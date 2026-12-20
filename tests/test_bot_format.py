from job_radar.bot.app import build_vacancy_keyboard, format_vacancy_card
from job_radar.models import ScoredVacancy, Vacancy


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
