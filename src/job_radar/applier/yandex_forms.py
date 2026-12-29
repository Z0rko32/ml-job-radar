from __future__ import annotations

import logging
import re

import httpx

from job_radar.applier.forms_common import detect_phishing_form
from job_radar.applier.hh_playwright import _launch_browser_context
from job_radar.config import ProfileConfig, Settings
from job_radar.models import ApplyOutcome, Vacancy
from job_radar.pipeline.llm import answer_hh_question

logger = logging.getLogger(__name__)

_YFORM_URL_RE = re.compile(
    r"https?://forms\.yandex\.(?:ru|com)/(?:u|cloud|surveys)/[^\s<>()]+",
    re.IGNORECASE,
)

_CAPTCHA_TEXT_MARKERS = (
    "подтвердите, что запросы отправляли вы",
    "подтвердите, что вы не робот",
    "подтвердите что вы не робот",
)
_AUTH_TEXT_MARKERS = (
    "войдите в яндекс",
    "войти с яндекс id",
    "войдите, чтобы заполнить",
)
_SUCCESS_TEXT_MARKERS = (
    "спасибо",
    "ответ записан",
    "форма отправлена",
    "response has been recorded",
)


def detect_yandex_form_blocker(
    page_text: str,
    current_url: str = "",
    html: str = "",
) -> tuple[str, str, list[str]] | None:
    """Detect phishing, Yandex ID login wall, or SmartCaptcha without bypassing protections."""
    phish_reason = detect_phishing_form(page_text)
    if phish_reason:
        return (
            "phishing",
            phish_reason,
            ["Проверить форму на фишинг — не вводить паспорт/карты/коды"],
        )

    url_l = (current_url or "").lower()
    text_l = (page_text or "").lower()
    html_l = (html or "").lower()

    if "passport.yandex." in url_l or any(m in text_l for m in _AUTH_TEXT_MARKERS):
        return (
            "auth",
            "Яндекс Форма требует вход через Яндекс ID",
            [
                "Открыть Яндекс Форму по кнопке ниже",
                "Войти в Яндекс ID и заполнить анкету",
            ],
        )

    if (
        "smartcaptcha" in html_l
        or "checkboxcaptcha" in html_l
        or any(m in text_l for m in _CAPTCHA_TEXT_MARKERS)
    ):
        return (
            "captcha",
            "На Яндекс Форме обнаружена SmartCaptcha",
            [
                "Открыть Яндекс Форму по кнопке ниже",
                "Пройти SmartCaptcha и отправить анкету вручную",
            ],
        )

    return None


async def apply_yandex_form(
    vacancy: Vacancy,
    form_url: str,
    settings: Settings,
    profile: ProfileConfig,
) -> ApplyOutcome:
    """Safely fill and submit a Yandex Form application with phishing & fail-fast guards."""
    url = (form_url or "").strip()
    if not url or not _YFORM_URL_RE.match(url):
        return ApplyOutcome(
            status="needs_manual",
            reason="Некорректная ссылка на Яндекс Форму",
            blocker_type="other",
            action_url=url or vacancy.url,
            manual_steps=[
                "Проверить ссылку на форму и открыть её вручную",
                "Заполнить анкету и приложить резюме",
            ],
        )

    if settings.auto_apply_dry_run:
        return ApplyOutcome(status="dry_run", reason=f"DRY RUN: Yandex Form -> {url}")

    from playwright.async_api import async_playwright

    manual_default_steps = [
        "Открыть Яндекс Форму по кнопке ниже",
        "Дозаполнить обязательные поля и нажать «Отправить»",
    ]

    try:
        async with async_playwright() as pw:
            ctx = await _launch_browser_context(pw, settings, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                await page.wait_for_timeout(1500)

                body_text = await page.locator("body").inner_text()
                html = await page.content()
                blocker = detect_yandex_form_blocker(body_text, page.url, html)
                if blocker is not None:
                    b_type, b_reason, b_steps = blocker
                    return ApplyOutcome(
                        status="needs_manual",
                        reason=b_reason,
                        blocker_type=b_type,  # type: ignore[arg-type]
                        action_url=url,
                        manual_steps=b_steps,
                    )

                answered = 0
                file_inputs = page.locator('input[type="file"]')
                file_count = await file_inputs.count()
                if file_count > 0:
                    pdf_path = settings.resume_pdf_path
                    if pdf_path and pdf_path.exists():
                        await file_inputs.first.set_input_files(str(pdf_path))
                        answered += 1
                    else:
                        first_visible = False
                        try:
                            first_visible = await file_inputs.first.is_visible()
                        except Exception:
                            first_visible = True
                        if first_visible:
                            return ApplyOutcome(
                                status="needs_manual",
                                reason="Яндекс Форма требует загрузку файла, а PDF-резюме не найдено",
                                blocker_type="file_upload",
                                action_url=url,
                                manual_steps=[
                                    "Открыть Яндекс Форму по кнопке ниже",
                                    "Прикрепить PDF-резюме и заполнить поля",
                                ],
                            )

                items = page.locator(
                    '.Question, [class*="Question__"], [data-qa*="question"], .survey-question, fieldset'
                )
                count = await items.count()
                if count == 0 and answered == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Не удалось распознать поля Яндекс Формы",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=manual_default_steps,
                    )
                if count > 20:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason=f"Слишком большая Яндекс Форма ({count} вопросов, лимит 20)",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=manual_default_steps,
                    )

                async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
                    for i in range(count):
                        item = items.nth(i)
                        q_text = (await item.inner_text()).strip()
                        if not q_text:
                            continue

                        radios = item.locator('input[type="radio"], [role="radio"]')
                        checkboxes = item.locator('input[type="checkbox"], [role="checkbox"]')
                        selects = item.locator("select")
                        text_inputs = item.locator(
                            'input[type="text"], input[type="email"], input[type="url"], input[type="tel"], textarea'
                        )

                        if await radios.count() > 0:
                            r_count = await radios.count()
                            options = [
                                (await radios.nth(j).get_attribute("aria-label") or "").strip()
                                or (await radios.nth(j).get_attribute("value") or "").strip()
                                or f"Вариант {j + 1}"
                                for j in range(r_count)
                            ]
                            choice = await answer_hh_question(
                                q_text, options, vacancy, profile, settings, client
                            )
                            if not isinstance(choice, int) or choice < 0 or choice >= r_count:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Яндекс Форма: не удалось выбрать вариант на вопрос #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=manual_default_steps,
                                )
                            await radios.nth(choice).click()
                            answered += 1
                        elif await checkboxes.count() > 0:
                            c_count = await checkboxes.count()
                            options = [
                                (await checkboxes.nth(j).get_attribute("aria-label") or "").strip()
                                or (await checkboxes.nth(j).get_attribute("value") or "").strip()
                                or f"Вариант {j + 1}"
                                for j in range(c_count)
                            ]
                            choice = await answer_hh_question(
                                q_text, options, vacancy, profile, settings, client
                            )
                            if not isinstance(choice, int) or choice < 0 or choice >= c_count:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Яндекс Форма: не удалось отметить checkbox #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=manual_default_steps,
                                )
                            await checkboxes.nth(choice).click()
                            answered += 1
                        elif await selects.count() > 0:
                            sel = selects.first
                            opts_loc = sel.locator("option")
                            o_count = await opts_loc.count()
                            options = [
                                (await opts_loc.nth(j).inner_text()).strip()
                                for j in range(o_count)
                            ]
                            choice = await answer_hh_question(
                                q_text, options, vacancy, profile, settings, client
                            )
                            if not isinstance(choice, int) or choice < 0 or choice >= o_count:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Яндекс Форма: не удалось выбрать из списка #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=manual_default_steps,
                                )
                            await sel.select_option(index=choice)
                            answered += 1
                        elif await text_inputs.count() > 0:
                            ans = await answer_hh_question(
                                q_text, [], vacancy, profile, settings, client
                            )
                            if not isinstance(ans, str) or not ans:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Яндекс Форма: не удалось ответить на вопрос #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=manual_default_steps,
                                )
                            await text_inputs.first.fill(ans)
                            answered += 1

                if answered == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Яндекс Форма: поля не заполнены",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=manual_default_steps,
                    )

                submit_btn = page.locator(
                    'button[type="submit"], button:has-text("Отправить"), button:has-text("Submit")'
                ).first
                if await submit_btn.count() == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Яндекс Форма: кнопка Отправить не найдена",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=manual_default_steps,
                    )

                await submit_btn.click()
                await page.wait_for_timeout(2000)

                after_text = await page.locator("body").inner_text()
                after_html = await page.content()
                after_url = (page.url or "").lower()
                after_blocker = detect_yandex_form_blocker(after_text, page.url, after_html)
                if after_blocker is not None:
                    b_type, b_reason, b_steps = after_blocker
                    return ApplyOutcome(
                        status="needs_manual",
                        reason=b_reason,
                        blocker_type=b_type,  # type: ignore[arg-type]
                        action_url=url,
                        manual_steps=b_steps,
                    )

                if "/success" in after_url or any(
                    m in after_text.lower() for m in _SUCCESS_TEXT_MARKERS
                ):
                    return ApplyOutcome(
                        status="applied",
                        reason=f"Яндекс Форма заполнена и отправлена ({answered} полей)",
                    )
                return ApplyOutcome(
                    status="needs_manual",
                    reason=f"Яндекс Форма: не подтверждена отправка после {answered} полей",
                    blocker_type="extra_fields",
                    action_url=url,
                    manual_steps=manual_default_steps,
                )
            finally:
                await ctx.close()
    except Exception as exc:
        logger.warning("Yandex Form auto-apply error for %s: %r", url, exc)
        return ApplyOutcome(
            status="needs_manual",
            reason=f"Ошибка Яндекс Формы: {exc}",
            blocker_type="other",
            action_url=url,
            manual_steps=manual_default_steps,
        )
