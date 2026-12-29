from pathlib import Path

import pytest

from job_radar.config import load_profile
from job_radar.models import Vacancy
from job_radar.pipeline.prefilter import evaluate_vacancy


@pytest.fixture(scope="module")
def profile():
    return load_profile(Path("config/profile.yaml"))


def _v(title: str, desc: str = "", loc: str = "", salary: str = "", source: str = "hh") -> Vacancy:
    return Vacancy(
        source=source,
        external_id="1",
        title=title,
        company="TestCo",
        url="https://example.com/1",
        description=desc,
        location=loc,
        salary=salary,
    )


def test_passes_remote_junior_ml_and_rostov_intern(profile):
    r1 = evaluate_vacancy(
        _v("Junior ML Engineer", "Python, PyTorch, FastAPI, Docker. Полностью удалённо."),
        profile,
    )
    assert r1.passed is True
    assert r1.scam_flags == []

    r2 = evaluate_vacancy(
        _v("Стажёр Data Scientist", "Офис/гибрид в Ростове-на-Дону. Python, SQL, ML.", loc="Ростов-на-Дону"),
        profile,
    )
    assert r2.passed is True


def test_rejects_resume_posts(profile):
    r = evaluate_vacancy(
        _v("Junior ML / Python", "#резюме #python ищу работу удаленно", source="telegram:python_jobs"),
        profile,
    )
    assert r.passed is False
    assert "resume" in r.reason


def test_rejects_senior_and_high_experience(profile):
    r1 = evaluate_vacancy(_v("Senior Machine Learning Engineer", "Удалённо, PyTorch"), profile)
    assert r1.passed is False

    r2 = evaluate_vacancy(_v("ML Engineer", "Требуется опыт от 3 лет, удалённо"), profile)
    assert r2.passed is False

    # Pure Middle is rejected, while Junior/Middle hybrid passes
    r_mid = evaluate_vacancy(
        _v(
            "Data Scientist — Middle",
            "Офис: Владивосток, Новосибирск или Томск. После трёхмесячного испытательного срока возможна удалённая работа.",
            source="telegram:datajob",
        ),
        profile,
    )
    assert r_mid.passed is False

    r_jun_mid = evaluate_vacancy(
        _v("Junior / Middle ML Engineer", "Удалённо, Python, PyTorch"),
        profile,
    )
    assert r_jun_mid.passed is True


def test_junior_not_rejected_by_prose_words_in_body(profile):
    r = evaluate_vacancy(
        _v(
            "Junior Data Scientist",
            "Удалённо. Мы ведущий финтех, главный фокус — ML и Python. "
            "Работать в команде с senior-инженерами, руководитель поможет на онбординге.",
            loc="Москва (Удалённо)",
        ),
        profile,
    )
    assert r.passed is True


def test_rejects_promo_and_infobiz_posts(profile):
    r1 = evaluate_vacancy(
        _v("Акция! Только до 10 декабря: курс по Data Science", "Удалённо, Python, ML"),
        profile,
    )
    assert r1.passed is False
    r2 = evaluate_vacancy(
        _v("70 000 ₽ за первый месяц на AI-контенте", "Удалённо, нейросети и LLM"),
        profile,
    )
    assert r2.passed is False


def test_rejects_office_in_other_cities_without_remote(profile):
    r = evaluate_vacancy(
        _v("Стажёр Data Scientist", "Только офис в Москве, 5/2.", loc="Москва"),
        profile,
    )
    assert r.passed is False
    assert "location" in r.reason


def test_rejects_unrelated_roles(profile):
    r = evaluate_vacancy(_v("Junior Frontend React Developer", "Удалённо, TypeScript, React"), profile)
    assert r.passed is False

    # Generic "Стажер" without ML/DS/AI or in B2B sales must be rejected
    r_sales = evaluate_vacancy(
        _v(
            "Стажер в компанию (Услуги Яндекс)",
            "Мы ищем представителей бренда. B2B Продажи, ведение переговоров, холодные продажи.",
            loc="Ростов-на-Дону",
        ),
        profile,
    )
    assert r_sales.passed is False


def test_scam_hard_block_rejects_dangerous_posts(profile):
    r1 = evaluate_vacancy(
        _v("Стажёр AI", "Удалённо. Для оформления нужна верификация через Госуслуги."),
        profile,
    )
    assert r1.passed is False
    assert "scam" in r1.reason

    r2 = evaluate_vacancy(
        _v("Junior ML", "Удалённо. Скачайте архив test_task.exe и запустите."),
        profile,
    )
    assert r2.passed is False
    assert "scam" in r2.reason

    r3 = evaluate_vacancy(
        _v("ML стажёр", "Удалённо. Перед стажировкой нужно оплатить обучение."),
        profile,
    )
    assert r3.passed is False
    assert "scam" in r3.reason


def test_scam_soft_warnings_flag_suspicious_salary_and_shorteners(profile):
    r = evaluate_vacancy(
        _v(
            "Стажёр Data Scientist (без опыта)",
            "Удалённо, Python, ML. Отклик: https://clck.ru/abc123",
            salary="300 000 ₽",
        ),
        profile,
    )
    assert r.passed is True
    assert len(r.scam_flags) >= 2


def test_rejects_foreign_language_and_usdt_scam(profile):
    r_de = evaluate_vacancy(
        _v("German speaking Data Scientist", "Remote, Python, Machine Learning, PyTorch, SQL."),
        profile,
    )
    assert r_de.passed is False

    r_es = evaluate_vacancy(
        _v(
            "AI Engineer",
            "Gratia orquestratio de agentes con Python, LLM, FastAPI y Docker para clientes internacionales.",
        ),
        profile,
    )
    assert r_es.passed is False

    r_usdt = evaluate_vacancy(
        _v(
            "ML Researcher",
            "Удалённо. Выплаты в USDT еженедельно, Python, PyTorch, анализ данных.",
        ),
        profile,
    )
    assert r_usdt.passed is False
    assert "scam" in r_usdt.reason


def test_passes_ai_solutions_and_prompt_roles_without_matching_driver(profile):
    r_solutions = evaluate_vacancy(
        _v("Инженер внедрения AI-решений", "", loc="Москва (Удалённо)"),
        profile,
    )
    assert r_solutions.passed is True

    r_prompt = evaluate_vacancy(
        _v("Промпт-инженер / AI-разработчик", "", loc="Удалённо"),
        profile,
    )
    assert r_prompt.passed is True

    r_driver = evaluate_vacancy(
        _v("Водитель категории С", "", loc="Удалённо"),
        profile,
    )
    assert r_driver.passed is False
    assert r_driver.reason == "not_ml_ds_role"


def test_tg_post_with_yandex_form_passes_without_handle(profile):
    v = Vacancy(
        source="telegram:datajob",
        external_id="yf1",
        title="Стажёр ML Engineer",
        company="ML Startup",
        url="https://t.me/datajob/999",
        description="Удалённо. Python, PyTorch. Анкета: https://forms.yandex.ru/u/abc123/",
        contact="",
    )
    r = evaluate_vacancy(v, profile)
    assert r.passed is True


def test_blacklisted_company_rejected_ignoring_prefix_and_case(profile):
    v = Vacancy(
        source="hh",
        external_id="bl1",
        title="Junior ML Engineer",
        company="[BigTech] Bad Agency",
        url="https://hh.ru/vacancy/bl1",
        description="Удалённо. Python, PyTorch.",
    )
    r = evaluate_vacancy(v, profile, blacklisted_companies={"bad agency"})
    assert r.passed is False
    assert r.reason.startswith("blacklisted_company:")
