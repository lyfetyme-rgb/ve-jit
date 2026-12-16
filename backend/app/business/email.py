"""Transactional email with a durable outbox.

Messages are stored before they are sent so an SMTP/API outage does not lose
an invite, password reset or audit-request notification. Providers are
configurable and vendor-neutral behind a tiny ``send`` interface.

Security: tokens live in message bodies; never log bodies or return them from
admin endpoints. Only the delivery status and metadata are exposed.
"""

from __future__ import annotations

import logging
import re
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Protocol

import httpx
from sqlalchemy.orm import Session

from app.business.errors import EmailNotConfigured
from app.business.models import EmailOutbox
from app.config import settings

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _clean_address(value: str) -> str:
    address = (value or "").strip()
    if not _EMAIL_RE.match(address):
        raise ValueError(f"Invalid email address: {address!r}")
    return address.lower()


class EmailSender(Protocol):
    name: str

    def send(self, *, to_email: str, subject: str, text_body: str, html_body: str | None) -> None:
        ...


class MemorySender:
    """Test/dev sender that records messages in-process and sends nothing."""

    name = "memory"

    def __init__(self) -> None:
        self.messages: list[dict] = []

    def send(self, *, to_email: str, subject: str, text_body: str, html_body: str | None) -> None:
        self.messages.append({
            "to": to_email,
            "subject": subject,
            "text": text_body,
            "html": html_body,
        })


class SMTPSender:
    name = "smtp"

    def send(self, *, to_email: str, subject: str, text_body: str, html_body: str | None) -> None:
        if not settings.SMTP_HOST:
            raise EmailNotConfigured("SMTP_HOST is not configured")
        message = EmailMessage()
        message["From"] = settings.EMAIL_FROM
        message["To"] = to_email
        message["Subject"] = subject
        message.set_content(text_body)
        if html_body:
            message.add_alternative(html_body, subtype="html")

        timeout = 10
        if settings.SMTP_USE_SSL:
            with smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=timeout) as smtp:
                if settings.SMTP_USERNAME:
                    smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                smtp.send_message(message)
            return

        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=timeout) as smtp:
            smtp.ehlo()
            if settings.SMTP_USE_TLS:
                smtp.starttls()
                smtp.ehlo()
            if settings.SMTP_USERNAME:
                smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            smtp.send_message(message)


class ResendSender:
    name = "resend"

    def send(self, *, to_email: str, subject: str, text_body: str, html_body: str | None) -> None:
        if not settings.RESEND_API_KEY:
            raise EmailNotConfigured("RESEND_API_KEY is not configured")
        payload: dict = {
            "from": settings.EMAIL_FROM,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
        }
        if html_body:
            payload["html"] = html_body
        response = httpx.post(
            "https://api.resend.com/emails",
            json=payload,
            headers={
                "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            timeout=10.0,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"Email provider rejected message ({response.status_code})")


MEMORY_SENDER = MemorySender()


def current_sender() -> EmailSender:
    provider = (settings.EMAIL_PROVIDER or "none").strip().lower()
    if provider == "none":
        raise EmailNotConfigured("EMAIL_PROVIDER is not configured")
    if provider == "smtp":
        return SMTPSender()
    if provider == "resend":
        return ResendSender()
    if provider == "memory":
        return MEMORY_SENDER
    raise EmailNotConfigured(f"Unsupported EMAIL_PROVIDER {provider!r}")


def queue_email(
    db: Session,
    *,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    kind: str = "transactional",
) -> EmailOutbox:
    """Persist an outbox row. Delivery is attempted separately (background task)."""
    address = _clean_address(to_email)
    clean_subject = (subject or "").replace("\r", " ").replace("\n", " ").strip()
    if not clean_subject:
        raise ValueError("Email subject is required")
    message = EmailOutbox(
        to_email=address,
        subject=clean_subject[:512],
        text_body=text_body,
        html_body=html_body,
        kind=kind,
        status="QUEUED",
    )
    db.add(message)
    db.flush()
    return message


def deliver_outbox_message(message_id: int, bind=None) -> str:
    """Attempt delivery for one outbox row and return its final status.

    Uses its own session because FastAPI background tasks run after the
    request-scoped session is closed. ``bind`` lets callers (and tests) target
    the engine associated with the request instead of the process default.
    """
    from sqlalchemy.orm import sessionmaker

    from app.db.database import SessionLocal

    factory = SessionLocal if bind is None else sessionmaker(
        autocommit=False, autoflush=False, bind=bind
    )
    db = factory()
    try:
        row = db.get(EmailOutbox, message_id)
        if row is None or row.status == "SENT":
            return row.status if row is not None else "MISSING"
        row.attempts = int(row.attempts or 0) + 1
        try:
            sender = current_sender()
            sender.send(
                to_email=row.to_email,
                subject=row.subject,
                text_body=row.text_body,
                html_body=row.html_body,
            )
            row.status = "SENT"
            row.sent_at = _utcnow()
            row.last_error = None
        except EmailNotConfigured as exc:
            row.status = "SKIPPED"
            row.last_error = str(exc)[:1000]
        except Exception as exc:  # noqa: BLE001 - delivery failures are persisted, not raised
            logger.warning("Email delivery failed for outbox id=%s: %s", message_id, exc)
            row.status = "FAILED"
            row.last_error = str(exc)[:1000]
        db.commit()
        return row.status
    finally:
        db.close()


def retry_outbox_message(db: Session, message_id: int) -> EmailOutbox | None:
    row = db.get(EmailOutbox, message_id)
    if row is None:
        return None
    if row.status in {"FAILED", "SKIPPED"}:
        row.status = "QUEUED"
        row.last_error = None
        db.commit()
    return row


def retry_failed_outbox(db: Session, limit: int = 20) -> list[int]:
    rows = (
        db.query(EmailOutbox)
        .filter(EmailOutbox.status.in_(("FAILED", "SKIPPED")))
        .order_by(EmailOutbox.created_at.asc())
        .limit(max(1, min(limit, 100)))
        .all()
    )
    ids = [row.id for row in rows]
    for row in rows:
        row.status = "QUEUED"
        row.last_error = None
    db.commit()
    return ids


def outbox_to_dict(row: EmailOutbox, include_body: bool = False) -> dict:
    data = {
        "id": row.id,
        "to_email": row.to_email,
        "subject": row.subject,
        "kind": row.kind,
        "status": row.status,
        "attempts": row.attempts,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "sent_at": row.sent_at.isoformat() if row.sent_at else None,
    }
    if include_body:
        data["text_body"] = row.text_body
    return data
