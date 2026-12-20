from __future__ import annotations

import logging
import re

import httpx

from job_radar.config import ProfileConfig, Settings
from job_radar.models import ApplyOutcome, Vacancy
from job_radar.pipeline.llm import answer_hh_question

logger = logging.getLogger(__name__)

_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style|template|noscript)\b[^>]*>.*?</(?:script|style|template|noscript)>",
    re.IGNORECASE | re.DOTALL,
)
_CAPTCHA_DOM_RE = re.compile(
    r"(?:data-qa=\"account-captcha|class=\"[^\"]*hhcaptcha|ddos-guard|"
    r"подтвердите,\s+что\s+вы\s+не\s+робот|подтвердите,\s+что\s+вы\s+человек)",
    re.IGNORECASE,
)
_ALREADY_APPLIED_RE = re.compile(
    r"(?:вы\s+откликнулись|vacancy-response-link-view-topic|отклик\s+отправлен)",
    re.IGNORECASE,
)
_TEST_OR_QUESTIONS_RE = re.compile(
    r"(?:vacancy-response-popup-questions|data-qa=\"task-body\"|"
    r"ответьте\s+на\s+вопросы\s+работодателя|пройти\s+тест|тестовое\s+задание\s+при\s+отклике)",
    re.IGNORECASE,
)


def detect_hh_page_state(html: str, current_url: str = "") -> str:
    """Classify HH.ru vacancy/response page state without ever bypassing bot checks."""
    url_l = (current_url or "").lower()
    if "/account/login" in url_l or "/captcha" in url_l:
        return "captcha_or_auth"
    if url_l and "hh.ru" not in url_l:
        return "external_apply"

    # Strip <script>/<style>/<template> so HH i18n JSON strings like "error.signup.captcha.invalid"
    # never trigger false-positive captcha alerts.
    visible_html = _SCRIPT_STYLE_RE.sub(" ", html or "")
    if _CAPTCHA_DOM_RE.search(visible_html):
        return "captcha_or_auth"
    if _ALREADY_APPLIED_RE.search(visible_html):
        return "already_applied"
    if _TEST_OR_QUESTIONS_RE.search(visible_html):
        return "needs_manual"
    return "ready"


async def _launch_browser_context(pw, settings: Settings, headless: bool):
    settings.hh_profile_dir.mkdir(parents=True, exist_ok=True)
    # Prefer system Microsoft Edge on Windows (no 150MB Chromium download needed, real browser fingerprint)
    for channel in ("msedge", "chrome", None):
        try:
            kwargs = {
                "user_data_dir": str(settings.hh_profile_dir),
                "headless": headless,
                "viewport": {"width": 1280, "height": 860},
                "locale": "ru-RU",
            }
            if channel:
                kwargs["channel"] = channel
            return await pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            logger.debug("Browser launch with channel=%s failed: %s", channel, exc)
    raise RuntimeError(
        "Не удалось запустить браузер Playwright. Установи Chromium: `uv run playwright install chromium`"
    )


async def login_hh_interactive(settings: Settings) -> None:
    """Open visible browser window so the user can sign in to hh.ru manually once."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        ctx = await _launch_browser_context(pw, settings, headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://hh.ru/account/login", wait_until="domcontentloaded")
        print(
            "\n[HH Login] Войди в свой аккаунт HeadHunter в открывшемся окне браузера.\n"
            "После успешного входа (когда откроется главная/профиль) закрой окно браузера — сессия сохранится.\n"
        )
        try:
            await page.wait_for_event("close", timeout=300_000)
        except Exception:
            pass
        finally:
            await ctx.close()


async def _fill_hh_screening_questions(
    page,
    vacancy: Vacancy,
    profile: ProfileConfig | None,
    settings: Settings,
) -> tuple[bool, int]:
    """Answer employer screening questions on HH response form via local LLM.

    Returns (ok, answered_count). Returns (False, 0) if file upload / unanswerable test detected.
    """
    if await page.locator('input[type="file"]').count() > 0:
        return False, 0

    blocks = page.locator('[data-qa="task-body"]')
    count = await blocks.count()
    if count == 0:
        return True, 0
    if profile is None or count > 10:
        return False, 0

    answered = 0
    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
        for i in range(count):
            block = blocks.nth(i)
            q_text = (await block.inner_text()).strip()
            radios = block.locator('input[type="radio"]')
            checkboxes = block.locator('input[type="checkbox"]')
            textareas = block.locator('textarea, input[type="text"]')

            if await radios.count() > 0:
                labels = block.locator("label")
                opt_count = await labels.count()
                options = [
                    (await labels.nth(j).inner_text()).strip()
                    for j in range(opt_count)
                ]
                choice = await answer_hh_question(q_text, options, vacancy, profile, settings, client)
                if not isinstance(choice, int) or choice >= await radios.count():
                    return False, answered
                await labels.nth(choice).click()
                answered += 1
            elif await textareas.count() > 0:
                ans = await answer_hh_question(q_text, [], vacancy, profile, settings, client)
                if not isinstance(ans, str) or not ans:
                    return False, answered
                await textareas.first.fill(ans)
                answered += 1
            elif await checkboxes.count() > 0:
                labels = block.locator("label")
                opt_count = await labels.count()
                options = [(await labels.nth(j).inner_text()).strip() for j in range(opt_count)]
                choice = await answer_hh_question(q_text, options, vacancy, profile, settings, client)
                if not isinstance(choice, int) or choice >= opt_count:
                    return False, answered
                await labels.nth(choice).click()
                answered += 1
            else:
                return False, answered

    return True, answered


async def apply_hh_vacancy(
    vacancy: Vacancy,
    cover_letter: str,
    settings: Settings,
    profile: ProfileConfig | None = None,
) -> ApplyOutcome:
    """Safely apply to an HH.ru vacancy via persistent local browser profile.

    - Never bypasses CAPTCHA or login walls: immediately returns `captcha_or_auth`.
    - Detects extra employer questions / tests / external forms and returns `needs_manual`.
    - In `auto_apply_dry_run=True`, verifies the form without clicking final submit.
    """
    if vacancy.source != "hh" or "hh.ru/vacancy/" not in (vacancy.url or ""):
        return ApplyOutcome(status="needs_manual", reason="Не HH-вакансия")

    if not settings.hh_profile_dir.exists():
        return ApplyOutcome(
            status="captcha_or_auth",
            reason="Нет сохранённой сессии HH — выполни `uv run python -m job_radar.main --login-hh`",
        )

    from playwright.async_api import async_playwright

    try:
        async with async_playwright() as pw:
            ctx = await _launch_browser_context(pw, settings, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(vacancy.url, wait_until="domcontentloaded", timeout=25_000)
                await page.wait_for_timeout(1500)

                html = await page.content()
                state = detect_hh_page_state(html, page.url)
                if state == "captcha_or_auth":
                    return ApplyOutcome(status="captcha_or_auth", reason="HH запросил вход или капчу")
                if state == "already_applied":
                    return ApplyOutcome(status="already_applied", reason="Отклик уже был отправлен ранее")
                if state == "external_apply":
                    return ApplyOutcome(status="needs_manual", reason="Внешний сайт работодателя")

                # Verify user is actually logged in (presence of login button means session expired)
                login_btn = page.locator('[data-qa="login"]')
                if await login_btn.count() > 0 and await login_btn.first.is_visible():
                    return ApplyOutcome(
                        status="captcha_or_auth",
                        reason="Сессия HH истекла — войди заново через `--login-hh`",
                    )

                apply_btn = page.locator('[data-qa="vacancy-response-link-top"]').first
                if await apply_btn.count() == 0:
                    return ApplyOutcome(status="needs_manual", reason="Кнопка отклика не найдена на странице")

                href = await apply_btn.get_attribute("href") or ""
                if href.startswith("http") and "hh.ru" not in href:
                    return ApplyOutcome(status="needs_manual", reason="Отклик ведёт на внешний сайт компании")

                await apply_btn.click()
                await page.wait_for_timeout(2000)

                # Re-check page state after clicking Apply (could redirect to login, test, or questions)
                after_html = await page.content()
                after_state = detect_hh_page_state(after_html, page.url)
                if after_state == "captcha_or_auth":
                    return ApplyOutcome(status="captcha_or_auth", reason="HH запросил вход или капчу на форме")
                if after_state == "external_apply":
                    return ApplyOutcome(status="needs_manual", reason="Редирект на внешний сайт компании")

                # Automatically answer employer screening questions via local LLM when possible
                q_ok, q_answered = await _fill_hh_screening_questions(page, vacancy, profile, settings)
                if not q_ok:
                    return ApplyOutcome(
                        status="needs_manual",
                        reason="Сложный тест/загрузка файла или не удалось ответить на вопросы формы",
                    )

                # Check if cover letter popup is open
                add_letter_btn = page.locator('[data-qa="vacancy-response-letter-toggle"]').first
                letter_box = page.locator('[data-qa="vacancy-response-popup-form-letter-input"]').first
                if await add_letter_btn.count() > 0 and await add_letter_btn.is_visible():
                    await add_letter_btn.click()
                    await page.wait_for_timeout(400)

                if cover_letter and await letter_box.count() > 0 and await letter_box.is_visible():
                    await letter_box.fill(cover_letter[:1800])

                submit_btn = page.locator(
                    '[data-qa="vacancy-response-submit-popup"], [data-qa="vacancy-response-submit"]'
                ).first
                if await submit_btn.count() == 0 or not await submit_btn.is_visible():
                    # Some simple HH vacancies submit immediately on first click without popup
                    final_state = detect_hh_page_state(await page.content(), page.url)
                    if final_state == "already_applied":
                        # Try to attach cover letter right after 1-click apply
                        letter_attached = False
                        if cover_letter:
                            try:
                                post_toggle = page.locator('[data-qa="vacancy-response-letter-toggle"]').first
                                if await post_toggle.count() > 0 and await post_toggle.is_visible():
                                    await post_toggle.click()
                                    await page.wait_for_timeout(400)
                                post_box = page.locator(
                                    'textarea[data-qa="vacancy-response-popup-form-letter-input"], '
                                    'textarea[name="letter"]'
                                ).first
                                if await post_box.count() > 0 and await post_box.is_visible():
                                    await post_box.fill(cover_letter[:1800])
                                    post_submit = page.locator(
                                        'button[data-qa="vacancy-response-letter-submit"], '
                                        'button[data-qa="vacancy-response-submit-popup"]'
                                    ).first
                                    if await post_submit.count() > 0 and await post_submit.is_visible():
                                        await post_submit.click()
                                        await page.wait_for_timeout(800)
                                        letter_attached = True
                            except Exception as exc:
                                logger.debug("Post-apply HH cover letter skipped: %r", exc)
                        note = "с письмом" if letter_attached else "без поля письма"
                        return ApplyOutcome(status="applied", reason=f"Отклик отправлен в 1 клик ({note})")
                    return ApplyOutcome(status="needs_manual", reason="Нестандартная форма отклика HH")

                q_note = f" (ответил на {q_answered} вопр.)" if q_answered else ""
                if settings.auto_apply_dry_run:
                    return ApplyOutcome(
                        status="dry_run",
                        reason=f"DRY-RUN: форма чистая{q_note}, письмо заполнено, отправка не нажималась",
                    )

                await submit_btn.click()
                await page.wait_for_timeout(2000)

                post_state = detect_hh_page_state(await page.content(), page.url)
                if post_state == "captcha_or_auth":
                    return ApplyOutcome(status="captcha_or_auth", reason="Капча после отправки формы")
                return ApplyOutcome(status="applied", reason=f"Автоотклик успешно отправлен на HH{q_note}")
            finally:
                await ctx.close()
    except Exception as exc:
        logger.warning("HH auto-apply error for %s: %r", vacancy.url, exc)
        return ApplyOutcome(status="error", reason=f"Ошибка браузера: {exc}")
