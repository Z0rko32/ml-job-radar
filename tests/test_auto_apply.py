from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from job_radar.applier.habr_playwright import detect_habr_page_state
from job_radar.applier.hh_playwright import detect_hh_page_state
from job_radar.config import load_profile, load_settings
from job_radar.models import ApplyOutcome, ScoredVacancy, Vacancy
from job_radar.pipeline.llm import answer_hh_question
from job_radar.pipeline.runner import run_scan_cycle
from job_radar.storage.db import JobDatabase


def test_detect_hh_page_state():
    assert detect_hh_page_state('<img data-qa="account-captcha-picture"/>', "https://hh.ru/vacancy/1") == "captcha_or_auth"
    assert detect_hh_page_state("<html></html>", "https://hh.ru/account/login") == "captcha_or_auth"
    assert detect_hh_page_state("<html></html>", "https://company.example.com/apply") == "external_apply"
    assert detect_hh_page_state("<div>Вы откликнулись</div>", "https://hh.ru/vacancy/1") == "already_applied"
    assert (
        detect_hh_page_state('<div data-qa="task-body">Ответьте на вопросы работодателя</div>', "https://hh.ru/vacancy/1")
        == "needs_manual"
    )
    # Real HH pages embed captcha i18n strings inside <script> — must NOT trigger false positive!
    hh_with_script = (
        '<html><script>{"error.signup.captcha.invalid":"Пожалуйста, подтвердите, что вы не робот"}</script>'
        '<body><a data-qa="vacancy-response-link-top">Откликнуться</a></body></html>'
    )
    assert detect_hh_page_state(hh_with_script, "https://rostov.hh.ru/vacancy/140310913") == "ready"


@pytest.mark.asyncio
async def test_runner_auto_apply_respects_score_limit_and_captcha_stop(tmp_path, monkeypatch):
    profile = load_profile(Path("config/profile.yaml"))
    settings = load_settings(env_file=tmp_path / "empty.env")
    settings.min_score = 5
    settings.auto_apply_enabled = True
    settings.auto_apply_dry_run = False
    settings.auto_apply_min_score = 8
    settings.auto_apply_daily_limit = 2
    settings.auto_apply_delay_min_sec = 0
    settings.auto_apply_delay_max_sec = 0

    db = JobDatabase(tmp_path / "test.db")
    db.init()

    v1 = Vacancy(
        source="hh",
        external_id="101",
        title="Стажёр ML Engineer",
        company="CompA",
        url="https://hh.ru/vacancy/101",
        description="Удалённо. Python, PyTorch.",
    )
    v2 = Vacancy(
        source="hh",
        external_id="102",
        title="Junior Data Scientist",
        company="CompB",
        url="https://hh.ru/vacancy/102",
        description="Удалённо. Python, SQL, ML.",
    )
    v3 = Vacancy(
        source="hh",
        external_id="103",
        title="Junior MLOps Engineer",
        company="CompC",
        url="https://hh.ru/vacancy/103",
        description="Удалённо. Python, Docker, MLOps.",
    )

    monkeypatch.setattr("job_radar.pipeline.runner.collect_hh", AsyncMock(return_value=[v1, v2, v3]))
    monkeypatch.setattr("job_radar.pipeline.runner.collect_habr", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.collect_telegram", AsyncMock(return_value=[]))
    monkeypatch.setattr("job_radar.pipeline.runner.fetch_hh_vacancy_detail", AsyncMock(return_value=""))

    async def fake_score(v, p, s, flags, client):
        return ScoredVacancy(
            vacancy=v, score=9, summary=["Ок"], cover_letter="Привет!", scam_flags=[], llm_used=True
        )

    monkeypatch.setattr("job_radar.pipeline.runner.score_vacancy", fake_score)

    outcomes = iter(
        [
            ApplyOutcome(status="applied", reason="ok"),
            ApplyOutcome(status="captcha_or_auth", reason="Капча"),
            ApplyOutcome(status="applied", reason="should not be called"),
        ]
    )
    apply_mock = AsyncMock(side_effect=lambda v, letter, s, profile=None: next(outcomes))
    monkeypatch.setattr("job_radar.pipeline.runner.apply_hh_vacancy", apply_mock)

    events: list[str] = []

    async def on_apply(vid, scored, outcome):
        events.append(f"{scored.vacancy.external_id}:{outcome.status}")

    stats = await run_scan_cycle(
        settings, profile, db, auto_apply_allowed=True, on_apply_event=on_apply
    )
    # v1 applied -> waiting_reply, v2 hit captcha -> needs_manual & stops queue, v3 not attempted
    assert apply_mock.await_count == 2
    assert stats.auto_applied == 1
    assert stats.needs_manual == 1
    assert db.count_auto_applied_today() == 1
    assert events == ["101:applied", "102:captcha_or_auth"]
    assert db.get_stats()["waiting_reply"] == 1
    assert db.get_stats()["needs_manual"] == 1


@pytest.mark.asyncio
async def test_answer_hh_question_radio_and_text(tmp_path):
    profile = load_profile(Path("config/profile.yaml"))
    settings = load_settings(env_file=tmp_path / "empty.env")
    v = Vacancy(
        source="hh",
        external_id="200",
        title="Junior Python / ML",
        company="TestAI",
        url="https://hh.ru/vacancy/200",
        description="Python, FastAPI, Docker",
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"choices": [{"message": {"content": '{"choice_index": 1}'}}]})
        )
    ) as client:
        idx = await answer_hh_question(
            "Готовы ли работать удалённо?", ["Нет", "Да, полностью готов"], v, profile, settings, client
        )
        assert idx == 1

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"answer": "Учусь на 4 курсе ДГТУ, готов к полной занятости."}'}}]},
            )
        )
    ) as client:
        ans = await answer_hh_question("Расскажите о себе", [], v, profile, settings, client)
        assert "ДГТУ" in ans


def test_detect_habr_page_state():
    assert detect_habr_page_state("<div>Откликнуться</div>", "https://career.habr.com/vacancies/123") == "ready"
    assert detect_habr_page_state("<div>Вы уже откликнулись</div>", "https://career.habr.com/vacancies/123") == "already_applied"
    assert detect_habr_page_state("<html></html>", "https://account.habr.com/login") == "captcha_or_auth"
    assert detect_habr_page_state("<html></html>", "https://example.org/apply") == "external_apply"
