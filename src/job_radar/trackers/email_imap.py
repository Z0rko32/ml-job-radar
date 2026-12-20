from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message

from bs4 import BeautifulSoup

from job_radar.config import Settings
from job_radar.models import EmailEvent
from job_radar.storage.db import JobDatabase

logger = logging.getLogger(__name__)

_JOB_SENDER_RE = re.compile(
    r"(?:@hh\.ru|@headhunter\.ru|@career\.habr\.com|@habr\.com|@getmatch\.ru|@superjob\.ru)",
    re.IGNORECASE,
)
_RECRUITING_SUBJECT_RE = re.compile(
    r"(?:приглашени|собеседован|интервью|тестов\w+\s+задан|отклик|ваканси|стажировк|hr\b|рекрутер|отказ)",
    re.IGNORECASE,
)
_INTERVIEW_RE = re.compile(
    r"(?:приглашени|приглашаем\s+вас|собеседован|техническ\w+\s+интервью|созвон|яндекс\.?\s*телемост|google\s+meet|zoom)",
    re.IGNORECASE,
)
_TEST_TASK_RE = re.compile(
    r"(?:тестов\w+\s+задан|выполнить\s+тестов|test\s+task|практическ\w+\s+задан)",
    re.IGNORECASE,
)
_REJECTION_RE = re.compile(
    r"(?:к\s+сожалению[^.\n]{0,80}(?:не\s+готов|не\s+смож|выбрали|отказ)|"
    r"отказ\s+по\s+вакансии|приняли\s+решение\s+продолжить\s+с\s+другим|"
    r"не\s+готовы\s+пригласить)",
    re.IGNORECASE,
)
_REPLY_RE = re.compile(
    r"(?:новое\s+сообщени|работодатель\s+написал|ответ\s+на\s+отклик|чат\s+по\s+вакансии|просмотрел\s+ваш\s+отклик)",
    re.IGNORECASE,
)
_HH_ID_RE = re.compile(r"hh\.ru/vacancy/(\d+)")
_HABR_ID_RE = re.compile(r"career\.habr\.com/vacancies/(\d+)")


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, encoding in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(encoding or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return " ".join(parts).strip()


def _extract_body_text(msg: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        text = "\n".join(plain_parts)
    elif html_parts:
        text = BeautifulSoup("\n".join(html_parts), "html.parser").get_text(" ", strip=True)
    else:
        text = ""
    # Strip invisible email preheader spacers (e.g. HH.ru Braille blanks \u2800, zero-width chars)
    text = re.sub(r"[\u2800\u200b\u200c\u200d\ufeff\u00ad\u034f\u00a0]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(?:Письмо\s+Сообщение\s+в\s+письме\s*)+", "", text, flags=re.IGNORECASE)
    return text.strip()


def _match_vacancy(full_text: str, waiting_vacancies: list[dict]) -> dict | None:
    # 1. Exact ID match via HH or Habr URL inside email body
    hh_ids = set(_HH_ID_RE.findall(full_text))
    habr_ids = set(_HABR_ID_RE.findall(full_text))
    for v in waiting_vacancies:
        if v["source"] == "hh" and v["external_id"] in hh_ids:
            return v
        if v["source"] == "habr" and v["external_id"] in habr_ids:
            return v

    # 2. Fuzzy match by company name or vacancy title (length >= 4)
    text_l = full_text.lower()
    for v in waiting_vacancies:
        company = (v.get("company") or "").strip().lower()
        if len(company) >= 4 and company in text_l:
            return v
        title = (v.get("title") or "").strip().lower()
        if len(title) >= 8 and title in text_l:
            return v
    return None


def classify_email(
    uid: str,
    sender: str,
    subject: str,
    body: str,
    waiting_vacancies: list[dict],
) -> EmailEvent | None:
    """Classify an incoming email into a job-search event, or None if unrelated."""
    full_text = f"{subject}\n{body}"
    matched = _match_vacancy(full_text, waiting_vacancies)
    is_job_sender = bool(_JOB_SENDER_RE.search(sender or ""))
    is_job_subject = bool(_RECRUITING_SUBJECT_RE.search(subject or ""))

    if not matched and not is_job_sender and not is_job_subject:
        return None

    # Priority: rejection -> interview -> test_task -> reply
    if _REJECTION_RE.search(full_text):
        category = "rejection"
    elif _INTERVIEW_RE.search(full_text):
        category = "interview"
    elif _TEST_TASK_RE.search(full_text):
        category = "test_task"
    elif _REPLY_RE.search(full_text) or matched is not None:
        category = "reply"
    else:
        return None

    snippet = body[:350].strip()
    return EmailEvent(
        uid=uid,
        sender=sender,
        subject=subject,
        snippet=snippet,
        category=category,
        matched_vacancy_id=int(matched["id"]) if matched else None,
        matched_company=(matched.get("company") or "") if matched else "",
        matched_title=(matched.get("title") or "") if matched else "",
    )


def _fetch_recent_emails_sync(settings: Settings, db: JobDatabase, lookback_days: int = 3) -> list[EmailEvent]:
    events: list[EmailEvent] = []
    waiting = db.get_waiting_vacancies()
    since_str = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%d-%b-%Y")

    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as imap:
        imap.login(settings.imap_user, settings.imap_password)
        # Strictly read-only: never marks emails as read or modifies mailbox
        imap.select("INBOX", readonly=True)
        status, data = imap.uid("search", None, f'(SINCE "{since_str}")')
        if status != "OK" or not data or not data[0]:
            return []

        uids = data[0].decode("ascii", errors="ignore").split()
        # Process newest 50 messages max per cycle
        for raw_uid in uids[-50:]:
            uid_key = f"{settings.imap_user}:{raw_uid}"
            if db.is_email_processed(uid_key):
                continue

            f_status, msg_data = imap.uid("fetch", raw_uid, "(RFC822)")
            if f_status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue

            msg = email.message_from_bytes(msg_data[0][1])
            sender = _decode_mime_header(msg.get("From"))
            subject = _decode_mime_header(msg.get("Subject"))
            body = _extract_body_text(msg)

            event = classify_email(uid_key, sender, subject, body, waiting)
            if event is None:
                db.mark_email_processed(uid_key, sender, subject, "ignored", None)
                continue

            db.mark_email_processed(
                uid_key, sender, subject, event.category, event.matched_vacancy_id
            )
            if event.matched_vacancy_id is not None:
                status_map = {
                    "interview": "interview",
                    "test_task": "test_task",
                    "reply": "replied",
                    "rejection": "rejected_by_employer",
                }
                new_status = status_map.get(event.category, "replied")
                db.record_employer_event(
                    event.matched_vacancy_id,
                    new_status,
                    f"{subject}: {event.snippet}",
                )
            events.append(event)

    return events


async def check_email_replies(settings: Settings, db: JobDatabase) -> list[EmailEvent]:
    """Async wrapper around read-only IMAP check."""
    if not settings.imap_enabled:
        return []
    try:
        return await asyncio.to_thread(_fetch_recent_emails_sync, settings, db)
    except Exception as exc:
        logger.warning("IMAP reply check failed: %r", exc)
        return []
