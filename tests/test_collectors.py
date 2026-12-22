from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from job_radar.collectors.habr import parse_habr_rss
from job_radar.collectors.hh import parse_hh_html, parse_hh_vacancy_detail
from job_radar.collectors.telegram_ch import (
    collect_telegram,
    extract_tg_contact,
    parse_tg_web_html,
)
from job_radar.config import load_profile, load_settings
from job_radar.storage.db import JobDatabase


def test_parse_hh_html_from_initial_state_json():
    html = """
    <html><body>
    <template id="HH-Lux-InitialState">
    {"vacancySearchResult": {"vacancies": [
        {
            "vacancyId": 98765432,
            "name": "Стажёр Machine Learning",
            "company": {"name": "AI Lab"},
            "area": {"name": "Ростов-на-Дону"},
            "compensation": {"from": 60000, "to": 80000, "currencyCode": "RUR"},
            "snippet": {"requirement": "Python, PyTorch", "responsibility": "Обучение моделей"},
            "links": {"desktop": "https://hh.ru/vacancy/98765432"},
            "publicationTime": {"$": "2026-12-08T10:00:00+0300"}
        }
    ]}}
    </template>
    </body></html>
    """
    items = parse_hh_html(html)
    assert len(items) == 1
    assert items[0].source == "hh"
    assert items[0].external_id == "98765432"
    assert items[0].title == "Стажёр Machine Learning"
    assert items[0].company == "AI Lab"
    assert "60000" in items[0].salary
    assert items[0].location == "Ростов-на-Дону"


def test_parse_hh_html_dom_fallback_and_broken_html():
    dom_html = """
    <div data-qa="vacancy-serp__vacancy">
        <a data-qa="serp-item__title" href="https://hh.ru/vacancy/112233?query=ml">Junior Data Scientist</a>
        <a data-qa="vacancy-serp__vacancy-employer">SmartData</a>
        <span data-qa="vacancy-serp__vacancy-address">Москва</span>
    </div>
    """
    items = parse_hh_html(dom_html)
    assert len(items) == 1
    assert items[0].external_id == "112233"
    assert items[0].company == "SmartData"
    assert items[0].url == "https://hh.ru/vacancy/112233"

    # Malformed HTML should return [] without raising
    assert parse_hh_html("<html><body>broken<<<") == []


def test_parse_hh_vacancy_detail():
    html = """
    <div data-qa="vacancy-description"><p>Обучение моделей PyTorch и FastAPI.</p></div>
    <span data-qa="skills-element">Python</span>
    <span data-qa="skills-element">PyTorch</span>
    """
    detail = parse_hh_vacancy_detail(html)
    assert "PyTorch и FastAPI" in detail
    assert "Ключевые навыки: Python, PyTorch" in detail


def test_parse_habr_rss():
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Habr Career</title>
      <item>
        <title>Junior ML Engineer (Удалённо)</title>
        <link>https://career.habr.com/vacancies/1000169411</link>
        <description>&lt;p&gt;Компания DataHub ищет Junior ML Engineer. Python, FastAPI, Docker.&lt;/p&gt;</description>
        <pubDate>Tue, 08 Dec 2026 12:00:00 +0300</pubDate>
        <author>DataHub</author>
      </item>
    </channel></rss>
    """
    items = parse_habr_rss(rss)
    assert len(items) == 1
    assert items[0].source == "habr"
    assert items[0].external_id == "1000169411"
    assert "FastAPI" in items[0].description
    assert "<p>" not in items[0].description


def test_extract_tg_contact():
    assert extract_tg_contact("Писать HR: @anna_hr_ml", []) == "https://t.me/anna_hr_ml"
    assert extract_tg_contact("Отклик: https://t.me/ml_recruiter", []) == "https://t.me/ml_recruiter"
    assert extract_tg_contact("Без контактов", []) == ""
    # Must ignore ad/footer bots and navigation channels, picking real HR contact
    assert (
        extract_tg_contact(
            "Вакансия ML. Откликнуться: @real_hr_person\nНавигация: @pyproglib",
            [
                "https://t.me/vakansii_it_bot?start=footer-ds",
                "https://t.me/pyproglib",
            ],
            channel="datajob",
        )
        == "https://t.me/real_hr_person"
    )


def test_parse_tg_web_html_skips_boilerplate_title_lines():
    html = """
    <div class="tgme_widget_message" data-post="devops_jobs_feed/500">
      <div class="tgme_widget_message_text">
        Публикатор: Liz<br/>
        Обсуждение: @devops_jobs<br/>
        #вакансия #mlops<br/>
        Junior MLOps Engineer (Удалённо)
      </div>
    </div>
    """
    items, _ = parse_tg_web_html("devops_jobs_feed", html, min_id=0)
    assert len(items) == 1
    assert items[0].title == "Junior MLOps Engineer (Удалённо)"


def test_parse_tg_web_html():
    html = """
    <div class="tgme_widget_message" data-post="datajob/100">
      <div class="tgme_widget_message_text">Старый пост</div>
      <time datetime="2026-12-01T10:00:00+00:00"></time>
    </div>
    <div class="tgme_widget_message" data-post="datajob/105">
      <div class="tgme_widget_message_text">
        Junior ML Engineer (Удалённо)<br/>
        Откликаться: <a href="https://career.habr.com/vacancies/1000170788">Подробнее</a> или @hr_ml
      </div>
      <time datetime="2026-12-08T12:00:00+00:00"></time>
    </div>
    """
    items, max_id = parse_tg_web_html("datajob", html, min_id=100)
    assert max_id == 105
    assert len(items) == 1
    assert items[0].source == "telegram:datajob"
    assert items[0].external_id == "datajob:105"
    assert "https://career.habr.com/vacancies/1000170788" in items[0].description
    assert items[0].contact == "https://t.me/hr_ml"


@pytest.mark.asyncio
async def test_collect_telegram_uses_web_when_telethon_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    settings = load_settings(env_file=empty_env)
    profile = load_profile(Path("config/profile.yaml"))
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    mock_web = AsyncMock(return_value=[])
    monkeypatch.setattr("job_radar.collectors.telegram_ch.collect_telegram_web", mock_web)
    result = await collect_telegram(profile, settings, db)
    assert result == []
    mock_web.assert_awaited_once()


@pytest.mark.asyncio
async def test_collect_hh_includes_bigtech_employers(monkeypatch):
    from job_radar.collectors.hh import collect_hh
    from job_radar.config import CandidateProfile, ProfileConfig

    profile = ProfileConfig(
        candidate=CandidateProfile(name="Test", resume_text="ML"),
        hh_queries=[],
        bigtech_employer_ids=["1740", "3529"],
    )
    sample_html = """
    <html><body>
      <template id="HH-Lux-InitialState">
        {"vacancySearchResult":{"vacancies":[
          {"vacancyId": 999888, "name": "Стажёр ML-инженер", "company": {"name": "Яндекс"}, "area": {"name": "Москва"}, "workFormat": [{"id": "REMOTE"}], "links": {"desktop": "https://hh.ru/vacancy/999888"}}
        ]}}
      </template>
    </body></html>
    """
    seen_urls: list[str] = []

    class FakeResp:
        text = sample_html
        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        async def get(self, url: str, **_kwargs):
            seen_urls.append(url)
            return FakeResp()

    monkeypatch.setattr("job_radar.collectors.hh.asyncio.sleep", AsyncMock())
    items = await collect_hh(profile, FakeClient())  # type: ignore[arg-type]
    assert len(seen_urls) == 2
    assert all("employer_id=1740" in u and "employer_id=3529" in u for u in seen_urls)
    assert len(items) == 1
    assert items[0].company == "[BigTech] Яндекс"
    assert items[0].external_id == "999888"


def test_parse_hh_vacancy_meta_title_company_and_archived():
    from job_radar.collectors.hh import parse_hh_vacancy_meta

    html = """
    <html><body>
      <h1 data-qa="vacancy-title">Junior ML Engineer</h1>
      <a data-qa="vacancy-company-name">ТехЛаб</a>
      <div data-qa="vacancy-description">Python, PyTorch, удалённо</div>
    </body></html>
    """
    meta = parse_hh_vacancy_meta(html)
    assert meta["title"] == "Junior ML Engineer"
    assert meta["company"] == "ТехЛаб"
    assert meta["archived"] is False
    assert "PyTorch" in str(meta["description"])

    archived_html = """
    <html><body>
      <div data-qa="vacancy-archived-notification">Вакансия в архиве</div>
      <h1 data-qa="vacancy-title">Old Job</h1>
    </body></html>
    """
    assert parse_hh_vacancy_meta(archived_html)["archived"] is True

    live_with_i18n_html = """
    <html><body>
      <template id="HH-Lux-InitialState">
        {"applicant.negotiations.vacancyArchived":"Вакансия в архиве"}
      </template>
      <h1 data-qa="vacancy-title">AI Engineer</h1>
      <a data-qa="vacancy-response-link-top">Откликнуться</a>
      <div data-qa="vacancy-description">Python, LLM, удалённо</div>
    </body></html>
    """
    assert parse_hh_vacancy_meta(live_with_i18n_html)["archived"] is False
