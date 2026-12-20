from email.message import EmailMessage

from job_radar.bot.app import format_email_event_alert
from job_radar.models import ScoredVacancy, Vacancy
from job_radar.storage.db import JobDatabase
from job_radar.trackers.email_imap import _extract_body_text, classify_email


def test_classify_email_matches_and_categorizes():
    waiting = [
        {
            "id": 10,
            "source": "hh",
            "external_id": "139692537",
            "title": "Junior Data Scientist",
            "company": "AcmeAI",
        },
        {
            "id": 11,
            "source": "habr",
            "external_id": "1000170788",
            "title": "ML Engineer",
            "company": "Sportmenu",
        },
    ]

    ev_interview = classify_email(
        "u1",
        "noreply@hh.ru",
        "Приглашение на собеседование от AcmeAI",
        "Здравствуйте! Приглашаем вас на созвон по вакансии https://hh.ru/vacancy/139692537",
        waiting,
    )
    assert ev_interview is not None
    assert ev_interview.category == "interview"
    assert ev_interview.matched_vacancy_id == 10

    ev_test = classify_email(
        "u2",
        "hr@sportmenu.ru",
        "Тестовое задание — ML Engineer",
        "Привет! Компания Sportmenu направляет вам тестовое задание.",
        waiting,
    )
    assert ev_test is not None
    assert ev_test.category == "test_task"
    assert ev_test.matched_vacancy_id == 11

    ev_reject = classify_email(
        "u3",
        "noreply@hh.ru",
        "Ответ на ваш отклик",
        "К сожалению, мы не готовы пригласить вас на дальнейшее интервью по https://hh.ru/vacancy/139692537",
        waiting,
    )
    assert ev_reject is not None
    assert ev_reject.category == "rejection"

    ev_unrelated = classify_email(
        "u4",
        "promo@ozon.ru",
        "Скидки 50% на технику",
        "Успейте купить ноутбуки со скидкой!",
        waiting,
    )
    assert ev_unrelated is None

    alert = format_email_event_alert(ev_interview)
    assert "Приглашение" in alert
    assert "AcmeAI" in alert


def test_db_email_dedup_and_employer_event_recording(tmp_path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    v = Vacancy(
        source="hh",
        external_id="555",
        title="Junior ML",
        company="TechCo",
        url="https://hh.ru/vacancy/555",
        description="Python",
    )
    vid = db.save_vacancy(
        ScoredVacancy(vacancy=v, score=9, summary=["Ок"], cover_letter="Привет", scam_flags=[], llm_used=True),
        status="sent",
    )
    db.mark_applied(vid, mode="auto", status="waiting_reply")
    assert len(db.get_waiting_vacancies()) == 1
    assert db.count_auto_applied_today() == 1

    assert db.is_email_processed("mail:1") is False
    db.mark_email_processed("mail:1", "hr@techco.ru", "Приглашение", "interview", vid)
    assert db.is_email_processed("mail:1") is True

    db.record_employer_event(vid, "interview", "Ждём вас завтра в 15:00")
    row = db.get_vacancy(vid)
    assert row["status"] == "interview"
    assert "15:00" in row["employer_reply_snippet"]
    assert db.get_stats()["interview"] == 1


def test_extract_body_strips_hh_braille_preheader():
    msg = EmailMessage()
    msg.set_content(
        "Письмо Сообщение в письме " + ("\u2800" * 200) + " Приглашаем вас на собеседование в Сбер!",
        charset="utf-8",
    )
    cleaned = _extract_body_text(msg)
    assert "\u2800" not in cleaned
    assert cleaned.startswith("Приглашаем вас на собеседование")
