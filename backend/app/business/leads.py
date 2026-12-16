"""Audit-request intake and sales pipeline for the commercial control plane.

A lead is a public, consent-based request for a paid operations audit or pilot.
Leads are not tenant data; they live in the business database and are only
readable by platform sales/system roles. Submitting a lead queues a sales
notification and a plain acknowledgment through the transactional outbox.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.business.email import queue_email
from app.business.errors import BusinessError
from app.business.models import EmailOutbox, Lead
from app.config import settings

LEAD_STATUSES = ("NEW", "CONTACTED", "QUALIFIED", "WON", "LOST")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def lead_to_dict(lead: Lead) -> dict:
    return {
        "id": lead.id,
        "company": lead.company,
        "contact_name": lead.contact_name,
        "email": lead.email,
        "phone": lead.phone,
        "stores": lead.stores,
        "vertical": lead.vertical,
        "message": lead.message,
        "source": lead.source,
        "status": lead.status,
        "notes": lead.notes,
        "consent": bool(lead.consent),
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
        "updated_at": lead.updated_at.isoformat() if lead.updated_at else None,
    }


def create_lead(
    db: Session,
    *,
    company: str,
    contact_name: str,
    email: str,
    phone: str | None = None,
    stores: int = 1,
    vertical: str | None = None,
    message: str | None = None,
    consent: bool = False,
    source: str = "website",
) -> tuple[Lead, list[EmailOutbox]]:
    if not consent:
        raise BusinessError(422, "Consent to be contacted is required")
    clean_company = (company or "").strip()
    clean_name = (contact_name or "").strip()
    if not clean_company or len(clean_company) > 255:
        raise BusinessError(422, "Company name is required")
    if not clean_name or len(clean_name) > 255:
        raise BusinessError(422, "Contact name is required")
    normalized_email = (email or "").strip().lower()
    if "@" not in normalized_email or "." not in normalized_email.split("@")[-1] or " " in normalized_email:
        raise BusinessError(422, "A valid email address is required")
    if int(stores) < 1:
        raise BusinessError(422, "stores must be at least 1")

    lead = Lead(
        company=clean_company[:255],
        contact_name=clean_name[:255],
        email=normalized_email[:255],
        phone=(phone or "").strip()[:64] or None,
        stores=int(stores),
        vertical=(vertical or "").strip()[:64] or None,
        message=(message or "").strip() or None,
        source=(source or "website").strip()[:64] or "website",
        status="NEW",
        consent=True,
    )
    db.add(lead)
    db.flush()

    queued: list[EmailOutbox] = []

    # A misconfigured sales inbox must not lose a captured lead; the lead stays
    # in the database and can be worked from the platform API.
    if settings.SALES_EMAIL:
        try:
            queued.append(
                queue_email(
                    db,
                    to_email=settings.SALES_EMAIL,
                    subject=f"New VE-JIT audit request: {lead.company}",
                    text_body=(
                        f"Lead #{lead.id}\n"
                        f"Company: {lead.company}\n"
                        f"Contact: {lead.contact_name} <{lead.email}>\n"
                        f"Phone: {lead.phone or '-'}\n"
                        f"Stores: {lead.stores}\n"
                        f"Vertical: {lead.vertical or '-'}\n"
                        f"Message:\n{lead.message or '-'}\n"
                    ),
                    kind="lead_notification",
                )
            )
        except ValueError:
            pass

    try:
        queued.append(
            queue_email(
                db,
                to_email=lead.email,
                subject="We received your VE-JIT request",
                text_body=(
                    f"Hello {lead.contact_name},\n\n"
                    "Thank you for your interest in a VE-JIT operations audit. "
                    "We have received your request and will follow up shortly.\n\n"
                    f"Reference: lead #{lead.id}"
                ),
                kind="lead_acknowledgment",
            )
        )
    except ValueError:
        pass
    return lead, queued


def update_lead(
    db: Session,
    lead: Lead,
    *,
    status: str | None = None,
    notes: str | None = None,
) -> Lead:
    if status is not None:
        clean_status = str(status).strip().upper()
        if clean_status not in LEAD_STATUSES:
            raise BusinessError(422, f"Status must be one of: {', '.join(LEAD_STATUSES)}")
        lead.status = clean_status
    if notes is not None:
        lead.notes = notes[:5000] if notes else None
    db.flush()
    return lead


def list_leads(
    db: Session,
    *,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Lead]:
    query = db.query(Lead)
    if status:
        clean_status = status.strip().upper()
        if clean_status not in LEAD_STATUSES:
            raise BusinessError(422, f"Status must be one of: {', '.join(LEAD_STATUSES)}")
        query = query.filter(Lead.status == clean_status)
    return (
        query.order_by(Lead.id.desc())
        .offset(max(0, offset))
        .limit(max(1, min(limit, 500)))
        .all()
    )


def lead_counts(db: Session) -> dict[str, int]:
    counts = {status: 0 for status in LEAD_STATUSES}
    rows = db.query(Lead.status).all()
    for (status,) in rows:
        if status in counts:
            counts[status] += 1
    return counts
