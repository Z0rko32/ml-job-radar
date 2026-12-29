from job_radar.bot.app import (
    _split_text_chunks,
    append_apply_status_to_card,
    build_email_event_keyboard,
    build_manual_apply_keyboard,
    build_vacancy_keyboard,
    format_email_event_alert,
    format_manual_apply_alert,
    format_vacancy_card,
)
from job_radar.models import ApplyOutcome, EmailEvent, ScoredVacancy, Vacancy


def test_format_vacancy_card_escapes_html_and_truncates():
    v = Vacancy(
        source="hh",
        external_id="42",
        title="Junior ML <script>&alert</script>",
        company="R&D <AI>",
        url="https://hh.ru/vacancy/42",
        description="A" * 5000,
        location="Ростов-на-Дону / Удалённо",
        salary="60 000 – 80 000 ₽",
    )
    scored = ScoredVacancy(
        vacancy=v,
        score=8,
        summary=["Стек: Python & PyTorch <3", "Подходит без опыта"],
        cover_letter="Здравствуйте!",
        scam_flags=["Сокращённая ссылка"],
        llm_used=True,
    )
    card = format_vacancy_card(42, scored)
    assert "<script>" not in card
    assert "&lt;script&gt;" in card
    assert "🚨 ОСТОРОЖНО" in card
    assert "8/10" in card
    assert len(card) <= 4000


def test_format_vacancy_card_fallback_badge():
    v = Vacancy(
        source="habr",
        external_id="99",
        title="Стажёр MLOps",
        company="CloudAI",
        url="https://career.habr.com/vacancies/99",
        description="Docker, Python",
    )
    scored = ScoredVacancy(
        vacancy=v,
        score=None,
        summary=["Базовый фильтр"],
        cover_letter="Привет",
        scam_flags=[],
        llm_used=False,
    )
    card = format_vacancy_card(99, scored)
    assert "Без LLM-оценки" in card


def test_build_vacancy_keyboard_buttons():
    kb = build_vacancy_keyboard(7, "https://hh.ru/vacancy/7", "https://t.me/hr_ml")
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    urls = [b.url for b in buttons if b.url]
    callbacks = [b.callback_data for b in buttons if b.callback_data]
    assert "https://hh.ru/vacancy/7" in urls
    assert "https://t.me/hr_ml" in urls
    assert "letter:7" in callbacks
    assert "apply:7" in callbacks
    assert "skip:7" in callbacks


def test_format_email_event_alert_keeps_long_text_and_full_button():
    long_snippet = "Приглашение на техническое интервью по ML. " * 35  # ~1505 chars
    full_body = long_snippet + ("Дополнительные детали созвона. " * 40)
    ev = EmailEvent(
        uid="user@gmail.com:42",
        sender="hr@bigtech.ru",
        subject="Приглашение на собеседование",
        snippet=long_snippet.strip(),
        full_body=full_body.strip(),
        mailbox="Gmail",
        email_rowid=7,
        category="interview",
    )
    alert = format_email_event_alert(ev)
    assert "Gmail" in alert
    assert len(alert) > 1400
    assert "Показать целиком" in alert
    kb = build_email_event_keyboard(ev)
    assert kb is not None
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    assert buttons[0].callback_data == "email:7"


def test_format_manual_apply_alert_and_keyboard():
    v = Vacancy(
        source="hh",
        external_id="123",
        title="Junior ML Engineer",
        company="AcmeAI",
        url="https://hh.ru/vacancy/123",
        contact="https://t.me/hr_acme",
    )
    scored = ScoredVacancy(vacancy=v, score=9, summary=["Ок"], cover_letter="Привет", llm_used=True)
    outcome = ApplyOutcome(
        status="needs_manual",
        reason="Отклик ведёт на внешний сайт компании",
        blocker_type="external_site",
        action_url="https://careers.acme.ai/apply/123",
        manual_steps=["Открыть сайт компании", "Прикрепить резюме PDF"],
    )
    alert = format_manual_apply_alert(123, scored, outcome)
    assert "Внешний сайт" in alert
    assert "9/10" in alert
    assert "1. Открыть сайт компании" in alert
    assert "2. Прикрепить резюме PDF" in alert

    kb = build_manual_apply_keyboard(123, scored, outcome)
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    urls = [b.url for b in buttons if b.url]
    callbacks = [b.callback_data for b in buttons if b.callback_data]
    assert "https://careers.acme.ai/apply/123" in urls
    assert "https://t.me/hr_acme" in urls
    assert "letter:123" in callbacks
    assert "apply:123" in callbacks
    assert "skip:123" in callbacks


def test_split_text_chunks_preserves_content():
    text = "\n\n".join(f"Блок {i}: " + ("слово " * 120).strip() for i in range(12))
    assert len(text) > 8000
    chunks = _split_text_chunks(text, chunk_size=3800)
    assert len(chunks) >= 3
    assert all(len(c) <= 3800 for c in chunks)
    assert "Блок 0:" in chunks[0]
    assert "Блок 11:" in chunks[-1]


def test_build_vacancy_keyboard_blacklist_button_and_append_status():
    kb_no_co = build_vacancy_keyboard(7, "https://hh.ru/vacancy/7", "https://t.me/hr_ml")
    cb_no_co = [b.callback_data for row in kb_no_co.inline_keyboard for b in row if b.callback_data]
    assert not any(c.startswith("ban_co:") for c in cb_no_co)

    kb_co = build_vacancy_keyboard(7, "https://hh.ru/vacancy/7", "", company="AcmeAI")
    cb_co = [b.callback_data for row in kb_co.inline_keyboard for b in row if b.callback_data]
    assert "ban_co:7" in cb_co

    short_card = "<b>Junior ML</b>"
    updated = append_apply_status_to_card(short_card, "🚀 <b>Автоотклик отправлен</b>")
    assert "Junior ML" in updated
    assert "Автоотклик отправлен" in updated

    huge_card = "X" * 4000
    updated_huge = append_apply_status_to_card(huge_card, "🚀 <b>OK</b>")
    assert len(updated_huge) <= 3950
    assert updated_huge.endswith("🚀 <b>OK</b>")
