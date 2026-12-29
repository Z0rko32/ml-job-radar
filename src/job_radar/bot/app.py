from __future__ import annotations

import asyncio
import html
import logging
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from job_radar.config import ProfileConfig, Settings
from job_radar.models import ApplyOutcome, EmailEvent, ScoredVacancy
from job_radar.pipeline.runner import run_scan_cycle
from job_radar.storage.db import JobDatabase
from job_radar.trackers.email_imap import check_email_replies

logger = logging.getLogger(__name__)


def _esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def format_vacancy_card(vacancy_id: int, scored: ScoredVacancy) -> str:
    v = scored.vacancy
    if scored.llm_used and scored.score is not None:
        badge = f"⭐ <b>{scored.score}/10</b>"
    else:
        badge = "⚠️ <b>Без LLM-оценки</b> (Ollama недоступна)"

    lines = [
        f"{badge} · <code>{_esc(v.source)}</code>",
        f"<b>{_esc(v.title)}</b>",
    ]
    meta_parts = [p for p in (v.company, v.location, v.salary) if p]
    if meta_parts:
        lines.append(" · ".join(_esc(p) for p in meta_parts))

    if scored.summary:
        lines.append("")
        for bullet in scored.summary[:4]:
            lines.append(f"• {_esc(bullet)}")

    if scored.scam_flags:
        lines.append("")
        lines.append("<b>🚨 ОСТОРОЖНО (проверь перед откликом):</b>")
        for flag in scored.scam_flags[:4]:
            lines.append(f"  — {_esc(flag)}")

    if v.description:
        snippet = v.description.strip().replace("\n\n", "\n")
        if len(snippet) > 450:
            snippet = snippet[:447].rstrip() + "..."
        lines.append("")
        lines.append(f"<i>{_esc(snippet)}</i>")

    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3947] + "..."
    return text


def _split_text_chunks(text: str, chunk_size: int = 3800) -> list[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    chunks: list[str] = []
    pos = 0
    total = len(clean)
    while pos < total:
        end = min(pos + chunk_size, total)
        if end < total:
            min_cut = pos + int(chunk_size * 0.7)
            cut = -1
            for sep in ("\n\n", "\n", ". ", " "):
                idx = clean.rfind(sep, min_cut, end)
                if idx != -1:
                    cut = idx + 1 if sep == ". " else idx
                    break
            if cut != -1:
                end = cut
        piece = clean[pos:end].strip()
        if piece:
            chunks.append(piece)
        pos = end
    return chunks


def format_email_event_alert(event: EmailEvent) -> str:
    badge_map = {
        "interview": "🎉 <b>Приглашение / Собеседование!</b>",
        "test_task": "🧪 <b>Тестовое задание от работодателя</b>",
        "reply": "📩 <b>Ответ работодателя по почте</b>",
        "rejection": "❌ <b>Отказ по отклику</b>",
    }
    badge = badge_map.get(event.category, "📩 <b>Событие по отклику</b>")
    lines = [badge]
    if event.matched_title or event.matched_company:
        meta = " · ".join(p for p in (event.matched_title, event.matched_company) if p)
        lines.append(f"Вакансия: <b>{_esc(meta)}</b>")
    if event.mailbox:
        lines.append(f"Ящик: <code>{_esc(event.mailbox)}</code>")
    lines.append(f"От: <code>{_esc(event.sender[:120])}</code>")
    lines.append(f"Тема: <b>{_esc(event.subject[:200])}</b>")

    is_truncated = bool(
        event.full_body and len(event.full_body) > len(event.snippet) + 20
    )
    footer = "\n\n<i>(письмо длинное — нажми «Показать целиком»)</i>" if is_truncated else ""
    header = "\n".join(lines)
    body_text = (event.snippet or "").strip()
    if body_text:
        budget = max(200, 3950 - len(header) - len(footer) - 12)
        if len(body_text) > budget:
            body_text = body_text[: budget - 3].rstrip() + "..."
            if not footer:
                footer = "\n\n<i>(письмо длинное — нажми «Показать целиком»)</i>"
        return f"{header}\n\n<i>{_esc(body_text)}</i>{footer}"[:3950]
    return f"{header}{footer}"[:3950]


def build_email_event_keyboard(event: EmailEvent) -> InlineKeyboardMarkup | None:
    if event.email_rowid is None:
        return None
    has_more = bool(
        (event.full_body and len(event.full_body) > len(event.snippet) + 20)
        or event.snippet.endswith("...")
    )
    if not has_more:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📄 Показать целиком",
                    callback_data=f"email:{event.email_rowid}",
                )
            ]
        ]
    )


def format_manual_apply_alert(
    vacancy_id: int, scored: ScoredVacancy, outcome: ApplyOutcome
) -> str:
    blocker_badges = {
        "captcha": "🧩 Капча",
        "auth": "🔑 Нужен вход",
        "external_site": "🌐 Внешний сайт",
        "test_task": "🧪 Тестовое задание",
        "extra_fields": "📝 Доп. поля анкеты",
        "file_upload": "📎 Загрузка файла",
        "phishing": "🚨 Антифишинг",
        "other": "✋ Ручной отклик",
    }
    badge = blocker_badges.get(outcome.blocker_type, "✋ Ручной отклик")
    v = scored.vacancy
    score_part = f" · ⭐ {scored.score}/10" if scored.score is not None else ""
    lines = [
        f"✋ <b>Нужен ручной отклик</b> · {badge}{score_part}",
        f"Вакансия: <b>{_esc(v.title)}</b>",
    ]
    if v.company:
        lines.append(f"Компания: {_esc(v.company)}")
    if outcome.reason:
        lines.append(f"Причина: {_esc(outcome.reason)}")
    steps = outcome.manual_steps or ["Открыть ссылку ниже и завершить отклик вручную"]
    lines.append("")
    lines.append("<b>Что сделать руками:</b>")
    for idx, step in enumerate(steps[:5], start=1):
        lines.append(f"{idx}. {_esc(step)}")
    return "\n".join(lines)[:3950]


def build_manual_apply_keyboard(
    vacancy_id: int, scored: ScoredVacancy, outcome: ApplyOutcome
) -> InlineKeyboardMarkup:
    v = scored.vacancy
    action_url = outcome.action_url or v.url
    top_row: list[InlineKeyboardButton] = []
    if action_url and action_url.startswith(("http://", "https://")):
        top_row.append(InlineKeyboardButton(text="🔗 Открыть форму/сайт", url=action_url))
    if (
        v.contact
        and v.contact.startswith(("http://", "https://"))
        and v.contact != action_url
    ):
        top_row.append(InlineKeyboardButton(text="💬 Написать HR", url=v.contact))

    rows: list[list[InlineKeyboardButton]] = []
    if top_row:
        rows.append(top_row)
    rows.append(
        [
            InlineKeyboardButton(text="📝 Письмо", callback_data=f"letter:{vacancy_id}"),
            InlineKeyboardButton(text="✅ Откликнулся", callback_data=f"apply:{vacancy_id}"),
            InlineKeyboardButton(text="❌ Скрыть", callback_data=f"skip:{vacancy_id}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def append_apply_status_to_card(card_html: str, status_line: str) -> str:
    """Append an auto-apply status block to an existing vacancy card within Telegram limits."""
    suffix = f"\n\n{status_line.strip()}"
    base = (card_html or "").rstrip()
    max_base = max(0, 3950 - len(suffix))
    if len(base) > max_base:
        base = base[: max(0, max_base - 3)].rstrip() + "..."
    return f"{base}{suffix}"[:3950]


def build_vacancy_keyboard(
    vacancy_id: int, url: str, contact: str = "", company: str = ""
) -> InlineKeyboardMarkup:
    top_row: list[InlineKeyboardButton] = []
    if url and url.startswith(("http://", "https://")):
        top_row.append(InlineKeyboardButton(text="🔗 Открыть вакансию", url=url))
    if contact and contact.startswith(("http://", "https://")) and contact != url:
        top_row.append(InlineKeyboardButton(text="💬 Написать HR", url=contact))

    rows: list[list[InlineKeyboardButton]] = []
    if top_row:
        rows.append(top_row)
    action_row = [
        InlineKeyboardButton(text="📝 Письмо", callback_data=f"letter:{vacancy_id}"),
        InlineKeyboardButton(text="✅ Откликнулся", callback_data=f"apply:{vacancy_id}"),
        InlineKeyboardButton(text="❌ Скрыть", callback_data=f"skip:{vacancy_id}"),
    ]
    rows.append(action_row)
    if company and company.strip():
        rows.append(
            [InlineKeyboardButton(text="🚫 Компания", callback_data=f"ban_co:{vacancy_id}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


class BotRuntimeState:
    def __init__(self, auto_apply_enabled: bool = False) -> None:
        self.paused: bool = False
        self.auto_apply_enabled: bool = auto_apply_enabled
        self.auto_apply_resume_at: float | None = None
        self.scan_lock = asyncio.Lock()
        self.sent_card_messages: dict[int, tuple[int, str]] = {}


def create_bot_and_dispatcher(
    settings: Settings,
    profile: ProfileConfig,
    db: JobDatabase,
    state: BotRuntimeState | None = None,
) -> tuple[Bot, Dispatcher, BotRuntimeState]:
    runtime = state or BotRuntimeState(auto_apply_enabled=settings.auto_apply_enabled)
    session = AiohttpSession(proxy=settings.telegram_proxy) if settings.telegram_proxy else None
    bot = Bot(
        token=settings.tg_bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    router = Router()

    def _is_owner(user_id: int | None) -> bool:
        return settings.tg_owner_id != 0 and user_id == settings.tg_owner_id

    async def _send_with_retry(
        text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> Message:
        last_exc: Exception | None = None
        for attempt, delay in enumerate((0, 2, 5), start=1):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await bot.send_message(
                    chat_id=settings.tg_owner_id,
                    text=text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                last_exc = exc
                logger.warning("Telegram send attempt %d/3 failed: %r", attempt, exc)
        assert last_exc is not None
        raise last_exc

    def _build_applied_keyboard(vacancy_id: int, url: str, contact: str = "") -> InlineKeyboardMarkup | None:
        kept_rows: list[list[InlineKeyboardButton]] = []
        top: list[InlineKeyboardButton] = []
        if url and url.startswith(("http://", "https://")):
            top.append(InlineKeyboardButton(text="🔗 Открыть вакансию", url=url))
        if contact and contact.startswith(("http://", "https://")) and contact != url:
            top.append(InlineKeyboardButton(text="💬 Написать HR", url=contact))
        if top:
            kept_rows.append(top)
        kept_rows.append(
            [InlineKeyboardButton(text="📝 Письмо (✅ Ждём ответа)", callback_data=f"letter:{vacancy_id}")]
        )
        return InlineKeyboardMarkup(inline_keyboard=kept_rows) if kept_rows else None

    async def send_match(vacancy_id: int, scored: ScoredVacancy) -> None:
        text = format_vacancy_card(vacancy_id, scored)
        kb = build_vacancy_keyboard(
            vacancy_id, scored.vacancy.url, scored.vacancy.contact, scored.vacancy.company
        )
        msg = await _send_with_retry(text, reply_markup=kb)
        if msg and getattr(msg, "message_id", None):
            runtime.sent_card_messages[vacancy_id] = (msg.message_id, text)
            if len(runtime.sent_card_messages) > 200:
                oldest = next(iter(runtime.sent_card_messages))
                runtime.sent_card_messages.pop(oldest, None)

    async def send_apply_event(vacancy_id: int, scored: ScoredVacancy, outcome: ApplyOutcome) -> None:
        title = _esc(scored.vacancy.title)
        used = db.count_auto_applied_today()
        limit = settings.auto_apply_daily_limit
        if outcome.status == "applied":
            status_line = (
                f"🚀 <b>Автоотклик отправлен ({used}/{limit} за сегодня)</b> · "
                f"<code>waiting_reply</code>"
            )
            saved = runtime.sent_card_messages.get(vacancy_id)
            if saved:
                msg_id, card_html = saved
                updated_text = append_apply_status_to_card(card_html, status_line)
                updated_kb = _build_applied_keyboard(
                    vacancy_id, scored.vacancy.url, scored.vacancy.contact
                )
                try:
                    await bot.edit_message_text(
                        chat_id=settings.tg_owner_id,
                        message_id=msg_id,
                        text=updated_text,
                        reply_markup=updated_kb,
                        disable_web_page_preview=True,
                    )
                    runtime.sent_card_messages[vacancy_id] = (msg_id, updated_text)
                    return
                except Exception as exc:
                    logger.debug("Could not edit card %d in-place: %r", vacancy_id, exc)
            msg = (
                f"🚀 <b>Автоотклик отправлен ({used}/{limit} за сегодня)</b>\n"
                f"Вакансия: <b>{title}</b>\n"
                f"Статус: <code>waiting_reply</code> (ждём ответа)"
            )
        elif outcome.status == "dry_run":
            status_line = f"🧪 <b>[DRY-RUN]</b> {_esc(outcome.reason)}"
            saved = runtime.sent_card_messages.get(vacancy_id)
            if saved:
                msg_id, card_html = saved
                updated_text = append_apply_status_to_card(card_html, status_line)
                try:
                    await bot.edit_message_text(
                        chat_id=settings.tg_owner_id,
                        message_id=msg_id,
                        text=updated_text,
                        reply_markup=build_vacancy_keyboard(
                            vacancy_id,
                            scored.vacancy.url,
                            scored.vacancy.contact,
                            scored.vacancy.company,
                        ),
                        disable_web_page_preview=True,
                    )
                    runtime.sent_card_messages[vacancy_id] = (msg_id, updated_text)
                    return
                except Exception as exc:
                    logger.debug("Could not edit dry-run card %d in-place: %r", vacancy_id, exc)
            msg = (
                f"🧪 <b>[DRY-RUN] Автоотклик проверен (без отправки)</b>\n"
                f"Вакансия: <b>{title}</b>\n"
                f"Детали: {_esc(outcome.reason)}"
            )
        elif outcome.status == "needs_manual":
            msg = format_manual_apply_alert(vacancy_id, scored, outcome)
            kb = build_manual_apply_keyboard(vacancy_id, scored, outcome)
            await _send_with_retry(msg, reply_markup=kb)
            return
        elif outcome.status == "captcha_or_auth":
            runtime.auto_apply_enabled = False
            runtime.auto_apply_resume_at = time.time() + 3600
            msg = (
                f"🛑 <b>Автоотклики на паузе на 60 мин</b>\n"
                f"Причина: {_esc(outcome.reason)}\n"
                f"Через час бот сам проверит сессию и попробует продолжить. "
                f"Если сессия истекла — обнови вход через <code>--login-hh</code> и нажми /auto_on."
            )
        else:
            return
        await _send_with_retry(msg)

    async def send_email_event(event: EmailEvent) -> None:
        if event.category == "rejection":
            # Quietly recorded in SQLite stats without noisy alert
            return
        await _send_with_retry(
            format_email_event_alert(event),
            reply_markup=build_email_event_keyboard(event),
        )

    @router.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        await message.answer(
            "<b>ML Job Radar запущен.</b>\n\n"
            "Команды:\n"
            "/scan — запустить поиск прямо сейчас\n"
            "/manual — очередь ручных откликов\n"
            "/blacklist — чёрный список компаний\n"
            "/check_mail — проверить ответы в почте сейчас\n"
            "/stats — воронка откликов и ответов\n"
            "/status — статус источников, автооткликов и почты\n"
            "/auto_on / /auto_off — вкл/выкл автоотклик на HH\n"
            "/pause / /resume — пауза автоскана"
        )

    @router.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        st = db.get_stats()
        waiting = st["waiting_reply"] + st["applied"]
        await message.answer(
            f"<b>Воронка ML Job Radar:</b>\n"
            f"• Всего в базе: {st['total']}\n"
            f"• Прислано тебе: {st['sent']}\n"
            f"• Ждём ответа (откликнулся): {waiting} (авто сегодня: {st['auto_applied_today']}/{settings.auto_apply_daily_limit})\n"
            f"• Нужен ручной отклик (тест/форма): {st['needs_manual']}\n"
            f"• 🎉 Приглашения: {st['interview']} · 🧪 Тестовые: {st['test_task']} · 📩 Ответы: {st['replied']}\n"
            f"• Отказы работодателей: {st['rejected_by_employer']}\n"
            f"• Скрыто: {st['skipped']} · Отсеяно фильтром: {st['rejected']}"
        )

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        tg_mode = (
            f"Telethon ({len(profile.telegram_channels)} каналов)"
            if settings.telethon_enabled
            else f"веб-лента t.me/s ({len(profile.telegram_channels)} каналов)"
        )
        used = db.count_auto_applied_today()
        auto_mode = (
            f"▶️ ВКЛ ({'DRY-RUN' if settings.auto_apply_dry_run else 'БОЕВОЙ'}, ≥{settings.auto_apply_min_score}/10, сегодня {used}/{settings.auto_apply_daily_limit})"
            if runtime.auto_apply_enabled
            else "⏸ ВЫКЛ (/auto_on)"
        )
        imap_mode = (
            f"▶️ ВКЛ ({_esc(settings.imap_user)}, раз в {settings.imap_check_interval_minutes} мин)"
            if settings.imap_enabled
            else "⏸ ВЫКЛ (нет IMAP_USER/IMAP_PASSWORD в .env)"
        )
        if settings.gmail_imap_enabled:
            gmail_mode = f"▶️ ВКЛ ({_esc(settings.gmail_imap_user)})"
        elif settings.gmail_oauth_enabled:
            gmail_mode = "▶️ ВКЛ (OAuth read-only)"
        else:
            gmail_mode = "⏸ ВЫКЛ (опционально: GMAIL_IMAP_* / GMAIL_OAUTH_TOKEN_PATH)"
        quiet_label = (
            f"{_esc(settings.quiet_hours)} (UTC+{settings.quiet_hours_tz_offset}, кроме HR, BigTech и ≥8/10)"
            if settings.quiet_hours.strip()
            else "выкл"
        )
        bl_count = len(db.get_blacklisted_company_norms())
        await message.answer(
            f"<b>Статус:</b> {'⏸ На паузе' if runtime.paused else '▶️ Активен'}\n"
            f"• Интервал: каждые {settings.scan_interval_minutes} мин\n"
            f"• Порог показа: ≥ {settings.min_score}/10\n"
            f"• Тихие часы: {quiet_label}\n"
            f"• Чёрный список компаний: {bl_count} (/blacklist)\n"
            f"• LLM: <code>{_esc(settings.llm_model)}</code>\n"
            f"• HH.ru + Habr RSS: вкл\n"
            f"• Telegram-каналы: {tg_mode}\n"
            f"• Автоотклик HH: {auto_mode}\n"
            f"• Почта Яндекс (IMAP): {imap_mode}\n"
            f"• Почта Gmail (IMAP): {gmail_mode}"
        )

    @router.message(Command("auto_on"))
    async def cmd_auto_on(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        runtime.auto_apply_enabled = True
        runtime.auto_apply_resume_at = None
        mode = "DRY-RUN (без финальной отправки)" if settings.auto_apply_dry_run else "БОЕВОЙ"
        await message.answer(
            f"▶️ Автоотклик на HH включён ({mode}, порог ≥ {settings.auto_apply_min_score}/10, лимит {settings.auto_apply_daily_limit}/день)."
        )

    @router.message(Command("auto_off"))
    async def cmd_auto_off(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        runtime.auto_apply_enabled = False
        await message.answer("⏸ Автоотклик на HH выключен. Карточки продолжат приходить как обычно.")

    @router.message(Command("check_mail"))
    async def cmd_check_mail(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        if not settings.any_imap_enabled:
            await message.answer(
                "Почта не настроена: добавь <code>IMAP_USER</code>/<code>IMAP_PASSWORD</code> "
                "или <code>GMAIL_IMAP_USER</code>/<code>GMAIL_IMAP_PASSWORD</code> в <code>.env</code>."
            )
            return
        await message.answer("📬 Проверяю почту (read-only)...")
        events = await check_email_replies(settings, db)
        for ev in events:
            await send_email_event(ev)
        await message.answer(f"✅ Проверка почты завершена. Новых событий по вакансиям: {len(events)}.")

    @router.message(Command("manual"))
    async def cmd_manual(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        rows = db.get_needs_manual_vacancies(limit=10)
        if not rows:
            await message.answer("✅ Очередь ручных откликов пуста.")
            return
        await message.answer(f"✋ <b>Очередь ручных откликов ({len(rows)}):</b>")
        for row in rows:
            score_str = f"⭐ {row['score']}/10" if row.get("score") is not None else "без оценки"
            company = f" · {_esc(row['company'])}" if row.get("company") else ""
            reason = row.get("employer_reply_snippet") or "Требуется ручной отклик"
            card = (
                f"<b>{_esc(row['title'])}</b>{company} ({score_str})\n"
                f"Причина: {_esc(reason[:400])}"
            )
            kb = build_vacancy_keyboard(int(row["id"]), row.get("url", ""), row.get("contact", ""), row.get("company", ""))
            await message.answer(card, reply_markup=kb, disable_web_page_preview=True)

    @router.message(Command("blacklist"))
    async def cmd_blacklist(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        raw_text = (message.text or "").strip()
        parts = raw_text.split(maxsplit=2)
        if len(parts) >= 2 and parts[1].lower() == "clear":
            removed = db.clear_blacklisted_companies()
            await message.answer(f"🗑 Чёрный список очищен (удалено: {removed}).")
            return
        if len(parts) >= 3 and parts[1].lower() == "remove":
            target = parts[2].strip()
            if db.remove_blacklisted_company(target):
                await message.answer(f"✅ Компания «{_esc(target)}» удалена из чёрного списка.")
            else:
                await message.answer(f"Компания «{_esc(target)}» не найдена в чёрном списке.")
            return

        companies = db.get_blacklisted_companies()
        if not companies:
            await message.answer("🚫 Чёрный список компаний пуст.")
            return
        lines = [f"🚫 <b>Чёрный список компаний ({len(companies)}):</b>"]
        for idx, item in enumerate(companies[:40], start=1):
            lines.append(f"{idx}. {_esc(item['company_display'])}")
        lines.append("\nУбрать одну: <code>/blacklist remove Название</code>")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🗑 Очистить ЧС", callback_data="bl_clear")]
            ]
        )
        await message.answer("\n".join(lines), reply_markup=kb)

    @router.callback_query(F.data == "bl_clear")
    async def cb_blacklist_clear(callback: CallbackQuery) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer()
            return
        removed = db.clear_blacklisted_companies()
        await callback.message.edit_text(f"🗑 Чёрный список очищен (удалено: {removed}).")
        await callback.answer("ЧС очищен")

    @router.callback_query(F.data.startswith("ban_co:"))
    async def cb_ban_company(callback: CallbackQuery) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer()
            return
        vid = int(callback.data.split(":", 1)[1])
        row = db.get_vacancy(vid)
        company = (row.get("company") or "").strip() if row else ""
        if not company:
            await callback.answer("У этой вакансии не указана компания", show_alert=True)
            return
        db.add_blacklisted_company(company)
        db.update_status(vid, "skipped")
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.answer(f"🚫 Компания «{company[:40]}» в чёрном списке", show_alert=True)

    @router.message(Command("pause"))
    async def cmd_pause(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        runtime.paused = True
        await message.answer("⏸ Автосканирование на паузе. Вернуть: /resume")

    @router.message(Command("resume"))
    async def cmd_resume(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        runtime.paused = False
        await message.answer("▶️ Автосканирование возобновлено.")

    @router.message(Command("scan"))
    async def cmd_scan(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        if runtime.scan_lock.locked():
            await message.answer("⏳ Скан уже идёт, подожди немного.")
            return
        await message.answer("🔍 Запускаю поиск по источникам...")
        async with runtime.scan_lock:
            stats = await run_scan_cycle(
                settings,
                profile,
                db,
                on_match=send_match,
                auto_apply_allowed=runtime.auto_apply_enabled,
                on_apply_event=send_apply_event,
            )
        err_line = f"\n⚠️ Ошибки: {_esc('; '.join(stats.errors))}" if stats.errors else ""
        auto_line = (
            f" · Автоотклик: {stats.auto_applied} · Ручной: {stats.needs_manual}"
            if (stats.auto_applied or stats.needs_manual)
            else ""
        )
        await message.answer(
            f"✅ Скан завершён:\n"
            f"Собрано: {stats.collected} · Новых: {stats.new} · "
            f"Прошли фильтр: {stats.prefiltered} · Прислано: {stats.sent}{auto_line}{err_line}"
        )

    @router.callback_query(F.data.startswith("email:"))
    async def cb_email_full(callback: CallbackQuery) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer()
            return
        try:
            email_rowid = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный ID письма", show_alert=True)
            return
        row = db.get_processed_email_by_rowid(email_rowid)
        body_text = (row.get("body_text") or "").strip() if row else ""
        if not row or not body_text:
            await callback.answer("Полный текст письма не найден", show_alert=True)
            return
        chunks = _split_text_chunks(body_text, chunk_size=3700)
        subject = (row.get("subject") or "")[:200]
        for idx, chunk in enumerate(chunks):
            prefix = f"📄 <b>{_esc(subject)}</b>\n\n" if idx == 0 else ""
            await callback.message.answer(f"{prefix}{_esc(chunk)}", disable_web_page_preview=True)
        await callback.answer("Письмо показано целиком")

    @router.callback_query(F.data.startswith("letter:"))
    async def cb_letter(callback: CallbackQuery) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer()
            return
        vid = int(callback.data.split(":", 1)[1])
        row = db.get_vacancy(vid)
        if not row or not row.get("cover_letter"):
            await callback.answer("Письмо не найдено", show_alert=True)
            return
        await callback.message.answer(f"<code>{_esc(row['cover_letter'][:3900])}</code>")
        await callback.answer("Письмо отправлено — тапни, чтобы скопировать")

    @router.callback_query(F.data.startswith("apply:"))
    async def cb_apply(callback: CallbackQuery) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer()
            return
        vid = int(callback.data.split(":", 1)[1])
        db.mark_applied(vid, mode="manual", status="waiting_reply")
        row = db.get_vacancy(vid)
        kept_rows: list[list[InlineKeyboardButton]] = []
        if row:
            top: list[InlineKeyboardButton] = []
            if row.get("url", "").startswith(("http://", "https://")):
                top.append(InlineKeyboardButton(text="🔗 Открыть вакансию", url=row["url"]))
            if row.get("contact", "").startswith(("http://", "https://")) and row["contact"] != row.get("url"):
                top.append(InlineKeyboardButton(text="💬 Написать HR", url=row["contact"]))
            if top:
                kept_rows.append(top)
            kept_rows.append(
                [InlineKeyboardButton(text="📝 Письмо (✅ Ждём ответа)", callback_data=f"letter:{vid}")]
            )
        kb = InlineKeyboardMarkup(inline_keyboard=kept_rows) if kept_rows else None
        await callback.message.edit_reply_markup(reply_markup=kb)
        await callback.answer("✅ Статус: откликнулся / ждём ответа!")

    @router.callback_query(F.data.startswith("skip:"))
    async def cb_skip(callback: CallbackQuery) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer()
            return
        vid = int(callback.data.split(":", 1)[1])
        db.update_status(vid, "skipped")
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.answer("❌ Скрыто")

    dp.include_router(router)
    dp["send_match"] = send_match
    dp["send_apply_event"] = send_apply_event
    dp["send_email_event"] = send_email_event
    return bot, dp, runtime
