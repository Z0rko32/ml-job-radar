from pathlib import Path

from job_radar.config import load_profile, load_settings
from job_radar.models import PrefilterResult, RunStats, ScoredVacancy, Vacancy


def test_load_profile_from_yaml():
    profile = load_profile(Path("config/profile.yaml"))
    assert profile.candidate.name == "Радион Кныш"
    assert len(profile.telegram_channels) >= 7
    assert "data_science_ml_vakansii" in profile.telegram_channels
    assert "Работа и вакансии на hh.ru" in profile.telegram_bots
    assert len(profile.hh_queries) >= 3
    assert len(profile.habr_queries) >= 3
    assert len(profile.filters.scam_hard_block) >= 5
    assert "Whisper" in profile.candidate.resume_text


def test_load_settings_defaults(monkeypatch, tmp_path):
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")

    settings = load_settings(env_file=empty_env)
    assert settings.scan_interval_minutes == 30
    assert settings.min_score == 6
    assert settings.llm_base_url == "http://localhost:11434/v1"
    assert settings.telethon_enabled is False


def test_models_construct_cleanly():
    v = Vacancy(
        source="hh",
        external_id="12345",
        title="Junior ML Engineer",
        company="Acme AI",
        url="https://hh.ru/vacancy/12345",
        description="Python, PyTorch, FastAPI",
    )
    pf = PrefilterResult(passed=True)
    sv = ScoredVacancy(
        vacancy=v,
        score=8,
        summary=["Подходит по стеку"],
        cover_letter="Привет!",
        scam_flags=[],
        llm_used=True,
    )
    stats = RunStats(collected=10, new=5, prefiltered=3, sent=2, errors=[])
    assert pf.passed is True
    assert sv.score == 8
    assert stats.sent == 2
