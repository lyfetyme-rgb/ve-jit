"""Commercial control plane API: leads, onboarding, users, billing and exports.

Three routers:

- ``public_router``: pricing catalog and public audit-request intake (no auth).
- ``webhook_router``: signature-verified Stripe webhook (no bearer auth).
- ``router`` / ``platform_router``: tenant-admin and platform-admin operations
  protected by the normal verified bearer-token dependency in ``main.py``.

Tenant admins are confined to tenants in their token by ``require_tenant``.
Only platform permissions can cross tenant boundaries.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.business.billing import (
    create_checkout_session,
    create_portal_session,
    process_stripe_event,
    subscription_to_dict,
    sync_subscription_quantity,
    verify_stripe_signature,
)
from app.business.email import deliver_outbox_message, outbox_to_dict, retry_outbox_message
from app.business.errors import BusinessError
from app.business.leads import (
    create_lead,
    lead_counts,
    lead_to_dict,
    list_leads,
    update_lead,
)
from app.business.models import BillingEvent, EmailOutbox, Lead, UserInvite
from app.business.plans import public_plans
from app.business.tenants import (
    add_store,
    create_tenant,
    export_tenant_data,
    get_tenant,
    offboard_tenant,
    tenant_summary,
    update_subscription,
)
from app.business.users import (
    TENANT_ROLES,
    delete_pending_invite,
    invite_to_dict,
    invite_user,
    list_platform_outbox,
    list_tenant_users,
    pending_invites_for_tenant,
    resend_invite,
    update_business_user,
    user_to_dict,
)
from app.config import settings
from app.db.database import get_db
from app.security.principal import (
    PLATFORM_PERMISSION,
    Principal,
    get_current_principal,
    require_tenant,
)

public_router = APIRouter(prefix="/api/v1/public", tags=["public-business"])
webhook_router = APIRouter(prefix="/api/v1/billing", tags=["billing-webhook"])
router = APIRouter(prefix="/api/v1/business", tags=["business"])
platform_router = APIRouter(prefix="/api/v1/platform", tags=["platform"])


# ------------------------------------------------------------------ schemas


class LeadIn(BaseModel):
    company: str = Field(..., min_length=1, max_length=255)
    contact_name: str = Field(..., min_length=1, max_length=255)
    email: str = Field(..., min_length=3, max_length=255)
    phone: Optional[str] = Field(None, max_length=64)
    stores: int = Field(1, ge=1, le=100000)
    vertical: Optional[str] = Field(None, max_length=64)
    message: Optional[str] = Field(None, max_length=5000)
    consent: bool = False


class LeadUpdateIn(BaseModel):
    status: Optional[str] = None
    notes: Optional[str] = Field(None, max_length=5000)


class StoreIn(BaseModel):
    store_id: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    location: Optional[str] = Field(None, max_length=128)
    architecture: str = Field("amd64", min_length=1, max_length=16)
    channel: str = Field("store", min_length=1, max_length=32)


class TenantCreateIn(BaseModel):
    tenant_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    vertical: str = Field(..., min_length=1, max_length=64)
    description: Optional[str] = Field(None, max_length=512)
    sku_prefix: Optional[str] = Field(None, max_length=16)
    plan_code: str = Field("starter", min_length=1, max_length=32)
    stores: list[StoreIn] = Field(default_factory=list)
    admin_email: Optional[str] = Field(None, max_length=255)
    admin_name: Optional[str] = Field(None, max_length=255)


class InviteCreateIn(BaseModel):
    tenant_id: Optional[str] = None
    email: str = Field(..., min_length=3, max_length=255)
    name: str = Field(..., min_length=1, max_length=255)
    role: str = Field(..., min_length=1, max_length=64)
    stores: Optional[list[str]] = None


class UserUpdateIn(BaseModel):
    tenant_id: Optional[str] = None
    role: Optional[str] = None
    stores: Optional[list[str]] = None
    status: Optional[str] = None


class CheckoutIn(BaseModel):
    tenant_id: Optional[str] = None
    plan_code: str = Field(..., min_length=1, max_length=32)
    billing_email: Optional[str] = Field(None, max_length=255)


class PortalIn(BaseModel):
    tenant_id: Optional[str] = None


class SubscriptionUpdateIn(BaseModel):
    plan_code: Optional[str] = Field(None, max_length=32)
    status: Optional[str] = Field(None, max_length=32)
    cancel_at_period_end: Optional[bool] = None


class OffboardIn(BaseModel):
    confirm_tenant_id: str
    purge: bool = True


# ------------------------------------------------------------------ helpers


def _require_any(*permissions: str):
    def dependency(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not any(principal.has(permission) for permission in permissions):
            missing = ", ".join(permissions)
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient role: requires one of {missing}",
            )
        return principal

    return dependency


def _resolve_tenant_id(principal: Principal, requested: Optional[str]) -> str:
    """Derive/validate the target tenant for tenant-scoped business routes."""
    if principal.has(PLATFORM_PERMISSION) or principal.has("platform:billing"):
        if not requested:
            raise HTTPException(status_code=400, detail="tenant_id is required")
        return str(requested).strip()
    if requested:
        return require_tenant(principal, str(requested).strip())
    if len(principal.tenants) == 1:
        return next(iter(principal.tenants))
    raise HTTPException(
        status_code=400,
        detail="tenant_id is required for this account",
    )


def _deliver_messages(background_tasks: BackgroundTasks, db: Session, ids: list[int]) -> None:
    if not ids:
        return
    bind = db.get_bind()
    for message_id in ids:
        background_tasks.add_task(deliver_outbox_message, message_id, bind)


def _store_json(store) -> dict[str, Any]:
    return {
        "store_id": store.store_id,
        "tenant_id": store.tenant_id,
        "name": store.name,
        "location": store.location,
        "architecture": store.architecture,
        "channel": store.channel,
    }


def _export_response(data: dict[str, Any], tenant_id: str) -> JSONResponse:
    return JSONResponse(
        content=data,
        headers={
            "Content-Disposition": f'attachment; filename="{tenant_id}-export.json"',
        },
    )


# ----------------------------------------------------------- public routes


@public_router.get("/plans")
def get_plans() -> dict[str, Any]:
    return {"plans": public_plans()}


@public_router.post("/audit-requests", status_code=201)
def submit_audit_request(
    payload: LeadIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    lead, queued = create_lead(
        db,
        company=payload.company,
        contact_name=payload.contact_name,
        email=payload.email,
        phone=payload.phone,
        stores=payload.stores,
        vertical=payload.vertical,
        message=payload.message,
        consent=payload.consent,
    )
    db.commit()
    db.refresh(lead)
    _deliver_messages(background_tasks, db, [row.id for row in queued])
    return {
        "id": lead.id,
        "status": lead.status,
        "message": "Thanks - your audit request was received. We'll be in touch shortly.",
    }


# ---------------------------------------------------------- billing webhook


@webhook_router.post("/stripe/webhook")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    payload = await request.body()
    verify_stripe_signature(
        payload,
        request.headers.get("stripe-signature"),
        settings.STRIPE_WEBHOOK_SECRET,
    )
    try:
        event = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook JSON payload") from exc
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")
    result = process_stripe_event(db, event)
    return {"received": True, **result}


# ------------------------------------------------------ tenant admin routes


@router.get("/subscription")
def current_subscription(
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*", "platform:billing")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, tenant_id)
    get_tenant(db, tid)
    return subscription_to_dict(db, tid)


@router.post("/subscription/checkout")
def subscription_checkout(
    payload: CheckoutIn,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*", "platform:billing")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, payload.tenant_id)
    get_tenant(db, tid)
    return create_checkout_session(
        db,
        tenant_id=tid,
        plan_code=payload.plan_code,
        billing_email=payload.billing_email,
    )


@router.post("/subscription/portal")
def subscription_portal(
    payload: PortalIn,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*", "platform:billing")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, payload.tenant_id)
    get_tenant(db, tid)
    return create_portal_session(db, tenant_id=tid)


@router.get("/users")
def list_users(
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, tenant_id)
    get_tenant(db, tid)
    users = list_tenant_users(db, tid)
    invites = pending_invites_for_tenant(db, tid)
    return {
        "tenant_id": tid,
        "users": [user_to_dict(user) for user in users],
        "pending_invites": [invite_to_dict(invite) for invite in invites],
    }


@router.post("/users/invites", status_code=201)
def create_invite(
    payload: InviteCreateIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, payload.tenant_id)
    get_tenant(db, tid)
    invite, outbox = invite_user(
        db,
        tenant_id=tid,
        email=payload.email,
        name=payload.name,
        role=payload.role,
        stores=payload.stores,
        invited_by=principal.subject,
    )
    db.commit()
    db.refresh(invite)
    _deliver_messages(background_tasks, db, [outbox.id])
    return {**invite_to_dict(invite), "email_id": outbox.id}


@router.post("/users/invites/{invite_id}/resend")
def resend_user_invite(
    invite_id: int,
    background_tasks: BackgroundTasks,
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, tenant_id)
    get_tenant(db, tid)
    invite = (
        db.query(UserInvite)
        .filter(UserInvite.id == invite_id, UserInvite.tenant_id == tid)
        .first()
    )
    if invite is None:
        raise HTTPException(status_code=404, detail="Invitation not found")
    invite, outbox = resend_invite(db, invite, invited_by=principal.subject)
    db.commit()
    db.refresh(invite)
    _deliver_messages(background_tasks, db, [outbox.id])
    return {**invite_to_dict(invite), "email_id": outbox.id}


@router.delete("/users/invites/{invite_id}")
def delete_user_invite(
    invite_id: int,
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, tenant_id)
    get_tenant(db, tid)
    invite = (
        db.query(UserInvite)
        .filter(UserInvite.id == invite_id, UserInvite.tenant_id == tid)
        .first()
    )
    if invite is None:
        raise HTTPException(status_code=404, detail="Invitation not found")
    delete_pending_invite(db, invite)
    db.commit()
    return {"deleted": True, "id": invite_id}


@router.patch("/users/{user_id}")
def patch_user(
    user_id: int,
    payload: UserUpdateIn,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, payload.tenant_id)
    get_tenant(db, tid)
    from app.business.models import BusinessUser

    user = (
        db.query(BusinessUser)
        .filter(BusinessUser.id == user_id, BusinessUser.tenant_id == tid)
        .first()
    )
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    update_business_user(
        db,
        user,
        role=payload.role,
        stores=payload.stores,
        status=payload.status,
    )
    db.commit()
    db.refresh(user)
    return user_to_dict(user)


@router.post("/stores", status_code=201)
def create_business_store(
    payload: StoreIn,
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> dict[str, Any]:
    tid = _resolve_tenant_id(principal, tenant_id)
    store, subscription = add_store(db, tid, payload.model_dump())
    db.commit()
    db.refresh(store)
    warning = sync_subscription_quantity(db, subscription)
    return {
        "store": _store_json(store),
        "subscription": subscription_to_dict(db, tid),
        "billing_sync_warning": warning,
    }


@router.get("/export")
def export_business_tenant(
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("admin:*")),
) -> Response:
    tid = _resolve_tenant_id(principal, tenant_id)
    data = export_tenant_data(db, tid)
    return _export_response(data, tid)


# -------------------------------------------------------- platform routes


@platform_router.get("/leads")
def platform_leads(
    status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:leads")),
) -> dict[str, Any]:
    rows = list_leads(db, status=status, limit=limit, offset=offset)
    return {
        "leads": [lead_to_dict(row) for row in rows],
        "counts": lead_counts(db),
    }


@platform_router.patch("/leads/{lead_id}")
def platform_update_lead(
    lead_id: int,
    payload: LeadUpdateIn,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:leads")),
) -> dict[str, Any]:
    lead = db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    update_lead(db, lead, status=payload.status, notes=payload.notes)
    db.commit()
    db.refresh(lead)
    return lead_to_dict(lead)


@platform_router.get("/tenants")
def platform_tenants(
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    from app.console.models import ConsoleTenant

    rows = db.query(ConsoleTenant).order_by(ConsoleTenant.id.asc()).all()
    return {"tenants": [tenant_summary(db, row) for row in rows]}


@platform_router.post("/tenants", status_code=201)
def platform_create_tenant(
    payload: TenantCreateIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    tenant, _subscription, stores = create_tenant(
        db,
        tenant_id=payload.tenant_id,
        name=payload.name,
        vertical=payload.vertical,
        description=payload.description,
        sku_prefix=payload.sku_prefix,
        plan_code=payload.plan_code,
        stores=[store.model_dump() for store in payload.stores],
    )
    admin_invite_data = None
    outbox_ids: list[int] = []
    if payload.admin_email:
        if not payload.admin_name:
            raise BusinessError(422, "admin_name is required when admin_email is provided")
        invite, outbox = invite_user(
            db,
            tenant_id=tenant.tenant_id,
            email=payload.admin_email,
            name=payload.admin_name,
            role="tenant_admin",
            stores=None,
            invited_by=principal.subject,
        )
        admin_invite_data = {**invite_to_dict(invite), "email_id": outbox.id}
        outbox_ids.append(outbox.id)
    db.commit()
    db.refresh(tenant)
    _deliver_messages(background_tasks, db, outbox_ids)
    summary = tenant_summary(db, tenant)
    summary["stores"] = [_store_json(store) for store in stores]
    return {"tenant": summary, "admin_invite": admin_invite_data}


@platform_router.get("/tenants/{tenant_id}")
def platform_tenant_detail(
    tenant_id: str,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    tenant = get_tenant(db, tenant_id)
    summary = tenant_summary(db, tenant)
    summary["users"] = [
        user_to_dict(user) for user in list_tenant_users(db, tenant_id)
    ]
    summary["pending_invites"] = [
        invite_to_dict(invite) for invite in pending_invites_for_tenant(db, tenant_id)
    ]
    return summary


@platform_router.post("/tenants/{tenant_id}/stores", status_code=201)
def platform_add_store(
    tenant_id: str,
    payload: StoreIn,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    store, subscription = add_store(db, tenant_id, payload.model_dump())
    db.commit()
    db.refresh(store)
    warning = sync_subscription_quantity(db, subscription)
    return {
        "store": _store_json(store),
        "subscription": subscription_to_dict(db, tenant_id),
        "billing_sync_warning": warning,
    }


@platform_router.patch("/tenants/{tenant_id}/subscription")
def platform_update_tenant_subscription(
    tenant_id: str,
    payload: SubscriptionUpdateIn,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin", "platform:billing")),
) -> dict[str, Any]:
    get_tenant(db, tenant_id)
    update_subscription(
        db,
        tenant_id,
        plan_code=payload.plan_code,
        status=payload.status,
        cancel_at_period_end=payload.cancel_at_period_end,
    )
    db.commit()
    return subscription_to_dict(db, tenant_id)


@platform_router.get("/tenants/{tenant_id}/export")
def platform_export_tenant(
    tenant_id: str,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> Response:
    return _export_response(export_tenant_data(db, tenant_id), tenant_id)


@platform_router.post("/tenants/{tenant_id}/offboard")
def platform_offboard_tenant(
    tenant_id: str,
    payload: OffboardIn,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    if not payload.purge:
        raise BusinessError(422, "Offboarding currently requires purge=true")
    if payload.confirm_tenant_id.strip() != tenant_id:
        raise BusinessError(422, "confirm_tenant_id must exactly match the tenant_id path")
    result = offboard_tenant(db, tenant_id)
    db.commit()
    return {"status": "offboarded", **result}


@platform_router.get("/email-outbox")
def platform_email_outbox(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    rows: list[EmailOutbox] = list_platform_outbox(db, limit=limit)
    return {"messages": [outbox_to_dict(row) for row in rows]}


@platform_router.post("/email-outbox/{message_id}/retry")
def platform_retry_email(
    message_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:admin")),
) -> dict[str, Any]:
    row = db.get(EmailOutbox, message_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Outbox message not found")
    if row.status not in {"FAILED", "SKIPPED"}:
        raise HTTPException(
            status_code=409,
            detail=f"Only FAILED or SKIPPED messages can be retried (current: {row.status})",
        )
    updated = retry_outbox_message(db, message_id)
    _deliver_messages(background_tasks, db, [updated.id])
    return {"queued": True, "id": updated.id}


@platform_router.get("/billing/events")
def platform_billing_events(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _principal: Principal = Depends(_require_any("platform:billing")),
) -> dict[str, Any]:
    rows = (
        db.query(BillingEvent)
        .order_by(BillingEvent.id.desc())
        .limit(max(1, min(limit, 500)))
        .all()
    )
    return {
        "events": [
            {
                "id": row.id,
                "provider": row.provider,
                "event_id": row.event_id,
                "event_type": row.event_type,
                "status": row.status,
                "error": row.error,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "processed_at": row.processed_at.isoformat() if row.processed_at else None,
            }
            for row in rows
        ]
    }
