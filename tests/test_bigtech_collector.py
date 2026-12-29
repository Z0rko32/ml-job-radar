from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from job_radar.collectors import bigtech
from job_radar.config import load_profile, load_settings
from job_radar.models import ScoredVacancy, Vacancy
from job_radar.pipeline.runner import run_scan_cycle
from job_radar.storage.db import JobDatabase


def test_parse_yandex_jobs_json() -> None:
    payload = {
        "results": [
            {
                "id": 1000223,
                "title": "Стажёр ML-инженер",
                "publication_slug_url": "stazher-ml-1000223",
                "short_summary": "<p>Работа с LLM и PyTorch</p>",
                "modified": "2026-12-29T10:00:00Z",
                "public_service": {"name": "Поиск и Алиса"},
                "vacancy": {
                    "cities": [{"name": "Москва"}],
                    "work_modes": [{"name": "Удалённо"}],
                    "skills": [{"name": "Python"}, {"name": "PyTorch"}],
                },
            }
        ]
    }
    items = bigtech.parse_yandex_jobs_json(payload)
    assert len(items) == 1
    v = items[0]
    assert v.source == "bigtech:yandex"
    assert v.external_id == "1000223"
    assert v.company == "[BigTech] Яндекс"
    assert v.url == "https://yandex.ru/jobs/vacancies/stazher-ml-1000223"
    assert "Удалённо" in v.location
    assert "PyTorch" in v.description


def test_parse_vk_team_html_next_data_and_fallback() -> None:
    next_html = """
    <html><head>
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"initialVacancies":[
      {"id":55678,"title":"Стажёр Data Scientist","town":{"name":"Москва"},
       "work_format":"удалённо","remote":true,"specialty":{"name":"Data Science"},
       "tags":[{"name":"Python"}]}
    ]}}}
    </script></head><body></body></html>
    """
    items = bigtech.parse_vk_team_html(next_html)
    assert len(items) == 1
    assert items[0].source == "bigtech:vk"
    assert items[0].company == "[BigTech] VK"
    assert items[0].url == "https://team.vk.company/vacancy/55678/"
    assert "Удалённо" in items[0].location

    dom_html = '<a href="/vacancy/77777/">ML-инженер (стажёр)</a>'
    dom_items = bigtech.parse_vk_team_html(dom_html)
    assert len(dom_items) == 1
    assert dom_items[0].external_id == "77777"


def test_parse_ozon_jobs_json() -> None:
    payload = {
        "items": [
            {
                "hhId": 136849808,
                "internalUuid": "uuid-1",
                "title": "Стажёр Data Science",
                "city": "Санкт-Петербург",
                "department": "Ozon Tech",
                "experience": "Нет опыта",
                "grade": "Intern",
                "workFormat": ["Удалённо"],
                "description": "<p>Python, SQL, CatBoost</p>",
                "externalLink": "",
            }
        ]
    }
    items = bigtech.parse_ozon_jobs_json(payload)
    assert len(items) == 1
    v = items[0]
    assert v.source == "bigtech:ozon"
    assert v.company == "[BigTech] Ozon"
    assert v.url == "https://job.ozon.ru/vacancy/136849808/"
    assert "Удалённо" in v.location
    assert "CatBoost" in v.description


def test_parse_avito_career_html() -> None:
    html = """
    <section class="vacancies-section">
      <div class="vacancies-section__item"
           data-vacancy-id="9991"
           data-vacancy-geo="Москва"
           data-vacancy-intern="Да"
           data-vacancy-remote="Да"
           data-vacancy-section="Data Science"
           data-vacancy-team="Авито AI">
        <a class="vacancies-section__item-name" href="/publications/ds/abc-123/">
          Стажёр ML-инженер
        </a>
      </div>
    </section>
    """
    items = bigtech.parse_avito_career_html(html)
    assert len(items) == 1
    v = items[0]
    assert v.source == "bigtech:avito"
    assert v.company == "[BigTech] Авито"
    assert v.url == "https://career.avito.com/publications/ds/abc-123/"
    assert "Удалённо" in v.location
    assert "Стажировка" in v.description


@pytest.mark.asyncio
async def test_collect_bigtech_portals_isolates_errors(monkeypatch) -> None:
    v_ya = Vacancy(source="bigtech:yandex", external_id="1", title="ML Intern", company="[BigTech] Яндекс")
    v_oz = Vacancy(source="bigtech:ozon", external_id="2", title="DS Intern", company="[BigTech] Ozon")

    monkeypatch.setattr(bigtech, "_fetch_yandex", AsyncMock(return_value=[v_ya]))
    monkeypatch.setattr(bigtech, "_fetch_vk", AsyncMock(side_effect=RuntimeError("VK 403 WAF")))
    monkeypatch.setattr(bigtech, "_fetch_ozon", AsyncMock(return_value=[v_oz]))
    monkeypatch.setattr(bigtech, "_fetch_avito", AsyncMock(side_effect=httpx.ReadTimeout("timeout")))

    async with httpx.AsyncClient() as client:
        items, errors = await bigtech.collect_bigtech_portals(client)

    assert len(items) == 2
    assert {v.source for v in items} == {"bigtech:yandex", "bigtech:ozon"}
    assert len(errors) == 2
    assert any("bigtech:vk" in e for e in errors)
    assert any("bigtech:avito" in e for e in errors)


@pytest.mark.asyncio
async def test_runner_bigtech_manual_only_and_6h_interval(tmp_path, monkeypatch) -> None:
    profile = load_profile(Path("config/profile.yaml"))
    settings = load_settings(env_file=tmp_path / "empty.env")
    settings.min_score = 6
    settings.bigtech_portals_enabled = True
    settings.bigtech_scan_interval_hours = 6
    settings.quiet_hours = ""
    db = JobDatabase(tmp_path / "bt.db")
    db.init()

    bt_vac = Vacancy(
        source="bigtech:yandex",
        external_id="bt-1",
        title="Стажёр ML Engineer",
        company="[BigTech] Яндекс",
        url="https://yandex.ru/jobs/vacancies/stazher-ml-bt-1",
        description="Удалённо. Python, PyTorch, LLM.",
        location="Москва (Удалённо)",
    )
    mock_bt = AsyncMock(return_value=([bt_vac], []))
    mock_hh_apply = AsyncMock()
    monkeypatch.setattr("job_radar.pipeline.runner.collect_bigtech_portals", mock_bt)
    monkeypatch.setattr("job_radar.pipeline.runner.collect_hh", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.collect_habr", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.collect_telegram", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.apply_hh_vacancy", mock_hh_apply)

    async def fake_score(v, p, s, flags, client):
        return ScoredVacancy(
            vacancy=v, score=9, summary=["Top BigTech"], cover_letter="Привет!", scam_flags=flags, llm_used=True
        )

    monkeypatch.setattr("job_radar.pipeline.runner.score_vacancy", fake_score)

    apply_events = []

    async def on_apply(vid, scored, outcome):
        apply_events.append((vid, outcome))

    t0 = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    stats1 = await run_scan_cycle(
        settings, profile, db, auto_apply_allowed=True, on_apply_event=on_apply, now_utc=t0
    )
    assert mock_bt.await_count == 1
    assert mock_hh_apply.await_count == 0
    assert stats1.needs_manual == 1
    assert len(apply_events) == 1
    assert apply_events[0][1].status == "needs_manual"
    assert apply_events[0][1].blocker_type == "external_site"
    assert apply_events[0][1].action_url == bt_vac.url

    # Second scan 1 hour later -> should NOT call collect_bigtech_portals again
    t1 = datetime(2026, 12, 30, 11, 0, tzinfo=timezone.utc)
    await run_scan_cycle(settings, profile, db, auto_apply_allowed=True, on_apply_event=on_apply, now_utc=t1)
    assert mock_bt.await_count == 1

    # Third scan 6 hours later -> SHOULD call collect_bigtech_portals again
    t2 = datetime(2026, 12, 30, 16, 1, tzinfo=timezone.utc)
    await run_scan_cycle(settings, profile, db, auto_apply_allowed=True, on_apply_event=on_apply, now_utc=t2)
    assert mock_bt.await_count == 2
