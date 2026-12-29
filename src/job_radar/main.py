from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time

import httpx

from job_radar.applier.habr_playwright import login_habr_interactive
from job_radar.applier.hh_playwright import login_hh_interactive
from job_radar.bot.app import BotRuntimeState, create_bot_and_dispatcher
from job_radar.collectors.bigtech import collect_bigtech_detailed
from job_radar.collectors.habr import collect_habr
from job_radar.collectors.hh import collect_hh
from job_radar.collectors.telegram_ch import _parse_telethon_proxy, collect_telegram_web
from job_radar.config import load_profile, load_settings
from job_radar.pipeline.prefilter import evaluate_vacancy
from job_radar.pipeline.runner import run_scan_cycle
from job_radar.storage.db import JobDatabase
from job_radar.trackers.email_imap import check_email_replies

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("job_radar")


async def _cmd_check_sources() -> int:
    settings = load_settings()
    profile = load_profile(settings.profile_path)
    async with httpx.AsyncClient(timeout=20.0) as client:
        for name, coro in (
            ("HH.ru", collect_hh(profile, client)),
            ("Habr Career RSS", collect_habr(profile, client)),
        ):
            try:
                items = await coro
                passed = [v for v in items if evaluate_vacancy(v, profile).passed]
                print(f"[OK] {name}: collected={len(items)}, passed_prefilter={len(passed)}")
                for sample in passed[:3]:
                    print(f"     - {sample.title} | {sample.company} | {sample.location} | {sample.url}")
            except Exception as exc:
                print(f"[ERR] {name}: {exc}")

        try:
            bt_detailed = await collect_bigtech_detailed(client)
            for bt_name, (bt_items, bt_err) in bt_detailed.items():
                if bt_err:
                    print(f"[ERR] BigTech {bt_name}: {bt_err}")
                else:
                    bt_passed = [v for v in bt_items if evaluate_vacancy(v, profile).passed]
                    print(
                        f"[OK] BigTech {bt_name}: collected={len(bt_items)}, passed_prefilter={len(bt_passed)}"
                    )
                    for sample in bt_passed[:2]:
                        print(f"     - {sample.title} | {sample.location} | {sample.url}")
        except Exception as exc:
            print(f"[ERR] BigTech portals: {exc}")

    temp_db = JobDatabase(settings.db_path)
    temp_db.init()
    try:
        tg_items = await collect_telegram_web(profile, settings, temp_db, update_cursors=False)
        tg_passed = [v for v in tg_items if evaluate_vacancy(v, profile).passed]
        print(f"[OK] Telegram web (t.me/s): collected={len(tg_items)}, passed_prefilter={len(tg_passed)}")
        for sample in tg_passed[:3]:
            print(f"     - {sample.title} | {sample.source} | {sample.url}")
    except Exception as exc:
        print(f"[ERR] Telegram web (t.me/s): {exc}")
    print(
        f"[INFO] Telethon mode: {settings.telethon_enabled} | "
        f"IMAP Yandex: {settings.imap_enabled} | "
        f"Gmail: {settings.gmail_imap_enabled or settings.gmail_oauth_enabled}"
    )
    return 0


async def _cmd_auth_tg() -> int:
    settings = load_settings()
    if not settings.telethon_enabled:
        print("Заполни TG_API_ID и TG_API_HASH в .env (получить на https://my.telegram.org).")
        return 1
    from telethon import TelegramClient

    settings.tg_session_path.parent.mkdir(parents=True, exist_ok=True)
    proxy = _parse_telethon_proxy(settings.telegram_proxy)
    client = TelegramClient(
        str(settings.tg_session_path),
        int(settings.tg_api_id),
        settings.tg_api_hash,
        proxy=proxy,
    )
    await client.start()
    me = await client.get_me()
    print(f"Telethon read-only сессия готова: {me.username or me.id}")
    await client.disconnect()
    return 0


async def _cmd_login_hh() -> int:
    settings = load_settings()
    await login_hh_interactive(settings)
    print(f"Профиль HH сохранён в {settings.hh_profile_dir}")
    return 0


async def _cmd_login_habr() -> int:
    settings = load_settings()
    await login_habr_interactive(settings)
    print(f"Сессия Habr Career сохранена в {settings.hh_profile_dir}")
    return 0


async def _cmd_once() -> int:
    settings = load_settings()
    profile = load_profile(settings.profile_path)
    db = JobDatabase(settings.db_path)
    db.init()

    async def print_match(vid: int, scored) -> None:
        score_str = f"{scored.score}/10" if scored.score is not None else "no-llm"
        print(f"[MATCH #{vid}] ({score_str}) {scored.vacancy.title} — {scored.vacancy.url}")

    stats = await run_scan_cycle(settings, profile, db, on_match=print_match)
    print(
        f"Done: collected={stats.collected}, new={stats.new}, "
        f"prefiltered={stats.prefiltered}, sent={stats.sent}, errors={stats.errors}"
    )
    return 0


async def _scheduler_loop(
    settings,
    profile,
    db: JobDatabase,
    runtime: BotRuntimeState,
    send_match,
    send_apply_event,
) -> None:
    interval = max(5, settings.scan_interval_minutes) * 60
    while True:
        if not runtime.paused:
            if (
                not runtime.auto_apply_enabled
                and runtime.auto_apply_resume_at is not None
                and time.time() >= runtime.auto_apply_resume_at
            ):
                runtime.auto_apply_enabled = True
                runtime.auto_apply_resume_at = None
                logger.info("Auto-apply cooldown elapsed; re-enabling automatic applies")
            async with runtime.scan_lock:
                try:
                    stats = await run_scan_cycle(
                        settings,
                        profile,
                        db,
                        on_match=send_match,
                        auto_apply_allowed=runtime.auto_apply_enabled,
                        on_apply_event=send_apply_event,
                    )
                    logger.info(
                        "Scheduled scan: collected=%d new=%d prefiltered=%d sent=%d auto=%d manual=%d errors=%d",
                        stats.collected,
                        stats.new,
                        stats.prefiltered,
                        stats.sent,
                        stats.auto_applied,
                        stats.needs_manual,
                        len(stats.errors),
                    )
                except Exception as exc:
                    logger.exception("Scheduled scan failed: %s", exc)
        await asyncio.sleep(interval)


async def _session_keepalive_loop(settings, runtime: BotRuntimeState) -> None:
    """Quietly refresh HH/Habr cookies every 6h so persistent sessions don't expire from idleness."""
    from playwright.async_api import async_playwright
    from job_radar.applier.hh_playwright import _launch_browser_context

    interval = 6 * 3600
    await asyncio.sleep(interval)
    while True:
        if settings.hh_profile_dir.exists() and not runtime.paused:
            async with runtime.scan_lock:
                try:
                    async with async_playwright() as pw:
                        ctx = await _launch_browser_context(pw, settings, headless=True)
                        try:
                            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                            for url in ("https://hh.ru/", "https://career.habr.com/"):
                                try:
                                    await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
                                    await page.wait_for_timeout(1200)
                                except Exception:
                                    pass
                        finally:
                            await ctx.close()
                    logger.info("Session keep-alive refreshed HH/Habr cookies")
                except Exception as exc:
                    logger.debug("Session keep-alive skipped: %r", exc)
        await asyncio.sleep(interval)


async def _email_tracker_loop(settings, db: JobDatabase, send_email_event) -> None:
    interval = max(5, settings.imap_check_interval_minutes) * 60
    while True:
        if settings.any_imap_enabled:
            try:
                events = await check_email_replies(settings, db)
                for ev in events:
                    await send_email_event(ev)
                if events:
                    logger.info("IMAP tracker processed %d employer email event(s)", len(events))
            except Exception as exc:
                logger.warning("Email tracker loop error: %r", exc)
        await asyncio.sleep(interval)


async def _cmd_run() -> int:
    settings = load_settings()
    if not settings.tg_bot_token or not settings.tg_owner_id:
        print("Заполни TG_BOT_TOKEN и TG_OWNER_ID в файле .env (см. README.md).")
        return 1

    profile = load_profile(settings.profile_path)
    db = JobDatabase(settings.db_path)
    db.init()

    bot, dp, runtime = create_bot_and_dispatcher(settings, profile, db)
    send_match = dp["send_match"]
    send_apply_event = dp["send_apply_event"]
    send_email_event = dp["send_email_event"]

    scheduler_task = asyncio.create_task(
        _scheduler_loop(settings, profile, db, runtime, send_match, send_apply_event)
    )
    email_task = asyncio.create_task(
        _email_tracker_loop(settings, db, send_email_event)
    )
    keepalive_task = asyncio.create_task(_session_keepalive_loop(settings, runtime))
    try:
        logger.info("Starting ML Job Radar bot (owner=%d)", settings.tg_owner_id)
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
        email_task.cancel()
        keepalive_task.cancel()
        await bot.session.close()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="ML Job Radar")
    parser.add_argument("--check-sources", action="store_true", help="Test HH, Habr & TG collectors")
    parser.add_argument("--once", action="store_true", help="Run a single scan cycle and print matches")
    parser.add_argument("--auth-tg", action="store_true", help="Authorize read-only Telethon session once")
    parser.add_argument("--login-hh", action="store_true", help="Open browser to sign in to hh.ru for auto-apply")
    parser.add_argument("--login-habr", action="store_true", help="Open browser to sign in to career.habr.com for auto-apply")
    args = parser.parse_args()

    if args.check_sources:
        code = asyncio.run(_cmd_check_sources())
    elif args.auth_tg:
        code = asyncio.run(_cmd_auth_tg())
    elif args.login_hh:
        code = asyncio.run(_cmd_login_hh())
    elif args.login_habr:
        code = asyncio.run(_cmd_login_habr())
    elif args.once:
        code = asyncio.run(_cmd_once())
    else:
        code = asyncio.run(_cmd_run())
    sys.exit(code)


if __name__ == "__main__":
    main()
