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
_HH_VACANCY_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)?hh\.ru/vacancy/(\d+)",
    re.IGNORECASE,
)
_HH_SHORTLINK_RE = re.compile(
    r"https?://my\.hh\.ru/b/[a-zA-Z0-9_-]+",
    re.IGNORECASE,
)
_BOT_SKIP_PHRASES = (
    "вам пришел отказ",
    "вам пришло приглашение",
    "ваше резюме",
    "отклик просмотрен",
)
_HABR_VACANCY_RE = re.compile(
    r"https?://career\.habr\.com/vacancies/(\d+)",
    re.IGNORECASE,
)
_GFORM_RE = re.compile(
    r"https?://(?:docs\.google\.com/forms/[^\s<>()]+|forms\.gle/[a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
_YFORM_RE = re.compile(
    r"https?://forms\.yandex\.(?:ru|com)/(?:u|cloud|surveys)/[^\s<>()]+",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(
    r"\b([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b",
)
_IGNORE_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "support", "abuse")
_IGNORE_EMAIL_FULL = {"info@hh.ru", "career@habr.com"}
_IGNORE_EMAIL_DOMAINS = {"example.com", "example.org", "sentry.io", "localhost"}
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
    "чтобы посмотреть подробную",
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


def extract_hh_url(text: str, links: list[str] | None = None) -> str:
    for candidate in [*(links or []), text or ""]:
        m = _HH_VACANCY_RE.search(candidate)
        if m:
            return f"https://hh.ru/vacancy/{m.group(1)}"
    return ""


async def resolve_hh_shortlink(url: str, client: httpx.AsyncClient) -> str:
    try:
        resp = await client.get(url, follow_redirects=False, timeout=10.0)
        loc = resp.headers.get("location") or ""
        return extract_hh_url(loc)
    except Exception as exc:
        logger.debug("Failed resolving HH shortlink %s: %s", url, exc)
        return ""


def extract_habr_url(text: str, links: list[str] | None = None) -> str:
    for candidate in [*(links or []), text or ""]:
        m = _HABR_VACANCY_RE.search(candidate)
        if m:
            return f"https://career.habr.com/vacancies/{m.group(1)}"
    return ""


def extract_google_form_url(text: str, links: list[str] | None = None) -> str:
    for candidate in [*(links or []), text or ""]:
        m = _GFORM_RE.search(candidate)
        if m:
            return m.group(0).rstrip(".,;)")
    return ""


def extract_yandex_form_url(text: str, links: list[str] | None = None) -> str:
    for candidate in [*(links or []), text or ""]:
        m = _YFORM_RE.search(candidate)
        if m:
            return m.group(0).rstrip(".,;)")
    return ""


def extract_email_contact(text: str) -> str:
    for raw_email in _EMAIL_RE.findall(text or ""):
        low = raw_email.lower().strip(".")
        if low in _IGNORE_EMAIL_FULL:
            continue
        local, _, domain = low.partition("@")
        if not domain or domain in _IGNORE_EMAIL_DOMAINS:
            continue
        if any(local == p or local.startswith(f"{p}.") or local.startswith(f"{p}-") for p in _IGNORE_EMAIL_PREFIXES):
            continue
        return low
    return ""


def extract_urls_from_telethon_message(text: str, button_urls: list[str] | None = None) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for candidate in [*(button_urls or []), *re.findall(r"https?://[^\s<>()]+", text or "")]:
        u = candidate.strip().rstrip(".,;)")
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


def extract_apply_target(vacancy: Vacancy) -> tuple[str, str]:
    """Return (kind, value) with priority: hh -> habr -> email -> tg_dm -> ('', '')."""
    text = f"{vacancy.title}\n{vacancy.description}\n{vacancy.url}"
    hh_url = extract_hh_url(text)
    if hh_url:
        return ("hh", hh_url)
    habr_url = extract_habr_url(text)
    if habr_url:
        return ("habr", habr_url)
    gform_url = extract_google_form_url(text)
    if gform_url:
        return ("google_form", gform_url)
    yform_url = extract_yandex_form_url(text)
    if yform_url:
        return ("yandex_form", yform_url)
    email = extract_email_contact(vacancy.description)
    if email:
        return ("email", email)
    channel = vacancy.source.split(":", 1)[1] if vacancy.source.startswith("telegram:") else ""
    contact = vacancy.contact or extract_tg_contact(vacancy.description, channel=channel)
    if contact:
        m = _TG_USER_URL_RE.match(contact.strip())
        if m and _is_valid_hr_username(m.group(1), channel):
            return ("tg_dm", m.group(1))
    return ("", "")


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
        cleaned = re.sub(r"^рекомендуем\s+вам\s*:\s*", "", cleaned, flags=re.IGNORECASE).strip()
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
                    entity_urls = [
                        str(getattr(e, "url"))
                        for e in (getattr(msg, "entities", None) or [])
                        if getattr(e, "url", None)
                    ]
                    external_links = [
                        u for u in entity_urls if "t.me/" not in u.lower() and u not in text
                    ]
                    full_desc = text
                    if external_links:
                        full_desc = f"{text}\n\nСсылки:\n" + "\n".join(dict.fromkeys(external_links))
                    title = _extract_title_from_post(text)
                    contact = extract_tg_contact(text, links=entity_urls, channel=channel)
                    post_url = f"https://t.me/{channel}/{msg.id}"
                    collected.append(
                        Vacancy(
                            source=f"telegram:{channel}",
                            external_id=f"{channel}:{msg.id}",
                            title=title,
                            company="",
                            url=post_url,
                            description=full_desc,
                            contact=contact,
                            published_at=msg.date.isoformat() if msg.date else "",
                        )
                    )
            except Exception as exc:
                logger.warning("Failed reading TG channel @%s: %s", channel, exc)

        # Read configured Telegram bots (e.g. "Работа и вакансии на hh.ru")
        if profile.telegram_bots:
            wanted_bots = [b.strip().lower() for b in profile.telegram_bots if b.strip()]
            matched_dialogs: list[tuple[str, object]] = []
            try:
                async for dialog in client.iter_dialogs():
                    dname = (getattr(dialog, "name", "") or "").strip()
                    entity = getattr(dialog, "entity", None)
                    uname = (getattr(entity, "username", "") or "").strip()
                    dname_l = dname.lower()
                    uname_l = uname.lower()
                    for wb in wanted_bots:
                        if wb in dname_l or (uname_l and wb == uname_l):
                            matched_dialogs.append((dname or uname, entity))
                            break
            except Exception as exc:
                logger.warning("Failed listing TG dialogs for bots: %s", exc)

            async with httpx.AsyncClient(headers=_BROWSER_HEADERS, timeout=10.0) as http_client:
                for bot_label, entity in matched_dialogs:
                    cursor_key = f"bot:{bot_label}"
                    last_id = db.get_channel_cursor(cursor_key)
                    max_seen = last_id
                    try:
                        async for msg in client.iter_messages(
                            entity, min_id=last_id, limit=limit_per_channel
                        ):
                            if not msg.id:
                                continue
                            if msg.id > max_seen:
                                max_seen = msg.id
                            text = (msg.message or "").strip()
                            if any(p in text.lower() for p in _BOT_SKIP_PHRASES):
                                continue
                            entity_urls = [
                                str(getattr(e, "url"))
                                for e in (getattr(msg, "entities", None) or [])
                                if getattr(e, "url", None)
                            ]
                            btn_urls: list[str] = []
                            markup = getattr(msg, "reply_markup", None)
                            for row in getattr(markup, "rows", None) or []:
                                for btn in getattr(row, "buttons", None) or []:
                                    burl = getattr(btn, "url", None)
                                    if burl:
                                        btn_urls.append(str(burl))
                            all_urls = extract_urls_from_telethon_message(
                                text, [*entity_urls, *btn_urls]
                            )
                            hh_url = extract_hh_url(text, all_urls)
                            if not hh_url:
                                for candidate in all_urls:
                                    m_short = _HH_SHORTLINK_RE.search(candidate)
                                    if m_short:
                                        resolved = await resolve_hh_shortlink(
                                            m_short.group(0), http_client
                                        )
                                        if resolved:
                                            hh_url = resolved
                                            break
                            habr_url = extract_habr_url(text, all_urls)
                            if hh_url:
                                vac_id = _HH_VACANCY_RE.search(hh_url).group(1)  # type: ignore[union-attr]
                                collected.append(
                                    Vacancy(
                                        source="hh",
                                        external_id=f"hh:{vac_id}",
                                        title=_extract_title_from_post(text),
                                        company="",
                                        url=hh_url,
                                        description=text,
                                        published_at=msg.date.isoformat() if msg.date else "",
                                    )
                                )
                            elif habr_url:
                                vac_id = _HABR_VACANCY_RE.search(habr_url).group(1)  # type: ignore[union-attr]
                                collected.append(
                                    Vacancy(
                                        source="habr",
                                        external_id=f"habr:{vac_id}",
                                        title=_extract_title_from_post(text),
                                        company="",
                                        url=habr_url,
                                        description=text,
                                        published_at=msg.date.isoformat() if msg.date else "",
                                    )
                                )
                        if max_seen > last_id:
                            db.set_channel_cursor(cursor_key, max_seen)
                    except Exception as exc:
                        logger.warning("Failed reading TG bot '%s': %s", bot_label, exc)
    finally:
        await client.disconnect()

    return collected
