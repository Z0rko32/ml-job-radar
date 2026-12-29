from __future__ import annotations

import logging
import re

import httpx

from job_radar.applier.hh_playwright import _launch_browser_context
from job_radar.config import ProfileConfig, Settings
from job_radar.models import ApplyOutcome, Vacancy
from job_radar.pipeline.llm import answer_hh_question

logger = logging.getLogger(__name__)

_PHISHING_PATTERNS = (
    (r"паспорт\w*", "запрос паспортных данных"),
    (r"\bснилс\b", "запрос СНИЛС"),
    (r"госуслуг\w*", "упоминание Госуслуг"),
    (r"номер\s+карт\w*", "запрос номера карты"),
    (r"\b(?:cvv|cvc)\b", "запрос CVV/CVC"),
    (r"код\s+из\s+(?:смс|sms)", "запрос кода из СМС"),
    (r"предоплат\w*", "требование предоплаты"),
    (r"\bвзнос\w*", "требование взноса"),
    (r"криптокошел\w*", "запрос криптокошелька"),
    (r"seed[- ]?фраз\w*", "запрос seed-фразы"),
    (r"пароль\s+от\s+аккаунт\w*", "запрос пароля от аккаунта"),
    (r"банковск\w*\s+карт\w*", "запрос банковской карты"),
)


def detect_phishing_form(page_text: str) -> str | None:
    """Return a warning reason if the form asks for sensitive/scam data, else None."""
    low = (page_text or "").lower()
    for pat, label in _PHISHING_PATTERNS:
        if re.search(pat, low, re.IGNORECASE):
            return f"Антифишинг: обнаружен {label} — форма НЕ заполнялась"
    return None


async def apply_google_form(
    vacancy: Vacancy,
    form_url: str,
    settings: Settings,
    profile: ProfileConfig,
) -> ApplyOutcome:
    """Safely fill and submit a Google Form application with phishing guard."""
    url = (form_url or "").strip()
    if not url or not re.search(r"(?:docs\.google\.com/forms|forms\.gle/)", url, re.IGNORECASE):
        return ApplyOutcome(status="needs_manual", reason="Некорректная ссылка на Google Form")

    if settings.auto_apply_dry_run:
        return ApplyOutcome(status="dry_run", reason=f"DRY RUN: Google Form -> {url}")

    from playwright.async_api import async_playwright

    try:
        async with async_playwright() as pw:
            ctx = await _launch_browser_context(pw, settings, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                await page.wait_for_timeout(1500)

                body_text = await page.locator("body").inner_text()
                phish_reason = detect_phishing_form(body_text)
                if phish_reason:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason=phish_reason,
                        blocker_type="phishing",
                        action_url=url,
                        manual_steps=[
                            "Проверить форму на фишинг — не вводить паспорт/карты/коды",
                        ],
                    )

                items = page.locator('[role="listitem"]')
                count = await items.count()
                if count == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Не удалось распознать поля Google Form",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=[
                            "Открыть Google Form по кнопке ниже",
                            "Дозаполнить обязательные поля и нажать «Отправить»",
                        ],
                    )
                if count > 20:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason=f"Слишком большая Google Form ({count} вопросов, лимит 20)",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=[
                            "Открыть Google Form по кнопке ниже",
                            "Дозаполнить обязательные поля и нажать «Отправить»",
                        ],
                    )

                answered = 0
                async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
                    for i in range(count):
                        item = items.nth(i)
                        q_text = (await item.inner_text()).strip()
                        if not q_text:
                            continue

                        radios = item.locator('[role="radio"]')
                        checkboxes = item.locator('[role="checkbox"]')
                        text_inputs = item.locator(
                            'input[type="text"], textarea, input[type="email"], input[type="url"]'
                        )

                        if await radios.count() > 0:
                            r_count = await radios.count()
                            options = [
                                (await radios.nth(j).get_attribute("aria-label") or "").strip()
                                or (await radios.nth(j).inner_text()).strip()
                                or f"Вариант {j + 1}"
                                for j in range(r_count)
                            ]
                            choice = await answer_hh_question(
                                q_text, options, vacancy, profile, settings, client
                            )
                            if not isinstance(choice, int) or choice < 0 or choice >= r_count:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Google Form: не удалось выбрать вариант на вопрос #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=[
                                        "Открыть Google Form по кнопке ниже",
                                        "Дозаполнить обязательные поля и нажать «Отправить»",
                                    ],
                                )
                            await radios.nth(choice).click()
                            answered += 1
                        elif await checkboxes.count() > 0:
                            c_count = await checkboxes.count()
                            options = [
                                (await checkboxes.nth(j).get_attribute("aria-label") or "").strip()
                                or (await checkboxes.nth(j).inner_text()).strip()
                                or f"Вариант {j + 1}"
                                for j in range(c_count)
                            ]
                            choice = await answer_hh_question(
                                q_text, options, vacancy, profile, settings, client
                            )
                            if not isinstance(choice, int) or choice < 0 or choice >= c_count:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Google Form: не удалось отметить checkbox #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=[
                                        "Открыть Google Form по кнопке ниже",
                                        "Дозаполнить обязательные поля и нажать «Отправить»",
                                    ],
                                )
                            await checkboxes.nth(choice).click()
                            answered += 1
                        elif await text_inputs.count() > 0:
                            ans = await answer_hh_question(
                                q_text, [], vacancy, profile, settings, client
                            )
                            if not isinstance(ans, str) or not ans:
                                return ApplyOutcome(
                                    status="needs_manual",
                                    reason=f"Google Form: не удалось ответить на вопрос #{i + 1}",
                                    blocker_type="extra_fields",
                                    action_url=url,
                                    manual_steps=[
                                        "Открыть Google Form по кнопке ниже",
                                        "Дозаполнить обязательные поля и нажать «Отправить»",
                                    ],
                                )
                            await text_inputs.first.fill(ans)
                            answered += 1

                if answered == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Google Form: поля не заполнены",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=[
                            "Открыть Google Form по кнопке ниже",
                            "Дозаполнить обязательные поля и нажать «Отправить»",
                        ],
                    )

                submit_btn = page.locator(
                    '[role="button"]:has-text("Отправить"), [role="button"]:has-text("Submit")'
                ).first
                if await submit_btn.count() == 0:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Google Form: кнопка Отправить не найдена",
                        blocker_type="extra_fields",
                        action_url=url,
                        manual_steps=[
                            "Открыть Google Form по кнопке ниже",
                            "Дозаполнить обязательные поля и нажать «Отправить»",
                        ],
                    )

                await submit_btn.click()
                await page.wait_for_timeout(2000)

                after_text = (await page.locator("body").inner_text()).lower()
                if "ответ записан" in after_text or "response has been recorded" in after_text:
                    return ApplyOutcome(
                        status="applied",
                        reason=f"Google Form заполнена и отправлена ({answered} вопр.)",
                    )
                return ApplyOutcome(
                    status="needs_manual",
                    reason=f"Google Form: не подтверждена отправка после {answered} ответов",
                    blocker_type="extra_fields",
                    action_url=url,
                    manual_steps=[
                        "Открыть Google Form по кнопке ниже",
                        "Дозаполнить обязательные поля и нажать «Отправить»",
                    ],
                )
            finally:
                await ctx.close()
    except Exception as exc:
        logger.warning("Google Form auto-apply error for %s: %r", url, exc)
        return ApplyOutcome(
            status="needs_manual",
            reason=f"Ошибка Google Form: {exc}",
            blocker_type="other",
            action_url=url,
            manual_steps=[
                "Открыть Google Form по кнопке ниже",
                "Дозаполнить обязательные поля и нажать «Отправить»",
            ],
        )
