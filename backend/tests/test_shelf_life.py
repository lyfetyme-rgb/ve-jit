"""Shelf-life rules, dated lots, FEFO and lot-linked waste."""

import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./vejit.db")

from app.db.database import Base, get_db
from app.db.models import InventoryItem
import app.planes.models  # noqa: F401
import app.edge.models  # noqa: F401
import app.cloud.models  # noqa: F401
import app.integrations.models  # noqa: F401
import app.console.models  # noqa: F401
from app.console.seed import seed_demo
from app.edge.policy import seed_default_policies
from app.main import app
from app.planes.models import InventoryLot, LotMovement, WasteRecord
from app.planes.operations import record_waste
from app.planes.shelf_life import (
    consume_lots_fefo,
    create_lot,
    expiration_risk,
    resolve_rule,
    upsert_rule,
)

_tmp = os.path.join(tempfile.gettempdir(), f"vejit_freshness_test_{uuid.uuid4().hex}.db")
_engine = create_engine(f"sqlite:///{_tmp}", connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)


def override():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _isolate():
    app.dependency_overrides[get_db] = override
    Base.metadata.create_all(bind=_engine)
    db = TestingSessionLocal()
    seed_default_policies(db)
    seed_demo(db)
    db.close()
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_db, None)


client = TestClient(app)


def sfx():
    return uuid.uuid4().hex[:8].upper()


def make_item(sku, quantity=20, unit_cost=2.0, category="dairy"):
    db = TestingSessionLocal()
    item = InventoryItem(
        sku=sku, name=sku, quantity=quantity, reorder_point=2,
        unit_cost=unit_cost, category=category, version=1,
    )
    db.add(item)
    db.commit()
    db.close()
    return item


def test_rule_resolution_prefers_sku_then_store():
    tenant = f"tenant-{sfx()}"
    store = f"store-{sfx()}"
    sku = f"RULE-{sfx()}"
    db = TestingSessionLocal()
    try:
        upsert_rule(db, tenant_id=tenant, category="dairy", shelf_life_days=14)
        upsert_rule(db, tenant_id=tenant, category="dairy", store_id=store, shelf_life_days=10)
        upsert_rule(db, tenant_id=tenant, sku=sku, shelf_life_days=7)
        db.commit()

        rule = resolve_rule(db, tenant_id=tenant, store_id=store, sku=sku, category="dairy")
        assert rule is not None and rule.shelf_life_days == 7
    finally:
        db.close()


def test_fefo_consumes_soonest_expiry_first():
    tenant = f"tenant-{sfx()}"
    store = f"store-{sfx()}"
    sku = f"FEFO-{sfx()}"
    make_item(sku, quantity=15)
    db = TestingSessionLocal()
    try:
        soon = create_lot(
            db, tenant_id=tenant, store_id=store, sku=sku, quantity=5,
            expiration_date=datetime.now(timezone.utc).date() + timedelta(days=2),
            lot_code=f"{sku}-SOON", unit_cost=2.0, actor="tester",
        )
        later = create_lot(
            db, tenant_id=tenant, store_id=store, sku=sku, quantity=10,
            expiration_date=datetime.now(timezone.utc).date() + timedelta(days=10),
            lot_code=f"{sku}-LATER", unit_cost=2.0, actor="tester",
        )
        db.commit()

        result = consume_lots_fefo(
            db, tenant_id=tenant, store_id=store, sku=sku, quantity=6,
            reason="SALE", ref="order-1", actor="register-1",
        )
        db.commit()
        assert result["shortfall"] == 0
        assert [(a["lot_code"], a["quantity"]) for a in result["allocations"]] == [
            (soon.lot_code, 5), (later.lot_code, 1),
        ]
        db.refresh(soon)
        db.refresh(later)
        assert soon.quantity_remaining == 0 and soon.status == "DISPOSED"
        assert later.quantity_remaining == 9
        movements = db.query(LotMovement).filter(LotMovement.sku == sku).all()
        assert any(m.delta == -5 and m.reason == "SALE" and m.ref == "order-1" for m in movements)
    finally:
        db.close()


def test_waste_is_lot_linked_and_idempotent():
    tenant = f"tenant-{sfx()}"
    store = f"store-{sfx()}"
    sku = f"WASTE-{sfx()}"
    event_id = f"evt-{sfx()}"
    make_item(sku, quantity=10, unit_cost=3.0)
    db = TestingSessionLocal()
    try:
        lot = create_lot(
            db, tenant_id=tenant, store_id=store, sku=sku, quantity=10,
            expiration_date=datetime.now(timezone.utc).date() + timedelta(days=5),
            lot_code=f"{sku}-LOT", unit_cost=3.0, actor="receiver",
        )
        db.commit()

        first = record_waste(
            db, sku=sku, store_id=store, quantity=4, reason="EXPIRED",
            recorded_by="clerk", lot_id=lot.id, disposition="COMPOSTED",
            event_id=event_id, tenant_id=tenant, notes="test disposal",
        )
        second = record_waste(
            db, sku=sku, store_id=store, quantity=4, reason="EXPIRED",
            recorded_by="clerk", lot_id=lot.id, disposition="COMPOSTED",
            event_id=event_id, tenant_id=tenant,
        )
        assert first.id == second.id
        db.refresh(lot)
        assert lot.quantity_remaining == 6
        ledger_count = db.query(WasteRecord).filter(WasteRecord.event_id == event_id).count()
        assert ledger_count == 1
        item = db.query(InventoryItem).filter(InventoryItem.sku == sku).first()
        assert item.quantity == 6
    finally:
        db.close()


def test_expiration_risk_is_tenant_scoped_and_priced():
    tenant_a, tenant_b = f"tenant-a-{sfx()}", f"tenant-b-{sfx()}"
    store_a, store_b = f"store-a-{sfx()}", f"store-b-{sfx()}"
    sku_a, sku_b = f"RISK-A-{sfx()}", f"RISK-B-{sfx()}"
    make_item(sku_a, quantity=4, unit_cost=2.5)
    make_item(sku_b, quantity=9, unit_cost=2.5)
    db = TestingSessionLocal()
    try:
        create_lot(
            db, tenant_id=tenant_a, store_id=store_a, sku=sku_a, quantity=4,
            expiration_date=datetime.now(timezone.utc).date() + timedelta(days=1),
            lot_code=f"{sku_a}-LOT", unit_cost=2.5, actor="tester",
        )
        create_lot(
            db, tenant_id=tenant_b, store_id=store_b, sku=sku_b, quantity=9,
            expiration_date=datetime.now(timezone.utc).date() + timedelta(days=1),
            lot_code=f"{sku_b}-LOT", unit_cost=2.5, actor="tester",
        )
        db.commit()

        risk = expiration_risk(db, tenant_id=tenant_a, store_id=store_a, days=14)
        assert [row["sku"] for row in risk["lots"]] == [sku_a]
        assert risk["summary"]["at_risk_value"] == 10.0
        assert risk["summary"]["by_bucket"]["critical"] == 1
    finally:
        db.close()


def test_console_freshness_view_and_waste_action():
    body = client.get(
        "/api/v1/console/freshness?tenant_id=grocery_demo&store_id=GR-VA-042&days=14"
    )
    assert body.status_code == 200, body.text
    data = body.json()
    assert data["summary"]["lots"] >= 1
    assert data["waste"]["total_units_lost"] >= 3
    assert any(rule["category"] == "dairy" for rule in data["rules"])

    lot_code = f"UI-LOT-{sfx()}"
    received = client.post("/api/v1/console/freshness/lots", json={
        "tenant_id": "grocery_demo", "store_id": "GR-VA-042",
        "sku": "GR-MILK-1G", "quantity": 5, "actor": "test-principal",
        "lot_code": lot_code,
        "expiration_date": (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat(),
    })
    assert received.status_code == 201, received.text
    lot = received.json()
    assert lot["quantity_remaining"] == 5

    waste = client.post("/api/v1/console/freshness/waste", json={
        "tenant_id": "grocery_demo", "store_id": "GR-VA-042",
        "sku": "GR-MILK-1G", "quantity": 1, "reason": "EXPIRED",
        "disposition": "DISCARDED", "lot_id": lot["id"],
        "actor": "test-principal", "event_id": f"ui-waste-{sfx()}",
    })
    assert waste.status_code == 201, waste.text
    assert waste.json()["lot_code"] == lot_code
    assert waste.json()["lot_id"] == lot["id"]

    refreshed = client.get(
        f"/api/v1/console/freshness/lots?tenant_id=grocery_demo&store_id=GR-VA-042&sku=GR-MILK-1G"
    ).json()["lots"]
    assert any(row["id"] == lot["id"] and row["quantity_remaining"] == 4 for row in refreshed)

    rule = client.post("/api/v1/console/freshness/rules", json={
        "tenant_id": "grocery_demo", "store_id": "GR-VA-042",
        "category": "dairy", "shelf_life_days": 12, "actor": "test-principal",
        "min_remaining_at_receipt_days": 3, "min_remaining_at_sale_days": 0,
        "markdown_after_days": 3,
    })
    assert rule.status_code == 201, rule.text
    assert rule.json()["store_id"] == "GR-VA-042"

    cross = client.get(
        "/api/v1/console/freshness?tenant_id=grocery_demo&store_id=HW-NC-001"
    )
    assert cross.status_code == 404


def test_startup_schema_upgrade_adds_freshness_columns(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect, text

    import app.db.database as database

    legacy = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with legacy.begin() as conn:
        conn.execute(text("CREATE TABLE inventory_items (id INTEGER PRIMARY KEY, sku TEXT)"))
        conn.execute(text("CREATE TABLE waste_records (id INTEGER PRIMARY KEY, sku TEXT)"))

    monkeypatch.setattr(database, "engine", legacy)
    database.ensure_version_columns()

    inspector = inspect(legacy)
    inventory_columns = {column["name"] for column in inspector.get_columns("inventory_items")}
    waste_columns = {column["name"] for column in inspector.get_columns("waste_records")}
    assert {"version", "category"} <= inventory_columns
    assert {"disposition", "lot_id", "lot_code", "expiration_date", "notes", "event_id"} <= waste_columns

    # Idempotent: a second startup is a no-op.
    database.ensure_version_columns()
