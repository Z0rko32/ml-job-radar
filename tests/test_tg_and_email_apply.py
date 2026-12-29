from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from job_radar.applier.email_smtp import apply_email_vacancy
from job_radar.applier.telegram_dm import apply_telegram_dm
from job_radar.collectors.telegram_ch import (
    extract_apply_target,
    extract_email_contact,
    extract_urls_from_telethon_message,
)
from job_radar.config import CandidateProfile, FilterConfig, ProfileConfig, Settings
from job_radar.models import ApplyOutcome, ScoredVacancy, Vacancy
from job_radar.pipeline.prefilter import evaluate_vacancy
from job_radar.pipeline.runner import run_scan_cycle
from job_radar.storage.db import JobDatabase


def _sample_profile() -> ProfileConfig:
    return ProfileConfig(
        candidate=CandidateProfile(
            name="Радион Кныш",
            city="Ростов-на-Дону",
            github="https://github.com/Z0rko32",
            telegram="@Zorko32",
            resume_text="Junior ML Engineer",
        ),
        telegram_channels=["datajob"],
        telegram_bots=["Работа и вакансии на hh.ru"],
        filters=FilterConfig(
            include_roles=["ml", "data scientist", "machine learning", "python"],
            remote_keywords=["удален", "удалён", "remote"],
            allowed_cities=["ростов"],
            office_only_cities=["москва"],
            resume_markers=["какие навыки", "пригодятся в 202", "дайджест", "новая статья"],
        ),
    )


def test_extract_email_and_apply_target_priority() -> None:
    assert extract_email_contact("Пишите на noreply@hh.ru или hr@mlteam.ru") == "hr@mlteam.ru"
    assert extract_email_contact("info@hh.ru support@company.ru") == ""

    v_hh = Vacancy(
        source="telegram:datajob",
        external_id="1",
        title="Junior ML Engineer",
        url="https://t.me/datajob/1",
        description="Отклик: https://rostov.hh.ru/vacancy/12345678 или hr@test.ru",
        contact="https://t.me/hr_anna",
    )
    assert extract_apply_target(v_hh) == ("hh", "https://hh.ru/vacancy/12345678")

    v_habr = Vacancy(
        source="telegram:datajob",
        external_id="2",
        title="Junior DS",
        url="https://t.me/datajob/2",
        description="Ссылка: https://career.habr.com/vacancies/1000171141 или hr@test.ru",
        contact="https://t.me/hr_anna",
    )
    assert extract_apply_target(v_habr) == ("habr", "https://career.habr.com/vacancies/1000171141")

    v_email = Vacancy(
        source="telegram:datajob",
        external_id="3",
        title="Junior DS",
        url="https://t.me/datajob/3",
        description="Резюме сюда: jobs@startup.ru",
        contact="https://t.me/hr_anna",
    )
    assert extract_apply_target(v_email) == ("email", "jobs@startup.ru")

    v_dm = Vacancy(
        source="telegram:datajob",
        external_id="4",
        title="Junior DS",
        url="https://t.me/datajob/4",
        description="Пишите @hr_ml_team",
        contact="https://t.me/hr_ml_team",
    )
    assert extract_apply_target(v_dm) == ("tg_dm", "hr_ml_team")

    v_bot = Vacancy(
        source="telegram:datajob",
        external_id="5",
        title="Junior DS",
        url="https://t.me/datajob/5",
        description="Пишите @helper_bot",
        contact="https://t.me/helper_bot",
    )
    assert extract_apply_target(v_bot) == ("", "")


def test_extract_urls_from_telethon_message() -> None:
    urls = extract_urls_from_telethon_message(
        "Новая вакансия https://hh.ru/vacancy/999, подробнее там.",
        ["https://hh.ru/vacancy/999", "https://career.habr.com/vacancies/555"],
    )
    assert urls == ["https://hh.ru/vacancy/999", "https://career.habr.com/vacancies/555"]


def test_prefilter_blocks_tg_articles_and_no_contact() -> None:
    profile = _sample_profile()
    article = Vacancy(
        source="telegram:datajob",
        external_id="10",
        title="Какие навыки с ИИ пригодятся в 2027 году",
        url="https://t.me/datajob/10",
        description="Большой разбор рынка ML и Python, пишите @editor",
        contact="https://t.me/editor",
    )
    assert not evaluate_vacancy(article, profile).passed

    no_contact = Vacancy(
        source="telegram:datajob",
        external_id="11",
        title="Junior ML Engineer",
        url="https://t.me/datajob/11",
        description="Удалённо, Python и PyTorch, крутая команда.",
        contact="",
    )
    res = evaluate_vacancy(no_contact, profile)
    assert not res.passed
    assert res.reason == "tg_no_apply_contact"

    with_hr = Vacancy(
        source="telegram:datajob",
        external_id="12",
        title="Junior ML Engineer",
        url="https://t.me/datajob/12",
        description="Удалённо, Python и PyTorch. Писать @hr_ml",
        contact="https://t.me/hr_ml",
    )
    assert evaluate_vacancy(with_hr, profile).passed


@pytest.mark.asyncio
async def test_apply_email_vacancy_attaches_pdf_and_supports_dry_run(tmp_path: Path) -> None:
    profile = _sample_profile()
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")

    vac = Vacancy(
        source="telegram:datajob",
        external_id="e1",
        title="Junior ML Engineer",
        url="https://t.me/datajob/100",
        description="Резюме на hr@company.ru",
    )

    dry_settings = Settings(
        _env_file=None,
        imap_user="me@yandex.ru",
        imap_password="secret",
        auto_apply_dry_run=True,
        resume_pdf_path=pdf,
    )
    dry_res = await apply_email_vacancy(vac, "hr@company.ru", "Привет!", dry_settings, profile)
    assert dry_res.status == "dry_run"

    live_settings = Settings(
        _env_file=None,
        imap_user="me@yandex.ru",
        imap_password="secret",
        auto_apply_dry_run=False,
        resume_pdf_path=pdf,
    )
    captured = {}

    def fake_smtp(host: str, port: int, user: str, password: str, msg) -> None:
        captured["host"] = host
        captured["port"] = port
        captured["to"] = msg["To"]
        captured["subject"] = msg["Subject"]
        captured["attachments"] = [part.get_filename() for part in msg.iter_attachments()]

    with patch("job_radar.applier.email_smtp._send_smtp_sync", side_effect=fake_smtp):
        res = await apply_email_vacancy(vac, "hr@company.ru", "Готов к тестовому", live_settings, profile)

    assert res.status == "applied"
    assert "+PDF" in res.reason
    assert captured["host"] == "smtp.yandex.ru"
    assert captured["port"] == 465
    assert captured["to"] == "hr@company.ru"
    assert captured["attachments"] == ["resume.pdf"]


@pytest.mark.asyncio
async def test_apply_telegram_dm_guards_and_flood_error(tmp_path: Path) -> None:
    vac = Vacancy(
        source="telegram:datajob",
        external_id="t1",
        title="Junior ML Engineer",
        url="https://t.me/datajob/200",
        description="Пишите @hr_ml",
        contact="https://t.me/hr_ml",
    )

    no_telethon = Settings(_env_file=None, tg_api_id=None, tg_api_hash="")
    res = await apply_telegram_dm(vac, "hr_ml", "Привет", no_telethon)
    assert res.status == "needs_manual"

    session_base = tmp_path / "telethon_test"
    session_base.with_suffix(".session").write_bytes(b"sqlite")
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    settings = Settings(
        _env_file=None,
        tg_api_id=12345,
        tg_api_hash="abc",
        tg_session_path=session_base,
        auto_apply_dry_run=False,
        resume_pdf_path=pdf,
    )

    from telethon.errors import PeerFloodError
    from telethon.tl.types import User

    fake_user = MagicMock(spec=User)
    fake_user.bot = False
    fake_user.is_self = False
    fake_user.scam = False
    fake_user.fake = False

    fake_client = AsyncMock()
    fake_client.connect = AsyncMock()
    fake_client.disconnect = AsyncMock()
    fake_client.is_user_authorized = AsyncMock(return_value=True)
    fake_client.get_entity = AsyncMock(return_value=fake_user)
    fake_client.send_file = AsyncMock()

    with patch("telethon.TelegramClient", return_value=fake_client):
        ok_res = await apply_telegram_dm(vac, "hr_ml", "Короткое письмо", settings)
    assert ok_res.status == "applied"
    assert "+PDF" in ok_res.reason
    fake_client.send_file.assert_awaited_once()

    # Bot entity must be rejected
    fake_bot = MagicMock(spec=User)
    fake_bot.bot = True
    fake_client.get_entity = AsyncMock(return_value=fake_bot)
    with patch("telethon.TelegramClient", return_value=fake_client):
        bot_res = await apply_telegram_dm(vac, "some_bot", "Привет", settings)
    assert bot_res.status == "needs_manual"

    # PeerFloodError must trigger circuit-breaker status
    fake_client.get_entity = AsyncMock(return_value=fake_user)
    fake_client.send_file = AsyncMock(side_effect=PeerFloodError(request=None))
    with patch("telethon.TelegramClient", return_value=fake_client):
        flood_res = await apply_telegram_dm(vac, "hr_ml", "Привет", settings)
    assert flood_res.status == "captcha_or_auth"


@pytest.mark.asyncio
async def test_runner_routes_tg_hh_email_and_dm_with_limits(tmp_path: Path) -> None:
    profile = _sample_profile()
    db = JobDatabase(tmp_path / "radar.db")
    db.init()
    settings = Settings(
        _env_file=None,
        min_score=7,
        auto_apply_enabled=True,
        auto_apply_dry_run=False,
        auto_apply_min_score=7,
        auto_apply_daily_limit=10,
        auto_apply_delay_min_sec=0,
        auto_apply_delay_max_sec=0,
        tg_dm_enabled=True,
        tg_dm_min_score=8,
        tg_dm_daily_limit=1,
        tg_dm_delay_min_sec=0,
        tg_dm_delay_max_sec=0,
    )

    v_hh = Vacancy(
        source="telegram:datajob",
        external_id="r1",
        title="Junior ML Engineer (HH link)",
        url="https://t.me/datajob/1",
        description="Удалённо Python ML https://hh.ru/vacancy/111222",
    )
    v_email = Vacancy(
        source="telegram:datajob",
        external_id="r2",
        title="Junior ML Engineer (Email)",
        url="https://t.me/datajob/2",
        description="Удалённо Python ML пишите hr@mlcorp.ru",
    )
    v_dm1 = Vacancy(
        source="telegram:datajob",
        external_id="r3",
        title="Junior ML Engineer (DM 1)",
        url="https://t.me/datajob/3",
        description="Удалённо Python ML пишите @hr_one",
        contact="https://t.me/hr_one",
    )
    v_dm2 = Vacancy(
        source="telegram:datajob",
        external_id="r4",
        title="Junior ML Engineer (DM 2)",
        url="https://t.me/datajob/4",
        description="Удалённо Python ML пишите @hr_two",
        contact="https://t.me/hr_two",
    )

    async def fake_score(v: Vacancy, *_args, **_kwargs) -> ScoredVacancy:
        return ScoredVacancy(vacancy=v, score=8, summary=["ok"], cover_letter="Привет", llm_used=True)

    hh_mock = AsyncMock(return_value=ApplyOutcome(status="applied", reason="HH OK"))
    email_mock = AsyncMock(return_value=ApplyOutcome(status="applied", reason="Email OK"))
    dm_mock = AsyncMock(return_value=ApplyOutcome(status="applied", reason="DM OK"))

    with (
        patch("job_radar.pipeline.runner.collect_telegram", AsyncMock(return_value=[v_hh, v_email, v_dm1, v_dm2])),
        patch("job_radar.pipeline.runner.collect_habr", AsyncMock(return_value=[])),
        patch("job_radar.pipeline.runner.collect_hh", AsyncMock(return_value=[])),
        patch("job_radar.pipeline.runner.score_vacancy", side_effect=fake_score),
        patch("job_radar.pipeline.runner.apply_hh_vacancy", hh_mock),
        patch("job_radar.pipeline.runner.apply_email_vacancy", email_mock),
        patch("job_radar.pipeline.runner.apply_telegram_dm", dm_mock),
    ):
        stats = await run_scan_cycle(settings, profile, db, auto_apply_allowed=True, include_bigtech=False)

    assert hh_mock.await_count == 1
    assert hh_mock.await_args.args[0].url == "https://hh.ru/vacancy/111222"
    assert email_mock.await_count == 1
    assert dm_mock.await_count == 1  # limited by tg_dm_daily_limit=1
    assert stats.auto_applied == 3
    assert db.count_tg_dm_today() == 1
    assert db.count_auto_applied_today() == 3


@pytest.mark.asyncio
async def test_resolve_hh_shortlink_and_recommend_title() -> None:
    from job_radar.collectors.telegram_ch import _extract_title_from_post, resolve_hh_shortlink

    class FakeResp:
        headers = {
            "location": "https://hh.ru/vacancy/140459171?utm_source=hh-chatbot&utm_medium=chatbot_tg"
        }

    class FakeClient:
        async def get(self, url: str, **_kwargs):
            return FakeResp()

    resolved = await resolve_hh_shortlink("https://my.hh.ru/b/1v24hev", FakeClient())  # type: ignore[arg-type]
    assert resolved == "https://hh.ru/vacancy/140459171"
    assert (
        _extract_title_from_post("Рекомендуем вам: Junior ML Engineer, Яндекс")
        == "Junior ML Engineer, Яндекс"
    )
