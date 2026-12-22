from __future__ import annotations

import csv
import json
import ssl
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from job_radar.config import CandidateProfile, ProfileConfig, Settings
from job_radar.models import ApplyOutcome
from job_radar.outreach import (
    CSV_FIELDNAMES,
    extract_clean_html_text,
    fetch_company_context,
    import_drafts_markdown,
    run_prepare,
    run_send,
    select_best_project,
    validate_outreach_draft,
)
from job_radar.storage.db import JobDatabase


def _profile() -> ProfileConfig:
    return ProfileConfig(
        candidate=CandidateProfile(
            name="Радион Кныш",
            city="Ростов-на-Дону",
            github="https://github.com/Z0rko32",
            telegram="@Zorko32",
            resume_text="Студент 4 курса ДГТУ (ML и ИИ).",
        )
    )


def _settings(tmp_path: Path) -> Settings:
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    return Settings(
        db_path=tmp_path / "test.db",
        resume_pdf_path=pdf,
        imap_user="radion.knish@yandex.ru",
        imap_password="app-password",
    )


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in CSV_FIELDNAMES})


def test_select_best_project_matches_all_four_domains():
    assert select_best_project("Computer Vision и сегментация снимков", "")[0] == "Sat Change Monitor"
    assert select_best_project("Голосовые LLM и RAG-ассистенты", "")[0] == "LogiVoice AI"
    assert select_best_project("ИИ-агенты и автоматизация бизнес-процессов", "")[0] == "ML Job Radar"
    assert select_best_project("Табличный скоринг и прогноз оттока, SQL", "")[0] == "Dota 2 Match Predictor"


@pytest.mark.asyncio
async def test_extract_clean_html_text_and_fetch_error_handling():
    html = """
    <html><head><style>.x{color:red}</style><script>alert(1)</script></head>
    <body><nav>Menu</nav><main><h1>AI Lab</h1><p>Делаем   RAG-решения.</p></main><footer>Copyright</footer></body></html>
    """
    clean = extract_clean_html_text(html, max_chars=50)
    assert "AI Lab" in clean
    assert "RAG-решения" in clean
    assert "alert" not in clean
    assert "Menu" not in clean
    assert "Copyright" not in clean
    assert len(clean) <= 50

    class FailingClient:
        async def get(self, url, **_kwargs):
            if "bad-ssl" in url:
                raise ssl.SSLError("certificate verify failed")
            raise httpx.ConnectTimeout("timeout")

    ctx = await fetch_company_context("https://bad-ssl.test", "https://timeout.test/careers", FailingClient())  # type: ignore[arg-type]
    assert ctx == ""


@pytest.mark.asyncio
async def test_prepare_generates_drafts_writes_markdown_and_dedups(tmp_path: Path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    csv_path = tmp_path / "targets.csv"
    drafts_path = tmp_path / "drafts.md"
    _write_csv(
        csv_path,
        [
            {
                "company": "VoiceAI",
                "url": "https://voiceai.test",
                "careers_url": "",
                "contact_email": "HR@VoiceAI.test",
                "contact_name": "Анна",
                "focus": "LLM и голосовые RAG-ассистенты",
                "status": "new",
            },
            {
                "company": "BrokenLLM",
                "url": "",
                "careers_url": "",
                "contact_email": "jobs@broken.test",
                "focus": "Computer Vision",
                "status": "new",
            },
        ],
    )

    class FakeResp:
        def __init__(self, text="", json_data=None):
            self.text = text
            self._json = json_data

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

    class FakeClient:
        async def get(self, url, **_kwargs):
            return FakeResp(text="<html><body><main>Голосовые LLM и Whisper для колл-центров.</main></body></html>")

        async def post(self, url, json=None, **_kwargs):
            assert json["think"] is False
            if "BrokenLLM" in json["messages"][1]["content"]:
                raise httpx.ConnectError("ollama down")
            return FakeResp(
                json_data={
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"subject":"Стажёр ML / LLM в VoiceAI",'
                                    '"body":"Анна, добрый день! Учусь на 4 курсе ДГТУ (ML и ИИ), '
                                    'собрал LogiVoice AI на Faster-Whisper, FAISS и локальной Llama. '
                                    'Резюме приложил в PDF, готов сделать небольшое тестовое задание или коротко созвониться."}'
                                )
                            }
                        }
                    ]
                }
            )

    res = await run_prepare(csv_path, drafts_path, _settings(tmp_path), _profile(), db, client=FakeClient())  # type: ignore[arg-type]
    assert res["prepared"] == 2
    assert res["drafts_total"] == 2

    voice = db.get_outreach_by_email("hr@voiceai.test")
    assert voice is not None
    assert voice["status"] == "draft_ready"
    assert voice["selected_project"] == "LogiVoice AI"
    assert voice["is_fallback"] == 0
    assert "LogiVoice AI" in voice["body"]

    broken = db.get_outreach_by_email("jobs@broken.test")
    assert broken is not None
    assert broken["status"] == "draft_ready"
    assert broken["selected_project"] == "Sat Change Monitor"
    assert broken["is_fallback"] == 1

    md_text = drafts_path.read_text(encoding="utf-8")
    assert "VoiceAI" in md_text and "BrokenLLM" in md_text
    assert "[FALLBACK — проверить вручную]" in md_text
    assert "Fallback-шаблон" in md_text
    assert "VoiceAI (`draft_ready`) [FALLBACK" not in md_text

    # Second prepare must skip already prepared rows (no duplicate generation)
    res2 = await run_prepare(csv_path, drafts_path, _settings(tmp_path), _profile(), db, client=FakeClient())  # type: ignore[arg-type]
    assert res2["prepared"] == 0


@pytest.mark.asyncio
async def test_send_respects_daily_limit_dry_run_and_blocks_resends(tmp_path: Path, monkeypatch):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    csv_path = tmp_path / "targets.csv"

    rows = []
    for i in range(10):
        email = f"hr{i}@co{i}.test"
        rows.append(
            {
                "company": f"Co{i}",
                "contact_email": email,
                "focus": "LLM",
                "status": "approved",
            }
        )
        db.upsert_outreach_target(company=f"Co{i}", contact_email=email, status="approved")
        db.save_outreach_draft(
            contact_email=email,
            site_context="",
            selected_project="LogiVoice AI",
            subject=f"Тема {i}",
            body="Короткое тестовое письмо для проверки лимита отправки.",
            status="approved",
        )
    _write_csv(csv_path, rows)

    sent_calls: list[str] = []

    async def fake_send(target_email, subject, body, settings, profile, dry_run=False):
        if dry_run:
            return ApplyOutcome(status="dry_run", reason=f"DRY RUN: {target_email}")
        sent_calls.append(target_email)
        return ApplyOutcome(status="applied", reason=f"sent to {target_email}")

    monkeypatch.setattr("job_radar.outreach.send_custom_email", fake_send)

    # 1. Dry-run must NOT call live SMTP or mark sent
    dry_res = await run_send(
        csv_path, _settings(tmp_path), _profile(), db, dry_run=True, max_emails=10, sleep_fn=AsyncMock()
    )
    assert dry_res["dry_run"] == 7
    assert dry_res["sent"] == 0
    assert sent_calls == []
    assert db.count_outreach_sent_today() == 0

    # 2. Live send must hard-cap at 7 even when max_emails=10 and 10 are approved
    live_res = await run_send(
        csv_path, _settings(tmp_path), _profile(), db, dry_run=False, max_emails=10, sleep_fn=AsyncMock()
    )
    assert live_res["sent"] == 7
    assert len(sent_calls) == 7
    assert db.count_outreach_sent_today() == 7

    # 3. Even if CSV changes a sent email back to approved with new company/casing/spaces, DB must refuse to resend it
    rows[0]["company"] = "Co0 Renamed"
    rows[0]["contact_email"] = "  HR0@CO0.TEST  "
    rows[0]["status"] = "approved"
    _write_csv(csv_path, rows)
    assert db.upsert_outreach_target("Co0 Renamed", "  HR0@CO0.TEST  ", status="approved") == "sent"
    assert db.upsert_outreach_target("Co0 Renamed", "hr0@co0.test", status="new") == "sent"

    res3 = await run_send(
        csv_path, _settings(tmp_path), _profile(), db, dry_run=False, max_emails=7, sleep_fn=AsyncMock()
    )
    assert res3["sent"] == 0
    assert res3["remaining_limit"] == 0


@pytest.mark.asyncio
async def test_rolling_24h_limit_replied_guard_and_csv_email_dedup(tmp_path: Path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    db = JobDatabase(tmp_path / "test.db")
    db.init()
    csv_path = tmp_path / "targets.csv"

    # CSV dedup by normalized email even when company name differs
    rows = [
        {"company": "Alpha AI", "contact_email": "hr@Alpha.ru", "focus": "LLM", "status": "approved"},
        {"company": "Alpha Duplicate", "contact_email": "  HR@alpha.ru ", "focus": "CV", "status": "new"},
    ]
    for i in range(7):
        rows.append({"company": f"Target{i}", "contact_email": f"t{i}@t.ru", "focus": "LLM", "status": "approved"})
    _write_csv(csv_path, rows)

    for i in range(7):
        email = f"t{i}@t.ru"
        db.upsert_outreach_target(f"Target{i}", email, status="approved")
        db.save_outreach_draft(email, "", "LogiVoice AI", f"S{i}", "Короткое тестовое письмо.", status="approved")
    db.upsert_outreach_target("Alpha AI", "hr@alpha.ru", status="approved")
    db.save_outreach_draft("hr@alpha.ru", "", "LogiVoice AI", "SA", "Короткое тестовое письмо.", status="approved")

    # 1 old sent email (25h ago) must NOT reduce the 24h limit; 1 recent replied (2h ago) MUST reduce it to 6
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    db.upsert_outreach_target("OldCo", "old@co.ru", status="sent")
    db.upsert_outreach_target("RepliedCo", "rep@co.ru", status="replied")
    with db._connect() as conn:
        conn.execute("UPDATE outreach_targets SET sent_at = ? WHERE contact_email = 'old@co.ru'", (old_ts,))
        conn.execute("UPDATE outreach_targets SET sent_at = ? WHERE contact_email = 'rep@co.ru'", (recent_ts,))

    # Syncing replied row as approved/new with renamed company must NOT overwrite 'replied'
    assert db.upsert_outreach_target("RepliedCo v2", "  REP@CO.RU ", status="approved") == "replied"
    assert db.count_outreach_sent_last_24h() == 1

    sent_calls: list[str] = []

    async def fake_send(target_email, subject, body, settings, profile, dry_run=False):
        sent_calls.append(target_email)
        return ApplyOutcome(status="applied", reason=f"sent to {target_email}")

    monkeypatch.setattr("job_radar.outreach.send_custom_email", fake_send)

    res = await run_send(csv_path, _settings(tmp_path), _profile(), db, dry_run=False, max_emails=7, sleep_fn=AsyncMock())
    assert res["remaining_limit"] == 6
    assert res["sent"] == 6
    assert len(sent_calls) == 6
    assert db.count_outreach_sent_last_24h() == 7

    # Repeated --send immediately after must send 0 due to rolling 24h cap
    res2 = await run_send(csv_path, _settings(tmp_path), _profile(), db, dry_run=False, max_emails=7, sleep_fn=AsyncMock())
    assert res2["remaining_limit"] == 0
    assert res2["sent"] == 0

    # Alpha duplicate row must not exist separately
    assert len([r for r in db.list_outreach_targets() if "alpha" in r["contact_email"]]) == 1


def test_validate_outreach_draft_rules():
    good_body = (
        "Добрый день! Я учусь на 4 курсе ДГТУ по направлению ML и ИИ и ищу стажировку "
        "или Junior ML-позицию. Собрал проект Sat Change Monitor для детекции застройки "
        "на спутниковых снимках (U-Net ResNet34, F1=0.7826). Резюме приложил в PDF, "
        "готов сделать небольшое тестовое задание или созвониться на 10–15 минут."
    )
    assert validate_outreach_draft("Стажировка ML в компании", good_body, "", "Smart Engines") == []

    hallucinated = good_body.replace("Добрый день!", "Пётр, добрый день!")
    issues = validate_outreach_draft("Стажировка ML", hallucinated, "", "Friflex")
    assert any("выдуманное имя" in i for i in issues)

    # Named greeting is allowed when contact_name is provided
    assert validate_outreach_draft("Стажировка ML", hallucinated, "Пётр", "Friflex") == []

    # 3rd-person, B2B pitch, and filler word must be flagged
    bad_tone = (
        "Здравствуйте! Пишу вам от Радиона Кныша, он уже разработал решение и "
        "предлагаю внедрить его, чтобы сэкономить бюджет вашей команды. "
        "Приложил резюме в PDF и готов обсудить детали на коротком созвоне."
    )
    bad_issues = validate_outreach_draft("Тема", bad_tone, "", "EORA")
    assert any("3-м лице" in i for i in bad_issues)
    assert any("запрещённая/B2B-фраза" in i for i in bad_issues)
    assert any("уже" in i for i in bad_issues)

    # Dangling link promise without URL, plus missing resume/PDF and CTA
    dangling = (
        "Добрый день! Я учусь на 4 курсе ДГТУ по направлению ML и ИИ и собрал проект "
        "Sat Change Monitor (U-Net ResNet34, F1=0.7826), а вот ссылка на репозиторий "
        "для подробного знакомства с кодом и архитектурой."
    )
    dangling_issues = validate_outreach_draft("Тема", dangling, "", "KTS")
    assert any("ссылка" in i for i in dangling_issues)
    assert any("резюме" in i for i in dangling_issues)
    assert any("призыва к действию" in i for i in dangling_issues)

    # Mentioning "47 автоматических тестов" must NOT count as a CTA
    unit_tests_only = (
        "Добрый день! Я учусь на 4 курсе ДГТУ по направлению ML и ИИ и собрал проект "
        "Sat Change Monitor (U-Net ResNet34, F1=0.7826) с 47 автоматических тестов. "
        "Резюме приложено в PDF, а код доступен в репозитории."
    )
    ut_issues = validate_outreach_draft("Тема", unit_tests_only, "", "Dbrain")
    assert any("призыва к действию" in i for i in ut_issues)

    # Explicit reference to a test assignment ("к тестовому заданию") IS a valid CTA
    test_task_cta = unit_tests_only + " Готов к тестовому заданию."
    assert validate_outreach_draft("Тема", test_task_cta, "", "Dbrain") == []


def test_upsert_allows_sent_to_replied_from_csv_without_downgrade(tmp_path: Path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    db.upsert_outreach_target("ReplyCo", "hr@reply.test", status="approved")
    db.save_outreach_draft("hr@reply.test", "", "LogiVoice AI", "Subj", "Body", status="approved")
    db.mark_outreach_sent("hr@reply.test")
    assert db.count_outreach_sent_last_24h() == 1

    # sent cannot be downgraded back to new/draft_ready/approved/skipped
    for bad in ("new", "draft_ready", "approved", "skipped"):
        assert db.upsert_outreach_target("ReplyCo", "hr@reply.test", status=bad) == "sent"

    # manual sent -> replied transition from CSV IS allowed and preserves sent_at for 24h cap
    assert db.upsert_outreach_target("ReplyCo", "  HR@REPLY.TEST ", status="replied") == "replied"
    row = db.get_outreach_by_email("hr@reply.test")
    assert row is not None and row["status"] == "replied"
    assert row["sent_at"]
    assert db.count_outreach_sent_last_24h() == 1

    # replied cannot be overwritten to any other status
    for bad in ("new", "draft_ready", "approved", "skipped", "sent"):
        assert db.upsert_outreach_target("ReplyCo", "hr@reply.test", status=bad) == "replied"


@pytest.mark.asyncio
async def test_prepare_retry_on_postcheck_and_force_preserves_protected_statuses(tmp_path: Path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    csv_path = tmp_path / "targets.csv"
    drafts_path = tmp_path / "drafts.md"
    _write_csv(
        csv_path,
        [
            {"company": "RetryCo", "contact_email": "hr@retry.test", "focus": "CV", "status": "new"},
            {"company": "FailCo", "contact_email": "hr@fail.test", "focus": "LLM", "status": "new"},
            {"company": "ApprovedCo", "contact_email": "hr@approved.test", "focus": "CV", "status": "approved"},
            {"company": "SentCo", "contact_email": "hr@sent.test", "focus": "CV", "status": "sent"},
            {"company": "RepliedCo", "contact_email": "hr@replied.test", "focus": "CV", "status": "replied"},
        ],
    )
    db.upsert_outreach_target("ApprovedCo", "hr@approved.test", status="approved")
    db.save_outreach_draft("hr@approved.test", "", "Sat Change Monitor", "KeepA", "Keep body A", status="approved")
    db.upsert_outreach_target("SentCo", "hr@sent.test", status="approved")
    db.save_outreach_draft("hr@sent.test", "", "Sat Change Monitor", "KeepS", "Keep body S", status="approved")
    db.mark_outreach_sent("hr@sent.test")
    db.upsert_outreach_target("RepliedCo", "hr@replied.test", status="approved")
    db.save_outreach_draft("hr@replied.test", "", "Sat Change Monitor", "KeepR", "Keep body R", status="approved")
    with db._connect() as conn:
        conn.execute("UPDATE outreach_targets SET status = 'replied' WHERE contact_email = 'hr@replied.test'")

    calls: dict[str, int] = {"retry": 0, "fail": 0}

    class FakeResp:
        def __init__(self, json_data):
            self._json = json_data

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

    class FakeClient:
        async def get(self, url, **_kwargs):
            raise httpx.ConnectTimeout("skip")

        async def post(self, url, json=None, **_kwargs):
            user_text = json["messages"][1]["content"]
            if "RetryCo" in user_text:
                calls["retry"] += 1
                if calls["retry"] == 1:
                    body = (
                        "Алексей, добрый день! Я учусь на 4 курсе ДГТУ по ML и ищу стажировку. "
                        "Собрал Sat Change Monitor (U-Net ResNet34, F1=0.7826). Резюме в PDF, готов к тестовому."
                    )
                else:
                    body = (
                        "Добрый день! Я учусь на 4 курсе ДГТУ по ML и ИИ и ищу стажировку. "
                        "Собрал Sat Change Monitor (U-Net ResNet34, F1=0.7826). "
                        "Резюме приложил в PDF, готов сделать тестовое или созвониться."
                    )
            else:
                calls["fail"] += 1
                body = (
                    "Игорь, добрый день! Пишу вам от Радиона Кныша, он уже готов внедрять решения. "
                    "Собрал проект LogiVoice AI на Faster-Whisper и локальной Llama. Резюме в PDF."
                )
            return FakeResp(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json_lib.dumps(
                                    {"subject": "Стажировка ML / Python", "body": body},
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            )

    json_lib = json
    res1 = await run_prepare(csv_path, drafts_path, _settings(tmp_path), _profile(), db, client=FakeClient())  # type: ignore[arg-type]
    assert res1["prepared"] == 2
    assert res1["fallbacks"] == 1
    assert calls["retry"] == 2
    assert calls["fail"] == 2

    retry_row = db.get_outreach_by_email("hr@retry.test")
    assert retry_row is not None and retry_row["is_fallback"] == 0
    assert retry_row["body"].startswith("Добрый день!")

    fail_row = db.get_outreach_by_email("hr@fail.test")
    assert fail_row is not None and fail_row["is_fallback"] == 1

    # force=True must regenerate draft_ready (RetryCo & FailCo) and leave approved/sent/replied untouched
    res2 = await run_prepare(
        csv_path, drafts_path, _settings(tmp_path), _profile(), db, client=FakeClient(), force=True  # type: ignore[arg-type]
    )
    assert res2["prepared"] == 2
    assert db.get_outreach_by_email("hr@approved.test")["subject"] == "KeepA"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@approved.test")["status"] == "approved"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@sent.test")["subject"] == "KeepS"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@sent.test")["status"] == "sent"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@replied.test")["subject"] == "KeepR"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@replied.test")["status"] == "replied"  # type: ignore[index]


def test_import_drafts_markdown_updates_editable_and_protects_sent_replied_and_mismatched(tmp_path: Path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    drafts_path = tmp_path / "outreach_drafts.md"

    # Seed editable and protected rows
    db.upsert_outreach_target("DraftCo", "hr@draft.test", status="draft_ready")
    db.save_outreach_draft("hr@draft.test", "ctx", "LogiVoice AI", "Old Draft", "Old body draft", status="draft_ready", is_fallback=True)

    db.upsert_outreach_target("ApprovedCo", "hr@approved.test", status="approved")
    db.save_outreach_draft("hr@approved.test", "ctx", "Sat Change Monitor", "Old Approved", "Old body approved", status="approved")

    db.upsert_outreach_target("SentCo", "hr@sent.test", status="approved")
    db.save_outreach_draft("hr@sent.test", "ctx", "LogiVoice AI", "Keep Sent", "Keep sent body", status="approved")
    db.mark_outreach_sent("hr@sent.test")

    db.upsert_outreach_target("RepliedCo", "hr@replied.test", status="approved")
    db.save_outreach_draft("hr@replied.test", "ctx", "LogiVoice AI", "Keep Replied", "Keep replied body", status="approved")
    db.mark_outreach_sent("hr@replied.test")
    db.upsert_outreach_target("RepliedCo", "hr@replied.test", status="replied")

    db.upsert_outreach_target("SkippedCo", "hr@skipped.test", status="skipped")
    db.save_outreach_draft("hr@skipped.test", "ctx", "LogiVoice AI", "Keep Skipped", "Keep skipped body", status="skipped")

    db.upsert_outreach_target("RealName", "hr@mismatch.test", status="draft_ready")
    db.save_outreach_draft("hr@mismatch.test", "ctx", "LogiVoice AI", "Keep Mismatch", "Keep mismatch body", status="draft_ready")

    md = """# Черновики cold outreach

Инструкция...

## 1. DraftCo (`draft_ready`) [FALLBACK — проверить вручную]
- **Кому:** `HR@draft.test`
- **Выбранный проект:** LogiVoice AI
- **Тема:** New Draft Subject
- **Источник текста:** ⚠️ Fallback-шаблон

Новый текст черновика для DraftCo.
Вторая строка текста.

---

## 2. ApprovedCo (`approved`)
- **Кому:** `hr@approved.test`
- **Выбранный проект:** Sat Change Monitor
- **Тема:** New Approved Subject

Новый текст для ApprovedCo.

---

## 3. SentCo (`sent`)
- **Кому:** `hr@sent.test`
- **Тема:** Hacked Sent Subject

Нельзя перезаписывать sent.

---

## 4. RepliedCo (`replied`)
- **Кому:** `hr@replied.test`
- **Тема:** Hacked Replied Subject

Нельзя перезаписывать replied.

---

## 5. SkippedCo (`skipped`)
- **Кому:** `hr@skipped.test`
- **Тема:** Hacked Skipped Subject

Нельзя перезаписывать skipped.

---

## 6. WrongCompany (`draft_ready`)
- **Кому:** `hr@mismatch.test`
- **Тема:** Mismatched Subject

Нельзя перезаписывать при несовпадении компании.

---
"""
    drafts_path.write_text(md, encoding="utf-8")

    res = import_drafts_markdown(drafts_path, db)
    assert res == {
        "parsed": 6,
        "updated": 2,
        "unchanged": 0,
        "skipped_status": 3,
        "mismatched": 1,
        "not_found": 0,
    }

    draft_row = db.get_outreach_by_email("hr@draft.test")
    assert draft_row is not None
    assert draft_row["subject"] == "New Draft Subject"
    assert draft_row["body"] == "Новый текст черновика для DraftCo.\nВторая строка текста."
    assert draft_row["status"] == "draft_ready"
    assert draft_row["is_fallback"] == 0

    approved_row = db.get_outreach_by_email("hr@approved.test")
    assert approved_row is not None
    assert approved_row["subject"] == "New Approved Subject"
    assert approved_row["body"] == "Новый текст для ApprovedCo."
    assert approved_row["status"] == "approved"

    assert db.get_outreach_by_email("hr@sent.test")["subject"] == "Keep Sent"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@replied.test")["subject"] == "Keep Replied"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@skipped.test")["subject"] == "Keep Skipped"  # type: ignore[index]
    assert db.get_outreach_by_email("hr@mismatch.test")["subject"] == "Keep Mismatch"  # type: ignore[index]

    # Second import with no changes must report updated=0, unchanged=2
    res2 = import_drafts_markdown(drafts_path, db)
    assert res2["updated"] == 0
    assert res2["unchanged"] == 2
