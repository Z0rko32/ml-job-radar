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
    assert detect_hh_page_state('<button data-qa="account-signup-submit">Продолжить</button>', "https://rostov.hh.ru/vacancy/1") == "captcha_or_auth"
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
    monkeypatch.setattr("job_radar.pipeline.runner.fetch_hh_vacancy_meta", AsyncMock(return_value={}))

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
        settings, profile, db, auto_apply_allowed=True, on_apply_event=on_apply, include_bigtech=False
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


@pytest.mark.asyncio
async def test_fill_hh_screening_questions_hidden_and_visible_file(tmp_path):
    from unittest.mock import AsyncMock
    from job_radar.applier.hh_playwright import _fill_hh_screening_questions
    from job_radar.config import Settings

    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    settings = Settings(_env_file=None, resume_pdf_path=pdf)
    profile = load_profile(Path("config/profile.yaml"))
    v = Vacancy(source="hh", external_id="300", title="Junior ML", url="https://hh.ru/vacancy/300")

    class FakeLocator:
        def __init__(self, count_val=0, visible=False):
            self._count = count_val
            self._visible = visible
            self.set_input_files = AsyncMock()

        async def count(self):
            return self._count

        def nth(self, _idx):
            return self

        async def is_visible(self):
            return self._visible

    # 1) Hidden file input must NOT block application
    class FakePageHidden:
        def locator(self, selector: str):
            if selector == 'input[type="file"]':
                return FakeLocator(count_val=1, visible=False)
            return FakeLocator(count_val=0)

    ok, answered, reason = await _fill_hh_screening_questions(FakePageHidden(), v, profile, settings)
    assert ok is True
    assert answered == 0
    assert reason == ""

    # 2) Visible file input must attach PDF resume
    vis_file = FakeLocator(count_val=1, visible=True)

    class FakePageVisible:
        def locator(self, selector: str):
            if selector == 'input[type="file"]':
                return vis_file
            return FakeLocator(count_val=0)

    ok2, answered2, reason2 = await _fill_hh_screening_questions(FakePageVisible(), v, profile, settings)
    assert ok2 is True
    assert answered2 == 1
    assert reason2 == ""
    vis_file.set_input_files.assert_awaited_once_with(str(pdf))


def test_deterministic_personal_answers_no_typos():
    from job_radar.config import Settings
    from job_radar.pipeline.llm import _deterministic_personal_answer

    profile = load_profile(Path("config/profile.yaml"))
    settings = Settings(
        _env_file=None,
        imap_user="radion.knish@yandex.ru",
        candidate_phone="+7 928 112-40-91",
    )
    assert _deterministic_personal_answer("Ваше ФИО", profile, settings) == "Радион Кныш"
    assert _deterministic_personal_answer("Как вас зовут?", profile, settings) == "Радион Кныш"
    assert _deterministic_personal_answer("Ссылка на ваш GitHub", profile, settings) == "https://github.com/Z0rko32"
    assert _deterministic_personal_answer("Ваш ник в Telegram", profile, settings) == "@Zorko32"
    assert _deterministic_personal_answer("Электронная почта (email)", profile, settings) == "radion.knish@yandex.ru"
    assert _deterministic_personal_answer("Номер телефона для связи", profile, settings) == "+7 928 112-40-91"
    # Multi-field question should fall back to LLM with exact contacts in prompt
    assert _deterministic_personal_answer("Укажите ФИО, email и Telegram", profile, settings) is None


def test_db_get_needs_manual_vacancies(tmp_path):
    from job_radar.models import ScoredVacancy, Vacancy
    from job_radar.storage.db import JobDatabase

    db = JobDatabase(tmp_path / "manual.db")
    db.init()
    v1 = Vacancy(source="hh", external_id="1", title="ML Intern", url="https://hh.ru/vacancy/1")
    v2 = Vacancy(source="hh", external_id="2", title="DS Junior", url="https://hh.ru/vacancy/2")
    id1 = db.save_vacancy(
        ScoredVacancy(vacancy=v1, score=8, summary=["A"], cover_letter="hi", llm_used=True),
        status="sent",
    )
    id2 = db.save_vacancy(
        ScoredVacancy(vacancy=v2, score=9, summary=["B"], cover_letter="hi", llm_used=True),
        status="sent",
    )
    db.mark_needs_manual(id1, "Внешний сайт компании")
    db.mark_applied(id2, mode="auto", status="waiting_reply")

    rows = db.get_needs_manual_vacancies()
    assert len(rows) == 1
    assert rows[0]["id"] == id1
    assert rows[0]["employer_reply_snippet"] == "Внешний сайт компании"
