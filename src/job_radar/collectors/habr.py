from __future__ import annotations

import asyncio
import re
from urllib.parse import urlencode

import feedparser
import httpx
from bs4 import BeautifulSoup

from job_radar.config import ProfileConfig
from job_radar.models import Vacancy

_HABR_ID_RE = re.compile(r"/vacancies/(\d+)")


def _clean_html(raw: str) -> str:
    if not raw:
        return ""
    return BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)


def parse_habr_rss(xml_text: str) -> list[Vacancy]:
    feed = feedparser.parse(xml_text or "")
    items: list[Vacancy] = []
    for entry in feed.entries:
        link = str(entry.get("link") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not link or not title:
            continue
        match = _HABR_ID_RE.search(link)
        ext_id = match.group(1) if match else link
        desc = _clean_html(str(entry.get("summary") or entry.get("description") or ""))
        company = str(entry.get("author") or "").strip()
        published_at = str(entry.get("published") or "").strip()
        items.append(
            Vacancy(
                source="habr",
                external_id=ext_id,
                title=title,
                company=company,
                url=link.split("?")[0],
                description=desc,
                published_at=published_at,
            )
        )
    return items


async def collect_habr(profile: ProfileConfig, client: httpx.AsyncClient) -> list[Vacancy]:
    seen: set[str] = set()
    collected: list[Vacancy] = []
    headers = {"User-Agent": "MLJobRadar/1.0"}
    for idx, query in enumerate(profile.habr_queries):
        if idx > 0:
            await asyncio.sleep(1.0)
        qs = urlencode({"q": query, "type": "all"})
        url = f"https://career.habr.com/vacancies/rss?{qs}"
        resp = await client.get(url, headers=headers, follow_redirects=True)
        resp.raise_for_status()
        for item in parse_habr_rss(resp.text):
            if item.external_id not in seen:
                seen.add(item.external_id)
                collected.append(item)
    return collected
