from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import httpx

from job_radar.applier.email_smtp import apply_email_vacancy
from job_radar.applier.google_forms import apply_google_form
from job_radar.applier.habr_playwright import apply_habr_vacancy
from job_radar.applier.hh_playwright import apply_hh_vacancy
from job_radar.applier.telegram_dm import apply_telegram_dm
from job_radar.applier.yandex_forms import apply_yandex_form
from job_radar.collectors.bigtech import collect_bigtech_portals
from job_radar.collectors.habr import collect_habr
from job_radar.collectors.hh import collect_hh, fetch_hh_vacancy_meta
from job_radar.collectors.telegram_ch import collect_telegram, extract_apply_target
from job_radar.config import ProfileConfig, Settings
from job_radar.models import ApplyOutcome, RunStats, ScoredVacancy, Vacancy
from job_radar.pipeline.llm import score_vacancy
from job_radar.pipeline.prefilter import evaluate_vacancy
from job_radar.storage.db import JobDatabase

logger = logging.getLogger(__name__)

MatchCallback = Callable[[int, ScoredVacancy], Awaitable[None]]
ApplyEventCallback = Callable[[int, ScoredVacancy, ApplyOutcome], Awaitable[None]]


def _interleave_batches(batches: list[list[Vacancy]]) -> list[Vacancy]:
    """Round-robin interleave so no single source starves others when max_llm_per_run is hit."""
    result: list[Vacancy] = []
    max_len = max((len(b) for b in batches), default=0)
    for i in range(max_len):
        for batch in batches:
            if i < len(batch):
                result.append(batch[i])
    return result


_QUIET_HOURS_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})\s*$")
_BIGTECH_CURSOR_KEY = "__bigtech_last_scan__"


def is_in_quiet_hours(
    quiet_hours: str,
    tz_offset_hours: int = 3,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if local time falls inside HH:MM-HH:MM window (supports midnight wrap)."""
    m = _QUIET_HOURS_RE.match(quiet_hours or "")
    if not m:
        return False
    sh, sm, eh, em = (int(x) for x in m.groups())
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return False
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False
    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    local_dt = ref_utc.astimezone(timezone(timedelta(hours=tz_offset_hours)))
    cur_min = local_dt.hour * 60 + local_dt.minute
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def is_urgent_vacancy(scored: ScoredVacancy) -> bool:
    """High-score (>=8) and BigTech vacancies bypass quiet hours."""
    if scored.score is not None and scored.score >= 8:
        return True
    if "[bigtech]" in (scored.vacancy.company or "").lower():
        return True
    return False


async def run_scan_cycle(
    settings: Settings,
    profile: ProfileConfig,
    db: JobDatabase,
    on_match: MatchCallback | None = None,
    auto_apply_allowed: bool = False,
    on_apply_event: ApplyEventCallback | None = None,
    now_utc: datetime | None = None,
    include_bigtech: bool | None = None,
) -> RunStats:
    stats = RunStats()
    batches: list[list[Vacancy]] = []
    quiet_now = is_in_quiet_hours(
        settings.quiet_hours, settings.quiet_hours_tz_offset, now_utc=now_utc
    )
    blacklisted = db.get_blacklisted_company_norms()

    # Retry any previously undelivered notifications (deferring non-urgent during quiet hours)
    if on_match is not None:
        for row in db.get_pending_notifications():
            pending_scored = ScoredVacancy(
                vacancy=Vacancy(
                    source=row["source"],
                    external_id=row["external_id"],
                    title=row["title"],
                    company=row["company"],
                    url=row["url"],
                    description=row["description"],
                    location=row["location"],
                    salary=row["salary"],
                    contact=row["contact"],
                    published_at=row["published_at"],
                ),
                score=row["score"],
                summary=row["summary"],
                cover_letter=row["cover_letter"],
                scam_flags=row["scam_flags"],
                llm_used=bool(row["llm_used"]),
            )
            if quiet_now and not is_urgent_vacancy(pending_scored):
                continue
            try:
                await on_match(int(row["id"]), pending_scored)
                db.update_status(int(row["id"]), "sent")
                stats.sent += 1
            except Exception as exc:
                logger.warning("Retry notify failed for %s: %r", row["id"], exc)
                stats.errors.append(f"notify:{row['id']}: {exc}")

    async with httpx.AsyncClient(timeout=20.0) as client:
        # Telegram first (warmest low-competition leads), then Habr, then HH
        for name, coro in (
            ("telegram", collect_telegram(profile, settings, db)),
            ("habr", collect_habr(profile, client)),
            ("hh", collect_hh(profile, client)),
        ):
            try:
                batch = await coro
                batches.append(batch)
                logger.info("Collector %s returned %d items", name, len(batch))
            except Exception as exc:
                msg = f"{name}: {exc}"
                logger.warning("Collector failed: %s", msg)
                stats.errors.append(msg)

        # Direct BigTech RF career portals (rare interval, default 6h)
        now_ts = int((now_utc or datetime.now(timezone.utc)).timestamp()) if now_utc else int(time.time())
        if include_bigtech is None:
            last_bt_ts = db.get_channel_cursor(_BIGTECH_CURSOR_KEY)
            interval_sec = max(1, settings.bigtech_scan_interval_hours) * 3600
            should_scan_bt = settings.bigtech_portals_enabled and (now_ts - last_bt_ts >= interval_sec)
        else:
            should_scan_bt = include_bigtech

        if should_scan_bt:
            try:
                bt_items, bt_errors = await collect_bigtech_portals(client)
                batches.append(bt_items)
                stats.errors.extend(bt_errors)
                db.set_channel_cursor(_BIGTECH_CURSOR_KEY, now_ts)
                logger.info("Collector bigtech returned %d items (%d errors)", len(bt_items), len(bt_errors))
            except Exception as exc:
                msg = f"bigtech: {exc}"
                logger.warning("BigTech collector failed: %s", msg)
                stats.errors.append(msg)

        raw_vacancies = _interleave_batches(batches)
        stats.collected = len(raw_vacancies)
        llm_calls = 0
        apply_attempts_this_run = 0
        tg_dm_attempts_this_run = 0
        can_auto_apply_hh = auto_apply_allowed
        can_auto_apply_habr = auto_apply_allowed
        can_auto_apply_gform = auto_apply_allowed
        can_auto_apply_yform = auto_apply_allowed
        can_auto_apply_email = auto_apply_allowed
        can_auto_apply_tg_dm = auto_apply_allowed and settings.tg_dm_enabled

        for vacancy in raw_vacancies:
            if db.is_duplicate(vacancy):
                continue
            stats.new += 1

            pf = evaluate_vacancy(vacancy, profile, blacklisted_companies=blacklisted)
            if not pf.passed:
                rejected = ScoredVacancy(
                    vacancy=vacancy,
                    score=0,
                    summary=[f"Отсеяна фильтром: {pf.reason}"],
                    cover_letter="",
                    scam_flags=pf.scam_flags,
                    llm_used=False,
                )
                db.save_vacancy(rejected, status="rejected")
                continue

            if llm_calls >= settings.max_llm_per_run:
                # Leave unsaved so the next scan cycle picks it up cleanly
                continue

            # Enrich HH vacancies with real title, company, archive flag & full description
            if vacancy.source == "hh" and vacancy.url:
                meta = await fetch_hh_vacancy_meta(vacancy.url, client)
                if meta:
                    if meta.get("archived"):
                        rejected = ScoredVacancy(
                            vacancy=vacancy,
                            score=0,
                            summary=["Отсеяна: вакансия на HH уже в архиве"],
                            cover_letter="",
                            scam_flags=pf.scam_flags,
                            llm_used=False,
                        )
                        db.save_vacancy(rejected, status="rejected")
                        continue
                    if meta.get("title"):
                        vacancy.title = str(meta["title"])
                    if meta.get("company") and not vacancy.company:
                        vacancy.company = str(meta["company"])
                    if meta.get("description"):
                        vacancy.description = str(meta["description"])
                    pf = evaluate_vacancy(vacancy, profile, blacklisted_companies=blacklisted)
                    if not pf.passed:
                        rejected = ScoredVacancy(
                            vacancy=vacancy,
                            score=0,
                            summary=[f"Отсеяна после загрузки описания: {pf.reason}"],
                            cover_letter="",
                            scam_flags=pf.scam_flags,
                            llm_used=False,
                        )
                        db.save_vacancy(rejected, status="rejected")
                        continue

            stats.prefiltered += 1
            llm_calls += 1
            scored = await score_vacancy(vacancy, profile, settings, pf.scam_flags, client)

            should_send = scored.score is None or scored.score >= settings.min_score
            defer_quiet = should_send and quiet_now and not is_urgent_vacancy(scored)
            if not should_send:
                status = "rejected"
            elif defer_quiet:
                status = "pending_notify"
            else:
                status = "sent"
            vacancy_id = db.save_vacancy(scored, status=status)

            if should_send:
                if defer_quiet:
                    continue
                if on_match is not None:
                    try:
                        await on_match(vacancy_id, scored)
                    except Exception as exc:
                        logger.warning("Failed sending vacancy %d: %r", vacancy_id, exc)
                        db.update_status(vacancy_id, "pending_notify")
                        stats.errors.append(f"notify:{vacancy_id}: {exc}")
                        continue
                stats.sent += 1

                # Direct BigTech portals are always manual_only (company SSO / contest / WAF)
                if vacancy.source.startswith("bigtech:"):
                    bt_outcome = ApplyOutcome(
                        status="needs_manual",
                        reason="Прямой портал БигТеха (требуется вход через ID компании / анкета / контест)",
                        blocker_type="external_site",
                        action_url=vacancy.url,
                        manual_steps=[
                            "Открыть вакансию на карьерном портале по кнопке ниже",
                            "Войти через аккаунт компании (Яндекс ID / VK ID / Ozon / Avito)",
                            "Заполнить анкету и вставить сопроводительное кнопкой «Письмо»",
                        ],
                    )
                    db.mark_needs_manual(vacancy_id, bt_outcome.reason)
                    stats.needs_manual += 1
                    if on_apply_event is not None:
                        try:
                            await on_apply_event(vacancy_id, scored, bt_outcome)
                        except Exception as exc:
                            logger.warning("Failed sending BigTech manual event %d: %s", vacancy_id, exc)
                    continue

                # Safe routed auto-apply: HH, Habr, Email (SMTP + PDF), and TG DM (Telethon + PDF)
                if vacancy.source == "hh":
                    target_kind, target_value = ("hh", vacancy.url)
                elif vacancy.source == "habr":
                    target_kind, target_value = ("habr", vacancy.url)
                elif vacancy.source.startswith("telegram:"):
                    target_kind, target_value = extract_apply_target(vacancy)
                else:
                    target_kind, target_value = ("", "")

                if target_kind == "tg_dm":
                    source_allowed = can_auto_apply_tg_dm
                    min_score_needed = settings.tg_dm_min_score
                    under_kind_limit = db.count_tg_dm_today() < settings.tg_dm_daily_limit
                elif target_kind == "email":
                    source_allowed = can_auto_apply_email
                    min_score_needed = settings.auto_apply_min_score
                    under_kind_limit = True
                elif target_kind == "hh":
                    source_allowed = can_auto_apply_hh
                    min_score_needed = settings.auto_apply_min_score
                    under_kind_limit = True
                elif target_kind == "habr":
                    source_allowed = can_auto_apply_habr
                    min_score_needed = settings.auto_apply_min_score
                    under_kind_limit = True
                elif target_kind == "google_form":
                    source_allowed = can_auto_apply_gform
                    min_score_needed = settings.auto_apply_min_score
                    under_kind_limit = True
                elif target_kind == "yandex_form":
                    source_allowed = can_auto_apply_yform
                    min_score_needed = settings.auto_apply_min_score
                    under_kind_limit = True
                else:
                    source_allowed = False
                    min_score_needed = settings.auto_apply_min_score
                    under_kind_limit = False

                if (
                    source_allowed
                    and target_value
                    and under_kind_limit
                    and scored.score is not None
                    and scored.score >= min_score_needed
                    and not scored.scam_flags
                    and db.count_auto_applied_today() < settings.auto_apply_daily_limit
                ):
                    if target_kind == "tg_dm":
                        if tg_dm_attempts_this_run > 0 and settings.tg_dm_delay_max_sec > 0:
                            low = max(0, settings.tg_dm_delay_min_sec)
                            high = max(low, settings.tg_dm_delay_max_sec)
                            await asyncio.sleep(random.uniform(low, high))
                        tg_dm_attempts_this_run += 1
                    else:
                        if apply_attempts_this_run > 0 and settings.auto_apply_delay_max_sec > 0:
                            low = max(0, settings.auto_apply_delay_min_sec)
                            high = max(low, settings.auto_apply_delay_max_sec)
                            await asyncio.sleep(random.uniform(low, high))
                        apply_attempts_this_run += 1

                    if target_kind == "hh":
                        apply_vac = (
                            vacancy
                            if vacancy.source == "hh"
                            else vacancy.model_copy(update={"url": target_value})
                        )
                        outcome = await apply_hh_vacancy(
                            apply_vac, scored.cover_letter, settings, profile=profile
                        )
                    elif target_kind == "habr":
                        apply_vac = (
                            vacancy
                            if vacancy.source == "habr"
                            else vacancy.model_copy(update={"url": target_value})
                        )
                        outcome = await apply_habr_vacancy(
                            apply_vac, scored.cover_letter, settings
                        )
                    elif target_kind == "google_form":
                        outcome = await apply_google_form(
                            vacancy, target_value, settings, profile
                        )
                    elif target_kind == "yandex_form":
                        outcome = await apply_yandex_form(
                            vacancy, target_value, settings, profile
                        )
                    elif target_kind == "email":
                        outcome = await apply_email_vacancy(
                            vacancy, target_value, scored.cover_letter, settings, profile
                        )
                    else:
                        outcome = await apply_telegram_dm(
                            vacancy, target_value, scored.cover_letter, settings
                        )

                    if outcome.status == "applied":
                        mode = "auto_tg_dm" if target_kind == "tg_dm" else "auto"
                        db.mark_applied(vacancy_id, mode=mode, status="waiting_reply")
                        stats.auto_applied += 1
                    elif outcome.status == "already_applied":
                        db.mark_applied(vacancy_id, mode="manual", status="waiting_reply")
                    elif outcome.status == "needs_manual":
                        db.mark_needs_manual(vacancy_id, outcome.reason)
                        stats.needs_manual += 1
                    elif outcome.status == "captcha_or_auth":
                        db.mark_needs_manual(vacancy_id, outcome.reason)
                        stats.needs_manual += 1
                        if target_kind == "hh":
                            can_auto_apply_hh = False
                        elif target_kind == "habr":
                            can_auto_apply_habr = False
                        elif target_kind == "google_form":
                            can_auto_apply_gform = False
                        elif target_kind == "yandex_form":
                            can_auto_apply_yform = False
                        elif target_kind == "email":
                            can_auto_apply_email = False
                        else:
                            can_auto_apply_tg_dm = False

                    if on_apply_event is not None:
                        try:
                            await on_apply_event(vacancy_id, scored, outcome)
                        except Exception as exc:
                            logger.warning("Failed sending apply event %d: %s", vacancy_id, exc)

    db.record_run(stats)
    return stats
