from job_radar.models import RunStats, ScoredVacancy, Vacancy
from job_radar.pipeline.dedup import compute_fingerprint, extract_canonical_urls
from job_radar.storage.db import JobDatabase


def _make_scored(v: Vacancy, score: int = 8) -> ScoredVacancy:
    return ScoredVacancy(
        vacancy=v,
        score=score,
        summary=["Подходит"],
        cover_letter="Здравствуйте!",
        scam_flags=[],
        llm_used=True,
    )


def test_canonical_urls_strip_tracking():
    urls = extract_canonical_urls(
        "Отклик тут: https://career.habr.com/vacancies/1000169411?utm_source=tg&utm_medium=post",
        "https://hh.ru/vacancy/999?hhtmFrom=vacancy_search_list&query=ml",
    )
    assert "https://career.habr.com/vacancies/1000169411" in urls
    assert "https://hh.ru/vacancy/999" in urls


def test_canonical_urls_ignore_root_domains_and_footer_channels():
    urls = extract_canonical_urls(
        "Компания http://cloud.ru и http://cian.ru. Футер: https://t.me/pyproglib "
        "https://www.vseti.app/b2b Контакт: https://t.me/anna_hr",
        "https://t.me/datajob/555",
    )
    assert "https://t.me/datajob/555" in urls
    assert "http://cloud.ru" not in urls
    assert "http://cian.ru" not in urls
    assert "https://t.me/pyproglib" not in urls
    assert "https://t.me/anna_hr" not in urls
    assert "https://www.vseti.app/b2b" not in urls


def test_db_save_status_and_stats(tmp_path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    v = Vacancy(
        source="hh",
        external_id="1001",
        title="Junior ML Engineer",
        company="Acme AI",
        url="https://hh.ru/vacancy/1001",
        description="Python, PyTorch",
    )
    vid = db.save_vacancy(_make_scored(v), status="sent")
    row = db.get_vacancy(vid)
    assert row is not None
    assert row["title"] == "Junior ML Engineer"
    assert row["status"] == "sent"

    db.update_status(vid, "applied")
    assert db.get_vacancy(vid)["status"] == "applied"
    assert db.get_stats()["applied"] == 1
    assert db.get_stats()["total"] == 1

    db.record_run(RunStats(collected=5, new=2, prefiltered=1, sent=1, errors=[]))


def test_db_dedup_exact_cross_url_and_company_title(tmp_path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    habr_v = Vacancy(
        source="habr",
        external_id="habr-1000169411",
        title="Стажер Data Scientist",
        company="TechCorp",
        url="https://career.habr.com/vacancies/1000169411",
        description="Ищем стажера DS",
    )
    assert db.is_duplicate(habr_v) is False
    db.save_vacancy(_make_scored(habr_v), status="sent")

    # 1. Exact duplicate
    assert db.is_duplicate(habr_v) is True

    # 2. Cross-source repost in TG referencing Habr URL with UTM
    tg_repost = Vacancy(
        source="telegram:datajob",
        external_id="tg-555",
        title="Data Scientist (стажировка)",
        company="",
        url="https://t.me/datajob/555",
        description="Подробнее: https://career.habr.com/vacancies/1000169411?utm_source=tg",
    )
    assert db.is_duplicate(tg_repost) is True

    # 3. Cross-source duplicate by normalized company + title
    hh_same = Vacancy(
        source="hh",
        external_id="hh-777",
        title="Стажёр   Data Scientist!",
        company="techcorp",
        url="https://hh.ru/vacancy/777",
        description="Другое описание",
    )
    assert compute_fingerprint(habr_v) == compute_fingerprint(hh_same)
    assert db.is_duplicate(hh_same) is True


def test_channel_cursors(tmp_path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    assert db.get_channel_cursor("datajob") == 0
    db.set_channel_cursor("datajob", 4201)
    assert db.get_channel_cursor("datajob") == 4201


def test_blacklisted_companies_crud(tmp_path):
    db = JobDatabase(tmp_path / "test.db")
    db.init()
    assert db.get_blacklisted_company_norms() == set()

    norm = db.add_blacklisted_company("[BigTech]  Spam  Corp ")
    assert norm == "spam corp"
    assert db.get_blacklisted_company_norms() == {"spam corp"}
    items = db.get_blacklisted_companies()
    assert len(items) == 1
    assert items[0]["company_display"] == "Spam  Corp"

    assert db.remove_blacklisted_company("SPAM CORP") is True
    assert db.remove_blacklisted_company("nonexistent") is False
    assert db.get_blacklisted_company_norms() == set()

    db.add_blacklisted_company("A")
    db.add_blacklisted_company("B")
    assert db.clear_blacklisted_companies() == 2
    assert db.get_blacklisted_company_norms() == set()
