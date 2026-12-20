from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable

import httpx

from job_radar.applier.habr_playwright import apply_habr_vacancy
from job_radar.applier.hh_playwright import apply_hh_vacancy
from job_radar.collectors.habr import collect_habr
from job_radar.collectors.hh import collect_hh, fetch_hh_vacancy_detail
from job_radar.collectors.telegram_ch import collect_telegram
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


async def run_scan_cycle(
    settings: Settings,
    profile: ProfileConfig,
    db: JobDatabase,
    on_match: MatchCallback | None = None,
    auto_apply_allowed: bool = False,
    on_apply_event: ApplyEventCallback | None = None,
) -> RunStats:
    stats = RunStats()
    batches: list[list[Vacancy]] = []

    # Retry any previously undelivered notifications (e.g. transient proxy drop)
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

        raw_vacancies = _interleave_batches(batches)
        stats.collected = len(raw_vacancies)
        llm_calls = 0
        apply_attempts_this_run = 0
        can_auto_apply_hh = auto_apply_allowed
        can_auto_apply_habr = auto_apply_allowed

        for vacancy in raw_vacancies:
            if db.is_duplicate(vacancy):
                continue
            stats.new += 1

            pf = evaluate_vacancy(vacancy, profile)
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

            # Enrich HH vacancies with full page description & skills before final filter + LLM
            if vacancy.source == "hh" and vacancy.url:
                full_detail = await fetch_hh_vacancy_detail(vacancy.url, client)
                if full_detail:
                    vacancy.description = full_detail
                    pf = evaluate_vacancy(vacancy, profile)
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
            status = "sent" if should_send else "rejected"
            vacancy_id = db.save_vacancy(scored, status=status)

            if should_send:
                if on_match is not None:
                    try:
                        await on_match(vacancy_id, scored)
                    except Exception as exc:
                        logger.warning("Failed sending vacancy %d: %r", vacancy_id, exc)
                        db.update_status(vacancy_id, "pending_notify")
                        stats.errors.append(f"notify:{vacancy_id}: {exc}")
                        continue
                stats.sent += 1

                # Safe HH & Habr auto-apply for high-score, zero-scam-flag vacancies within daily limit
                source_allowed = (
                    (vacancy.source == "hh" and can_auto_apply_hh)
                    or (vacancy.source == "habr" and can_auto_apply_habr)
                )
                if (
                    source_allowed
                    and scored.score is not None
                    and scored.score >= settings.auto_apply_min_score
                    and not scored.scam_flags
                    and db.count_auto_applied_today() < settings.auto_apply_daily_limit
                ):
                    if apply_attempts_this_run > 0 and settings.auto_apply_delay_max_sec > 0:
                        low = max(0, settings.auto_apply_delay_min_sec)
                        high = max(low, settings.auto_apply_delay_max_sec)
                        await asyncio.sleep(random.uniform(low, high))

                    apply_attempts_this_run += 1
                    if vacancy.source == "hh":
                        outcome = await apply_hh_vacancy(
                            vacancy, scored.cover_letter, settings, profile=profile
                        )
                    else:
                        outcome = await apply_habr_vacancy(
                            vacancy, scored.cover_letter, settings
                        )

                    if outcome.status == "applied":
                        db.mark_applied(vacancy_id, mode="auto", status="waiting_reply")
                        stats.auto_applied += 1
                    elif outcome.status == "already_applied":
                        db.mark_applied(vacancy_id, mode="manual", status="waiting_reply")
                    elif outcome.status == "needs_manual":
                        db.mark_needs_manual(vacancy_id, outcome.reason)
                        stats.needs_manual += 1
                    elif outcome.status == "captcha_or_auth":
                        db.mark_needs_manual(vacancy_id, outcome.reason)
                        stats.needs_manual += 1
                        if vacancy.source == "hh":
                            can_auto_apply_hh = False
                        else:
                            can_auto_apply_habr = False

                    if on_apply_event is not None:
                        try:
                            await on_apply_event(vacancy_id, scored, outcome)
                        except Exception as exc:
                            logger.warning("Failed sending apply event %d: %s", vacancy_id, exc)

    db.record_run(stats)
    return stats
