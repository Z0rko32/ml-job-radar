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


def test_extract_body_html_strips_style_script_and_keeps_paragraphs():
    msg = EmailMessage()
    msg.set_content(
        "<html><head><title>HH</title><style>.x { color: red; }</style></head>"
        "<body><script>alert(1)</script><p>Здравствуйте!</p>"
        "<p>Приглашаем вас на собеседование.<br>Ссылка: https://zoom.us/j/123</p></body></html>",
        subtype="html",
        charset="utf-8",
    )
    cleaned = _extract_body_text(msg)
    assert "color: red" not in cleaned
    assert "alert(1)" not in cleaned
    assert "HH" not in cleaned
    assert "Здравствуйте!\nПриглашаем вас на собеседование.\nСсылка: https://zoom.us/j/123" == cleaned


def test_extract_body_prefers_html_when_plain_is_stub():
    msg = EmailMessage()
    msg.set_content("Включите HTML, чтобы прочитать письмо.", charset="utf-8")
    msg.add_alternative(
        "<html><body><p>Приглашаем вас на техническое интервью по позиции ML Intern.</p>"
        "<p>Время: завтра в 15:00 по МСК, встреча в Яндекс Телемост.</p></body></html>",
        subtype="html",
    )
    cleaned = _extract_body_text(msg)
    assert "техническое интервью" in cleaned
    assert "Яндекс Телемост" in cleaned


def test_classify_email_does_not_truncate_at_350_and_cuts_cleanly():
    waiting = []
    # ~1200 chars: should NOT be truncated at 350 or at all
    body_mid = ("Приглашаем вас на собеседование по стажировке ML. " * 24).strip()
    assert len(body_mid) > 1000
    ev_mid = classify_email("u10", "hr@company.ru", "Приглашение на интервью", body_mid, waiting)
    assert ev_mid is not None
    assert len(ev_mid.snippet) == len(body_mid)
    assert ev_mid.full_body == body_mid

    # > 3000 chars: snippet should cut cleanly at boundary <= 2403 with "...", full_body intact
    body_long = "\n\n".join(
        f"Абзац {i}: Приглашаем вас на собеседование и просим подтвердить удобное время созвона."
        for i in range(40)
    )
    assert len(body_long) > 3000
    ev_long = classify_email("u11", "hr@company.ru", "Приглашение на интервью", body_long, waiting)
    assert ev_long is not None
    assert ev_long.snippet.endswith("...")
    assert 1800 <= len(ev_long.snippet) <= 2405
    assert ev_long.full_body == body_long


def test_db_stores_and_reads_full_email_body(tmp_path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    full_text = "Длинное письмо от HR.\n" + ("Детали встречи. " * 200)
    rowid = db.mark_email_processed(
        "yandex:99",
        "hr@example.ru",
        "Приглашение на созвон",
        "interview",
        None,
        body_text=full_text,
    )
    assert rowid > 0
    # Idempotent repeat returns same rowid
    rowid2 = db.mark_email_processed(
        "yandex:99",
        "hr@example.ru",
        "Приглашение на созвон",
        "interview",
        None,
        body_text="other",
    )
    assert rowid2 == rowid
    stored = db.get_processed_email_by_rowid(rowid)
    assert stored is not None
    assert stored["body_text"] == full_text
    assert stored["subject"] == "Приглашение на созвон"


async def test_check_email_replies_multi_mailbox_isolates_errors(tmp_path, monkeypatch):
    import job_radar.trackers.email_imap as email_imap_mod
    from job_radar.config import Settings
    from job_radar.models import EmailEvent

    db = JobDatabase(tmp_path / "test.db")
    db.init()
    settings = Settings(
        _env_file=None,
        imap_user="user@yandex.ru",
        imap_password="ya-app-password",
        gmail_imap_user="user@gmail.com",
        gmail_imap_password="gm-app-password",
    )
    called_labels = []

    def fake_fetch(host, port, user, password, label, db_arg, lookback_days=3):
        called_labels.append((label, host, user))
        if label == "Gmail":
            raise RuntimeError("Gmail temporary timeout")
        return [
            EmailEvent(
                uid=f"{user}:1",
                sender="hr@yandex.ru",
                subject="Приглашение",
                snippet="Ждём на интервью",
                full_body="Ждём на интервью",
                mailbox=label,
                email_rowid=1,
                category="interview",
            )
        ]

    monkeypatch.setattr(email_imap_mod, "_fetch_mailbox_emails_sync", fake_fetch)
    events = await email_imap_mod.check_email_replies(settings, db)
    assert len(called_labels) == 2
    assert {c[0] for c in called_labels} == {"Яндекс", "Gmail"}
    assert len(events) == 1
    assert events[0].mailbox == "Яндекс"


async def test_check_email_replies_skips_unconfigured_gmail(tmp_path, monkeypatch):
    import job_radar.trackers.email_imap as email_imap_mod
    from job_radar.config import Settings

    db = JobDatabase(tmp_path / "test.db")
    db.init()
    settings = Settings(
        _env_file=None,
        imap_user="user@yandex.ru",
        imap_password="ya-app-password",
    )
    assert settings.imap_enabled is True
    assert settings.gmail_imap_enabled is False
    assert settings.any_imap_enabled is True

    called = []

    def fake_fetch(host, port, user, password, label, db_arg, lookback_days=3):
        called.append(label)
        return []

    monkeypatch.setattr(email_imap_mod, "_fetch_mailbox_emails_sync", fake_fetch)
    await email_imap_mod.check_email_replies(settings, db)
    assert called == ["Яндекс"]


async def test_check_email_replies_gmail_oauth_readonly(tmp_path):
    import base64
    import json
    import httpx
    import job_radar.trackers.email_imap as email_imap_mod
    from job_radar.config import Settings

    token_file = tmp_path / "token.json"
    original_content = json.dumps(
        {
            "refresh_token": "fake-refresh",
            "client_id": "fake-client-id",
            "client_secret": "fake-client-secret",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )
    token_file.write_text(original_content, encoding="utf-8")

    msg = EmailMessage()
    msg["From"] = "hr@coolai.ru"
    msg["Subject"] = "Приглашение на собеседование ML Intern"
    msg.set_content("Здравствуйте! Приглашаем вас на техническое интервью завтра в 14:00.")
    raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "fresh-tok"})
        if request.url.path == "/gmail/v1/users/me/messages":
            return httpx.Response(200, json={"messages": [{"id": "m1"}]})
        if request.url.path == "/gmail/v1/users/me/messages/m1":
            return httpx.Response(200, json={"raw": raw_b64})
        return httpx.Response(404)

    db = JobDatabase(tmp_path / "gmail.db")
    db.init()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        events = await email_imap_mod._fetch_gmail_oauth_emails(token_file, db, client=client)
        assert len(events) == 1
        assert events[0].mailbox == "Gmail"
        assert events[0].category == "interview"
        assert events[0].email_rowid is not None
        assert "14:00" in events[0].full_body

        # Second call deduplicates the same message ID
        events2 = await email_imap_mod._fetch_gmail_oauth_emails(token_file, db, client=client)
        assert events2 == []

    # token.json must never be modified
    assert token_file.read_text(encoding="utf-8") == original_content

    settings = Settings(_env_file=None, gmail_oauth_token_path=token_file)
    assert settings.gmail_oauth_enabled is True
    assert settings.any_imap_enabled is True
