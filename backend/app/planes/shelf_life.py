"""Shelf-life, lot and expiration domain services.

Operations owns the physical truth here:

- a :class:`ShelfLifeRule` says how long a product may live and when it should
  be marked down or pulled;
- an :class:`InventoryLot` is a received batch with an expiry date;
- FEFO (first-expired, first-out) consumption is how a sale or a waste record
  decrements the right batch;
- every lot change is appended to :class:`LotMovement`.

Intelligence only reads this data to produce expiration-risk views. It never
decrements a lot and never disposes of stock.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.models import InventoryItem
from app.planes.models import InventoryLot, LotMovement, ShelfLifeRule
from app.planes.operations import OperationsError, cas_update


class ShelfLifeError(OperationsError):
    """Domain error for shelf-life rules, lots and expiry handling."""


WASTE_REASONS = ("SPOILAGE", "EXPIRED", "DAMAGE", "SHRINK", "OTHER")
WASTE_DISPOSITIONS = ("DISCARDED", "DONATED", "COMPOSTED", "MARKDOWN_SOLD", "RETURNED_TO_VENDOR")


def today() -> date:
    return datetime.now(timezone.utc).date()


def _as_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    return value


def rule_to_dict(rule: ShelfLifeRule) -> dict:
    return {
        "id": rule.id,
        "tenant_id": rule.tenant_id,
        "store_id": rule.store_id,
        "sku": rule.sku,
        "category": rule.category,
        "shelf_life_days": rule.shelf_life_days,
        "min_remaining_at_receipt_days": rule.min_remaining_at_receipt_days,
        "min_remaining_at_sale_days": rule.min_remaining_at_sale_days,
        "markdown_after_days": rule.markdown_after_days,
        "track_lots": rule.track_lots,
        "active": rule.active,
    }


def lot_to_dict(lot: InventoryLot) -> dict:
    days_left = None
    if lot.expiration_date is not None:
        days_left = (lot.expiration_date - today()).days
    return {
        "id": lot.id,
        "tenant_id": lot.tenant_id,
        "store_id": lot.store_id,
        "sku": lot.sku,
        "lot_code": lot.lot_code,
        "quantity_received": lot.quantity_received,
        "quantity_remaining": lot.quantity_remaining,
        "unit_cost": lot.unit_cost,
        "received_at": lot.received_at.isoformat() if lot.received_at else None,
        "expiration_date": lot.expiration_date.isoformat() if lot.expiration_date else None,
        "days_to_expiry": days_left,
        "status": lot.status,
        "source_ref": lot.source_ref,
    }


def movement_to_dict(movement: LotMovement) -> dict:
    return {
        "id": movement.id,
        "store_id": movement.store_id,
        "sku": movement.sku,
        "lot_id": movement.lot_id,
        "lot_code": movement.lot_code,
        "delta": movement.delta,
        "reason": movement.reason,
        "ref": movement.ref,
        "actor": movement.actor,
        "created_at": movement.created_at.isoformat() if movement.created_at else None,
    }


# ------------------------------------------------------------------- rules

def resolve_rule(
    db: Session,
    *,
    tenant_id: Optional[str],
    store_id: str,
    sku: Optional[str] = None,
    category: Optional[str] = None,
) -> Optional[ShelfLifeRule]:
    """Return the most specific active rule, or None.

    Specificity: SKU (8) > category (4), plus store-specific (2) > chain-wide.
    """
    query = db.query(ShelfLifeRule).filter(ShelfLifeRule.active.is_(True))
    if tenant_id:
        query = query.filter(ShelfLifeRule.tenant_id == tenant_id)
    candidates = [
        rule
        for rule in query.all()
        if (rule.store_id is None or rule.store_id == store_id)
        and (rule.sku is None or rule.sku == sku)
        and (rule.category is None or rule.category == category)
    ]
    if not candidates:
        return None

    def score(rule: ShelfLifeRule) -> tuple:
        return (
            8 if rule.sku else 0,
            4 if rule.category else 0,
            2 if rule.store_id else 0,
            rule.id or 0,
        )

    return max(candidates, key=score)


def upsert_rule(
    db: Session,
    *,
    tenant_id: str,
    shelf_life_days: int,
    store_id: Optional[str] = None,
    sku: Optional[str] = None,
    category: Optional[str] = None,
    min_remaining_at_receipt_days: int = 0,
    min_remaining_at_sale_days: int = 0,
    markdown_after_days: int = 2,
    track_lots: bool = True,
    active: bool = True,
) -> ShelfLifeRule:
    if not tenant_id or not tenant_id.strip():
        raise ShelfLifeError(422, "tenant_id is required for a shelf-life rule")
    if shelf_life_days < 1 or shelf_life_days > 3650:
        raise ShelfLifeError(422, "shelf_life_days must be between 1 and 3650")
    if min_remaining_at_receipt_days < 0 or min_remaining_at_receipt_days > shelf_life_days:
        raise ShelfLifeError(422, "min_remaining_at_receipt_days must be between 0 and shelf_life_days")
    if min_remaining_at_sale_days < 0 or min_remaining_at_sale_days > shelf_life_days:
        raise ShelfLifeError(422, "min_remaining_at_sale_days must be between 0 and shelf_life_days")
    if markdown_after_days < 0 or markdown_after_days > shelf_life_days:
        raise ShelfLifeError(422, "markdown_after_days must be between 0 and shelf_life_days")

    rule = (
        db.query(ShelfLifeRule)
        .filter(
            ShelfLifeRule.tenant_id == tenant_id,
            ShelfLifeRule.store_id.is_(None) if store_id is None else ShelfLifeRule.store_id == store_id,
            ShelfLifeRule.sku.is_(None) if sku is None else ShelfLifeRule.sku == sku,
            ShelfLifeRule.category.is_(None) if category is None else ShelfLifeRule.category == category,
        )
        .first()
    )
    if rule is None:
        rule = ShelfLifeRule(tenant_id=tenant_id, store_id=store_id, sku=sku, category=category)
        db.add(rule)

    rule.shelf_life_days = int(shelf_life_days)
    rule.min_remaining_at_receipt_days = int(min_remaining_at_receipt_days)
    rule.min_remaining_at_sale_days = int(min_remaining_at_sale_days)
    rule.markdown_after_days = int(markdown_after_days)
    rule.track_lots = bool(track_lots)
    rule.active = bool(active)
    db.flush()
    return rule


# -------------------------------------------------------------------- lots

def create_lot(
    db: Session,
    *,
    tenant_id: Optional[str],
    store_id: str,
    sku: str,
    quantity: int,
    expiration_date: Optional[date] = None,
    lot_code: Optional[str] = None,
    unit_cost: float = 0.0,
    received_at: Optional[datetime] = None,
    source_ref: Optional[str] = None,
    actor: str = "operations",
    allow_short_dated: bool = False,
) -> InventoryLot:
    if quantity <= 0:
        raise ShelfLifeError(422, "Lot quantity must be positive")
    if not actor or not actor.strip():
        raise ShelfLifeError(422, "A non-empty actor is required for a lot receipt")

    item = db.query(InventoryItem).filter(InventoryItem.sku == sku).first()
    category = item.category if item is not None else None
    rule = resolve_rule(db, tenant_id=tenant_id, store_id=store_id, sku=sku, category=category)
    received = received_at or datetime.now(timezone.utc)
    expiry = _as_date(expiration_date)
    if expiry is None and rule is not None and rule.track_lots:
        expiry = (received.date() if isinstance(received, datetime) else received) + timedelta(days=rule.shelf_life_days)

    if expiry is not None and expiry < today() and not allow_short_dated:
        raise ShelfLifeError(422, f"Expiration date {expiry.isoformat()} is already in the past")
    if expiry is not None and rule is not None and rule.min_remaining_at_receipt_days > 0 and not allow_short_dated:
        remaining = (expiry - today()).days
        if remaining < rule.min_remaining_at_receipt_days:
            raise ShelfLifeError(
                422,
                f"{sku} has {remaining} day(s) remaining; rule requires at least "
                f"{rule.min_remaining_at_receipt_days} at receipt",
            )

    code = (lot_code or f"LOT-{received.strftime('%Y%m%d')}-{sku}").strip()
    existing = (
        db.query(InventoryLot)
        .filter(
            InventoryLot.store_id == store_id,
            InventoryLot.sku == sku,
            InventoryLot.lot_code == code,
        )
    )
    if tenant_id:
        existing = existing.filter(InventoryLot.tenant_id == tenant_id)
    existing = existing.first()
    if existing is not None:
        raise ShelfLifeError(409, f"Lot {code} already exists for {sku} at {store_id}")

    cost = float(unit_cost or 0.0)
    if cost <= 0 and item is not None:
        cost = float(item.unit_cost or 0.0)

    lot = InventoryLot(
        tenant_id=tenant_id,
        store_id=store_id,
        sku=sku,
        lot_code=code,
        quantity_received=int(quantity),
        quantity_remaining=int(quantity),
        unit_cost=cost,
        received_at=received,
        expiration_date=expiry,
        status="ACTIVE",
        source_ref=source_ref,
        version=1,
    )
    db.add(lot)
    db.flush()
    db.add(
        LotMovement(
            tenant_id=tenant_id,
            store_id=store_id,
            sku=sku,
            lot_id=lot.id,
            lot_code=lot.lot_code,
            delta=int(quantity),
            reason="RECEIPT",
            ref=source_ref,
            actor=actor.strip(),
        )
    )
    db.flush()
    return lot


def _decrement(
    db: Session,
    *,
    lot: InventoryLot,
    quantity: int,
    reason: str,
    ref: Optional[str],
    actor: str,
) -> None:
    if quantity <= 0:
        raise ShelfLifeError(422, "Lot movement quantity must be positive")
    if quantity > lot.quantity_remaining:
        raise ShelfLifeError(
            409,
            f"Lot {lot.lot_code} has only {lot.quantity_remaining} unit(s); cannot remove {quantity}",
        )
    new_remaining = lot.quantity_remaining - quantity
    cas_update(db, InventoryLot, lot.id, lot.version, {
        "quantity_remaining": new_remaining,
        "status": "DISPOSED" if new_remaining == 0 else lot.status,
    })
    db.refresh(lot)
    db.add(
        LotMovement(
            tenant_id=lot.tenant_id,
            store_id=lot.store_id,
            sku=lot.sku,
            lot_id=lot.id,
            lot_code=lot.lot_code,
            delta=-quantity,
            reason=reason,
            ref=ref,
            actor=actor.strip(),
        )
    )
    db.flush()


def decrement_lot(
    db: Session,
    *,
    lot: InventoryLot,
    quantity: int,
    reason: str,
    ref: Optional[str],
    actor: str,
) -> None:
    """Public wrapper for a targeted lot decrement (waste, audit adjustment)."""
    _decrement(db, lot=lot, quantity=quantity, reason=reason, ref=ref, actor=actor)


def consume_lots_fefo(
    db: Session,
    *,
    tenant_id: Optional[str],
    store_id: str,
    sku: str,
    quantity: int,
    reason: str = "SALE",
    ref: Optional[str] = None,
    actor: str = "commerce",
    include_expired: bool = False,
) -> dict:
    """Decrement the soonest-expiring usable lots first.

    Sales never consume expired stock. Waste logging may ask for expired lots so
    the disposal is traceable to the exact batch. If lot coverage is incomplete,
    the caller gets a ``shortfall`` instead of a failed sale — the aggregate
    inventory ledger remains authoritative.
    """
    if quantity <= 0:
        raise ShelfLifeError(422, "Quantity must be positive")

    query = db.query(InventoryLot).filter(
        InventoryLot.store_id == store_id,
        InventoryLot.sku == sku,
        InventoryLot.quantity_remaining > 0,
        InventoryLot.status == "ACTIVE",
    )
    if tenant_id:
        query = query.filter(or_(InventoryLot.tenant_id == tenant_id, InventoryLot.tenant_id.is_(None)))
    if not include_expired:
        query = query.filter(
            or_(InventoryLot.expiration_date.is_(None), InventoryLot.expiration_date >= today())
        )
    lots = query.order_by(
        InventoryLot.expiration_date.is_(None),
        InventoryLot.expiration_date.asc(),
        InventoryLot.received_at.asc(),
    ).all()

    remaining = int(quantity)
    allocations = []
    for lot in lots:
        if remaining <= 0:
            break
        take = min(int(lot.quantity_remaining), remaining)
        _decrement(db, lot=lot, quantity=take, reason=reason, ref=ref, actor=actor)
        allocations.append({
            "lot_id": lot.id,
            "lot_code": lot.lot_code,
            "quantity": take,
            "expiration_date": lot.expiration_date.isoformat() if lot.expiration_date else None,
        })
        remaining -= take

    return {
        "sku": sku,
        "store_id": store_id,
        "requested": int(quantity),
        "allocated": int(quantity) - remaining,
        "shortfall": remaining,
        "allocations": allocations,
    }


def list_lots(
    db: Session,
    *,
    tenant_id: Optional[str],
    store_id: str,
    sku: Optional[str] = None,
    include_empty: bool = False,
) -> list[InventoryLot]:
    query = db.query(InventoryLot).filter(InventoryLot.store_id == store_id)
    if tenant_id:
        query = query.filter(or_(InventoryLot.tenant_id == tenant_id, InventoryLot.tenant_id.is_(None)))
    if sku:
        query = query.filter(InventoryLot.sku == sku)
    if not include_empty:
        query = query.filter(InventoryLot.quantity_remaining > 0)
    return query.order_by(
        InventoryLot.expiration_date.is_(None),
        InventoryLot.expiration_date.asc(),
        InventoryLot.received_at.asc(),
    ).all()


# -------------------------------------------------------------- expiration

def _suggestion(days_left: Optional[int], rule: Optional[ShelfLifeRule]) -> str:
    if days_left is None:
        return "NO_EXPIRY"
    if days_left < 0:
        return "DISPOSE"
    if rule is not None and days_left <= rule.markdown_after_days:
        return "MARKDOWN"
    if days_left <= 7:
        return "SELL_THROUGH"
    return "OK"


def expiration_risk(
    db: Session,
    *,
    tenant_id: Optional[str],
    store_id: str,
    days: int = 14,
) -> dict:
    """Return expiring/expired lots and a dollar view of the risk."""
    if days < 1 or days > 365:
        raise ShelfLifeError(422, "days must be between 1 and 365")

    rows = []
    buckets = {"expired": 0, "critical": 0, "warning": 0, "watch": 0, "healthy": 0}
    units_by_bucket = {key: 0 for key in buckets}
    value_by_bucket = {key: 0.0 for key in buckets}
    total_units = 0
    total_value = 0.0

    query = db.query(InventoryLot).filter(
        InventoryLot.store_id == store_id,
        InventoryLot.quantity_remaining > 0,
        InventoryLot.status == "ACTIVE",
    )
    if tenant_id:
        query = query.filter(or_(InventoryLot.tenant_id == tenant_id, InventoryLot.tenant_id.is_(None)))
    lots = query.order_by(InventoryLot.expiration_date.asc()).all()

    item_costs = {
        item.sku: float(item.unit_cost or 0.0)
        for item in db.query(InventoryItem).all()
    }
    item_categories = {
        item.sku: item.category
        for item in db.query(InventoryItem).all()
    }

    for lot in lots:
        if lot.expiration_date is None:
            continue
        days_left = (lot.expiration_date - today()).days
        total_units += int(lot.quantity_remaining)
        unit_cost = float(lot.unit_cost or item_costs.get(lot.sku, 0.0))
        value = round(lot.quantity_remaining * unit_cost, 2)
        total_value += value

        if days_left < 0:
            bucket = "expired"
        elif days_left <= 2:
            bucket = "critical"
        elif days_left <= 7:
            bucket = "warning"
        elif days_left <= days:
            bucket = "watch"
        else:
            bucket = "healthy"
        buckets[bucket] += 1
        units_by_bucket[bucket] += int(lot.quantity_remaining)
        value_by_bucket[bucket] = round(value_by_bucket[bucket] + value, 2)

        if days_left > days:
            continue

        rule = resolve_rule(
            db,
            tenant_id=tenant_id,
            store_id=store_id,
            sku=lot.sku,
            category=item_categories.get(lot.sku),
        )
        rows.append({
            "lot_id": lot.id,
            "lot_code": lot.lot_code,
            "sku": lot.sku,
            "quantity_remaining": lot.quantity_remaining,
            "unit_cost": unit_cost,
            "value": value,
            "expiration_date": lot.expiration_date.isoformat(),
            "days_to_expiry": days_left,
            "bucket": bucket,
            "suggested_action": _suggestion(days_left, rule),
            "markdown_after_days": rule.markdown_after_days if rule else None,
        })

    rows.sort(key=lambda row: (row["days_to_expiry"], row["sku"]))
    return {
        "tenant_id": tenant_id,
        "store_id": store_id,
        "as_of": today().isoformat(),
        "window_days": days,
        "summary": {
            "lots": len(rows),
            "units": total_units,
            "value": round(total_value, 2),
            "expired_units": units_by_bucket["expired"],
            "expired_value": value_by_bucket["expired"],
            "critical_units": units_by_bucket["critical"],
            "critical_value": value_by_bucket["critical"],
            "warning_units": units_by_bucket["warning"],
            "warning_value": value_by_bucket["warning"],
            "at_risk_value": round(
                value_by_bucket["expired"] + value_by_bucket["critical"] + value_by_bucket["warning"], 2
            ),
            "by_bucket": buckets,
            "value_by_bucket": value_by_bucket,
        },
        "lots": rows,
        "note": "Expiration view only. Disposal or markdown becomes an Operations action after approval.",
    }
