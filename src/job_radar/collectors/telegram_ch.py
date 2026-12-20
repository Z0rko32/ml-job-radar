from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from job_radar.config import ProfileConfig, Settings
from job_radar.models import Vacancy
from job_radar.storage.db import JobDatabase

logger = logging.getLogger(__name__)

_TG_USERNAME_RE = re.compile(r"(?<!\w)@([a-zA-Z][a-zA-Z0-9_]{3,31})\b")
_TG_USER_URL_RE = re.compile(r"^https?://t\.me/([a-zA-Z][a-zA-Z0-9_]{3,31})(?:\?.*)?$", re.IGNORECASE)
_IGNORE_USERNAMES = {
    "bot",
    "channel",
    "vacancy",
    "vacancies",
    "pyproglib",
    "py_problems_lib",
    "py_interview_lib",
    "devops_jobs",
    "devops_jobs_feed",
    "datajob",
    "foranalysts",
    "it_vakansii_jobs",
    "juniors_rabota_jobs",
    "data_science_ml_vakansii",
    "it_jobs_data_science_ml",
    "python_jobs",
}
_SKIP_TITLE_PREFIXES = (
    "публикатор:",
    "обсуждение:",
    "источник:",
    "канал:",
)
_SKIP_TITLE_EXACT = {
    "вакансия",
    "новая вакансия",
    "вакансии",
    "job",
    "hiring",
}
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}


def _is_valid_hr_username(uname: str, channel: str = "") -> bool:
    u = uname.lower().strip()
    if not u or u in _IGNORE_USERNAMES or u.endswith("bot"):
        return False
    if channel and u == channel.lower().strip("@"):
        return False
    return True


def extract_tg_contact(text: str, links: list[str] | None = None, channel: str = "") -> str:
    # Prefer @username mentions right after "Контакт / Откликнуться / Писать"
    contact_ctx = re.search(
        r"(?:контакт\w*|отклик\w*|писат\w*|связ\w*|tg|telegram|hr)[^\n@]{0,40}@([a-zA-Z][a-zA-Z0-9_]{3,31})\b",
        text or "",
        re.IGNORECASE,
    )
    if contact_ctx and _is_valid_hr_username(contact_ctx.group(1), channel):
        return f"https://t.me/{contact_ctx.group(1)}"

    for link in links or []:
        m = _TG_USER_URL_RE.match(link.strip())
        if m and _is_valid_hr_username(m.group(1), channel):
            return f"https://t.me/{m.group(1)}"

    for raw_word in re.findall(r"https?://t\.me/[a-zA-Z0-9_]+", text or "", re.IGNORECASE):
        m = _TG_USER_URL_RE.match(raw_word)
        if m and _is_valid_hr_username(m.group(1), channel):
            return f"https://t.me/{m.group(1)}"

    for uname in _TG_USERNAME_RE.findall(text or ""):
        if _is_valid_hr_username(uname, channel):
            return f"https://t.me/{uname}"
    return ""


def _parse_telethon_proxy(proxy_url: str) -> tuple | None:
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        return None
    scheme = (parsed.scheme or "socks5").lower()
    if scheme.startswith("socks5"):
        proto = "socks5"
    elif scheme.startswith("socks4"):
        proto = "socks4"
    else:
        proto = "http"
    return (proto, parsed.hostname, parsed.port, True, parsed.username, parsed.password)


def _extract_title_from_post(text: str) -> str:
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw:
            continue
        # Skip hashtag-only lines
        if all(tok.startswith("#") for tok in raw.split()):
            continue
        cleaned = re.sub(r"^[\W_]+", "", raw).strip()
        low = cleaned.lower()
        if len(cleaned) < 5:
            continue
        if low in _SKIP_TITLE_EXACT:
            continue
        if low.startswith(_SKIP_TITLE_PREFIXES):
            continue
        return cleaned[:120]
    return "Вакансия из Telegram"


def parse_tg_web_html(
    channel: str, html: str, min_id: int = 0
) -> tuple[list[Vacancy], int]:
    soup = BeautifulSoup(html or "", "html.parser")
    items: list[Vacancy] = []
    max_seen_id = min_id

    for wrap in soup.select("div.tgme_widget_message"):
        data_post = str(wrap.get("data-post") or "")
        if "/" not in data_post:
            continue
        try:
            msg_id = int(data_post.rsplit("/", 1)[1])
        except ValueError:
            continue
        if msg_id > max_seen_id:
            max_seen_id = msg_id
        if msg_id <= min_id:
            continue

        text_el = wrap.select_one("div.tgme_widget_message_text")
        if text_el is None:
            continue
        text = text_el.get_text("\n", strip=True)
        if not text:
            continue

        links = [
            str(a.get("href")).strip()
            for a in text_el.select("a")
            if a.get("href") and str(a.get("href")).startswith(("http://", "https://"))
        ]
        external_links = [
            lnk for lnk in links if "t.me/" not in lnk.lower() and lnk not in text
        ]
        full_desc = text
        if external_links:
            full_desc = f"{text}\n\nСсылки:\n" + "\n".join(external_links)

        time_el = wrap.select_one("time")
        published_at = str(time_el.get("datetime") or "") if time_el else ""
        contact = extract_tg_contact(text, links, channel=channel)

        items.append(
            Vacancy(
                source=f"telegram:{channel}",
                external_id=f"{channel}:{msg_id}",
                title=_extract_title_from_post(text),
                company="",
                url=f"https://t.me/{channel}/{msg_id}",
                description=full_desc,
                contact=contact,
                published_at=published_at,
            )
        )

    return items, max_seen_id


async def collect_telegram_web(
    profile: ProfileConfig,
    settings: Settings,
    db: JobDatabase,
    update_cursors: bool = False,
) -> list[Vacancy]:
    """Read-only collector via public t.me/s/<channel> web previews.

    Note: We intentionally read all ~20 recent posts on the preview page (min_id=0)
    and rely on SQLite `db.is_duplicate` during pipeline processing so that items
    deferred by `max_llm_per_run` are never permanently lost.
    """
    collected: list[Vacancy] = []
    proxy = settings.telegram_proxy or None
    async with httpx.AsyncClient(
        proxy=proxy,
        timeout=15.0,
        follow_redirects=False,
        headers=_BROWSER_HEADERS,
    ) as client:
        for channel in profile.telegram_channels:
            last_id = db.get_channel_cursor(channel) if update_cursors else 0
            try:
                resp = await client.get(f"https://t.me/s/{channel}")
                if resp.status_code != 200:
                    logger.info(
                        "TG web preview skipped @%s (status=%d)",
                        channel,
                        resp.status_code,
                    )
                    continue
                items, max_seen_id = parse_tg_web_html(
                    channel, resp.text, min_id=last_id
                )
                collected.extend(items)
                if update_cursors and max_seen_id > last_id:
                    db.set_channel_cursor(channel, max_seen_id)
            except Exception as exc:
                logger.warning("Failed web preview for @%s: %s", channel, exc)
    return collected


async def collect_telegram(
    profile: ProfileConfig,
    settings: Settings,
    db: JobDatabase,
    limit_per_channel: int = 25,
) -> list[Vacancy]:
    """Read-only Telegram channel collector (Telethon if configured, else t.me/s web preview)."""
    if not settings.telethon_enabled:
        return await collect_telegram_web(profile, settings, db, update_cursors=False)

    from telethon import TelegramClient

    settings.tg_session_path.parent.mkdir(parents=True, exist_ok=True)
    proxy = _parse_telethon_proxy(settings.telegram_proxy)
    client = TelegramClient(
        str(settings.tg_session_path),
        int(settings.tg_api_id),
        settings.tg_api_hash,
        proxy=proxy,
    )

    collected: list[Vacancy] = []
    await client.connect()
    try:
        if not await client.is_user_authorized():
            logger.warning(
                "Telethon session is not authorized yet. Run `uv run python -m job_radar.main --auth-tg` once."
            )
            return []

        for channel in profile.telegram_channels:
            last_id = db.get_channel_cursor(channel)
            try:
                async for msg in client.iter_messages(
                    channel, min_id=last_id, limit=limit_per_channel
                ):
                    if not msg.id or not (msg.message or "").strip():
                        continue
                    text = msg.message.strip()
                    title = _extract_title_from_post(text)
                    contact = extract_tg_contact(text, channel=channel)
                    post_url = f"https://t.me/{channel}/{msg.id}"
                    collected.append(
                        Vacancy(
                            source=f"telegram:{channel}",
                            external_id=f"{channel}:{msg.id}",
                            title=title,
                            company="",
                            url=post_url,
                            description=text,
                            contact=contact,
                            published_at=msg.date.isoformat() if msg.date else "",
                        )
                    )
            except Exception as exc:
                logger.warning("Failed reading TG channel @%s: %s", channel, exc)
    finally:
        await client.disconnect()

    return collected
