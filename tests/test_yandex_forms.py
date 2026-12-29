from __future__ import annotations

from pathlib import Path

import pytest

from job_radar.applier.forms_common import detect_phishing_form
from job_radar.applier.yandex_forms import apply_yandex_form, detect_yandex_form_blocker
from job_radar.collectors.telegram_ch import extract_apply_target, extract_yandex_form_url
from job_radar.config import Settings, load_profile
from job_radar.models import Vacancy


def test_extract_yandex_form_urls_and_target() -> None:
    assert (
        extract_yandex_form_url("Заполни анкету https://forms.yandex.ru/u/66f123abc/")
        == "https://forms.yandex.ru/u/66f123abc/"
    )
    assert (
        extract_yandex_form_url("https://forms.yandex.ru/cloud/67890abcd/?from=tg.")
        == "https://forms.yandex.ru/cloud/67890abcd/?from=tg"
    )
    v = Vacancy(
        source="telegram:datajob",
        external_id="y1",
        title="ML Intern",
        url="https://t.me/datajob/1",
        description="Анкета: https://forms.yandex.ru/surveys/135790/ или @hr_team",
        contact="https://t.me/hr_team",
    )
    assert extract_apply_target(v) == ("yandex_form", "https://forms.yandex.ru/surveys/135790/")


def test_detect_yandex_form_blocker_guards() -> None:
    assert detect_phishing_form("Приложите скан паспорта") is not None
    assert (
        detect_yandex_form_blocker("Имя, Telegram, опыт Python", "https://forms.yandex.ru/u/1/", "<form></form>")
        is None
    )

    phish = detect_yandex_form_blocker("Введите номер карты для перевода", "https://forms.yandex.ru/u/1/", "")
    assert phish is not None and phish[0] == "phishing"

    auth = detect_yandex_form_blocker(
        "Войдите в Яндекс, чтобы заполнить форму",
        "https://passport.yandex.ru/auth?retpath=...",
        "",
    )
    assert auth is not None and auth[0] == "auth"

    captcha = detect_yandex_form_blocker(
        "Подтвердите, что запросы отправляли вы",
        "https://forms.yandex.ru/u/1/",
        '<iframe src="https://smartcaptcha.yandexcloud.net/checkbox"></iframe>',
    )
    assert captcha is not None and captcha[0] == "captcha"


@pytest.mark.asyncio
async def test_apply_yandex_form_dry_run_and_invalid_url() -> None:
    profile = load_profile(Path("config/profile.yaml"))
    v = Vacancy(source="telegram:datajob", external_id="y2", title="AI Intern", url="https://t.me/datajob/2")
    dry_settings = Settings(_env_file=None, auto_apply_dry_run=True)

    res = await apply_yandex_form(v, "https://forms.yandex.ru/u/66f123abc/", dry_settings, profile)
    assert res.status == "dry_run"

    bad = await apply_yandex_form(v, "https://evil.example/form", dry_settings, profile)
    assert bad.status == "needs_manual"
    assert bad.blocker_type == "other"
