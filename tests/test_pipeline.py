from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from job_radar.config import load_profile, load_settings
from job_radar.models import Vacancy
from job_radar.pipeline.llm import build_fallback_cover_letter, score_vacancy
from job_radar.pipeline.runner import run_scan_cycle
from job_radar.storage.db import JobDatabase


@pytest.fixture(scope="module")
def profile():
    return load_profile(Path("config/profile.yaml"))


def _sample_vacancy(vid: str = "1", title: str = "Junior ML Engineer") -> Vacancy:
    return Vacancy(
        source="hh",
        external_id=vid,
        title=title,
        company="AI Studio",
        url=f"https://hh.ru/vacancy/{vid}",
        description="Удалённо. Python, PyTorch, FastAPI, Docker, Whisper/LLM.",
        location="Удалённо",
    )


@pytest.mark.asyncio
async def test_score_vacancy_parses_fenced_json_and_merges_scam_flags(profile, tmp_path):
    settings = load_settings(env_file=tmp_path / "empty.env")
    payload = {
        "choices": [
            {
                "message": {
                    "content": (
                        "```json\n"
                        '{"score": 9, "summary": ["Совпадает стек FastAPI+Docker+LLM", "Удалённо"], '
                        '"cover_letter": "Здравствуйте! Учусь на 4 курсе ДГТУ, делал пайплайн Whisper+Ollama.", '
                        '"scam_flags": ["Нет ссылки на сайт компании"]}\n'
                        "```"
                    )
                }
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        scored = await score_vacancy(
            _sample_vacancy(), profile, settings, ["Сокращённая ссылка"], client
        )

    assert scored.llm_used is True
    assert scored.score == 9
    assert len(scored.summary) == 2
    assert "ДГТУ" in scored.cover_letter
    assert len(scored.scam_flags) == 2


@pytest.mark.asyncio
async def test_score_vacancy_drops_hallucinated_no_scam_strings(profile, tmp_path):
    settings = load_settings(env_file=tmp_path / "empty.env")
    payload = {
        "choices": [
            {
                "message": {
                    "content": (
                        '{"score": 8, "summary": ["Ок"], "cover_letter": "Привет!", '
                        '"scam_flags": ["нет явных признаков мошенничества", "[]", "зарплата не указана"]}'
                    )
                }
            }
        ]
    }

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    ) as client:
        scored = await score_vacancy(_sample_vacancy(), profile, settings, [], client)

    assert scored.scam_flags == []


@pytest.mark.asyncio
async def test_score_vacancy_graceful_fallback_when_ollama_down(profile, tmp_path):
    settings = load_settings(env_file=tmp_path / "empty.env")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        scored = await score_vacancy(_sample_vacancy(), profile, settings, [], client)

    assert scored.llm_used is False
    assert scored.score is None
    assert "github.com/Z0rko32" in scored.cover_letter


@pytest.mark.asyncio
async def test_run_scan_cycle_isolates_errors_dedups_and_notifies(profile, tmp_path, monkeypatch):
    settings = load_settings(env_file=tmp_path / "empty.env")
    settings.min_score = 7
    db = JobDatabase(tmp_path / "radar.db")
    db.init()

    good_v = _sample_vacancy("10", "Стажёр ML Engineer")
    senior_v = _sample_vacancy("11", "Senior ML Engineer")

    monkeypatch.setattr(
        "job_radar.pipeline.runner.collect_hh",
        AsyncMock(return_value=[good_v, senior_v]),
    )
    monkeypatch.setattr(
        "job_radar.pipeline.runner.collect_habr",
        AsyncMock(side_effect=RuntimeError("Habr timeout")),
    )
    monkeypatch.setattr(
        "job_radar.pipeline.runner.collect_telegram",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "job_radar.pipeline.runner.fetch_hh_vacancy_meta",
        AsyncMock(return_value={}),
    )

    async def fake_score(v, p, s, flags, client):
        return type(
            "S",
            (),
            {},
        ) and await _make_scored(v, flags)

    async def _make_scored(v, flags):
        from job_radar.models import ScoredVacancy

        return ScoredVacancy(
            vacancy=v,
            score=8,
            summary=["Ок"],
            cover_letter=build_fallback_cover_letter(v, profile),
            scam_flags=flags,
            llm_used=True,
        )

    monkeypatch.setattr("job_radar.pipeline.runner.score_vacancy", fake_score)

    delivered: list[tuple[int, str]] = []

    async def on_match(vid, scored):
        delivered.append((vid, scored.vacancy.title))

    stats = await run_scan_cycle(settings, profile, db, on_match=on_match, include_bigtech=False)
    assert stats.collected == 2
    assert stats.new == 2
    assert stats.prefiltered == 1
    assert stats.sent == 1
    assert len(stats.errors) == 1
    assert len(delivered) == 1
    assert delivered[0][1] == "Стажёр ML Engineer"

    # Second run with same vacancies should dedup everything
    stats2 = await run_scan_cycle(settings, profile, db, on_match=on_match, include_bigtech=False)
    assert stats2.new == 0
    assert stats2.sent == 0


def test_is_in_quiet_hours_windows():
    from datetime import datetime, timezone
    from job_radar.pipeline.runner import is_in_quiet_hours

    # 23:30 MSK = 20:30 UTC
    assert is_in_quiet_hours("23:00-08:00", 3, datetime(2026, 12, 30, 20, 30, tzinfo=timezone.utc)) is True
    # 07:59 MSK = 04:59 UTC
    assert is_in_quiet_hours("23:00-08:00", 3, datetime(2026, 12, 30, 4, 59, tzinfo=timezone.utc)) is True
    # 08:00 MSK = 05:00 UTC
    assert is_in_quiet_hours("23:00-08:00", 3, datetime(2026, 12, 30, 5, 0, tzinfo=timezone.utc)) is False
    # 15:00 MSK = 12:00 UTC
    assert is_in_quiet_hours("23:00-08:00", 3, datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)) is False
    # Disabled
    assert is_in_quiet_hours("", 3, datetime(2026, 12, 30, 20, 30, tzinfo=timezone.utc)) is False


@pytest.mark.asyncio
async def test_quiet_hours_defers_regular_and_delivers_urgent_then_flushes(
    profile, tmp_path, monkeypatch
):
    from datetime import datetime, timezone
    from job_radar.models import ScoredVacancy

    settings = load_settings(env_file=tmp_path / "empty.env")
    settings.min_score = 6
    settings.quiet_hours = "23:00-08:00"
    settings.quiet_hours_tz_offset = 3
    db = JobDatabase(tmp_path / "quiet.db")
    db.init()

    regular_v = _sample_vacancy("20", "Junior ML Engineer")
    urgent_v = _sample_vacancy("21", "Стажёр Data Scientist")
    bigtech_v = _sample_vacancy("22", "Junior AI Engineer").model_copy(
        update={"company": "[BigTech] Yandex"}
    )

    monkeypatch.setattr(
        "job_radar.pipeline.runner.collect_hh",
        AsyncMock(return_value=[regular_v, urgent_v, bigtech_v]),
    )
    monkeypatch.setattr("job_radar.pipeline.runner.collect_habr", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.collect_telegram", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.fetch_hh_vacancy_meta", AsyncMock(return_value={}))

    async def fake_score(v, p, s, flags, client):
        score_map = {"20": 6, "21": 8, "22": 6}
        return ScoredVacancy(
            vacancy=v,
            score=score_map[v.external_id],
            summary=["Ок"],
            cover_letter="hi",
            scam_flags=flags,
            llm_used=True,
        )

    monkeypatch.setattr("job_radar.pipeline.runner.score_vacancy", fake_score)

    delivered: list[str] = []

    async def on_match(vid, scored):
        delivered.append(scored.vacancy.external_id)

    # Night time: 01:00 MSK = 22:00 UTC
    night = datetime(2026, 12, 30, 22, 0, tzinfo=timezone.utc)
    await run_scan_cycle(settings, profile, db, on_match=on_match, now_utc=night, include_bigtech=False)
    assert set(delivered) == {"21", "22"}
    assert len(db.get_pending_notifications()) == 1
    assert db.get_pending_notifications()[0]["external_id"] == "20"

    # Day time: 10:00 MSK = 07:00 UTC -> deferred regular vacancy arrives
    day = datetime(2026, 12, 30, 7, 0, tzinfo=timezone.utc)
    await run_scan_cycle(settings, profile, db, on_match=on_match, now_utc=day, include_bigtech=False)
    assert "20" in delivered
    assert len(db.get_pending_notifications()) == 0
