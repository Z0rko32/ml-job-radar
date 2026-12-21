from __future__ import annotations

import json
import logging
import re

import httpx

from job_radar.config import ProfileConfig, Settings
from job_radar.models import ScoredVacancy, Vacancy

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

_SYSTEM_PROMPT = """Ты — карьерный ассистент студента 4 курса по направлению «Машинное обучение и ИИ» (Python, PyTorch, TensorFlow, Scikit-learn, NLP, локальные LLM/Ollama, Whisper, SQL, FastAPI, Docker).

Оцени вакансию от 1 до 10 по тому, насколько она подходит для отклика стажёру / junior ML/DS/MLOps/AI-инженеру, и верни СТРОГО валидный JSON:
{
  "score": <целое число 1..10>,
  "summary": ["<плюс: что совпадает по стеку/задачам>", "<минус или нюанс: чего может не хватать>"],
  "cover_letter": "<живое короткое сопроводительное 3-5 предложений на русском с опорой на реальные проекты кандидата>"
}

Шкала оценок (учитывай, что у кандидата сильные пет-проекты, а коммерческого опыта ещё нет — это нормально для стажёра/джуна):
- 9-10: стажировка или junior в ML / Data Science / AI / LLM / MLOps (полная удалёнка или Ростов-на-Дону).
- 7-8: junior / junior+ в ML / DS / LLM / AI / Python+AI, либо позиция без жёсткого грейда с подходящим стеком (Python, SQL, NLP/LLM, PyTorch, FastAPI, Docker).
- 5-6: смежная junior Data/Python/Analytics роль или позиция на вырост (1-2 года опыта, без жёсткого требования 3+ лет).
- 1-3: НЕ подходит — чистый Middle/Senior/Lead, требуется 3+ лет коммерческого опыта, нужно менторить младших, требуется офис не в Ростове-на-Дону (даже только на испытательный срок), либо это вообще не разработка/ML/Data.

Правила для cover_letter:
- НЕ выдумывай коммерческий опыт или технологии, которых нет в резюме кандидата.
- Пиши честно и по делу от лица студента 4 курса ДГТУ, упомяни 1-2 наиболее подходящих проекта из резюме и добавь ссылку GitHub: https://github.com/Z0rko32
"""

_NON_SCAM_RE = re.compile(
    r"^(?:\[\s*\]|нет\s*(?:явн\w+\s+)?признак|признак\w*\s+мошеннич\w*\s+нет|нет$|отсутств|не\s+обнаруж|не\s+выявл|none\b|no\b|"
    r"локация\s+не|зарплата\s+не|нет\s+указания|источник\s+вакансии\s+не|недостаточно\s+информации|poster\b)",
    re.IGNORECASE,
)


def _clean_llm_scam_flags(raw_flags: object) -> list[str]:
    if not isinstance(raw_flags, list):
        return []
    cleaned: list[str] = []
    for item in raw_flags:
        s = str(item or "").strip()
        if not s or _NON_SCAM_RE.search(s):
            continue
        cleaned.append(s)
    return cleaned


def build_fallback_cover_letter(vacancy: Vacancy, profile: ProfileConfig) -> str:
    c = profile.candidate
    return (
        f"Здравствуйте! Заинтересовала позиция «{vacancy.title}». "
        f"Учусь на 4 курсе ДГТУ по направлению «Машинное обучение и ИИ», "
        f"работаю с Python, PyTorch/TensorFlow, Scikit-learn, NLP/LLM, SQL, FastAPI и Docker "
        f"(из проектов: микросервис Whisper + локальная LLM на FastAPI/Docker и MLP-классификатор на 20k+ матчей). "
        f"Готов быстро включиться в задачи и выполнить тестовое задание. "
        f"GitHub: {c.github}"
    )


def _parse_llm_json(content: str) -> dict:
    cleaned = (content or "").strip()
    fence_match = _FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("LLM output is not a JSON object")
    return data


async def score_vacancy(
    vacancy: Vacancy,
    profile: ProfileConfig,
    settings: Settings,
    scam_flags: list[str],
    client: httpx.AsyncClient,
) -> ScoredVacancy:
    user_prompt = (
        f"РЕЗЮМЕ КАНДИДАТА:\n{profile.candidate.resume_text}\n\n"
        f"ВАКАНСИЯ:\n"
        f"Название: {vacancy.title}\n"
        f"Компания: {vacancy.company or 'не указана'}\n"
        f"Локация: {vacancy.location or 'не указана'}\n"
        f"Зарплата: {vacancy.salary or 'не указана'}\n"
        f"Источник: {vacancy.source}\n"
        f"Описание:\n{vacancy.description[:2500]}"
    )

    endpoint = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    body = {
        "model": settings.llm_model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "think": False,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=body,
            timeout=settings.llm_timeout_seconds,
        )
        resp.raise_for_status()
        raw_content = resp.json()["choices"][0]["message"]["content"]
        parsed = _parse_llm_json(raw_content)

        score_val = int(parsed.get("score", 5))
        score_val = max(1, min(10, score_val))
        summary = [str(x).strip() for x in (parsed.get("summary") or []) if str(x).strip()][:4]
        cover_letter = str(parsed.get("cover_letter") or "").strip() or build_fallback_cover_letter(
            vacancy, profile
        )
        llm_scam = _clean_llm_scam_flags(parsed.get("scam_flags"))
        merged_flags = list(dict.fromkeys([*scam_flags, *llm_scam]))

        return ScoredVacancy(
            vacancy=vacancy,
            score=score_val,
            summary=summary,
            cover_letter=cover_letter,
            scam_flags=merged_flags,
            llm_used=True,
        )
    except Exception as exc:
        logger.warning("LLM scoring fallback for %s (%s): %r", vacancy.external_id, vacancy.title, exc)
        return ScoredVacancy(
            vacancy=vacancy,
            score=None,
            summary=["Прошла базовый фильтр (ML/DS/MLOps, без сеньорских требований)"],
            cover_letter=build_fallback_cover_letter(vacancy, profile),
            scam_flags=list(scam_flags),
            llm_used=False,
        )


_QUESTION_SYSTEM_PROMPT = """Ты помогаешь кандидату (Радион, 20 лет, студент 4 курса ДГТУ «Машинное обучение и ИИ», Ростов-на-Дону, готов удалённо или в Ростове) отвечать на вопросы в форме отклика HeadHunter.
Правила:
- Имя кандидата пишется строго через «А» — Радион (никогда не «Родион»!).
- Отвечай строго от первого лица, кратко (1-3 предложения), вежливо, без канцелярита.
- НЕ выдумывай коммерческий опыт и технологии, которых нет в резюме. Проектный опыт в ДГТУ и пет-проекты (sat-change-monitor U-Net/MLflow/DVC, logivoice_ai Faster-Whisper+FAISS RAG+Ollama+FastAPI, dota2-match-predictor, SQL, Docker) упоминай уверенно.
- Если спрашивают про зарплатные ожидания — отвечай гибко: «Ориентируюсь на вилку компании для стажёра/джуна, готов обсудить на собеседовании».
- Если спрашивают ФИО, город, контакты, Telegram, email или GitHub — отвечай коротко и точно по данным кандидата.
- Если переданы варианты ответа (options), верни строго JSON: {"choice_index": <индекс 0..N-1>}.
- Если это открытый текстовый вопрос, верни строго JSON: {"answer": "<текст ответа>"}.
"""


def _deterministic_personal_answer(
    question_text: str,
    profile: ProfileConfig,
    settings: Settings,
) -> str | None:
    """Return exact typo-free contact/name values for simple single-field questions."""
    q = (question_text or "").strip().lower()
    if not q or len(q) > 120:
        return None
    hits: list[str] = []
    if ("ссылк" in q and "резюме" in q) or "resume url" in q or "resume link" in q:
        if profile.candidate.hh_resume_url:
            hits.append(profile.candidate.hh_resume_url)
    if any(k in q for k in ("github", "гитхаб", "репозитор")):
        if profile.candidate.github:
            hits.append(profile.candidate.github)
    if any(k in q for k in ("telegram", "телеграм", "тг", " tg")):
        if profile.candidate.telegram:
            hits.append(profile.candidate.telegram)
    if any(k in q for k in ("e-mail", "email", "почт")):
        if settings.imap_user:
            hits.append(settings.imap_user)
    if any(k in q for k in ("телефон", "номер", "phone")):
        if settings.candidate_phone:
            hits.append(settings.candidate_phone)
    if any(k in q for k in ("фио", "фамилия и имя", "как вас зовут", "ваше имя")):
        if profile.candidate.name:
            hits.append(profile.candidate.name)
    # Only short-circuit when the question asks for a single exact field
    if len(hits) == 1:
        return hits[0]
    return None


async def answer_hh_question(
    question_text: str,
    options: list[str],
    vacancy: Vacancy,
    profile: ProfileConfig,
    settings: Settings,
    client: httpx.AsyncClient,
) -> str | int | None:
    """Use exact rules for personal fields and local LLM for other HH screening questions."""
    q_clean = (question_text or "").strip()
    if not q_clean:
        return None

    if not options:
        exact = _deterministic_personal_answer(q_clean, profile, settings)
        if exact:
            return exact

    opts_block = ""
    if options:
        opts_lines = "\n".join(f"{idx}: {opt}" for idx, opt in enumerate(options))
        opts_block = f"\nВАРИАНТЫ ОТВЕТА (выбери лучший индекс):\n{opts_lines}"

    contact_parts = [f"ФИО: {profile.candidate.name}"]
    if profile.candidate.city:
        contact_parts.append(f"Город: {profile.candidate.city}")
    if settings.candidate_phone:
        contact_parts.append(f"Телефон: {settings.candidate_phone}")
    if profile.candidate.telegram:
        contact_parts.append(f"Telegram: {profile.candidate.telegram}")
    if profile.candidate.github:
        contact_parts.append(f"GitHub: {profile.candidate.github}")
    if settings.imap_user:
        contact_parts.append(f"Email: {settings.imap_user}")
    contacts_line = " | ".join(contact_parts)

    user_prompt = (
        f"КОНТАКТЫ КАНДИДАТА: {contacts_line}\n"
        f"РЕЗЮМЕ:\n{profile.candidate.resume_text}\n\n"
        f"ВАКАНСИЯ: {vacancy.title} ({vacancy.company})\n"
        f"ВОПРОС РАБОТОДАТЕЛЯ:\n{q_clean}{opts_block}"
    )
    endpoint = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    body = {
        "model": settings.llm_model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "think": False,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": _QUESTION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=body,
            timeout=settings.llm_timeout_seconds,
        )
        resp.raise_for_status()
        parsed = _parse_llm_json(resp.json()["choices"][0]["message"]["content"])
        if options:
            idx = int(parsed.get("choice_index", 0))
            if 0 <= idx < len(options):
                return idx
            return 0
        answer = str(parsed.get("answer") or "").strip()
        return answer[:900] if answer else None
    except Exception as exc:
        logger.warning("LLM question answering failed: %r", exc)
        return None
