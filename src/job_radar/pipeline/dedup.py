from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from job_radar.models import Vacancy

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_DROP_QUERY_PREFIXES = ("utm_", "hhtm", "ref", "fbclid", "gclid", "yclid")
_DROP_QUERY_EXACT = {"query", "from", "s", "source", "trk"}
_GENERIC_DOMAINS = {"ya.ru", "yandex.ru", "google.com", "vk.com", "github.com"}
_GENERIC_PATHS = {"/b2b", "/about", "/career", "/careers", "/jobs", "/vacancies"}
_TG_POST_PATH_RE = re.compile(r"^/(?:s/)?[a-zA-Z0-9_]+/\d+$")


def normalize_url(raw_url: str) -> str:
    cleaned = raw_url.strip().rstrip(".,;:!?")
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned
    if not parts.scheme or not parts.netloc:
        return cleaned
    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith(_DROP_QUERY_PREFIXES) and k.lower() not in _DROP_QUERY_EXACT
    ]
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(filtered_qs), ""))


def _is_specific_vacancy_url(norm_url: str) -> bool:
    """Return True only for URLs pointing to a specific vacancy/post, not root domains or channel footers."""
    try:
        parts = urlsplit(norm_url)
    except ValueError:
        return False
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    if not host or not path or len(path) < 4:
        return False
    if host in _GENERIC_DOMAINS:
        return False
    if path.lower() in _GENERIC_PATHS:
        return False
    if host in ("t.me", "telegram.me"):
        # Only index specific channel post URLs (t.me/<channel>/<msg_id>), never @hr usernames, bots, or footer channels
        return bool(_TG_POST_PATH_RE.match(path))
    return True


def extract_canonical_urls(text: str, url: str = "") -> set[str]:
    found: set[str] = set()
    if url:
        norm = normalize_url(url)
        if norm and _is_specific_vacancy_url(norm):
            found.add(norm)
    for match in _URL_RE.findall(text or ""):
        norm = normalize_url(match)
        if norm and _is_specific_vacancy_url(norm):
            found.add(norm)
    return found


def _norm_text(value: str) -> str:
    s = value.lower().replace("ё", "е")
    s = re.sub(r"[^a-zа-я0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def compute_fingerprint(vacancy: Vacancy) -> str:
    company = _norm_text(vacancy.company)
    title = _norm_text(vacancy.title)
    if company and title and title != "вакансия":
        key = f"ct:{company}|{title}"
    else:
        key = f"se:{vacancy.source}|{vacancy.external_id}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
