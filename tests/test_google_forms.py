from __future__ import annotations

from pathlib import Path

import pytest

from job_radar.applier.google_forms import apply_google_form, detect_phishing_form
from job_radar.collectors.telegram_ch import extract_apply_target
from job_radar.config import Settings, load_profile
from job_radar.models import Vacancy
from job_radar.pipeline.llm import _deterministic_personal_answer


def test_detect_phishing_form() -> None:
    assert detect_phishing_form("Пришлите ссылку на резюме и GitHub. Есть ли опыт с Python?") is None
    assert "паспорт" in (detect_phishing_form("Загрузите фото паспорта и прописку") or "")
    assert "Госуслуг" in (detect_phishing_form("Пришлите код входа с Госуслуг") or "")
    assert "номера карты" in (detect_phishing_form("Введите номер карты") or "")
    assert "CVV" in (detect_phishing_form("Введите три цифры CVV") or "")


def test_extract_apply_target_google_form() -> None:
    v1 = Vacancy(
        source="telegram:datajob",
        external_id="g1",
        title="Junior ML",
        url="https://t.me/datajob/1",
        description="Анкета: https://docs.google.com/forms/d/e/1FAIpQLSdTest/viewform или пишите @hr_ml",
        contact="https://t.me/hr_ml",
    )
    assert extract_apply_target(v1) == (
        "google_form",
        "https://docs.google.com/forms/d/e/1FAIpQLSdTest/viewform",
    )

    v2 = Vacancy(
        source="telegram:datajob",
        external_id="g2",
        title="Junior DS",
        url="https://t.me/datajob/2",
        description="Заполните https://forms.gle/abc123XYZ",
    )
    assert extract_apply_target(v2) == ("google_form", "https://forms.gle/abc123XYZ")


def test_deterministic_resume_link_answer() -> None:
    profile = load_profile(Path("config/profile.yaml"))
    settings = Settings(_env_file=None)
    ans = _deterministic_personal_answer("Пришлите ссылку на свое резюме *", profile, settings)
    assert ans == profile.candidate.hh_resume_url
    assert "hh.ru/resume/" in (ans or "")


@pytest.mark.asyncio
async def test_apply_google_form_dry_run_and_invalid_url() -> None:
    profile = load_profile(Path("config/profile.yaml"))
    v = Vacancy(source="telegram:datajob", external_id="g3", title="AI Intern", url="https://t.me/datajob/3")
    dry_settings = Settings(_env_file=None, auto_apply_dry_run=True)

    res = await apply_google_form(v, "https://docs.google.com/forms/d/e/123/viewform", dry_settings, profile)
    assert res.status == "dry_run"

    bad = await apply_google_form(v, "https://evil.example/form", dry_settings, profile)
    assert bad.status == "needs_manual"
