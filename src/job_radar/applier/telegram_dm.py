from __future__ import annotations

import logging

from job_radar.collectors.telegram_ch import _parse_telethon_proxy
from job_radar.config import Settings
from job_radar.models import ApplyOutcome, Vacancy

logger = logging.getLogger(__name__)


async def apply_telegram_dm(
    vacancy: Vacancy,
    username: str,
    cover_letter: str,
    settings: Settings,
) -> ApplyOutcome:
    """Safely send a personalized DM (+ optional PDF resume) to an HR user via Telethon."""
    clean_username = username.strip().lstrip("@")
    if not clean_username:
        return ApplyOutcome(status="needs_manual", reason="Пустой @username контакта")

    if not settings.telethon_enabled:
        return ApplyOutcome(
            status="needs_manual",
            reason="Telethon не подключён — напиши HR вручную или настрой TG_API_ID/TG_API_HASH + --auth-tg",
        )

    session_file = settings.tg_session_path.with_suffix(".session")
    if not session_file.exists():
        return ApplyOutcome(
            status="needs_manual",
            reason="Нет файла сессии Telethon — выполни один раз `uv run python -m job_radar.main --auth-tg`",
        )

    if settings.auto_apply_dry_run:
        return ApplyOutcome(status="dry_run", reason=f"DRY RUN: TG DM -> @{clean_username}")

    from telethon import TelegramClient
    from telethon.errors import FloodWaitError, PeerFloodError
    from telethon.tl.types import User

    proxy = _parse_telethon_proxy(settings.telegram_proxy)
    client = TelegramClient(
        str(settings.tg_session_path),
        int(settings.tg_api_id),  # type: ignore[arg-type]
        settings.tg_api_hash,
        proxy=proxy,
    )

    try:
        await client.connect()
        if not await client.is_user_authorized():
            return ApplyOutcome(
                status="captcha_or_auth",
                reason="Сессия Telethon не авторизована — выполни `uv run python -m job_radar.main --auth-tg`",
            )

        entity = await client.get_entity(clean_username)
        if not isinstance(entity, User):
            return ApplyOutcome(
                status="needs_manual",
                reason=f"@{clean_username} — не личный аккаунт (канал/группа), пропустил",
            )
        if getattr(entity, "bot", False):
            return ApplyOutcome(
                status="needs_manual",
                reason=f"@{clean_username} — бот, не HR",
            )
        if getattr(entity, "is_self", False):
            return ApplyOutcome(
                status="needs_manual",
                reason=f"@{clean_username} — твой собственный аккаунт",
            )
        if getattr(entity, "scam", False) or getattr(entity, "fake", False):
            return ApplyOutcome(
                status="needs_manual",
                reason=f"@{clean_username} помечен Telegram как scam/fake — пропустил",
            )

        text = (cover_letter or "").strip()
        if not text:
            text = f"Здравствуйте! Заинтересовала вакансия «{vacancy.title}». Буду рад пообщаться и выполнить тестовое."

        pdf_path = settings.resume_pdf_path
        if pdf_path and pdf_path.exists():
            if len(text) <= 1024:
                await client.send_file(entity, str(pdf_path), caption=text)
            else:
                await client.send_message(entity, text)
                await client.send_file(entity, str(pdf_path))
            return ApplyOutcome(status="applied", reason=f"Отправлено в TG @{clean_username} (+PDF)")

        await client.send_message(entity, text)
        return ApplyOutcome(status="applied", reason=f"Отправлено в TG @{clean_username}")
    except (PeerFloodError, FloodWaitError) as exc:
        logger.warning("Telegram flood protection triggered for @%s: %s", clean_username, exc)
        return ApplyOutcome(
            status="captcha_or_auth",
            reason=f"Telegram flood limit ({type(exc).__name__}) — автоотправка в ЛС остановлена",
        )
    except Exception as exc:
        logger.warning("TG DM failed for @%s: %s", clean_username, exc)
        return ApplyOutcome(status="needs_manual", reason=f"Не удалось написать @{clean_username}: {exc}")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
