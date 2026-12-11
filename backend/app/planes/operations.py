"""Operations plane domain services.

Operations owns the physical business processes: inventory ledger, purchasing,
receiving, replenishment, DC transfers, supplier terms and vendor collaboration.

Every stock change in VE-JIT flows through `apply_stock_movement`, which
updates the cached `inventory_items.quantity` and appends an
`inventory_ledger` row. The ledger is the audit trail; the cached quantity is
a convenience for reads. Ledger rows are never edited or deleted.
"""

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.db.models import InventoryItem
from app.planes.models import InventoryLedgerEntry, WasteRecord

LEDGER_REASONS = (
    "SALE",
    "RECEIPT",
    "ADJUSTMENT",
    "TRANSFER_IN",
    "TRANSFER_OUT",
    "CYCLE_COUNT",
    "WASTE",
    "RETURN",
)


class OperationsError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class OptimisticConcurrencyError(OperationsError):
    """Compare-and-swap failed: someone else updated the row since it was read."""

    def __init__(self, model: str, row_id: int, expected_version: int):
        super().__init__(409, f"Optimistic concurrency conflict on {model}#{row_id}: expected version {expected_version}")
        self.model = model
        self.row_id = row_id
        self.expected_version = expected_version


class InsufficientStock(OperationsError):
    def __init__(self, sku: str, on_hand: int, requested: int):
        super().__init__(409, f"Insufficient stock for {sku}: on hand {on_hand}, requested {requested}")
        self.sku = sku
        self.on_hand = on_hand
        self.requested = requested


def next_ref(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"{prefix}-{stamp}-{uuid.uuid4().hex[:6].upper()}"


def get_or_create_item(db: Session, sku: str, *, name: Optional[str] = None) -> tuple[InventoryItem, bool]:
    item = db.query(InventoryItem).filter(InventoryItem.sku == sku).first()
    if item is not None:
        return item, False
    item = InventoryItem(sku=sku, name=name or sku, quantity=0, reorder_point=10, unit_cost=0.0)
    db.add(item)
    db.flush()
    return item, True


def cas_update(db: Session, model, row_id: int, expected_version: int, values: dict):
    """Compare-and-swap update: WHERE id = :id AND version = :version, bump version."""
    payload = dict(values)
    payload["version"] = expected_version + 1
    updated = (
        db.query(model)
        .filter(model.id == row_id, model.version == expected_version)
        .update(payload, synchronize_session=False)
    )
    if updated != 1:
        raise OptimisticConcurrencyError(model.__name__, row_id, expected_version)
    return updated


def apply_stock_movement(
    db: Session,
    *,
    sku: str,
    store_id: str,
    delta: int,
    reason: str,
    actor: str,
    ref: Optional[str] = None,
    name: Optional[str] = None,
) -> tuple[InventoryItem, bool]:
    """Apply a signed stock delta. Returns (item, created)."""
    if not actor or not actor.strip():
        raise OperationsError(422, "A non-empty actor is required for stock movements")
    if reason not in LEDGER_REASONS:
        raise OperationsError(422, f"Unknown ledger reason {reason!r}; expected one of {LEDGER_REASONS}")
    if delta == 0:
        raise OperationsError(422, "Stock movement delta must be non-zero")

    item, created = get_or_create_item(db, sku, name=name)
    new_quantity = item.quantity + int(delta)
    if new_quantity < 0:
        raise InsufficientStock(sku, item.quantity, -delta)

    cas_update(db, InventoryItem, item.id, item.version, {"quantity": new_quantity})
    db.refresh(item)
    db.add(
        InventoryLedgerEntry(
            sku=sku,
            store_id=store_id,
            delta=int(delta),
            reason=reason,
            ref=ref,
            actor=actor.strip(),
        )
    )
    db.flush()
    return item, created


def record_waste(
    db: Session,
    *,
    sku: str,
    store_id: str,
    quantity: int,
    reason: str,
    recorded_by: str,
    unit: str = "unit",
    estimated_cost: Optional[float] = None,
    lot_id: Optional[int] = None,
    disposition: str = "DISCARDED",
    notes: Optional[str] = None,
    event_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> WasteRecord:
    """Record a waste event and decrement the right lot(s).

    Waste is an operational record of what already happened, so it is allowed
    without a recommendation. If an ``event_id`` is supplied it is idempotent:
    an offline replay returns the original record instead of double-counting.
    """
    if quantity <= 0:
        raise OperationsError(422, "Waste quantity must be positive")
    waste_reasons = {"SPOILAGE", "EXPIRED", "DAMAGE", "SHRINK", "OTHER"}
    if reason not in waste_reasons:
        raise OperationsError(422, f"Unknown waste reason {reason!r}; expected one of {sorted(waste_reasons)}")
    dispositions = {"DISCARDED", "DONATED", "COMPOSTED", "MARKDOWN_SOLD", "RETURNED_TO_VENDOR"}
    if disposition not in dispositions:
        raise OperationsError(422, f"Unknown disposition {disposition!r}; expected one of {sorted(dispositions)}")
    if not recorded_by or not recorded_by.strip():
        raise OperationsError(422, "A non-empty actor is required for a waste record")

    if event_id:
        existing = (
            db.query(WasteRecord)
            .filter(WasteRecord.event_id == event_id, WasteRecord.store_id == store_id)
            .first()
        )
        if existing is not None:
            return existing

    from app.planes.shelf_life import ShelfLifeError, consume_lots_fefo, decrement_lot

    lot = None
    expiration_date = None
    lot_code = None
    ref = event_id or f"waste:{reason}"
    if lot_id is not None:
        from app.planes.models import InventoryLot

        lot = (
            db.query(InventoryLot)
            .filter(
                InventoryLot.id == lot_id,
                InventoryLot.store_id == store_id,
                InventoryLot.sku == sku,
            )
        )
        if tenant_id:
            lot = lot.filter(
                (InventoryLot.tenant_id == tenant_id) | (InventoryLot.tenant_id.is_(None))
            )
        lot = lot.first()
        if lot is None:
            raise OperationsError(404, f"Lot {lot_id} not found for {sku} at {store_id}")
        expiration_date = lot.expiration_date
        lot_code = lot.lot_code
        try:
            decrement_lot(
                db, lot=lot, quantity=quantity, reason="WASTE", ref=ref, actor=recorded_by
            )
        except ShelfLifeError as exc:
            raise OperationsError(exc.status_code, exc.detail)
    else:
        # No specific lot: consume the oldest usable batches first so expired
        # stock is cleared before fresher stock.
        try:
            consume_lots_fefo(
                db,
                tenant_id=tenant_id,
                store_id=store_id,
                sku=sku,
                quantity=quantity,
                reason="WASTE",
                ref=ref,
                actor=recorded_by,
                include_expired=True,
            )
        except ShelfLifeError as exc:
            raise OperationsError(exc.status_code, exc.detail)

    item = db.query(InventoryItem).filter(InventoryItem.sku == sku).first()
    cost = estimated_cost
    if cost is None:
        cost = round(quantity * float(item.unit_cost if item is not None else 0.0), 2)

    apply_stock_movement(
        db,
        sku=sku,
        store_id=store_id,
        delta=-quantity,
        reason="WASTE",
        actor=recorded_by,
        ref=ref,
    )
    record = WasteRecord(
        sku=sku,
        store_id=store_id,
        quantity=quantity,
        unit=unit,
        reason=reason,
        disposition=disposition,
        estimated_cost=float(cost),
        lot_id=lot.id if lot is not None else None,
        lot_code=lot_code,
        expiration_date=expiration_date,
        notes=notes,
        event_id=event_id,
        recorded_by=recorded_by.strip(),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def ledger_to_dict(entry: InventoryLedgerEntry) -> dict:
    return {
        "id": entry.id,
        "sku": entry.sku,
        "store_id": entry.store_id,
        "delta": entry.delta,
        "reason": entry.reason,
        "ref": entry.ref,
        "actor": entry.actor,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }
