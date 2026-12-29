from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage

from job_radar.config import ProfileConfig, Settings
from job_radar.models import ApplyOutcome, Vacancy

logger = logging.getLogger(__name__)


def _send_smtp_sync(
    host: str,
    port: int,
    user: str,
    password: str,
    msg: EmailMessage,
) -> None:
    with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


async def apply_email_vacancy(
    vacancy: Vacancy,
    target_email: str,
    cover_letter: str,
    settings: Settings,
    profile: ProfileConfig,
) -> ApplyOutcome:
    """Send an application email with optional PDF resume attachment via Yandex SMTP."""
    email_to = target_email.strip()
    if not email_to or "@" not in email_to:
        return ApplyOutcome(status="needs_manual", reason="Некорректный email работодателя")

    if not settings.imap_enabled:
        return ApplyOutcome(
            status="needs_manual",
            reason="Почта (IMAP_USER/IMAP_PASSWORD) не настроена — отправь письмо вручную",
            blocker_type="other",
            action_url=vacancy.url,
            manual_steps=[
                f"Отправить письмо вручную на {email_to}",
                "Прикрепить PDF-резюме и сопроводительное",
            ],
        )

    if settings.auto_apply_dry_run:
        return ApplyOutcome(status="dry_run", reason=f"DRY RUN: email -> {email_to}")

    msg = EmailMessage()
    msg["Subject"] = f"Отклик на вакансию: {vacancy.title} — {profile.candidate.name}"
    msg["From"] = settings.imap_user
    msg["To"] = email_to

    signature_parts = [profile.candidate.name]
    if profile.candidate.telegram:
        signature_parts.append(f"Telegram: {profile.candidate.telegram}")
    if profile.candidate.github:
        signature_parts.append(f"GitHub: {profile.candidate.github}")
    signature = "\n".join(signature_parts)

    body = (cover_letter or "").strip()
    if signature not in body:
        body = f"{body}\n\nС уважением,\n{signature}".strip()
    msg.set_content(body)

    pdf_attached = False
    pdf_path = settings.resume_pdf_path
    if pdf_path and pdf_path.exists():
        msg.add_attachment(
            pdf_path.read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=pdf_path.name,
        )
        pdf_attached = True

    try:
        await asyncio.to_thread(
            _send_smtp_sync,
            settings.smtp_host,
            settings.smtp_port,
            settings.imap_user,
            settings.imap_password,
            msg,
        )
        suffix = " (+PDF)" if pdf_attached else ""
        return ApplyOutcome(status="applied", reason=f"Отправлено на {email_to}{suffix}")
    except smtplib.SMTPAuthenticationError as exc:
        logger.warning("SMTP auth failed: %s", exc)
        return ApplyOutcome(status="captcha_or_auth", reason=f"Ошибка авторизации SMTP: {exc}")
    except Exception as exc:
        logger.warning("SMTP send failed for %s: %s", email_to, exc)
        return ApplyOutcome(
            status="needs_manual",
            reason=f"Ошибка отправки email ({email_to}): {exc}",
            blocker_type="other",
            action_url=vacancy.url,
            manual_steps=[
                f"Отправить письмо вручную на {email_to}",
                "Прикрепить PDF-резюме и сопроводительное",
            ],
        )


async def send_custom_email(
    target_email: str,
    subject: str,
    body: str,
    settings: Settings,
    profile: ProfileConfig,
    dry_run: bool = False,
) -> ApplyOutcome:
    """Send a personalized cold outreach email with optional PDF resume attachment via Yandex SMTP."""
    email_to = (target_email or "").strip()
    if not email_to or "@" not in email_to:
        return ApplyOutcome(status="needs_manual", reason="Некорректный email получателя")

    pdf_path = settings.resume_pdf_path
    pdf_name = pdf_path.name if pdf_path and pdf_path.exists() else "нет PDF"
    clean_subject = (subject or "").strip() or f"Стажировка / Junior ML — {profile.candidate.name}"

    if dry_run:
        return ApplyOutcome(
            status="dry_run",
            reason=f"DRY RUN: email -> {email_to} | subject={clean_subject!r} | pdf={pdf_name}",
        )

    if not settings.imap_enabled:
        return ApplyOutcome(
            status="needs_manual",
            reason="Почта (IMAP_USER/IMAP_PASSWORD) не настроена — отправь письмо вручную",
            blocker_type="other",
            manual_steps=[
                f"Отправить письмо вручную на {email_to}",
                "Прикрепить PDF-резюме и сопроводительное",
            ],
        )

    msg = EmailMessage()
    msg["Subject"] = clean_subject
    msg["From"] = settings.imap_user
    msg["To"] = email_to

    signature_parts = [profile.candidate.name]
    if profile.candidate.telegram:
        signature_parts.append(f"Telegram: {profile.candidate.telegram}")
    if profile.candidate.github:
        signature_parts.append(f"GitHub: {profile.candidate.github}")
    signature = "\n".join(signature_parts)

    clean_body = (body or "").strip()
    if profile.candidate.name not in clean_body or (
        profile.candidate.github and profile.candidate.github not in clean_body
    ):
        clean_body = f"{clean_body}\n\n{signature}".strip()
    msg.set_content(clean_body)

    pdf_attached = False
    if pdf_path and pdf_path.exists():
        msg.add_attachment(
            pdf_path.read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=pdf_path.name,
        )
        pdf_attached = True

    try:
        await asyncio.to_thread(
            _send_smtp_sync,
            settings.smtp_host,
            settings.smtp_port,
            settings.imap_user,
            settings.imap_password,
            msg,
        )
        suffix = " (+PDF)" if pdf_attached else ""
        return ApplyOutcome(status="applied", reason=f"Отправлено на {email_to}{suffix}")
    except smtplib.SMTPAuthenticationError as exc:
        logger.warning("SMTP auth failed: %s", exc)
        return ApplyOutcome(status="captcha_or_auth", reason=f"Ошибка авторизации SMTP: {exc}")
    except Exception as exc:
        logger.warning("SMTP send failed for %s: %s", email_to, exc)
        return ApplyOutcome(
            status="needs_manual",
            reason=f"Ошибка отправки email ({email_to}): {exc}",
            blocker_type="other",
            manual_steps=[
                f"Отправить письмо вручную на {email_to}",
                "Прикрепить PDF-резюме и сопроводительное",
            ],
        )
