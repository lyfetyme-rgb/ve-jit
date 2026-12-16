"""Persistence for the commercial control plane.

These tables support the business around the three planes: inbound audit
requests, tenant subscriptions, persistent tenant users/invites, password
resets, and the transactional email outbox. They do not move or mutate
operational inventory data.
"""

from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text
from sqlalchemy.sql import func

from app.db.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Lead(Base):
    """Inbound audit / pilot request from the public website."""

    __tablename__ = "business_leads"

    id = Column(Integer, primary_key=True, index=True)
    company = Column(String(255), nullable=False)
    contact_name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False, index=True)
    phone = Column(String(64), nullable=True)
    stores = Column(Integer, nullable=False, default=1)
    vertical = Column(String(64), nullable=True)
    message = Column(Text, nullable=True)
    source = Column(String(64), nullable=False, default="website")
    status = Column(String(32), nullable=False, default="NEW", index=True)  # NEW|CONTACTED|QUALIFIED|WON|LOST
    notes = Column(Text, nullable=True)
    consent = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Subscription(Base):
    """Plan and billing state for one tenant."""

    __tablename__ = "business_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(String(64), unique=True, nullable=False, index=True)
    plan_code = Column(String(32), nullable=False, default="internal")
    status = Column(String(32), nullable=False, default="ACTIVE", index=True)
    # TRIALING | ACTIVE | PAST_DUE | CANCELED | SUSPENDED | INCOMPLETE
    billing_email = Column(String(255), nullable=True)
    currency = Column(String(8), nullable=False, default="USD")
    quantity = Column(Integer, nullable=False, default=1)  # stores billed
    store_limit = Column(Integer, nullable=False, default=1)
    base_price = Column(Float, nullable=False, default=0.0)
    price_per_store = Column(Float, nullable=False, default=0.0)
    external_customer_id = Column(String(128), nullable=True, index=True)
    external_subscription_id = Column(String(128), nullable=True, index=True)
    trial_ends_at = Column(DateTime(timezone=True), nullable=True)
    current_period_end = Column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BillingEvent(Base):
    """Idempotency log for provider webhooks."""

    __tablename__ = "business_billing_events"

    id = Column(Integer, primary_key=True, index=True)
    provider = Column(String(32), nullable=False, default="stripe")
    event_id = Column(String(128), unique=True, nullable=False, index=True)
    event_type = Column(String(128), nullable=True)
    status = Column(String(32), nullable=False, default="PROCESSING")  # PROCESSING|PROCESSED|FAILED|IGNORED
    payload = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)


class BusinessUser(Base):
    """Persistent tenant user. Email is the login identifier."""

    __tablename__ = "business_users"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    role = Column(String(64), nullable=False)
    password_hash = Column(String(512), nullable=True)
    status = Column(String(32), nullable=False, default="INVITED", index=True)  # INVITED|ACTIVE|SUSPENDED|DISABLED
    stores = Column(Text, nullable=True)  # JSON array of store IDs
    token_version = Column(Integer, nullable=False, default=1, server_default="1")
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class UserInvite(Base):
    """Single-use invite token. Only the SHA-256 hash is stored."""

    __tablename__ = "business_user_invites"

    id = Column(Integer, primary_key=True, index=True)
    token_hash = Column(String(128), unique=True, nullable=False, index=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    role = Column(String(64), nullable=False)
    stores = Column(Text, nullable=True)  # JSON array
    invited_by = Column(String(255), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PasswordReset(Base):
    """Single-use password reset token (hashed at rest)."""

    __tablename__ = "business_password_resets"

    id = Column(Integer, primary_key=True, index=True)
    token_hash = Column(String(128), unique=True, nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class EmailOutbox(Base):
    """Reliable transactional email queue.

    Messages are persisted before delivery is attempted. Bodies live in the
    database only long enough for operators to inspect/retry failures; they
    are never returned by the public API.
    """

    __tablename__ = "business_email_outbox"

    id = Column(Integer, primary_key=True, index=True)
    to_email = Column(String(255), nullable=False, index=True)
    subject = Column(String(512), nullable=False)
    text_body = Column(Text, nullable=False)
    html_body = Column(Text, nullable=True)
    kind = Column(String(64), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="QUEUED", index=True)  # QUEUED|SENT|FAILED|SKIPPED
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    sent_at = Column(DateTime(timezone=True), nullable=True)
