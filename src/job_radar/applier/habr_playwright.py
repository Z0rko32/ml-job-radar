from __future__ import annotations

import logging
import re

from job_radar.applier.hh_playwright import _SCRIPT_STYLE_RE, _launch_browser_context
from job_radar.config import Settings
from job_radar.models import ApplyOutcome, Vacancy

logger = logging.getLogger(__name__)

_HABR_CAPTCHA_OR_AUTH_RE = re.compile(
    r"(?:data-qa=\"account-captcha|recaptcha|hcaptcha|подтвердите,\s+что\s+вы\s+не\s+робот)",
    re.IGNORECASE,
)
_HABR_ALREADY_APPLIED_RE = re.compile(
    r"(?:вы\s+уже\s+откликнулись|отклик\s+отправлен|вы\s+откликнулись\s+на\s+эту\s+вакансию)",
    re.IGNORECASE,
)


def detect_habr_page_state(html: str, current_url: str = "") -> str:
    """Classify Habr Career vacancy page state without bypassing auth or CAPTCHAs."""
    url_l = (current_url or "").lower()
    if "/login" in url_l or "account.habr.com" in url_l or "/auth/" in url_l:
        return "captcha_or_auth"
    if url_l and "career.habr.com" not in url_l:
        return "external_apply"

    visible_html = _SCRIPT_STYLE_RE.sub(" ", html or "")
    if _HABR_CAPTCHA_OR_AUTH_RE.search(visible_html):
        return "captcha_or_auth"
    if _HABR_ALREADY_APPLIED_RE.search(visible_html):
        return "already_applied"
    return "ready"


async def login_habr_interactive(settings: Settings) -> None:
    """Open visible browser window sharing HH persistent profile so user can sign in to Habr Career once."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        ctx = await _launch_browser_context(pw, settings, headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://career.habr.com/users/auth/habrid", wait_until="domcontentloaded")
        print(
            "\n[Habr Login] Войди в свой аккаунт Habr Career в открывшемся окне браузера.\n"
            "После успешного входа закрой окно браузера — сессия сохранится.\n"
        )
        try:
            await page.wait_for_event("close", timeout=300_000)
        except Exception:
            pass
        finally:
            await ctx.close()


async def apply_habr_vacancy(
    vacancy: Vacancy,
    cover_letter: str,
    settings: Settings,
) -> ApplyOutcome:
    """Safely apply to a Habr Career vacancy via shared persistent browser profile."""
    if vacancy.source != "habr" or "career.habr.com/vacancies/" not in (vacancy.url or ""):
        return ApplyOutcome(status="needs_manual", reason="Не Habr-вакансия")

    if not settings.hh_profile_dir.exists():
        return ApplyOutcome(
            status="captcha_or_auth",
            reason="Нет сессии Habr — выполни `uv run python -m job_radar.main --login-habr`",
        )

    from playwright.async_api import async_playwright

    try:
        async with async_playwright() as pw:
            ctx = await _launch_browser_context(pw, settings, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(vacancy.url, wait_until="domcontentloaded", timeout=25_000)
                await page.wait_for_timeout(1500)

                state = detect_habr_page_state(await page.content(), page.url)
                if state == "captcha_or_auth":
                    return ApplyOutcome(
                        status="captcha_or_auth",
                        reason="Habr запросил вход или капчу",
                        blocker_type="captcha",
                        action_url=vacancy.url,
                    )
                if state == "already_applied":
                    return ApplyOutcome(status="already_applied", reason="Отклик на Habr уже был отправлен")
                if state == "external_apply":
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Внешний сайт работодателя",
                        blocker_type="external_site",
                        action_url=page.url or vacancy.url,
                        manual_steps=[
                            "Открыть внешний сайт компании",
                            "Отправить отклик и резюме вручную",
                        ],
                    )

                login_link = page.locator('a[href*="/users/auth/habrid"]').first
                if await login_link.count() > 0 and await login_link.is_visible():
                    return ApplyOutcome(
                        status="captcha_or_auth",
                        reason="Не выполнен вход в Habr Career — запусти `--login-habr`",
                        blocker_type="auth",
                        action_url=vacancy.url,
                    )

                apply_btn = page.locator('button:has-text("Откликнуться"), a:has-text("Откликнуться")').first
                if await apply_btn.count() == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Кнопка отклика на Habr не найдена",
                        blocker_type="extra_fields",
                        action_url=vacancy.url,
                        manual_steps=[
                            "Открыть вакансию на Хабр Карьере",
                            "Откликнуться вручную с сопроводительным",
                        ],
                    )

                href = await apply_btn.get_attribute("href") or ""
                if href.startswith("http") and "career.habr.com" not in href:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Отклик ведёт на внешний сайт компании",
                        blocker_type="external_site",
                        action_url=href,
                        manual_steps=[
                            "Открыть внешний сайт компании",
                            "Отправить отклик и резюме вручную",
                        ],
                    )

                await apply_btn.click()
                await page.wait_for_timeout(1500)

                after_state = detect_habr_page_state(await page.content(), page.url)
                if after_state == "captcha_or_auth":
                    return ApplyOutcome(
                        status="captcha_or_auth",
                        reason="Habr запросил вход на форме",
                        blocker_type="auth",
                        action_url=vacancy.url,
                    )
                if after_state == "external_apply":
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Редирект на внешний сайт компании",
                        blocker_type="external_site",
                        action_url=page.url or vacancy.url,
                        manual_steps=[
                            "Открыть внешний сайт компании",
                            "Отправить отклик и резюме вручную",
                        ],
                    )

                letter_box = page.locator("textarea").first
                if cover_letter and await letter_box.count() > 0 and await letter_box.is_visible():
                    await letter_box.fill(cover_letter[:1800])

                submit_btn = page.locator('button:has-text("Отправить"), button[type="submit"]').first
                if await submit_btn.count() == 0 or not await submit_btn.is_visible():
                    if detect_habr_page_state(await page.content(), page.url) == "already_applied":
                        return ApplyOutcome(status="applied", reason="Отклик на Habr отправлен")
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Нестандартная форма отклика Habr",
                        blocker_type="extra_fields",
                        action_url=vacancy.url,
                        manual_steps=[
                            "Открыть вакансию на Хабр Карьере",
                            "Откликнуться вручную с сопроводительным",
                        ],
                    )

                if settings.auto_apply_dry_run:
                    return ApplyOutcome(
                        status="dry_run",
                        reason="DRY-RUN: форма Habr готова, письмо заполнено, отправка не нажималась",
                    )

                await submit_btn.click()
                await page.wait_for_timeout(1500)
                return ApplyOutcome(status="applied", reason="Автоотклик успешно отправлен на Habr Career")
            finally:
                await ctx.close()
    except Exception as exc:
        logger.warning("Habr auto-apply error for %s: %r", vacancy.url, exc)
        return ApplyOutcome(status="error", reason=f"Ошибка браузера Habr: {exc}")
