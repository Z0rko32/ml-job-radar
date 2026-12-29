from __future__ import annotations

import asyncio
import base64
import email
import imaplib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from pathlib import Path

import httpx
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


_PLAIN_STUB_RE = re.compile(
    r"(?:включите\s+html|view\s+this\s+email\s+in\s+your\s+browser|open\s+in\s+browser|не\s+поддерживает\s+html)",
    re.IGNORECASE,
)


def _clean_html_to_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup.find_all(["script", "style", "head", "noscript", "title"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def _normalize_email_text(raw: str) -> str:
    text = re.sub(r"[\u2800\u200b\u200c\u200d\ufeff\u00ad\u034f\u00a0]+", " ", raw or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned_lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    text = "\n".join(cleaned_lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = re.sub(r"^(?:Письмо\s+Сообщение\s+в\s+письме\s*)+", "", text, flags=re.IGNORECASE)
    return text.strip()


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

    plain_text = _normalize_email_text("\n\n".join(plain_parts)) if plain_parts else ""
    html_text = (
        _normalize_email_text(_clean_html_to_text("\n".join(html_parts))) if html_parts else ""
    )

    if plain_text and html_text:
        if (
            len(plain_text) < 80 or _PLAIN_STUB_RE.search(plain_text)
        ) and len(html_text) > len(plain_text):
            return html_text
        return plain_text
    if plain_text:
        return plain_text
    if html_text:
        return html_text
    return ""


def _make_email_snippet(body: str, max_len: int = 2400) -> str:
    text = (body or "").strip()
    if len(text) <= max_len:
        return text
    min_cut = int(max_len * 0.75)
    window = text[:max_len]
    for sep in ("\n\n", "\n", ". ", " "):
        idx = window.rfind(sep)
        if idx >= min_cut:
            end = idx + 1 if sep == ". " else idx
            return text[:end].rstrip() + "..."
    return window.rstrip() + "..."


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

    snippet = _make_email_snippet(body, max_len=2400)
    return EmailEvent(
        uid=uid,
        sender=sender,
        subject=subject,
        snippet=snippet,
        full_body=(body or "").strip(),
        category=category,
        matched_vacancy_id=int(matched["id"]) if matched else None,
        matched_company=(matched.get("company") or "") if matched else "",
        matched_title=(matched.get("title") or "") if matched else "",
    )


def _fetch_mailbox_emails_sync(
    host: str,
    port: int,
    user: str,
    password: str,
    mailbox_label: str,
    db: JobDatabase,
    lookback_days: int = 3,
) -> list[EmailEvent]:
    events: list[EmailEvent] = []
    waiting = db.get_waiting_vacancies()
    since_str = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%d-%b-%Y")

    with imaplib.IMAP4_SSL(host, port) as imap:
        imap.login(user, password)
        # Strictly read-only: never marks emails as read or modifies mailbox
        imap.select("INBOX", readonly=True)
        status, data = imap.uid("search", None, f'(SINCE "{since_str}")')
        if status != "OK" or not data or not data[0]:
            return []

        uids = data[0].decode("ascii", errors="ignore").split()
        # Process newest 50 messages max per cycle
        for raw_uid in uids[-50:]:
            uid_key = f"{user}:{raw_uid}"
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
                db.mark_email_processed(uid_key, sender, subject, "ignored", None, body_text="")
                continue

            rowid = db.mark_email_processed(
                uid_key,
                sender,
                subject,
                event.category,
                event.matched_vacancy_id,
                body_text=body,
            )
            event.mailbox = mailbox_label
            event.email_rowid = rowid or None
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


async def _fetch_gmail_oauth_emails(
    token_path: Path,
    db: JobDatabase,
    lookback_days: int = 3,
    client: httpx.AsyncClient | None = None,
) -> list[EmailEvent]:
    """Read-only Gmail fetch reusing an existing local Google OAuth authorized_user token.json.

    Never modifies token_path and never sends/marks/deletes messages.
    """
    creds = json.loads(token_path.read_text(encoding="utf-8"))
    refresh_token = str(creds.get("refresh_token") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()
    client_secret = str(creds.get("client_secret") or "").strip()
    token_uri = str(creds.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
    if not (refresh_token and client_id and client_secret):
        raise ValueError("Gmail OAuth token.json missing refresh_token/client_id/client_secret")

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        tok_resp = await http.post(
            token_uri,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        tok_resp.raise_for_status()
        access_token = str(tok_resp.json().get("access_token") or "").strip()
        if not access_token:
            raise ValueError("Gmail OAuth refresh returned empty access_token")

        headers = {"Authorization": f"Bearer {access_token}"}
        list_resp = await http.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            params={"q": f"newer_than:{lookback_days}d", "maxResults": 30},
            headers=headers,
        )
        list_resp.raise_for_status()
        raw_refs = list_resp.json().get("messages") or []

        waiting = db.get_waiting_vacancies()
        events: list[EmailEvent] = []
        for ref in raw_refs:
            msg_id = str(ref.get("id") or "").strip()
            if not msg_id:
                continue
            uid_key = f"gmail_oauth:{msg_id}"
            if db.is_email_processed(uid_key):
                continue

            msg_resp = await http.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}",
                params={"format": "raw"},
                headers=headers,
            )
            msg_resp.raise_for_status()
            raw_b64 = str(msg_resp.json().get("raw") or "")
            if not raw_b64:
                continue
            raw_bytes = base64.urlsafe_b64decode(raw_b64 + "==")
            msg = email.message_from_bytes(raw_bytes)
            sender = _decode_mime_header(msg.get("From"))
            subject = _decode_mime_header(msg.get("Subject"))
            body = _extract_body_text(msg)

            event = classify_email(uid_key, sender, subject, body, waiting)
            if event is None:
                db.mark_email_processed(uid_key, sender, subject, "ignored", None, body_text="")
                continue

            rowid = db.mark_email_processed(
                uid_key,
                sender,
                subject,
                event.category,
                event.matched_vacancy_id,
                body_text=body,
            )
            event.mailbox = "Gmail"
            event.email_rowid = rowid or None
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
    finally:
        if owns_client:
            await http.aclose()


async def check_email_replies(settings: Settings, db: JobDatabase) -> list[EmailEvent]:
    """Async wrapper around read-only multi-mailbox check (Yandex IMAP + optional Gmail IMAP/OAuth)."""
    mailboxes: list[tuple[str, int, str, str, str]] = []
    if settings.imap_enabled:
        label = "Яндекс" if "yandex" in settings.imap_host.lower() else settings.imap_host
        mailboxes.append(
            (settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password, label)
        )
    if settings.gmail_imap_enabled:
        mailboxes.append(
            (
                settings.gmail_imap_host,
                settings.gmail_imap_port,
                settings.gmail_imap_user,
                settings.gmail_imap_password,
                "Gmail",
            )
        )
    use_gmail_oauth = settings.gmail_oauth_enabled and not settings.gmail_imap_enabled
    if not mailboxes and not use_gmail_oauth:
        return []

    all_events: list[EmailEvent] = []
    for host, port, user, password, label in mailboxes:
        try:
            events = await asyncio.to_thread(
                _fetch_mailbox_emails_sync, host, port, user, password, label, db
            )
            all_events.extend(events)
        except Exception as exc:
            logger.warning("IMAP reply check failed for %s (%s): %r", label, user, exc)
    if use_gmail_oauth and settings.gmail_oauth_token_path is not None:
        try:
            events = await _fetch_gmail_oauth_emails(settings.gmail_oauth_token_path, db)
            all_events.extend(events)
        except Exception as exc:
            logger.warning("Gmail OAuth reply check failed: %r", exc)
    return all_events
