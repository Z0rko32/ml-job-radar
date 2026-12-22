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
        "IMAP/SMTP, pytest-покрытие).",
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

_OUTREACH_SYSTEM_PROMPT = """Ты пишешь короткое, живое холодное письмо ОТ ПЕРВОГО ЛИЦА от имени Радиона Кныша (студент 4 курса ДГТУ, направление «Машинное обучение и ИИ»).
Цель письма — попасть на стажировку или Junior ML / Python / AI-позицию (не продавать B2B-услугу и не предлагать внедрить продукт!).

Верни СТРОГО валидный JSON:
{
  "subject": "<короткая тема письма, 3–7 слов, без спам-триггеров и восклицательных знаков>",
  "body": "<текст письма на русском от 1-го лица, 4–6 предложений>"
}

Жёсткие правила:
- СТРОГО 1-е лицо («я учусь», «собрал проект», «ищу стажировку»). ЗАПРЕЩЕНО 3-е лицо («Пишу вам от Радиона Кныша», «Радион Кныш написал вам», «мой кандидат»).
- Тон кандидата на стажировку/Junior-роль, НЕ продажника. ЗАПРЕЩЕНЫ B2B-формулировки: «предлагаю внедрить», «сэкономить бюджет», «ваш продукт требует», «упростит интеграцию в ваши решения», «масштабировать ваш бизнес».
- Если КОНТАКТ указан как «не указано» или пуст — СТРОГО ЗАПРЕЩЕНО выдумывать любое имя получателя («Пётр», «Алексей», «Игорь», «Александр» и т.п.). Начни нейтрально: «Добрый день!» или «Здравствуйте!».
- Используй ТОЛЬКО факты, стек и метрики из блока «WHITELIST ФАКТОВ ВЫБРАННОГО ПРОЕКТА». ЗАПРЕЩЕНО выдумывать другие домены, цифры или метрики (например, не называй спутниковый проект медицинским и не путай свой учебный/пет-проект с продуктами компании).
- Ровно 4–6 предложений. Без воды, канцелярита и опечаток.
- ЗАПРЕЩЕНЫ шаблонные фразы и канцелярит: «Я с большим интересом изучил», «Буду рад стать частью вашей команды», «Меня вдохновляет», «Позвольте представиться», «Уверен, что мой опыт идеально подойдёт», «буду благодарен за», «уместен для ваших задач», «готов рассмотреть возможность».
- ЗАПРЕЩЕНО слово «уже» (0 раз на всё письмо).
- Коротко упомяни, что резюме приложено в PDF.
- Не пиши «вот ссылка» или «вот пример», если в тексте нет самого URL — ссылки на GitHub и контакты добавятся в подписи автоматически.
- В конце — простой призыв к действию: выполнить небольшое тестовое задание или коротко созвониться на 10–15 минут.
- Не дублируй подпись с контактами в конце — она добавится автоматически.
"""

_ALLOWED_OPENERS = {
    "здравствуйте",
    "добрый",
    "доброе",
    "доброй",
    "привет",
    "коллеги",
    "команда",
    "ребята",
}
_HALLUCINATED_NAME_RE = re.compile(
    r"^\s*([А-ЯЁ][а-яё]{2,15})\s*,\s*(?:добрый|доброе|доброй|здравствуй|привет|команда|ваш|[А-ЯЁA-Z])",
)
_THIRD_PERSON_PATTERNS = (
    re.compile(r"\bот\s+радиона\b", re.IGNORECASE),
    re.compile(r"радион\s+кныш.{0,45}(написал|разработал|ищет|предлагает|студент)", re.IGNORECASE),
)
_BANNED_PHRASES = (
    "предлагаю внедрить",
    "сэкономить бюджет",
    "ваш продукт требует",
    "я с большим интересом изучил",
    "буду рад стать частью вашей команды",
    "позвольте представиться",
    "уверен, что мой опыт идеально подойдёт",
    "уверен, что мой опыт идеально подойдет",
)
_UZHE_RE = re.compile(r"\bуже\b", re.IGNORECASE)
_DANGLING_LINK_RE = re.compile(
    r"\b(вот\s+ссылка|ссылка\s+на\s+репозиторий|вот\s+небольшой\s+пример)\b",
    re.IGNORECASE,
)
_CTA_RE = re.compile(
    r"(тестов(?:ое|ого|ому|ом|ую|ых)|созвон|обсуд|связ|напиш)",
    re.IGNORECASE,
)
_RESUME_RE = re.compile(r"(резюме|pdf)", re.IGNORECASE)


def validate_outreach_draft(
    subject: str,
    body: str,
    contact_name: str,
    company: str = "",
) -> list[str]:
    issues: list[str] = []
    subj = (subject or "").strip()
    text = (body or "").strip()
    if not subj:
        issues.append("пустая тема")
    if len(text) < 100 or len(text) > 1200:
        issues.append(f"неподходящая длина текста ({len(text)} симв., нужно 100–1200)")

    if not (contact_name or "").strip():
        m = _HALLUCINATED_NAME_RE.match(text)
        if m:
            candidate = m.group(1).lower()
            company_first = (company or "").strip().split()[0].lower() if (company or "").strip() else ""
            if candidate not in _ALLOWED_OPENERS and candidate != company_first:
                issues.append(f"выдуманное имя получателя «{m.group(1)}» при пустом contact_name")

    for pat in _THIRD_PERSON_PATTERNS:
        if pat.search(text):
            issues.append("упоминание себя в 3-м лице")
            break

    low = text.lower()
    for phrase in _BANNED_PHRASES:
        if phrase in low:
            issues.append(f"запрещённая/B2B-фраза «{phrase}»")

    if _UZHE_RE.search(text):
        issues.append("слово-паразит «уже»")

    if _DANGLING_LINK_RE.search(text) and "http" not in low and "github.com" not in low:
        issues.append("«висящая» ссылка без URL в тексте")

    if not _RESUME_RE.search(low):
        issues.append("нет упоминания резюме/PDF")

    if not _CTA_RE.search(low):
        issues.append("нет призыва к действию (тестовое или созвон)")

    return issues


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
    contact_name = (target.get("contact_name") or "").strip()
    company = (target.get("company") or "").strip()
    user_prompt = (
        f"КОМПАНИЯ: {company}\n"
        f"КОНТАКТ: {contact_name or 'не указано (имена получателей ЗАПРЕЩЕНЫ, начни нейтрально: «Добрый день!»)'}\n"
        f"ФОКУС: {target.get('focus', '') or 'AI/ML'}\n"
        f"ЗАМЕТКИ: {target.get('notes', '') or 'нет'}\n"
        f"КОНТЕКСТ С САЙТА:\n{site_context or '(сайт не удалось прочитать — ориентируйся на фокус компании)'}\n\n"
        f"WHITELIST ФАКТОВ ВЫБРАННОГО ПРОЕКТА (используй только этот проект и эти факты, ничего не додумывай):\n"
        f"{project_pitch}"
    )

    endpoint = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    messages = [
        {"role": "system", "content": _OUTREACH_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    try:
        last_issues: list[str] = []
        for attempt in range(2):
            payload = {
                "model": settings.llm_model,
                "temperature": 0.35 if attempt == 0 else 0.2,
                "response_format": {"type": "json_object"},
                "think": False,
                "reasoning_effort": "none",
                "messages": messages,
            }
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
            last_issues = validate_outreach_draft(subject, body, contact_name, company)
            if not last_issues:
                return project_name, subject, body, False
            if attempt == 0:
                logger.info(
                    "Outreach post-check retry for %s: %s",
                    company,
                    "; ".join(last_issues),
                )
                messages = [
                    *messages,
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": (
                            "Исправь черновик и верни ТОЛЬКО валидный JSON. Нарушения: "
                            + "; ".join(last_issues)
                            + ". Пиши строго от 1-го лица как кандидат на стажировку/Junior ML, "
                            "без выдуманных имён, без слова «уже», без B2B-продаж и без выдуманных доменов."
                        ),
                    },
                ]
        raise ValueError("Outreach draft failed post-check: " + "; ".join(last_issues))
    except Exception as exc:
        logger.warning("Outreach LLM fallback for %s: %s", company, exc)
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
            meta_lines.append(
                "- **Источник текста:** ⚠️ Fallback-шаблон (Ollama недоступна или черновик не прошёл пост-чек)"
            )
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


_DRAFT_HEADER_RE = re.compile(r"^##\s+\d+\.\s+(.+?)\s+\(")
_DRAFT_EMAIL_RE = re.compile(r"^-\s+\*\*Кому:\*\*\s+`([^`]+)`")
_DRAFT_SUBJECT_RE = re.compile(r"^-\s+\*\*Тема:\*\*\s+(.+)$")


def parse_drafts_markdown(text: str) -> list[dict[str, str]]:
    """Parse edited drafts from outreach_drafts.md into structured dicts."""
    sections = re.split(r"(?m)^(?=##\s+\d+\.\s+)", text or "")
    parsed: list[dict[str, str]] = []
    for sec in sections:
        lines = sec.splitlines()
        if not lines:
            continue
        hm = _DRAFT_HEADER_RE.match(lines[0].strip())
        if not hm:
            continue
        company = hm.group(1).strip()
        contact_email = ""
        subject = ""
        body_lines: list[str] = []
        in_body = False
        for raw_line in lines[1:]:
            stripped = raw_line.strip()
            if stripped == "---":
                break
            if not in_body:
                em = _DRAFT_EMAIL_RE.match(stripped)
                if em:
                    contact_email = em.group(1).strip().lower()
                    continue
                sm = _DRAFT_SUBJECT_RE.match(stripped)
                if sm:
                    subject = sm.group(1).strip()
                    continue
                if stripped.startswith("- **"):
                    continue
                if not stripped:
                    if contact_email or subject:
                        in_body = True
                    continue
                in_body = True
            body_lines.append(raw_line)
        body = "\n".join(body_lines).strip()
        if contact_email and subject and body:
            parsed.append(
                {
                    "company": company,
                    "contact_email": contact_email,
                    "subject": subject,
                    "body": body,
                }
            )
    return parsed


def import_drafts_markdown(drafts_path: Path, db: JobDatabase) -> dict[str, int]:
    """Safely sync manual edits from outreach_drafts.md into SQLite.

    Updates subject/body ONLY for rows matching both email and company name
    whose status is currently 'draft_ready' or 'approved'. Never modifies
    'sent', 'replied', 'new', or 'skipped' rows.
    """
    path = Path(drafts_path)
    if not path.exists():
        return {
            "parsed": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped_status": 0,
            "mismatched": 0,
            "not_found": 0,
        }
    items = parse_drafts_markdown(path.read_text(encoding="utf-8"))
    updated = 0
    unchanged = 0
    skipped_status = 0
    mismatched = 0
    not_found = 0

    for item in items:
        email = item["contact_email"]
        existing = db.get_outreach_by_email(email)
        if existing is None:
            not_found += 1
            continue
        if (existing.get("company") or "").strip().lower() != item["company"].strip().lower():
            logger.warning(
                "Skipping import for %s: company mismatch (md=%r, db=%r)",
                email,
                item["company"],
                existing.get("company"),
            )
            mismatched += 1
            continue
        if existing.get("status") not in ("draft_ready", "approved"):
            skipped_status += 1
            continue
        if item["subject"] == (existing.get("subject") or "") and item["body"] == (existing.get("body") or ""):
            unchanged += 1
            continue
        db.save_outreach_draft(
            contact_email=email,
            site_context=existing.get("site_context") or "",
            selected_project=existing.get("selected_project") or "",
            subject=item["subject"],
            body=item["body"],
            status=existing["status"],
            is_fallback=False,
        )
        updated += 1

    return {
        "parsed": len(items),
        "updated": updated,
        "unchanged": unchanged,
        "skipped_status": skipped_status,
        "mismatched": mismatched,
        "not_found": not_found,
    }


async def run_prepare(
    csv_path: Path,
    drafts_path: Path,
    settings: Settings,
    profile: ProfileConfig,
    db: JobDatabase,
    client: httpx.AsyncClient | None = None,
    force: bool = False,
) -> dict[str, int]:
    synced = sync_csv_to_db(csv_path, db)
    target_statuses = ("new", "draft_ready") if force else ("new",)
    pending = db.list_outreach_targets(statuses=target_statuses)
    prepared = 0
    fallbacks = 0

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
            if is_fallback:
                fallbacks += 1
    finally:
        if own_client and client is not None:
            await client.aclose()

    drafts = db.list_outreach_targets(statuses=("draft_ready", "approved"))
    write_drafts_markdown(drafts, drafts_path)
    return {
        "synced": synced,
        "prepared": prepared,
        "fallbacks": fallbacks,
        "drafts_total": len(drafts),
    }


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
    mode.add_argument(
        "--force-prepare",
        action="store_true",
        help="Regenerate drafts for new and draft_ready rows (keeps approved/sent/replied untouched)",
    )
    mode.add_argument(
        "--import-drafts",
        action="store_true",
        help="Import manual subject/body edits from drafts Markdown into SQLite (draft_ready/approved only)",
    )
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

    if args.prepare or args.force_prepare:
        result = asyncio.run(
            run_prepare(
                args.csv,
                args.drafts,
                settings,
                profile,
                db,
                force=bool(args.force_prepare),
            )
        )
        print(
            f"Prepared (force={bool(args.force_prepare)}): synced={result['synced']}, "
            f"new_drafts={result['prepared']}, fallbacks={result['fallbacks']}, "
            f"total_in_md={result['drafts_total']} -> {args.drafts}"
        )
    elif args.import_drafts:
        result = import_drafts_markdown(args.drafts, db)
        print(
            f"Imported from {args.drafts}: parsed={result['parsed']}, updated={result['updated']}, "
            f"unchanged={result['unchanged']}, skipped_status={result['skipped_status']}, "
            f"mismatched={result['mismatched']}, not_found={result['not_found']}"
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
