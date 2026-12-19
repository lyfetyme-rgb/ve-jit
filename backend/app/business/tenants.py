"""Tenant provisioning, store limits, export and offboarding.

Commercial onboarding creates a tenant registry row, its stores and a plan
subscription in one transaction. Store creation enforces the plan limit and
syncs the billed store count (Stripe when configured, local records always).
Exports contain tenant data only and never password hashes, invite/reset token
hashes or outbox bodies. Offboarding is an explicit platform-admin purge.

Append-only audit records (inventory ledger, waste records, edge events and
vendor messages) are deliberately retained during offboarding: they are
protected by database triggers and exist to prove what happened. Everything
mutable or PII-bearing (tenant config, stores, users, invites, resets, outbox,
subscriptions, lots, recommendations, orders, cloud projections) is removed.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.business.billing import (
    apply_plan_to_subscription,
    get_or_create_subscription,
    subscription_to_dict,
)
from app.business.errors import BusinessError
from app.business.models import (
    BusinessUser,
    EmailOutbox,
    PasswordReset,
    Subscription,
    UserInvite,
)
from app.business.plans import get_plan
from app.business.users import invite_to_dict, user_to_dict
from app.cloud.models import (
    CloudIngestedEvent,
    CloudReconciliationQuarantine,
    CloudStoreInventory,
    CloudStoreWatermark,
)
from app.console.models import ConsoleStore, ConsoleTenant
from app.db.models import InventoryItem
from app.edge.models import EdgeEvent, EdgeOutbox, EdgePolicyBundle
from app.integrations.models import EdgeIncident
from app.planes.models import (
    CommerceOrder,
    CommerceOrderLine,
    InventoryLedgerEntry,
    InventoryLot,
    LotMovement,
    ProductPrice,
    PurchaseOrder,
    PurchaseOrderLine,
    Recommendation,
    ShelfLifeRule,
    TransferOrder,
    VendorMessage,
    WasteRecord,
)

TENANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
STORE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
SKU_PREFIX_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,15}$")
ARCHITECTURES = ("amd64", "arm64")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_tenant(db: Session, tenant_id: str) -> ConsoleTenant:
    tenant = db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == tenant_id).first()
    if tenant is None:
        raise BusinessError(404, f"Tenant {tenant_id!r} not found")
    return tenant


def _normalize_sku_prefix(tenant_id: str, raw: str | None) -> str:
    if raw is not None and str(raw).strip():
        prefix = str(raw).strip().upper()
    else:
        base = re.sub(r"[^A-Z0-9]+", "-", tenant_id.upper()).strip("-") or "T"
        prefix = base[:15].rstrip("-") + "-"
    if not SKU_PREFIX_RE.match(prefix):
        raise BusinessError(
            422,
            "sku_prefix must start with a letter/digit and use 1-16 uppercase letters, digits, '-' or '_'",
        )
    return prefix


def _validate_store_payload(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    store_id = str(payload.get("store_id") or "").strip()
    if not STORE_ID_RE.match(store_id):
        raise BusinessError(
            422,
            "store_id must be 2-64 characters of letters, digits, '-' or '_'",
        )
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 128:
        raise BusinessError(422, "Store name is required (1-128 characters)")
    architecture = str(payload.get("architecture") or "amd64").strip().lower()
    if architecture not in ARCHITECTURES:
        raise BusinessError(422, f"architecture must be one of: {', '.join(ARCHITECTURES)}")
    channel = str(payload.get("channel") or "store").strip()
    if not channel or len(channel) > 32:
        raise BusinessError(422, "channel is required (1-32 characters)")
    location = payload.get("location")
    location_value = str(location).strip() if location is not None else None
    if location_value is not None and len(location_value) > 128:
        raise BusinessError(422, "location must be at most 128 characters")
    existing = db.query(ConsoleStore).filter(ConsoleStore.store_id == store_id).first()
    if existing is not None:
        raise BusinessError(409, f"Store {store_id!r} already exists")
    return {
        "store_id": store_id,
        "name": name,
        "location": location_value or None,
        "architecture": architecture,
        "channel": channel,
    }


def create_tenant(
    db: Session,
    *,
    tenant_id: str,
    name: str,
    vertical: str,
    description: str | None = None,
    sku_prefix: str | None = None,
    plan_code: str = "starter",
    stores: list[dict[str, Any]] | None = None,
) -> tuple[ConsoleTenant, Subscription, list[ConsoleStore]]:
    clean_tenant_id = (tenant_id or "").strip().lower()
    if not TENANT_ID_RE.match(clean_tenant_id):
        raise BusinessError(
            422,
            "tenant_id must be 1-64 lowercase letters, digits, '-' or '_' and start with a letter/digit",
        )
    if db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == clean_tenant_id).first():
        raise BusinessError(409, f"Tenant {clean_tenant_id!r} already exists")
    clean_name = (name or "").strip()
    if not clean_name or len(clean_name) > 128:
        raise BusinessError(422, "Tenant name is required (1-128 characters)")
    clean_vertical = (vertical or "").strip().lower()
    if not clean_vertical or len(clean_vertical) > 64:
        raise BusinessError(422, "vertical is required (1-64 characters)")
    clean_description = (description or "").strip() or None
    if clean_description is not None and len(clean_description) > 512:
        raise BusinessError(422, "description must be at most 512 characters")
    prefix = _normalize_sku_prefix(clean_tenant_id, sku_prefix)
    plan = get_plan((plan_code or "").strip().lower())

    store_payloads = list(stores or [])
    if len(store_payloads) > plan.store_limit:
        raise BusinessError(
            409,
            f"Plan {plan.code!r} allows at most {plan.store_limit} stores; {len(store_payloads)} requested",
        )
    validated_stores: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for payload in store_payloads:
        clean = _validate_store_payload(db, payload)
        if clean["store_id"] in seen_ids:
            raise BusinessError(422, f"Duplicate store_id {clean['store_id']!r} in request")
        seen_ids.add(clean["store_id"])
        validated_stores.append(clean)

    tenant = ConsoleTenant(
        tenant_id=clean_tenant_id,
        name=clean_name,
        vertical=clean_vertical,
        description=clean_description,
        sku_prefix=prefix,
    )
    db.add(tenant)
    db.flush()

    created_stores: list[ConsoleStore] = []
    for payload in validated_stores:
        store = ConsoleStore(tenant_id=clean_tenant_id, **payload)
        db.add(store)
        created_stores.append(store)
    db.flush()

    subscription = apply_plan_to_subscription(
        db,
        clean_tenant_id,
        plan.code,
        stores_count=len(created_stores),
    )
    return tenant, subscription, created_stores


def add_store(
    db: Session,
    tenant_id: str,
    payload: dict[str, Any],
) -> tuple[ConsoleStore, Subscription]:
    get_tenant(db, tenant_id)
    subscription = get_or_create_subscription(db, tenant_id)
    plan = get_plan(subscription.plan_code)
    count = db.query(ConsoleStore).filter(ConsoleStore.tenant_id == tenant_id).count()
    limit = int(subscription.store_limit or plan.store_limit)
    if count >= limit:
        raise BusinessError(
            409,
            f"Plan {plan.code!r} allows at most {limit} stores; upgrade to add more",
        )
    clean = _validate_store_payload(db, payload)
    store = ConsoleStore(tenant_id=tenant_id, **clean)
    db.add(store)
    db.flush()
    subscription.quantity = max(1, count + 1)
    db.flush()
    return store, subscription


def update_subscription(
    db: Session,
    tenant_id: str,
    *,
    plan_code: str | None = None,
    status: str | None = None,
    cancel_at_period_end: bool | None = None,
) -> Subscription:
    get_tenant(db, tenant_id)
    row = get_or_create_subscription(db, tenant_id)
    chosen_plan = (plan_code or row.plan_code).strip().lower()
    chosen_status = status.upper() if status is not None else row.status
    return apply_plan_to_subscription(
        db,
        tenant_id,
        chosen_plan,
        status=chosen_status,
        cancel_at_period_end=cancel_at_period_end,
    )


def tenant_summary(db: Session, tenant: ConsoleTenant) -> dict:
    stores = (
        db.query(ConsoleStore)
        .filter(ConsoleStore.tenant_id == tenant.tenant_id)
        .order_by(ConsoleStore.id.asc())
        .all()
    )
    users = (
        db.query(BusinessUser)
        .filter(BusinessUser.tenant_id == tenant.tenant_id)
        .count()
    )
    return {
        "tenant_id": tenant.tenant_id,
        "name": tenant.name,
        "vertical": tenant.vertical,
        "description": tenant.description,
        "sku_prefix": tenant.sku_prefix,
        "store_count": len(stores),
        "user_count": users,
        "stores": [
            {
                "store_id": s.store_id,
                "name": s.name,
                "location": s.location,
                "architecture": s.architecture,
                "channel": s.channel,
            }
            for s in stores
        ],
        "subscription": subscription_to_dict(db, tenant.tenant_id),
    }


# ------------------------------------------------------------------ export


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _row_dict(obj: Any, *, exclude: set[str] | None = None) -> dict:
    excluded = exclude or set()
    return {
        column.name: _json_value(getattr(obj, column.name))
        for column in obj.__table__.columns
        if column.name not in excluded
    }


def _like_prefix(prefix: str) -> tuple[str, str]:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%", "\\"


def _sku_rows(db: Session, model: Any, prefix: str) -> list[Any]:
    pattern, escape = _like_prefix(prefix)
    return (
        db.query(model)
        .filter(model.sku.like(pattern, escape=escape))
        .order_by(model.id.asc())
        .all()
    )


def _store_rows(db: Session, model: Any, store_ids: list[str]) -> list[Any]:
    if not store_ids:
        return []
    return (
        db.query(model)
        .filter(model.store_id.in_(store_ids))
        .order_by(model.id.asc())
        .all()
    )


def export_tenant_data(db: Session, tenant_id: str) -> dict:
    tenant = get_tenant(db, tenant_id)
    prefix = tenant.sku_prefix or (tenant_id.upper() + "-")
    stores = (
        db.query(ConsoleStore)
        .filter(ConsoleStore.tenant_id == tenant_id)
        .order_by(ConsoleStore.id.asc())
        .all()
    )
    store_ids = [store.store_id for store in stores]
    users = (
        db.query(BusinessUser)
        .filter(BusinessUser.tenant_id == tenant_id)
        .order_by(BusinessUser.id.asc())
        .all()
    )
    invites = (
        db.query(UserInvite)
        .filter(UserInvite.tenant_id == tenant_id)
        .order_by(UserInvite.id.asc())
        .all()
    )
    orders = _store_rows(db, CommerceOrder, store_ids)
    order_ids = [row.id for row in orders]
    order_lines = (
        db.query(CommerceOrderLine)
        .filter(CommerceOrderLine.order_id.in_(order_ids))
        .order_by(CommerceOrderLine.id.asc())
        .all()
        if order_ids
        else []
    )
    purchase_orders = _store_rows(db, PurchaseOrder, store_ids)
    po_ids = [row.id for row in purchase_orders]
    po_lines = (
        db.query(PurchaseOrderLine)
        .filter(PurchaseOrderLine.po_id.in_(po_ids))
        .order_by(PurchaseOrderLine.id.asc())
        .all()
        if po_ids
        else []
    )
    pattern, escape = _like_prefix(prefix)
    price_query = db.query(ProductPrice)
    if store_ids:
        price_query = price_query.filter(
            or_(ProductPrice.store_id.in_(store_ids), ProductPrice.sku.like(pattern, escape=escape))
        )
    else:
        price_query = price_query.filter(ProductPrice.sku.like(pattern, escape=escape))
    prices = price_query.order_by(ProductPrice.id.asc()).all()

    def tenant_rows(model: Any) -> list[Any]:
        rows = (
            db.query(model)
            .filter(model.tenant_id == tenant_id)
            .order_by(model.id.asc())
            .all()
        )
        return rows

    return {
        "exported_at": utcnow().isoformat(),
        "tenant": _row_dict(tenant),
        "stores": [_row_dict(row) for row in stores],
        "subscription": subscription_to_dict(db, tenant_id),
        "users": [user_to_dict(row) for row in users],
        "invites": [invite_to_dict(row) for row in invites],
        "inventory_items": [_row_dict(row) for row in _sku_rows(db, InventoryItem, prefix)],
        "product_prices": [_row_dict(row) for row in prices],
        "shelf_life_rules": [_row_dict(row) for row in tenant_rows(ShelfLifeRule)],
        "inventory_lots": [_row_dict(row) for row in tenant_rows(InventoryLot)],
        "lot_movements": [_row_dict(row) for row in tenant_rows(LotMovement)],
        "waste_records": [_row_dict(row) for row in _store_rows(db, WasteRecord, store_ids)],
        "recommendations": [_row_dict(row) for row in tenant_rows(Recommendation)],
        "commerce_orders": [_row_dict(row) for row in orders],
        "commerce_order_lines": [_row_dict(row) for row in order_lines],
        "inventory_ledger": [_row_dict(row) for row in _store_rows(db, InventoryLedgerEntry, store_ids)],
        "purchase_orders": [_row_dict(row) for row in purchase_orders],
        "purchase_order_lines": [_row_dict(row) for row in po_lines],
        "transfer_orders": [
            _row_dict(row)
            for row in db.query(TransferOrder)
            .filter(or_(TransferOrder.from_store.in_(store_ids), TransferOrder.to_store.in_(store_ids)))
            .order_by(TransferOrder.id.asc())
            .all()
        ]
        if store_ids
        else [],
        "edge_events": [_row_dict(row) for row in tenant_rows(EdgeEvent)],
        "edge_policy_bundles": [_row_dict(row) for row in tenant_rows(EdgePolicyBundle)],
        "cloud_store_watermarks": [_row_dict(row) for row in tenant_rows(CloudStoreWatermark)],
        "cloud_ingested_events": [_row_dict(row) for row in tenant_rows(CloudIngestedEvent)],
        "cloud_reconciliation_quarantine": [
            _row_dict(row) for row in tenant_rows(CloudReconciliationQuarantine)
        ],
        "cloud_store_inventory": [_row_dict(row) for row in tenant_rows(CloudStoreInventory)],
        "int_edge_incidents": [_row_dict(row) for row in tenant_rows(EdgeIncident)],
    }


# --------------------------------------------------------------- offboard


def _delete_ids(db: Session, model: Any, column: Any, ids: list[Any]) -> int:
    if not ids:
        return 0
    return (
        db.query(model)
        .filter(column.in_(list(ids)))
        .delete(synchronize_session=False)
    )


def offboard_tenant(db: Session, tenant_id: str) -> dict:
    """Permanently remove a tenant's mutable data and user PII.

    Append-only audit tables (inventory_ledger, waste_records, edge_events,
    vendor_messages) and platform billing webhook logs are retained as
    accounting/audit records; everything else tenant-owned is removed. Callers
    must commit.
    """
    tenant = get_tenant(db, tenant_id)
    stores = (
        db.query(ConsoleStore)
        .filter(ConsoleStore.tenant_id == tenant_id)
        .order_by(ConsoleStore.id.asc())
        .all()
    )
    store_ids = [store.store_id for store in stores]
    prefix = tenant.sku_prefix or (tenant_id.upper() + "-")
    pattern, escape = _like_prefix(prefix)
    deleted: dict[str, int] = {}

    order_ids = [
        row[0]
        for row in db.query(CommerceOrder.id).filter(CommerceOrder.store_id.in_(store_ids)).all()
    ] if store_ids else []
    deleted["commerce_order_lines"] = _delete_ids(
        db, CommerceOrderLine, CommerceOrderLine.order_id, order_ids
    )
    deleted["commerce_orders"] = _delete_ids(db, CommerceOrder, CommerceOrder.id, order_ids)

    purchase_orders = (
        db.query(PurchaseOrder).filter(PurchaseOrder.store_id.in_(store_ids)).all()
        if store_ids
        else []
    )
    po_ids = [po.id for po in purchase_orders]
    po_numbers = [po.po_number for po in purchase_orders]
    deleted["purchase_order_lines"] = _delete_ids(
        db, PurchaseOrderLine, PurchaseOrderLine.po_id, po_ids
    )
    deleted["purchase_orders"] = _delete_ids(db, PurchaseOrder, PurchaseOrder.id, po_ids)

    if store_ids:
        deleted["transfer_orders"] = (
            db.query(TransferOrder)
            .filter(
                or_(
                    TransferOrder.from_store.in_(store_ids),
                    TransferOrder.to_store.in_(store_ids),
                )
            )
            .delete(synchronize_session=False)
        )
    else:
        deleted["transfer_orders"] = 0

    # Append-only audit records stay: they are protected by DB triggers and
    # retained to prove what happened. Only mutable / PII-bearing rows go.
    retained = {
        "waste_records": (
            db.query(WasteRecord).filter(WasteRecord.store_id.in_(store_ids)).count()
            if store_ids
            else 0
        ),
        "inventory_ledger": (
            db.query(InventoryLedgerEntry)
            .filter(InventoryLedgerEntry.store_id.in_(store_ids))
            .count()
            if store_ids
            else 0
        ),
        "edge_events": db.query(EdgeEvent).filter(EdgeEvent.tenant_id == tenant_id).count(),
        "vendor_messages": (
            db.query(VendorMessage).filter(VendorMessage.po_number.in_(po_numbers)).count()
            if po_numbers
            else 0
        ),
    }

    for key, model in (("lot_movements", LotMovement), ("inventory_lots", InventoryLot)):
        query = db.query(model).filter(model.tenant_id == tenant_id)
        if store_ids:
            query = db.query(model).filter(
                or_(model.tenant_id == tenant_id, model.store_id.in_(store_ids))
            )
        deleted[key] = query.delete(synchronize_session=False)

    deleted["shelf_life_rules"] = (
        db.query(ShelfLifeRule)
        .filter(ShelfLifeRule.tenant_id == tenant_id)
        .delete(synchronize_session=False)
    )
    rec_query = db.query(Recommendation).filter(Recommendation.tenant_id == tenant_id)
    if store_ids:
        rec_query = db.query(Recommendation).filter(
            or_(Recommendation.tenant_id == tenant_id, Recommendation.store_id.in_(store_ids))
        )
    deleted["recommendations"] = rec_query.delete(synchronize_session=False)

    price_filter = ProductPrice.sku.like(pattern, escape=escape)
    if store_ids:
        price_filter = or_(ProductPrice.store_id.in_(store_ids), price_filter)
    deleted["product_prices"] = (
        db.query(ProductPrice).filter(price_filter).delete(synchronize_session=False)
    )
    deleted["inventory_items"] = (
        db.query(InventoryItem)
        .filter(InventoryItem.sku.like(pattern, escape=escape))
        .delete(synchronize_session=False)
    )

    edge_event_ids = [
        row[0]
        for row in db.query(EdgeEvent.event_id).filter(EdgeEvent.tenant_id == tenant_id).all()
    ]
    deleted["edge_outbox"] = _delete_ids(db, EdgeOutbox, EdgeOutbox.event_id, edge_event_ids)
    for key, model in (
        ("edge_policy_bundles", EdgePolicyBundle),
        ("cloud_store_watermarks", CloudStoreWatermark),
        ("cloud_ingested_events", CloudIngestedEvent),
        ("cloud_reconciliation_quarantine", CloudReconciliationQuarantine),
        ("cloud_store_inventory", CloudStoreInventory),
        ("int_edge_incidents", EdgeIncident),
    ):
        deleted[key] = (
            db.query(model)
            .filter(model.tenant_id == tenant_id)
            .delete(synchronize_session=False)
        )

    user_ids = [
        row[0]
        for row in db.query(BusinessUser.id).filter(BusinessUser.tenant_id == tenant_id).all()
    ]
    user_emails = [
        row[0]
        for row in db.query(BusinessUser.email).filter(BusinessUser.tenant_id == tenant_id).all()
    ]
    invite_emails = [
        row[0]
        for row in db.query(UserInvite.email).filter(UserInvite.tenant_id == tenant_id).all()
    ]
    emails = sorted(set(user_emails) | set(invite_emails))
    deleted["password_resets"] = _delete_ids(
        db, PasswordReset, PasswordReset.user_id, user_ids
    )
    deleted["email_outbox"] = _delete_ids(db, EmailOutbox, EmailOutbox.to_email, emails)
    deleted["users"] = _delete_ids(db, BusinessUser, BusinessUser.id, user_ids)
    deleted["invites"] = (
        db.query(UserInvite)
        .filter(UserInvite.tenant_id == tenant_id)
        .delete(synchronize_session=False)
    )
    deleted["subscriptions"] = (
        db.query(Subscription)
        .filter(Subscription.tenant_id == tenant_id)
        .delete(synchronize_session=False)
    )
    deleted["stores"] = _delete_ids(db, ConsoleStore, ConsoleStore.store_id, store_ids)
    deleted["tenants"] = (
        db.query(ConsoleTenant)
        .filter(ConsoleTenant.tenant_id == tenant_id)
        .delete(synchronize_session=False)
    )
    db.flush()
    return {
        "tenant_id": tenant_id,
        "deleted": deleted,
        "retained_append_only": retained,
        "retention_note": (
            "Append-only audit records (waste, inventory ledger, edge events, "
            "vendor messages) and billing webhook logs are retained."
        ),
    }
