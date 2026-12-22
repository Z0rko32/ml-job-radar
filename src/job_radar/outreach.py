from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import random
import re
import ssl
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from job_radar.applier.email_smtp import send_custom_email
from job_radar.config import ProfileConfig, Settings, load_profile, load_settings
from job_radar.pipeline.llm import _parse_llm_json
from job_radar.storage.db import JobDatabase

logger = logging.getLogger(__name__)

DEFAULT_TARGETS_CSV = Path("data/outreach_targets.csv")
DEFAULT_DRAFTS_MD = Path("data/outreach_drafts.md")
CSV_FIELDNAMES = (
    "company",
    "url",
    "careers_url",
    "contact_email",
    "contact_name",
    "focus",
    "status",
    "notes",
)
HARD_MAX_EMAILS_PER_DAY = 7
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}

_PROJECT_CATALOG: dict[str, tuple[tuple[str, ...], str]] = {
    "Sat Change Monitor": (
        (
            "computer vision",
            "cv",
            "компьютерн",
            "сегментац",
            "детекц",
            "спутник",
            "изображ",
            "видео",
            "opencv",
            "yolo",
            "u-net",
        ),
        "Sat Change Monitor (github.com/Z0rko32/sat-change-monitor) — детекция изменений "
        "застройки на спутниковых снимках (U-Net ResNet34, LEVIR-CD+, F1=0.7826, DVC, MLflow, "
        "FastAPI, Docker, GitHub Actions CI, 47 тестов).",
    ),
    "LogiVoice AI": (
        (
            "llm",
            "rag",
            "голос",
            "whisper",
            "speech",
            "nlp",
            "чат-бот",
            "ассистент",
            "эмбеддинг",
            "faiss",
        ),
        "LogiVoice AI (github.com/Z0rko32/logivoice_ai) — автономный голосовой RAG-ассистент "
        "без платных API: Faster-Whisper (CUDA int8) -> rubert-tiny2 + FAISS -> локальная "
        "Llama 3.1:8B (Ollama) -> FastAPI + Docker Compose (ответ 4–6 сек на RTX 3060 Ti).",
    ),
    "ML Job Radar": (
        (
            "агент",
            "agent",
            "автоматизац",
            "вайбкод",
            "playwright",
            "telegram",
            "парсинг",
            "rpa",
            "crm",
            "fastapi",
            "бэкенд",
        ),
        "ML Job Radar (github.com/Z0rko32/ml-job-radar) — автономный Python-агент мониторинга "
        "вакансий и автооткликов (aiogram 3, httpx, Playwright, SQLite, локальная Qwen 3.5:9B, "
        "IMAP/SMTP, 56 автотестов).",
    ),
    "Dota 2 Match Predictor": (
        (
            "таблич",
            "классическ",
            "скоринг",
            "прогноз",
            "аналитик",
            "data science",
            "bi",
            "sql",
            "рекомендац",
        ),
        "Dota 2 Match Predictor (github.com/Z0rko32/dota2-match-predictor) — датасет 20 000+ "
        "матчей через OpenDota API и SQL, 15 динамических признаков, MLP на TensorFlow/Keras "
        "(~75% accuracy) и веб-инференс на Flask.",
    ),
}

_OUTREACH_SYSTEM_PROMPT = """Ты помогаешь студенту 4 курса ДГТУ (Радион Кныш, направление «Машинное обучение и ИИ») написать короткое, живое, персональное холодное письмо в российскую AI/ML-компанию или студию автоматизации.

Верни СТРОГО валидный JSON:
{
  "subject": "<короткая тема письма, 3–7 слов, без спам-триггеров и восклицательных знаков>",
  "body": "<текст письма на русском, 4–6 предложений>"
}

Жёсткие правила:
- Ровно 4–6 предложений. Без воды, канцелярита и списка из 10 технологий.
- ЗАПРЕЩЕНЫ шаблонные ИИ-вступления и канцелярит: «Я с большим интересом изучил», «Буду рад стать частью вашей команды», «Меня вдохновляет», «Позвольте представиться», «Уверен, что мой опыт идеально подойдёт», «буду благодарен за», «уместен для ваших задач», «готов рассмотреть возможность».
- Не злоупотребляй словом-паразитом «уже» (максимум 1 раз на письмо, лучше вообще без него).
- Начни сразу по делу (если известно имя контакта — обратись по имени).
- Упомяни ТОЛЬКО ОДИН выбранный проект (его передадут в сообщении) с конкретными фактами, не выдумывай коммерческий опыт.
- В конце — простой понятный призыв к действию: выполнить небольшое тестовое задание или коротко созвониться на 10–15 минут.
- Не дублируй подпись с контактами в конце — она добавится автоматически.
"""


def load_targets_csv(csv_path: Path) -> list[dict[str, str]]:
    path = Path(csv_path)
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows: list[dict[str, str]] = []
        seen_emails: set[str] = set()
        for raw in reader:
            row = {k: str(v or "").strip() for k, v in raw.items() if k}
            norm_email = row.get("contact_email", "").strip().lower()
            if not norm_email or not row.get("company"):
                continue
            if norm_email in seen_emails:
                continue
            seen_emails.add(norm_email)
            row["contact_email"] = norm_email
            rows.append(row)
        return rows


def sync_csv_to_db(csv_path: Path, db: JobDatabase) -> int:
    rows = load_targets_csv(csv_path)
    for row in rows:
        db.upsert_outreach_target(
            company=row.get("company", ""),
            contact_email=row.get("contact_email", ""),
            url=row.get("url", ""),
            careers_url=row.get("careers_url", ""),
            contact_name=row.get("contact_name", ""),
            focus=row.get("focus", ""),
            status=row.get("status", "new") or "new",
            notes=row.get("notes", ""),
        )
    return len(rows)


def update_csv_statuses(csv_path: Path, status_by_email: dict[str, str]) -> None:
    path = Path(csv_path)
    if not path.exists() or not status_by_email:
        return
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or CSV_FIELDNAMES)
        rows = list(reader)

    changed = False
    for row in rows:
        email = (row.get("contact_email") or "").strip().lower()
        if email in status_by_email and row.get("status") != status_by_email[email]:
            row["status"] = status_by_email[email]
            changed = True

    if not changed:
        return

    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def extract_clean_html_text(html: str, max_chars: int = 1200) -> str:
    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


async def fetch_company_context(url: str, careers_url: str, client: httpx.AsyncClient) -> str:
    parts: list[str] = []
    targets: list[tuple[str, str, int]] = []
    main_url = (url or "").strip()
    car_url = (careers_url or "").strip()
    if main_url.startswith(("http://", "https://")):
        targets.append(("Главная", main_url, 1200))
    if car_url.startswith(("http://", "https://")) and car_url != main_url:
        targets.append(("Карьера", car_url, 1000))

    for label, target_url, limit in targets:
        try:
            resp = await client.get(
                target_url,
                headers=_BROWSER_HEADERS,
                follow_redirects=True,
                timeout=12.0,
            )
            resp.raise_for_status()
            snippet = extract_clean_html_text(resp.text, max_chars=limit)
            if snippet:
                parts.append(f"[{label}] {snippet}")
        except (httpx.HTTPError, ssl.SSLError, OSError) as exc:
            logger.warning("Failed fetching outreach context %s: %s", target_url, exc)
    return "\n\n".join(parts)[:2200]


def select_best_project(focus: str, site_context: str, notes: str = "") -> tuple[str, str]:
    blob = f"{focus} {notes} {site_context}".lower()
    best_name = "ML Job Radar"
    best_hits = 0
    for proj_name, (keywords, _pitch) in _PROJECT_CATALOG.items():
        hits = sum(1 for kw in keywords if kw in blob)
        if hits > best_hits:
            best_hits = hits
            best_name = proj_name
    return best_name, _PROJECT_CATALOG[best_name][1]


def build_fallback_outreach_email(
    target: dict,
    project_name: str,
    project_pitch: str,
    profile: ProfileConfig,
) -> tuple[str, str]:
    company = target.get("company") or "вашей команде"
    name = (target.get("contact_name") or "").strip()
    greeting = f"{name}, добрый день!" if name else "Добрый день!"
    subject = f"Стажировка или Junior ML/Python в {company}"
    body = (
        f"{greeting} Пишу напрямую — учусь на 4 курсе ДГТУ по направлению «Машинное обучение и ИИ» "
        f"и ищу первую стажировку или junior-роль на удалёнке.\n"
        f"Из свежих проектов ближе всего к вашим задачам {project_pitch}\n"
        f"Приложил резюме в PDF; буду рад сделать небольшое тестовое задание или коротко "
        f"созвониться на 10–15 минут, если сейчас ищете джуна/стажёра."
    )
    return subject, body


async def generate_outreach_email(
    target: dict,
    site_context: str,
    profile: ProfileConfig,
    settings: Settings,
    client: httpx.AsyncClient,
) -> tuple[str, str, str, bool]:
    project_name, project_pitch = select_best_project(
        target.get("focus", ""),
        site_context,
        target.get("notes", ""),
    )
    user_prompt = (
        f"КОМПАНИЯ: {target.get('company', '')}\n"
        f"КОНТАКТ: {target.get('contact_name', '') or 'не указано'}\n"
        f"ФОКУС: {target.get('focus', '') or 'AI/ML'}\n"
        f"ЗАМЕТКИ: {target.get('notes', '') or 'нет'}\n"
        f"КОНТЕКСТ С САЙТА:\n{site_context or '(сайт не удалось прочитать — ориентируйся на фокус компании)'}\n\n"
        f"ВЫБРАННЫЙ ПРОЕКТ (упомяни только его):\n{project_pitch}"
    )

    endpoint = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    payload = {
        "model": settings.llm_model,
        "temperature": 0.35,
        "response_format": {"type": "json_object"},
        "think": False,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": _OUTREACH_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=payload,
            timeout=settings.llm_timeout_seconds,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = _parse_llm_json(content)
        subject = str(parsed.get("subject") or "").strip().replace("!", "")
        body = str(parsed.get("body") or "").strip()
        if not subject or not body or len(body) < 40:
            raise ValueError("Empty outreach draft from LLM")
        return project_name, subject, body, False
    except Exception as exc:
        logger.warning("Outreach LLM fallback for %s: %s", target.get("company"), exc)
        subject, body = build_fallback_outreach_email(target, project_name, project_pitch, profile)
        return project_name, subject, body, True


def write_drafts_markdown(drafts: list[dict], output_path: Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Черновики cold outreach",
        "",
        "Проверь тексты ниже. Чтобы разрешить отправку, поменяй `status` на `approved`",
        "в `data/outreach_targets.csv` и запусти:",
        "",
        "```powershell",
        "uv run python outreach.py --send --dry-run",
        "uv run python outreach.py --send",
        "```",
        "",
    ]
    if not drafts:
        lines.append("_Пока нет подготовленных черновиков._")
    for idx, d in enumerate(drafts, 1):
        is_fallback = bool(d.get("is_fallback"))
        fb_badge = " [FALLBACK — проверить вручную]" if is_fallback else ""
        meta_lines = [
            f"## {idx}. {d['company']} (`{d['status']}`){fb_badge}",
            f"- **Кому:** `{d['contact_email']}`"
            + (f" ({d['contact_name']})" if d.get("contact_name") else ""),
            f"- **Выбранный проект:** {d.get('selected_project') or '—'}",
            f"- **Тема:** {d.get('subject') or '—'}",
        ]
        if is_fallback:
            meta_lines.append("- **Источник текста:** ⚠️ Fallback-шаблон (Ollama была недоступна)")
        lines.extend(
            [
                *meta_lines,
                "",
                d.get("body") or "",
                "",
                "---",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


async def run_prepare(
    csv_path: Path,
    drafts_path: Path,
    settings: Settings,
    profile: ProfileConfig,
    db: JobDatabase,
    client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    synced = sync_csv_to_db(csv_path, db)
    pending = db.list_outreach_targets(statuses=("new",))
    prepared = 0

    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=20.0)
    try:
        assert client is not None
        for target in pending:
            site_ctx = await fetch_company_context(
                target.get("url", ""),
                target.get("careers_url", ""),
                client,
            )
            project_name, subject, body, is_fallback = await generate_outreach_email(
                target, site_ctx, profile, settings, client
            )
            db.save_outreach_draft(
                contact_email=target["contact_email"],
                site_context=site_ctx,
                selected_project=project_name,
                subject=subject,
                body=body,
                status="draft_ready",
                is_fallback=is_fallback,
            )
            prepared += 1
    finally:
        if own_client and client is not None:
            await client.aclose()

    drafts = db.list_outreach_targets(statuses=("draft_ready", "approved"))
    write_drafts_markdown(drafts, drafts_path)
    return {"synced": synced, "prepared": prepared, "drafts_total": len(drafts)}


async def run_send(
    csv_path: Path,
    settings: Settings,
    profile: ProfileConfig,
    db: JobDatabase,
    dry_run: bool = True,
    max_emails: int = HARD_MAX_EMAILS_PER_DAY,
    delay_min: int = 180,
    delay_max: int = 420,
    sleep_fn=asyncio.sleep,
) -> dict[str, object]:
    sync_csv_to_db(csv_path, db)
    effective_cap = max(0, min(int(max_emails), HARD_MAX_EMAILS_PER_DAY))
    sent_last_24h = db.count_outreach_sent_last_24h()
    remaining = max(0, effective_cap - sent_last_24h)

    approved = db.list_outreach_targets(statuses=("approved",))
    to_process = approved[:remaining]
    sent_count = 0
    dry_run_count = 0
    errors: list[str] = []
    status_updates: dict[str, str] = {}

    for idx, target in enumerate(to_process):
        email = target["contact_email"]
        subject = target.get("subject") or ""
        body = target.get("body") or ""
        if not subject or not body:
            errors.append(f"{email}: пустой черновик (сначала запусти --prepare)")
            continue

        if idx > 0 and delay_max > 0:
            pause = random.uniform(max(0, delay_min), max(delay_min, delay_max))
            if dry_run:
                print(f"  [пауза между письмами: {delay_min}–{delay_max} сек]")
            else:
                await sleep_fn(pause)

        outcome = await send_custom_email(
            target_email=email,
            subject=subject,
            body=body,
            settings=settings,
            profile=profile,
            dry_run=dry_run,
        )
        print(f"[{outcome.status}] {target['company']} <{email}> — {outcome.reason}")

        if outcome.status == "dry_run":
            dry_run_count += 1
        elif outcome.status == "applied":
            db.mark_outreach_sent(email)
            status_updates[email.lower()] = "sent"
            sent_count += 1
        elif outcome.status == "captcha_or_auth":
            errors.append(outcome.reason)
            break
        else:
            errors.append(outcome.reason)

    if status_updates and not dry_run:
        update_csv_statuses(csv_path, status_updates)

    return {
        "approved": len(approved),
        "remaining_limit": remaining,
        "sent": sent_count,
        "dry_run": dry_run_count,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Personalized cold outreach for ML Job Radar")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true", help="Parse sites and generate drafts via Ollama")
    mode.add_argument("--send", action="store_true", help="Send approved outreach drafts via Yandex SMTP")
    parser.add_argument("--dry-run", action="store_true", help="Preview --send without sending emails")
    parser.add_argument("--csv", type=Path, default=DEFAULT_TARGETS_CSV, help="Path to targets CSV")
    parser.add_argument("--drafts", type=Path, default=DEFAULT_DRAFTS_MD, help="Path to drafts Markdown")
    parser.add_argument(
        "--max-emails",
        type=int,
        default=HARD_MAX_EMAILS_PER_DAY,
        help=f"Max emails per run (hard cap {HARD_MAX_EMAILS_PER_DAY})",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = _build_parser().parse_args(argv)
    settings = load_settings()
    profile = load_profile(settings.profile_path)
    db = JobDatabase(settings.db_path)
    db.init()

    if args.prepare:
        result = asyncio.run(run_prepare(args.csv, args.drafts, settings, profile, db))
        print(
            f"Prepared: synced={result['synced']}, new_drafts={result['prepared']}, "
            f"total_in_md={result['drafts_total']} -> {args.drafts}"
        )
    else:
        result = asyncio.run(
            run_send(
                args.csv,
                settings,
                profile,
                db,
                dry_run=bool(args.dry_run),
                max_emails=args.max_emails,
            )
        )
        print(
            f"Send done (dry_run={bool(args.dry_run)}): approved={result['approved']}, "
            f"remaining_limit={result['remaining_limit']}, sent={result['sent']}, "
            f"preview={result['dry_run']}, errors={len(result['errors'])}"
        )


if __name__ == "__main__":
    main()
