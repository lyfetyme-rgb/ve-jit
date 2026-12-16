"""Stripe billing adapter, checkout/portal sessions and signed webhooks.

The platform never stores card data. Checkout and the customer portal are
hosted by Stripe; this module stores only customer/subscription identifiers and
plan state. Webhooks are signature-verified and idempotent on the Stripe event
ID.

Set ``BILLING_PROVIDER=none`` to run sales-assisted invoicing without Stripe.
Checkout/portal then return 503 rather than pretending to charge.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.business.errors import BusinessError
from app.business.models import BillingEvent, Subscription
from app.business.plans import (
    DEFAULT_EXISTING_TENANT_PLAN,
    Plan,
    get_plan,
    store_price_setting,
)
from app.config import settings
from app.console.models import ConsoleStore, ConsoleTenant

logger = logging.getLogger(__name__)

_STRIPE_STATUS_MAP = {
    "trialing": "TRIALING",
    "active": "ACTIVE",
    "past_due": "PAST_DUE",
    "canceled": "CANCELED",
    "unpaid": "CANCELED",
    "paused": "SUSPENDED",
    "incomplete": "INCOMPLETE",
    "incomplete_expired": "CANCELED",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def billing_configured() -> bool:
    return (
        (settings.BILLING_PROVIDER or "none").strip().lower() == "stripe"
        and bool(settings.STRIPE_SECRET_KEY)
    )


def _require_stripe() -> None:
    if not billing_configured():
        raise BusinessError(503, "Billing is not configured (set BILLING_PROVIDER=stripe and STRIPE_SECRET_KEY)")


def _stripe_request(method: str, path: str, *, data: dict | None = None) -> dict:
    _require_stripe()
    url = f"{settings.STRIPE_API_BASE.rstrip('/')}/{path.lstrip('/')}"
    try:
        response = httpx.request(
            method,
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {settings.STRIPE_SECRET_KEY}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=15.0,
        )
    except httpx.HTTPError as exc:
        raise BusinessError(502, f"Billing provider unavailable: {exc}") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400:
        message = body.get("error", {}).get("message") if isinstance(body, dict) else None
        raise BusinessError(502, message or f"Billing provider returned HTTP {response.status_code}")
    if not isinstance(body, dict):
        raise BusinessError(502, "Billing provider returned an unexpected response")
    return body


def _price_id(plan: Plan) -> str:
    value = str(getattr(settings, store_price_setting(plan), "") or "").strip()
    if not value:
        raise BusinessError(
            503,
            f"Stripe price for plan {plan.code!r} is not configured ({store_price_setting(plan)})",
        )
    return value


def get_or_create_subscription(
    db: Session,
    tenant_id: str,
    *,
    plan_code: str = DEFAULT_EXISTING_TENANT_PLAN,
    status: str = "ACTIVE",
) -> Subscription:
    row = db.query(Subscription).filter(Subscription.tenant_id == tenant_id).first()
    if row is not None:
        return row
    plan = get_plan(plan_code)
    stores = db.query(ConsoleStore).filter(ConsoleStore.tenant_id == tenant_id).count()
    row = Subscription(
        tenant_id=tenant_id,
        plan_code=plan.code,
        status=status,
        currency=plan.currency,
        quantity=max(1, stores),
        store_limit=plan.store_limit,
        base_price=plan.base_price,
        price_per_store=plan.price_per_store,
    )
    db.add(row)
    db.flush()
    return row


def create_stripe_customer(db: Session, tenant_id: str, billing_email: str | None) -> str:
    tenant = db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == tenant_id).first()
    if tenant is None:
        raise BusinessError(404, f"Tenant {tenant_id!r} not found")
    data = {
        "name": tenant.name,
        "metadata[tenant_id]": tenant_id,
    }
    if billing_email:
        data["email"] = billing_email
    customer = _stripe_request("POST", "customers", data=data)
    customer_id = str(customer.get("id") or "")
    if not customer_id:
        raise BusinessError(502, "Billing provider returned no customer id")
    return customer_id


def create_checkout_session(
    db: Session,
    *,
    tenant_id: str,
    plan_code: str,
    billing_email: str | None = None,
    success_url: str | None = None,
    cancel_url: str | None = None,
) -> dict:
    _require_stripe()
    tenant = db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == tenant_id).first()
    if tenant is None:
        raise BusinessError(404, f"Tenant {tenant_id!r} not found")
    plan = get_plan(plan_code)
    if not plan.public:
        raise BusinessError(422, "That plan is not available for checkout")

    stores = db.query(ConsoleStore).filter(ConsoleStore.tenant_id == tenant_id).count()
    if plan.billing_mode == "subscription" and stores > plan.store_limit:
        raise BusinessError(
            409,
            f"Plan {plan.code!r} supports {plan.store_limit} stores; tenant already has {stores}",
        )
    price = _price_id(plan)
    subscription = get_or_create_subscription(db, tenant_id, plan_code=plan.code, status="INCOMPLETE")
    email = (billing_email or subscription.billing_email or "").strip().lower() or None
    if not subscription.external_customer_id:
        subscription.external_customer_id = create_stripe_customer(db, tenant_id, email)
    if email:
        subscription.billing_email = email

    quantity = max(1, stores) if plan.billing_mode == "subscription" else 1
    stripe_mode = "subscription" if plan.billing_mode == "subscription" else "payment"
    base = (settings.PUBLIC_APP_URL or "http://localhost:8000").rstrip("/")
    success = success_url or f"{base}/console?billing=success"
    cancel = cancel_url or f"{base}/console?billing=cancelled"

    data: dict[str, Any] = {
        "mode": stripe_mode,
        "success_url": success,
        "cancel_url": cancel,
        "client_reference_id": tenant_id,
        "customer": subscription.external_customer_id,
        "line_items[0][price]": price,
        "line_items[0][quantity]": str(quantity),
        "metadata[tenant_id]": tenant_id,
        "metadata[plan_code]": plan.code,
        "allow_promotion_codes": "true",
    }
    if plan.billing_mode == "subscription":
        data["subscription_data[metadata][tenant_id]"] = tenant_id
        data["subscription_data[metadata][plan_code]"] = plan.code
        data["subscription_data[metadata][store_limit]"] = str(plan.store_limit)
    else:
        data["payment_intent_data[metadata][tenant_id]"] = tenant_id
        data["payment_intent_data[metadata][plan_code]"] = plan.code
    if settings.STRIPE_AUTOMATIC_TAX:
        data["automatic_tax[enabled]"] = "true"
        data["customer_update[address]"] = "auto"
        data["customer_update[name]"] = "auto"

    session = _stripe_request("POST", "checkout/sessions", data=data)
    db.commit()
    url = session.get("url")
    if not url:
        raise BusinessError(502, "Billing provider returned no checkout URL")
    return {
        "url": str(url),
        "session_id": session.get("id"),
        "plan_code": plan.code,
        "mode": stripe_mode,
        "billing_mode": plan.billing_mode,
        "quantity": quantity,
        "tenant_id": tenant_id,
    }


def create_portal_session(db: Session, *, tenant_id: str, return_url: str | None = None) -> dict:
    subscription = db.query(Subscription).filter(Subscription.tenant_id == tenant_id).first()
    if subscription is None or not subscription.external_customer_id:
        raise BusinessError(409, "This tenant has no billing customer yet")
    base = (settings.PUBLIC_APP_URL or "http://localhost:8000").rstrip("/")
    portal = _stripe_request(
        "POST",
        "billing_portal/sessions",
        data={
            "customer": subscription.external_customer_id,
            "return_url": return_url or f"{base}/console?billing=portal",
        },
    )
    url = portal.get("url")
    if not url:
        raise BusinessError(502, "Billing provider returned no portal URL")
    return {"url": str(url), "tenant_id": tenant_id}


def sync_subscription_quantity(db: Session, subscription: Subscription) -> str | None:
    """Best-effort quantity sync after a store is added. Returns an error or None."""
    if not subscription.external_subscription_id or not billing_configured():
        return None
    try:
        current = _stripe_request("GET", f"subscriptions/{subscription.external_subscription_id}")
        items = (current.get("items") or {}).get("data") or []
        item_id = items[0].get("id") if items else None
        if not item_id:
            raise BusinessError(502, "Subscription has no billing item to update")
        _stripe_request(
            "POST",
            f"subscriptions/{subscription.external_subscription_id}",
            data={
                "items[0][id]": str(item_id),
                "items[0][quantity]": str(max(1, int(subscription.quantity))),
                "proration_behavior": "create_prorations",
            },
        )
        return None
    except BusinessError as exc:
        logger.warning("Could not sync Stripe quantity for tenant %s: %s", subscription.tenant_id, exc.detail)
        return exc.detail
    except Exception as exc:  # noqa: BLE001 - store creation must not fail after commit
        logger.warning("Could not sync Stripe quantity for tenant %s: %s", subscription.tenant_id, exc)
        return str(exc)


def verify_stripe_signature(
    payload: bytes,
    signature_header: str | None,
    secret: str | None,
    tolerance_seconds: int | None = None,
) -> None:
    """Verify a Stripe-Signature header; raises BusinessError(400) on failure."""
    if not secret:
        raise BusinessError(503, "Stripe webhook secret is not configured")
    if not signature_header:
        raise BusinessError(400, "Missing Stripe-Signature header")
    parts = dict(
        part.strip().split("=", 1)
        for part in signature_header.split(",")
        if "=" in part
    )
    timestamp_raw = parts.get("t")
    signatures = [
        part.strip().split("=", 1)[1]
        for part in signature_header.split(",")
        if part.strip().startswith("v1=") and "=" in part
    ]
    if not timestamp_raw or not signatures:
        raise BusinessError(400, "Malformed Stripe-Signature header")
    try:
        timestamp = int(timestamp_raw)
    except ValueError as exc:
        raise BusinessError(400, "Malformed Stripe-Signature timestamp") from exc
    tolerance = (
        settings.STRIPE_WEBHOOK_TOLERANCE_SECONDS
        if tolerance_seconds is None
        else tolerance_seconds
    )
    if tolerance and abs(int(time.time()) - timestamp) > tolerance:
        raise BusinessError(400, "Stripe webhook timestamp is outside the tolerance window")
    signed = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise BusinessError(400, "Invalid Stripe webhook signature")


def _epoch(value: Any) -> datetime | None:
    try:
        if value is None:
            return None
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _find_subscription(db: Session, *, external_id: str | None, tenant_id: str | None) -> Subscription | None:
    if external_id:
        row = db.query(Subscription).filter(Subscription.external_subscription_id == external_id).first()
        if row is not None:
            return row
    if tenant_id:
        return db.query(Subscription).filter(Subscription.tenant_id == tenant_id).first()
    return None


def _apply_stripe_event(db: Session, event_type: str, obj: dict) -> str:
    metadata = obj.get("metadata") or {}
    tenant_id = str(metadata.get("tenant_id") or obj.get("client_reference_id") or "") or None
    plan_code = str(metadata.get("plan_code") or "") or None

    if event_type == "checkout.session.completed":
        if not tenant_id:
            logger.warning("checkout.session.completed missing tenant metadata; ignoring")
            return "IGNORED"
        tenant = db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == tenant_id).first()
        if tenant is None:
            logger.warning("checkout.session.completed for unknown tenant %s; ignoring", tenant_id)
            return "IGNORED"
        subscription = get_or_create_subscription(db, tenant_id, plan_code=plan_code or DEFAULT_EXISTING_TENANT_PLAN)
        plan = get_plan(plan_code or subscription.plan_code)
        stores = db.query(ConsoleStore).filter(ConsoleStore.tenant_id == tenant_id).count()
        _apply_plan_fields(
            subscription,
            plan,
            stores=stores if plan.billing_mode == "subscription" else None,
            preserve_store_limit=plan.billing_mode != "subscription",
        )
        subscription.status = "ACTIVE"
        details = obj.get("customer_details") or {}
        if details.get("email"):
            subscription.billing_email = str(details["email"]).strip().lower()
        if isinstance(obj.get("customer"), str):
            subscription.external_customer_id = obj["customer"]
        if isinstance(obj.get("subscription"), str):
            subscription.external_subscription_id = obj["subscription"]
        return "APPLIED"

    if event_type in {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "customer.subscription.paused",
        "customer.subscription.resumed",
    }:
        external_id = str(obj.get("id") or "") or None
        subscription = _find_subscription(db, external_id=external_id, tenant_id=tenant_id)
        if subscription is None:
            logger.warning("Subscription webhook %s for unknown subscription %s; ignoring", event_type, external_id)
            return "IGNORED"
        if external_id:
            subscription.external_subscription_id = external_id
        if isinstance(obj.get("customer"), str):
            subscription.external_customer_id = obj["customer"]
        if plan_code:
            _apply_plan_fields(subscription, get_plan(plan_code))
        items = (obj.get("items") or {}).get("data") or []
        quantity = items[0].get("quantity") if items else None
        if quantity is not None:
            subscription.quantity = max(1, int(quantity))
        subscription.current_period_end = _epoch(obj.get("current_period_end"))
        subscription.cancel_at_period_end = bool(obj.get("cancel_at_period_end"))
        stripe_status = str(obj.get("status") or "").lower()
        subscription.status = _STRIPE_STATUS_MAP.get(stripe_status, subscription.status)
        if event_type == "customer.subscription.deleted":
            subscription.status = "CANCELED"
        if event_type == "customer.subscription.paused":
            subscription.status = "SUSPENDED"
        if event_type == "customer.subscription.resumed":
            subscription.status = "ACTIVE"
        if subscription.status == "TRIALING" and subscription.trial_ends_at is None and subscription.current_period_end:
            subscription.trial_ends_at = subscription.current_period_end
        return "APPLIED"

    if event_type.startswith("invoice."):
        subscription_id = obj.get("subscription")
        if isinstance(subscription_id, dict):
            subscription_id = subscription_id.get("id")
        if not subscription_id:
            parent = obj.get("parent") or {}
            details = parent.get("subscription_details") or {}
            subscription_id = details.get("subscription")
        subscription = _find_subscription(db, external_id=str(subscription_id) if subscription_id else None, tenant_id=tenant_id)
        if subscription is None:
            logger.warning("Invoice webhook %s for unknown subscription; ignoring", event_type)
            return "IGNORED"
        if event_type == "invoice.paid":
            if subscription.status not in {"CANCELED", "SUSPENDED"}:
                subscription.status = "ACTIVE"
        elif event_type in {"invoice.payment_failed", "invoice.payment_action_required"}:
            if subscription.status not in {"CANCELED", "SUSPENDED"}:
                subscription.status = "PAST_DUE"
        else:
            return "IGNORED"
        return "APPLIED"

    return "IGNORED"


def process_stripe_event(db: Session, event: dict) -> dict:
    """Apply a verified Stripe event exactly once (retries safe)."""
    event_id = str(event.get("id") or "").strip()
    event_type = str(event.get("type") or "").strip()
    if not event_id or not event_type:
        raise BusinessError(400, "Stripe event is missing id or type")
    row = db.query(BillingEvent).filter(BillingEvent.event_id == event_id).first()
    if row is not None and row.status in {"PROCESSED", "IGNORED"}:
        return {"status": "duplicate", "event_id": event_id, "event_type": event_type}
    if row is None:
        row = BillingEvent(
            provider="stripe",
            event_id=event_id,
            event_type=event_type,
            status="PROCESSING",
            payload=json.dumps(event)[:100_000],
        )
        db.add(row)
    else:
        row.event_type = event_type
        row.status = "PROCESSING"
        row.error = None
        row.payload = json.dumps(event)[:100_000]
    db.commit()

    try:
        obj = (event.get("data") or {}).get("object") or {}
        outcome = _apply_stripe_event(db, event_type, obj if isinstance(obj, dict) else {})
        row = db.query(BillingEvent).filter(BillingEvent.event_id == event_id).first()
        row.status = "IGNORED" if outcome == "IGNORED" else "PROCESSED"
        row.processed_at = _utcnow()
        row.error = None
        db.commit()
        return {
            "status": "processed",
            "outcome": outcome,
            "event_id": event_id,
            "event_type": event_type,
        }
    except Exception as exc:
        db.rollback()
        row = db.query(BillingEvent).filter(BillingEvent.event_id == event_id).first()
        if row is not None:
            row.status = "FAILED"
            row.error = str(exc)[:1000]
            db.commit()
        raise


def subscription_to_dict(db: Session, tenant_id: str) -> dict:
    stores_used = db.query(ConsoleStore).filter(ConsoleStore.tenant_id == tenant_id).count()
    row = db.query(Subscription).filter(Subscription.tenant_id == tenant_id).first()
    if row is None:
        plan = get_plan(DEFAULT_EXISTING_TENANT_PLAN)
        return {
            "tenant_id": tenant_id,
            "plan_code": plan.code,
            "plan_name": plan.name,
            "billing_mode": plan.billing_mode,
            "status": "ACTIVE",
            "currency": plan.currency,
            "stores_used": stores_used,
            "quantity": max(1, stores_used),
            "store_limit": plan.store_limit,
            "base_price": plan.base_price,
            "price_per_store": plan.price_per_store,
            "monthly_estimate": 0.0,
            "implementation_fee": plan.implementation_fee,
            "trial_ends_at": None,
            "current_period_end": None,
            "cancel_at_period_end": False,
            "billing_email": None,
            "billing_configured": billing_configured(),
            "has_billing_customer": False,
        }
    plan = get_plan(row.plan_code)
    monthly = 0.0
    if plan.billing_mode == "subscription":
        monthly = round(
            float(row.price_per_store) * max(1, int(row.quantity or stores_used)), 2
        )
    return {
        "tenant_id": tenant_id,
        "plan_code": row.plan_code,
        "plan_name": plan.name,
        "billing_mode": plan.billing_mode,
        "status": row.status,
        "currency": row.currency,
        "stores_used": stores_used,
        "quantity": row.quantity,
        "store_limit": row.store_limit,
        "base_price": row.base_price,
        "price_per_store": row.price_per_store,
        "monthly_estimate": monthly,
        "implementation_fee": plan.implementation_fee,
        "trial_ends_at": _as_utc(row.trial_ends_at).isoformat() if row.trial_ends_at else None,
        "current_period_end": _as_utc(row.current_period_end).isoformat() if row.current_period_end else None,
        "cancel_at_period_end": bool(row.cancel_at_period_end),
        "billing_email": row.billing_email,
        "billing_configured": billing_configured(),
        "has_billing_customer": bool(row.external_customer_id),
    }


SUBSCRIPTION_STATUSES = (
    "TRIALING",
    "ACTIVE",
    "PAST_DUE",
    "CANCELED",
    "SUSPENDED",
    "INCOMPLETE",
)


def _apply_plan_fields(
    subscription: Subscription,
    plan: Plan,
    *,
    stores: int | None = None,
    preserve_store_limit: bool = False,
) -> None:
    subscription.plan_code = plan.code
    if preserve_store_limit and subscription.store_limit:
        # One-time purchases (audit/pilot) must not shrink an existing
        # tenant's operational store allowance.
        subscription.store_limit = max(int(subscription.store_limit), int(plan.store_limit))
    else:
        subscription.store_limit = plan.store_limit
    subscription.base_price = plan.base_price
    subscription.price_per_store = plan.price_per_store
    subscription.currency = plan.currency
    if stores is not None:
        subscription.quantity = max(1, stores)


def apply_plan_to_subscription(
    db: Session,
    tenant_id: str,
    plan_code: str,
    *,
    status: str | None = None,
    stores_count: int | None = None,
    cancel_at_period_end: bool | None = None,
) -> Subscription:
    """Assign a plan (manual/sales-assisted or after checkout) and persist it."""
    plan = get_plan(plan_code)
    stores = (
        db.query(ConsoleStore).filter(ConsoleStore.tenant_id == tenant_id).count()
        if stores_count is None
        else int(stores_count)
    )
    one_time = plan.billing_mode != "subscription"
    if not one_time and stores > plan.store_limit:
        raise BusinessError(
            409,
            f"Plan {plan.code!r} supports {plan.store_limit} stores; tenant has {stores}",
        )
    chosen_status = status
    if chosen_status is None:
        chosen_status = "TRIALING" if plan.trial_days > 0 and plan.code != "internal" else "ACTIVE"
    chosen_status = str(chosen_status).upper()
    if chosen_status not in SUBSCRIPTION_STATUSES:
        raise BusinessError(422, f"Status must be one of: {', '.join(SUBSCRIPTION_STATUSES)}")
    row = get_or_create_subscription(db, tenant_id, plan_code=plan.code, status=chosen_status)
    _apply_plan_fields(
        row,
        plan,
        stores=None if one_time else max(1, stores),
        preserve_store_limit=one_time,
    )
    row.status = chosen_status
    if cancel_at_period_end is not None:
        row.cancel_at_period_end = bool(cancel_at_period_end)
    now = _utcnow()
    if chosen_status == "TRIALING" and row.trial_ends_at is None:
        trial_days = plan.trial_days if plan.trial_days > 0 else 14
        row.trial_ends_at = now + timedelta(days=trial_days)
        row.current_period_end = row.trial_ends_at
    db.flush()
    return row
