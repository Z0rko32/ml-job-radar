from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup

from job_radar.models import Vacancy

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}
_VK_ID_RE = re.compile(r"/vacancy/(\d+)/?")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    if not text:
        return ""
    if "<" not in text:
        return re.sub(r"\s+", " ", text).strip()
    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)


def parse_yandex_jobs_json(payload: dict) -> list[Vacancy]:
    """Parse Yandex Jobs public JSON API response into Vacancy items."""
    raw_items = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        return []

    items: list[Vacancy] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        vid = str(raw.get("id") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not vid or not title:
            continue

        slug = str(raw.get("publication_slug_url") or "").strip()
        redirect = str(raw.get("redirect_url") or "").strip()
        url = redirect if redirect.startswith("http") else (
            f"https://yandex.ru/jobs/vacancies/{slug}" if slug else "https://yandex.ru/jobs/vacancies"
        )

        vac_meta = raw.get("vacancy") if isinstance(raw.get("vacancy"), dict) else {}
        raw_cities = vac_meta.get("cities") if isinstance(vac_meta.get("cities"), list) else []
        city_names = [
            str(c.get("name") or "").strip() if isinstance(c, dict) else str(c).strip()
            for c in raw_cities
        ]
        city_names = [c for c in city_names if c]

        raw_modes = vac_meta.get("work_modes") if isinstance(vac_meta.get("work_modes"), list) else []
        mode_names = [
            str(m.get("name") or m.get("slug") or "").strip()
            if isinstance(m, dict)
            else str(m).strip()
            for m in raw_modes
        ]
        is_remote = any("remote" in m.lower() or "удален" in m.lower() or "удалён" in m.lower() for m in mode_names)
        location = ", ".join(city_names[:3])
        if is_remote and "удалён" not in location.lower():
            location = f"{location} (Удалённо)".strip()

        desc_parts: list[str] = []
        service = raw.get("public_service")
        if isinstance(service, dict) and service.get("name"):
            desc_parts.append(f"Сервис: {service['name']}")
        if raw.get("short_summary"):
            desc_parts.append(_strip_html(str(raw["short_summary"])))
        skills = vac_meta.get("skills") if isinstance(vac_meta.get("skills"), list) else []
        skill_names = [
            str(s.get("name") or "").strip() if isinstance(s, dict) else str(s).strip()
            for s in skills
        ]
        skill_names = [s for s in skill_names if s]
        if skill_names:
            desc_parts.append("Навыки: " + ", ".join(skill_names[:12]))
        if not desc_parts:
            desc_parts.append(title)

        items.append(
            Vacancy(
                source="bigtech:yandex",
                external_id=vid,
                title=title,
                company="[BigTech] Яндекс",
                url=url,
                description="\n".join(desc_parts),
                location=location,
                published_at=str(raw.get("modified") or ""),
            )
        )
    return items


def parse_vk_team_html(html: str) -> list[Vacancy]:
    """Parse VK Team vacancy page via __NEXT_DATA__ JSON with DOM fallback."""
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    items: list[Vacancy] = []
    seen: set[str] = set()

    nd = soup.find("script", id="__NEXT_DATA__")
    if nd is not None and nd.string:
        try:
            data = json.loads(nd.string)
            raw_list = (
                data.get("props", {}).get("pageProps", {}).get("initialVacancies")
                if isinstance(data, dict)
                else None
            )
            if isinstance(raw_list, list):
                for raw in raw_list:
                    if not isinstance(raw, dict):
                        continue
                    vid = str(raw.get("id") or "").strip()
                    title = str(raw.get("title") or raw.get("name") or "").strip()
                    if not vid or not title or vid in seen:
                        continue
                    seen.add(vid)

                    town_obj = raw.get("town")
                    town = (
                        str(town_obj.get("name") or "").strip()
                        if isinstance(town_obj, dict)
                        else str(town_obj or "").strip()
                    )
                    work_format = str(raw.get("work_format") or "").strip()
                    is_remote = bool(raw.get("remote")) or "удален" in work_format.lower() or "удалён" in work_format.lower()
                    location = town
                    if is_remote and "удалён" not in location.lower():
                        location = f"{location} (Удалённо)".strip()

                    desc_parts: list[str] = []
                    spec_obj = raw.get("specialty")
                    if isinstance(spec_obj, dict) and spec_obj.get("name"):
                        desc_parts.append(f"Направление: {spec_obj['name']}")
                    if isinstance(raw.get("prof_area"), dict) and raw["prof_area"].get("name"):
                        desc_parts.append(f"Область: {raw['prof_area']['name']}")
                    if work_format:
                        desc_parts.append(f"Формат: {work_format}")
                    tags = raw.get("tags") if isinstance(raw.get("tags"), list) else []
                    tag_names = [
                        str(t.get("name") or "").strip() if isinstance(t, dict) else str(t).strip()
                        for t in tags
                    ]
                    tag_names = [t for t in tag_names if t]
                    if tag_names:
                        desc_parts.append("Теги: " + ", ".join(tag_names[:10]))
                    if not desc_parts:
                        desc_parts.append(title)

                    items.append(
                        Vacancy(
                            source="bigtech:vk",
                            external_id=vid,
                            title=title,
                            company="[BigTech] VK",
                            url=f"https://team.vk.company/vacancy/{vid}/",
                            description="\n".join(desc_parts),
                            location=location,
                        )
                    )
        except json.JSONDecodeError:
            logger.debug("VK __NEXT_DATA__ JSON decode failed, falling back to DOM")

    if items:
        return items

    for link in soup.find_all("a", href=True):
        href = str(link["href"])
        m = _VK_ID_RE.search(href)
        if not m:
            continue
        vid = m.group(1)
        title = link.get_text(" ", strip=True)
        if not title or vid in seen:
            continue
        seen.add(vid)
        items.append(
            Vacancy(
                source="bigtech:vk",
                external_id=vid,
                title=title,
                company="[BigTech] VK",
                url=f"https://team.vk.company/vacancy/{vid}/",
                description=title,
            )
        )
    return items


def parse_ozon_jobs_json(payload: dict) -> list[Vacancy]:
    """Parse Ozon Job public JSON API (job-api.ozon.ru/v2/vacancy)."""
    raw_items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        return []

    items: list[Vacancy] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        hh_id = str(raw.get("hhId") or "").strip()
        uuid = str(raw.get("internalUuid") or "").strip()
        vid = hh_id or uuid
        title = str(raw.get("title") or "").strip()
        if not vid or not title:
            continue

        ext_link = str(raw.get("externalLink") or "").strip()
        if ext_link.startswith("http"):
            url = ext_link
        elif hh_id:
            url = f"https://job.ozon.ru/vacancy/{hh_id}/"
        else:
            url = "https://job.ozon.ru/vacancy/"

        city = str(raw.get("city") or "").strip()
        wf = raw.get("workFormat") if isinstance(raw.get("workFormat"), list) else []
        wf_str = ", ".join(str(x).strip() for x in wf if x)
        is_remote = "удален" in wf_str.lower() or "удалён" in wf_str.lower() or "remote" in wf_str.lower()
        location = city
        if is_remote and "удалён" not in location.lower():
            location = f"{location} (Удалённо)".strip()

        desc_parts: list[str] = []
        if raw.get("department"):
            desc_parts.append(f"Отдел: {raw['department']}")
        if raw.get("experience"):
            desc_parts.append(f"Опыт: {raw['experience']}")
        if raw.get("grade"):
            desc_parts.append(f"Грейд: {raw['grade']}")
        if wf_str:
            desc_parts.append(f"Формат: {wf_str}")
        if raw.get("description"):
            desc_parts.append(_strip_html(str(raw["description"]))[:600])
        if not desc_parts:
            desc_parts.append(title)

        items.append(
            Vacancy(
                source="bigtech:ozon",
                external_id=vid,
                title=title,
                company="[BigTech] Ozon",
                url=url,
                description="\n".join(desc_parts),
                location=location,
            )
        )
    return items


def parse_avito_career_html(html: str) -> list[Vacancy]:
    """Parse Avito Career vacancies page HTML cards."""
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    items: list[Vacancy] = []
    seen: set[str] = set()

    for card in soup.select(".vacancies-section__item"):
        vid = str(card.get("data-vacancy-id") or "").strip()
        name_el = card.select_one("a.vacancies-section__item-name")
        if name_el is None:
            continue
        title = name_el.get_text(" ", strip=True)
        href = str(name_el.get("href") or "").strip()
        if not vid or not title or vid in seen:
            continue
        seen.add(vid)

        url = href if href.startswith("http") else f"https://career.avito.com{href}"
        geo = str(card.get("data-vacancy-geo") or "").strip()
        is_remote = str(card.get("data-vacancy-remote") or "").strip().lower() in ("да", "yes", "true", "1")
        is_intern = str(card.get("data-vacancy-intern") or "").strip().lower() in ("да", "yes", "true", "1")
        section = str(card.get("data-vacancy-section") or "").strip()
        team = str(card.get("data-vacancy-team") or "").strip()

        location = geo
        if is_remote and "удалён" not in location.lower():
            location = f"{location} (Удалённо)".strip()

        desc_parts: list[str] = []
        if section:
            desc_parts.append(f"Раздел: {section}")
        if team:
            desc_parts.append(f"Команда: {team}")
        if is_intern:
            desc_parts.append("Стажировка (Intern)")
        if is_remote:
            desc_parts.append("Удалённо")
        if not desc_parts:
            desc_parts.append(title)

        items.append(
            Vacancy(
                source="bigtech:avito",
                external_id=vid,
                title=title,
                company="[BigTech] Авито",
                url=url,
                description="\n".join(desc_parts),
                location=location,
            )
        )
    return items


async def _fetch_yandex(client: httpx.AsyncClient) -> list[Vacancy]:
    seen: set[str] = set()
    items: list[Vacancy] = []
    for idx, level in enumerate(("intern", "junior")):
        if idx > 0:
            await asyncio.sleep(0.6)
        params = urlencode({"pro_levels": level, "page_size": 30})
        url = f"https://yandex.ru/jobs/api/publications?{params}"
        resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
        resp.raise_for_status()
        for v in parse_yandex_jobs_json(resp.json()):
            if v.external_id not in seen:
                seen.add(v.external_id)
                items.append(v)
    return items


async def _fetch_vk(client: httpx.AsyncClient) -> list[Vacancy]:
    seen: set[str] = set()
    items: list[Vacancy] = []
    for idx, query in enumerate(("ML", "Data", "стажёр")):
        if idx > 0:
            await asyncio.sleep(0.6)
        params = urlencode({"search": query})
        url = f"https://team.vk.company/vacancy/?{params}"
        resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
        resp.raise_for_status()
        for v in parse_vk_team_html(resp.text):
            if v.external_id not in seen:
                seen.add(v.external_id)
                items.append(v)
    return items


async def _fetch_ozon(client: httpx.AsyncClient) -> list[Vacancy]:
    seen: set[str] = set()
    items: list[Vacancy] = []
    for idx, query in enumerate(("ML", "Data", "стажер")):
        if idx > 0:
            await asyncio.sleep(0.6)
        params = urlencode({"page": 1, "perPage": 25, "search": query})
        url = f"https://job-api.ozon.ru/v2/vacancy?{params}"
        resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True)
        resp.raise_for_status()
        for v in parse_ozon_jobs_json(resp.json()):
            if v.external_id not in seen:
                seen.add(v.external_id)
                items.append(v)
    return items


async def _fetch_avito(client: httpx.AsyncClient) -> list[Vacancy]:
    url = "https://career.avito.com/vacancies/"
    resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True, timeout=25.0)
    resp.raise_for_status()
    return parse_avito_career_html(resp.text)


async def collect_bigtech_detailed(
    client: httpx.AsyncClient,
) -> dict[str, tuple[list[Vacancy], str | None]]:
    """Fetch all 4 BigTech portals independently and return per-portal (items, error)."""
    results: dict[str, tuple[list[Vacancy], str | None]] = {}
    for name, fn in (
        ("yandex", _fetch_yandex),
        ("vk", _fetch_vk),
        ("ozon", _fetch_ozon),
        ("avito", _fetch_avito),
    ):
        try:
            items = await fn(client)
            results[name] = (items, None)
            logger.info("BigTech portal %s returned %d items", name, len(items))
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            logger.warning("BigTech portal %s failed: %s", name, err)
            results[name] = ([], err)
    return results


async def collect_bigtech_portals(client: httpx.AsyncClient) -> tuple[list[Vacancy], list[str]]:
    """Collect vacancies from Yandex, VK, Ozon, Avito with strict per-portal error isolation."""
    detailed = await collect_bigtech_detailed(client)
    seen: set[tuple[str, str]] = set()
    vacancies: list[Vacancy] = []
    errors: list[str] = []
    for name, (items, err) in detailed.items():
        if err is not None:
            errors.append(f"bigtech:{name}: {err}")
        for v in items:
            key = (v.source, v.external_id)
            if key not in seen:
                seen.add(key)
                vacancies.append(v)
    return vacancies, errors
