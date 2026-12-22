from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup

from job_radar.config import ProfileConfig
from job_radar.models import Vacancy

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}
_VACANCY_ID_RE = re.compile(r"/vacancy/(\d+)")


def _format_compensation(comp: dict | None) -> str:
    if not isinstance(comp, dict):
        return ""
    low = comp.get("from")
    high = comp.get("to")
    cur = comp.get("currencyCode") or "RUR"
    cur_label = "₽" if cur in ("RUR", "RUB") else cur
    if low and high:
        return f"{low} – {high} {cur_label}"
    if low:
        return f"от {low} {cur_label}"
    if high:
        return f"до {high} {cur_label}"
    return ""


def _parse_initial_state(soup: BeautifulSoup) -> list[Vacancy]:
    tpl = soup.find("template", id="HH-Lux-InitialState")
    if tpl is None or not tpl.string:
        return []
    try:
        payload = json.loads(tpl.string)
    except json.JSONDecodeError:
        logger.warning("HH initial state JSON decode failed, falling back to DOM")
        return []

    raw_vacancies = (
        payload.get("vacancySearchResult", {}).get("vacancies")
        if isinstance(payload, dict)
        else None
    )
    if not isinstance(raw_vacancies, list):
        return []

    items: list[Vacancy] = []
    for raw in raw_vacancies:
        if not isinstance(raw, dict):
            continue
        vid = str(raw.get("vacancyId") or "").strip()
        title = str(raw.get("name") or "").strip()
        if not vid or not title:
            continue
        company = str((raw.get("company") or {}).get("name") or "").strip()
        location = str((raw.get("area") or {}).get("name") or "").strip()
        snippet = raw.get("snippet") or {}
        req = str(snippet.get("requirement") or "").strip()
        resp = str(snippet.get("responsibility") or "").strip()
        work_formats = [
            str(wf.get("id") or wf.get("name") or "")
            for wf in (raw.get("workFormat") or [])
            if isinstance(wf, dict)
        ]
        if any("REMOTE" in w.upper() for w in work_formats):
            location = f"{location} (Удалённо)".strip()
        desc = "\n".join(part for part in (req, resp) if part)
        url = str((raw.get("links") or {}).get("desktop") or f"https://hh.ru/vacancy/{vid}")
        pub = raw.get("publicationTime")
        published_at = str(pub.get("$") if isinstance(pub, dict) else (pub or ""))
        items.append(
            Vacancy(
                source="hh",
                external_id=vid,
                title=title,
                company=company,
                url=url.split("?")[0],
                description=desc,
                location=location,
                salary=_format_compensation(raw.get("compensation")),
                published_at=published_at,
            )
        )
    return items


def _parse_dom_fallback(soup: BeautifulSoup) -> list[Vacancy]:
    items: list[Vacancy] = []
    for link in soup.select('a[data-qa="serp-item__title"]'):
        href = str(link.get("href") or "")
        match = _VACANCY_ID_RE.search(href)
        if not match:
            continue
        vid = match.group(1)
        title = link.get_text(" ", strip=True)
        card = link.find_parent(attrs={"data-qa": re.compile(r"vacancy-serp__vacancy")})
        company = ""
        location = ""
        if card is not None:
            emp = card.select_one('[data-qa="vacancy-serp__vacancy-employer"]')
            addr = card.select_one('[data-qa="vacancy-serp__vacancy-address"]')
            if emp:
                company = emp.get_text(" ", strip=True)
            if addr:
                location = addr.get_text(" ", strip=True)
        items.append(
            Vacancy(
                source="hh",
                external_id=vid,
                title=title,
                company=company,
                url=f"https://hh.ru/vacancy/{vid}",
                description=title,
                location=location,
            )
        )
    return items


def parse_hh_html(html: str) -> list[Vacancy]:
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    items = _parse_initial_state(soup)
    if items:
        return items
    return _parse_dom_fallback(soup)


def parse_hh_vacancy_detail(html: str) -> str:
    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")
    parts: list[str] = []
    exp_el = soup.select_one('[data-qa="vacancy-experience"]')
    if exp_el and exp_el.get_text(strip=True):
        parts.append("Требуемый опыт работы: " + exp_el.get_text(" ", strip=True))
    mode_els = [
        el.get_text(" ", strip=True)
        for el in soup.select(
            '[data-qa="work-formats-text"], [data-qa="vacancy-view-employment-mode"]'
        )
        if el.get_text(strip=True)
    ]
    if mode_els:
        parts.append("Формат: " + " | ".join(dict.fromkeys(mode_els)))
    desc_el = soup.select_one('[data-qa="vacancy-description"]')
    if desc_el:
        text = desc_el.get_text("\n", strip=True)
        if text:
            parts.append(text)
    skills = [
        el.get_text(" ", strip=True)
        for el in soup.select('[data-qa="skills-element"], [data-qa="bloko-tag__text"]')
        if el.get_text(strip=True)
    ]
    if skills:
        parts.append("Ключевые навыки: " + ", ".join(dict.fromkeys(skills)))
    return "\n\n".join(parts)


def parse_hh_vacancy_meta(html: str) -> dict[str, object]:
    """Parse real title, company, archive flag, and full description from an HH vacancy page."""
    soup = BeautifulSoup(html or "", "html.parser")
    title_el = soup.select_one('[data-qa="vacancy-title"], h1')
    company_el = soup.select_one('[data-qa="vacancy-company-name"]')
    archived_el = soup.select_one('[data-qa="vacancy-archived-notification"]')
    has_apply_btn = soup.select_one('[data-qa="vacancy-response-link-top"]') is not None
    # Strip <script>/<style>/<template> because HH embeds i18n string "Вакансия в архиве"
    # inside <template id="HH-Lux-InitialState"> on every live vacancy page.
    visible_soup = BeautifulSoup(html or "", "html.parser")
    for tag in visible_soup.find_all(["script", "style", "template"]):
        tag.decompose()
    visible_text = visible_soup.get_text(" ", strip=True).lower()
    archived = archived_el is not None or (
        not has_apply_btn and "вакансия в архиве" in visible_text
    )
    return {
        "title": title_el.get_text(" ", strip=True) if title_el else "",
        "company": company_el.get_text(" ", strip=True) if company_el else "",
        "archived": archived,
        "description": parse_hh_vacancy_detail(html),
    }


async def fetch_hh_vacancy_detail(url: str, client: httpx.AsyncClient) -> str:
    if not url or "hh.ru/vacancy/" not in url:
        return ""
    try:
        resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
        resp.raise_for_status()
        return parse_hh_vacancy_detail(resp.text)
    except Exception as exc:
        logger.warning("Failed fetching HH detail %s: %s", url, exc)
        return ""


async def fetch_hh_vacancy_meta(url: str, client: httpx.AsyncClient) -> dict[str, object]:
    if not url or "hh.ru/vacancy/" not in url:
        return {}
    try:
        resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
        resp.raise_for_status()
        return parse_hh_vacancy_meta(resp.text)
    except Exception as exc:
        logger.warning("Failed fetching HH meta %s: %s", url, exc)
        return {}


async def collect_hh(profile: ProfileConfig, client: httpx.AsyncClient) -> list[Vacancy]:
    seen: set[str] = set()
    collected: list[Vacancy] = []
    # Targeted slices: all-Russia remote (area=113, work_format=REMOTE) and Rostov-on-Don (area=76),
    # covering both noExperience and between1And3 (where most junior ML/DS roles live on HH).
    slices = (
        ("remote", {"area": 113, "work_format": "REMOTE", "experience": "noExperience"}),
        ("remote", {"area": 113, "work_format": "REMOTE", "experience": "between1And3"}),
        ("rostov", {"area": 76, "experience": "noExperience"}),
        ("rostov", {"area": 76, "experience": "between1And3"}),
    )
    req_idx = 0
    for query in profile.hh_queries:
        for slice_name, extra in slices:
            if req_idx > 0:
                await asyncio.sleep(0.8)
            req_idx += 1
            params = urlencode(
                {
                    "text": query,
                    "order_by": "publication_time",
                    "search_period": 3,
                    "items_on_page": 20,
                    **extra,
                }
            )
            url = f"https://hh.ru/search/vacancy?{params}"
            resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
            resp.raise_for_status()
            for item in parse_hh_html(resp.text):
                if slice_name == "remote" and "удалён" not in item.location.lower():
                    item.location = f"{item.location} (Удалённо)".strip()
                if item.external_id not in seen:
                    seen.add(item.external_id)
                    collected.append(item)

    if profile.bigtech_employer_ids:
        bt_slices = (
            ("remote", {"area": 113, "work_format": "REMOTE"}),
            ("rostov", {"area": 76}),
        )
        for slice_name, extra in bt_slices:
            if req_idx > 0:
                await asyncio.sleep(0.8)
            req_idx += 1
            query_pairs: list[tuple[str, str | int]] = [
                ("text", "стажер OR intern OR стажировка OR junior"),
                ("order_by", "publication_time"),
                ("search_period", 7),
                ("items_on_page", 20),
            ]
            for k, v in extra.items():
                query_pairs.append((k, v))
            for eid in profile.bigtech_employer_ids:
                query_pairs.append(("employer_id", str(eid)))
            url = f"https://hh.ru/search/vacancy?{urlencode(query_pairs, doseq=True)}"
            resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
            resp.raise_for_status()
            for item in parse_hh_html(resp.text):
                if slice_name == "remote" and "удалён" not in item.location.lower():
                    item.location = f"{item.location} (Удалённо)".strip()
                if item.company and not item.company.startswith("[BigTech]"):
                    item.company = f"[BigTech] {item.company}"
                elif not item.company:
                    item.company = "[BigTech]"
                if item.external_id not in seen:
                    seen.add(item.external_id)
                    collected.append(item)
    return collected
