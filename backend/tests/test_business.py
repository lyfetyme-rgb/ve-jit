"""Commercial control-plane backend tests.

Covers the path needed to sell and operate VE-JIT beyond the hosted demo:
public plans and audit-request intake, tenant provisioning with store limits,
persistent invited customer users with immediate token revocation, tenant vs
platform authorization boundaries, password reset, Stripe checkout/portal and
signed/idempotent webhooks, transactional email outbox retry, tenant export,
and append-only-safe offboarding.
"""

import hashlib
import hmac
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func
from sqlalchemy.orm import sessionmaker

from app.business import billing
from app.business.email import MEMORY_SENDER
from app.business.models import (
    BillingEvent,
    BusinessUser,
    EmailOutbox,
    Lead,
    PasswordReset,
    Subscription,
    UserInvite,
)
from app.cloud.models import (
    CloudIngestedEvent,
    CloudReconciliationQuarantine,
    CloudStoreInventory,
    CloudStoreWatermark,
)
from app.config import settings
from app.console.models import ConsoleStore, ConsoleTenant
from app.console.seed import seed_demo
from app.db.database import Base, get_db
from app.db.models import InventoryItem
from app.edge.models import EdgeEvent, EdgeOutbox, EdgePolicyBundle
from app.edge.policy import seed_default_policies
from app.integrations.models import EdgeIncident
from app.main import app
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
    Supplier,
    VendorMessage,
    WasteRecord,
)
from app.security.auth import create_access_token, hash_password

pytestmark = pytest.mark.no_auth_override

AUTH = "/api/v1/auth"
PUBLIC = "/api/v1/public"
BUSINESS = "/api/v1/business"
PLATFORM = "/api/v1/platform"
WEBHOOK = "/api/v1/billing/stripe/webhook"
PASSWORD = "test-password-123"
STRIPE_WEBHOOK_SECRET = "test-webhook-secret"
STRIPE_SECRET_KEY = "test-stripe-key"


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "business.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    with Session() as db:
        seed_default_policies(db)
        seed_demo(db)
        db.commit()

    def override():
        db = Session()
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    monkeypatch.setattr(settings, "AUTH_MODE", "local")
    monkeypatch.setattr(settings, "LOCAL_USERS_JSON", "")
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "memory")
    monkeypatch.setattr(settings, "BILLING_PROVIDER", "none")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "STRIPE_PRICE_AUDIT", "")
    monkeypatch.setattr(settings, "STRIPE_PRICE_PILOT", "")
    monkeypatch.setattr(settings, "STRIPE_PRICE_STARTER", "")
    monkeypatch.setattr(settings, "STRIPE_PRICE_GROWTH", "")
    monkeypatch.setattr(settings, "STRIPE_PRICE_SCALE", "")
    monkeypatch.setattr(settings, "SALES_EMAIL", "")
    monkeypatch.setattr(settings, "PUBLIC_APP_URL", "https://console.example.test")
    MEMORY_SENDER.messages.clear()
    client = TestClient(app)
    try:
        yield SimpleNamespace(client=client, engine=engine, Session=Session, monkeypatch=monkeypatch)
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def legacy_token(
    *,
    subject: str = "platform-ops",
    role: str = "system_admin",
    tenants=None,
    stores=None,
) -> str:
    return create_access_token(
        subject=subject,
        role=role,
        tenants=["grocery_demo", "hardware_demo", "home_improvement_demo"] if tenants is None else tenants,
        stores=["GR-VA-042", "HW-NC-001", "HI-NC-DC1"] if stores is None else stores,
    )


def link_token(body: str, param: str) -> str:
    match = re.search(rf"[?&]{param}=([A-Za-z0-9_\-]+)", body)
    assert match, f"no {param}= link in email body: {body!r}"
    return match.group(1)


def store_payload(store_id: str, name: str | None = None) -> dict:
    return {
        "store_id": store_id,
        "name": name or f"Store {store_id}",
        "location": "Test City",
        "architecture": "amd64",
        "channel": "store",
    }


def provision_tenant(
    env,
    tenant_id: str,
    *,
    plan_code: str = "starter",
    stores=None,
    admin_email=None,
    admin_name="Tenant Admin",
    sku_prefix=None,
) -> str:
    """Create a tenant through the platform API and accept its admin invite."""
    stores = stores if stores is not None else [f"{tenant_id[:4].upper()}-001"]
    admin_email = admin_email or f"admin@{tenant_id}.example.test"
    payload = {
        "tenant_id": tenant_id,
        "name": tenant_id.replace("_", " ").title(),
        "vertical": "grocery",
        "plan_code": plan_code,
        "stores": stores,
        "admin_email": admin_email,
        "admin_name": admin_name,
    }
    if sku_prefix is not None:
        payload["sku_prefix"] = sku_prefix
    resp = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(legacy_token()),
        json=payload,
    )
    assert resp.status_code == 201, resp.text
    token = link_token(MEMORY_SENDER.messages[-1]["text"], "invite")
    accept = env.client.post(
        f"{AUTH}/invites/accept",
        json={"token": token, "password": PASSWORD},
    )
    assert accept.status_code == 200, accept.text
    return accept.json()["access_token"]


def db_scalar(env, model, *criteria):
    with env.Session() as db:
        query = db.query(model)
        if criteria:
            query = query.filter(*criteria)
        return query.count()


# --------------------------------------------------------------- public/leads


def test_public_plans_and_audit_request_pipeline(env):
    plans = env.client.get(f"{PUBLIC}/plans")
    assert plans.status_code == 200
    catalog = {plan["code"]: plan for plan in plans.json()["plans"]}
    assert set(catalog) == {"audit", "pilot", "starter", "growth", "scale"}
    assert "internal" not in catalog
    assert catalog["audit"]["base_price"] == 2500.0
    assert catalog["starter"]["price_per_store"] == 499.0
    assert catalog["growth"]["store_limit"] == 25

    no_consent = env.client.post(
        f"{PUBLIC}/audit-requests",
        json={
            "company": "Corner Grocer",
            "contact_name": "Pat Owner",
            "email": "pat@cornergrocer.example.test",
            "stores": 4,
            "vertical": "grocery",
            "message": "We waste too much produce.",
            "consent": False,
        },
    )
    assert no_consent.status_code == 422

    env.monkeypatch.setattr(settings, "SALES_EMAIL", "sales@example.test")
    created = env.client.post(
        f"{PUBLIC}/audit-requests",
        json={
            "company": "Corner Grocer",
            "contact_name": "Pat Owner",
            "email": "Pat@CornerGrocer.example.test",
            "phone": "555-0100",
            "stores": 4,
            "vertical": "grocery",
            "message": "We waste too much produce.",
            "consent": True,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "NEW"
    lead_id = body["id"]

    # Sales notification + lead acknowledgment are both delivered.
    recipients = {message["to"] for message in MEMORY_SENDER.messages}
    assert recipients == {"sales@example.test", "pat@cornergrocer.example.test"}
    with env.Session() as db:
        lead = db.get(Lead, lead_id)
        assert lead.email == "pat@cornergrocer.example.test"
        assert lead.consent is True
        statuses = [row.status for row in db.query(EmailOutbox).all()]
        assert statuses == ["SENT", "SENT"]

    # Unauthenticated access to the pipeline is rejected.
    assert env.client.get(f"{PLATFORM}/leads").status_code == 401

    # Tenant-scoped/unrelated roles cannot read platform leads.
    operator_token = legacy_token(subject="op", role="operator", tenants=["grocery_demo"], stores=["GR-VA-042"])
    assert env.client.get(f"{PLATFORM}/leads", headers=bearer(operator_token)).status_code == 403

    sales_token = legacy_token(subject="rep", role="sales", tenants=[], stores=[])
    listed = env.client.get(f"{PLATFORM}/leads", headers=bearer(sales_token))
    assert listed.status_code == 200, listed.text
    assert listed.json()["leads"][0]["id"] == lead_id
    assert listed.json()["counts"]["NEW"] == 1

    bad_status = env.client.patch(
        f"{PLATFORM}/leads/{lead_id}",
        headers=bearer(sales_token),
        json={"status": "MAYBE"},
    )
    assert bad_status.status_code == 422
    updated = env.client.patch(
        f"{PLATFORM}/leads/{lead_id}",
        headers=bearer(sales_token),
        json={"status": "contacted", "notes": "Booked discovery call"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "CONTACTED"
    assert updated.json()["notes"] == "Booked discovery call"
    assert env.client.patch(
        f"{PLATFORM}/leads/999999", headers=bearer(sales_token), json={"status": "LOST"}
    ).status_code == 404


# ------------------------------------------------------- provisioning + RBAC


def test_tenant_provisioning_store_limits_and_rbac_boundary(env):
    platform = legacy_token()
    admin_email = "owner@acme.example.test"
    created = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={
            "tenant_id": "acme_grocery",
            "name": "Acme Grocery",
            "vertical": "grocery",
            "description": "Independent regional chain",
            "sku_prefix": "ACME-",
            "plan_code": "starter",
            "stores": [store_payload("ACME-001"), store_payload("ACME-002")],
            "admin_email": admin_email,
            "admin_name": "Acme Owner",
        },
    )
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["tenant"]["tenant_id"] == "acme_grocery"
    assert data["tenant"]["store_count"] == 2
    assert data["tenant"]["sku_prefix"] == "ACME-"
    assert data["tenant"]["subscription"]["plan_code"] == "starter"
    assert data["tenant"]["subscription"]["status"] == "TRIALING"
    assert data["tenant"]["subscription"]["quantity"] == 2
    assert data["tenant"]["subscription"]["trial_ends_at"] is not None
    assert data["admin_invite"]["role"] == "tenant_admin"
    assert len(data["tenant"]["stores"]) == 2
    assert MEMORY_SENDER.messages[-1]["to"] == admin_email

    # Duplicate tenant, malformed id, duplicate stores and plan overflow fail.
    duplicate = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={"tenant_id": "acme_grocery", "name": "Other", "vertical": "grocery"},
    )
    assert duplicate.status_code == 409
    malformed = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={"tenant_id": "Bad Tenant!", "name": "Bad", "vertical": "grocery"},
    )
    assert malformed.status_code == 422
    duplicate_store = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={
            "tenant_id": "dup_store",
            "name": "Dup",
            "vertical": "grocery",
            "stores": [store_payload("DUP-1"), store_payload("DUP-1")],
        },
    )
    assert duplicate_store.status_code == 422
    overflow = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={
            "tenant_id": "audit_too_big",
            "name": "Too Big",
            "vertical": "grocery",
            "plan_code": "audit",
            "stores": [store_payload(f"ATB-{i}") for i in range(6)],
        },
    )
    assert overflow.status_code == 409
    unknown_plan = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={"tenant_id": "noplan", "name": "No Plan", "vertical": "grocery", "plan_code": "platinum"},
    )
    assert unknown_plan.status_code == 404
    audit_ok = env.client.post(
        f"{PLATFORM}/tenants",
        headers=bearer(platform),
        json={
            "tenant_id": "audit_chain",
            "name": "Audit Chain",
            "vertical": "grocery",
            "plan_code": "audit",
            "stores": [store_payload(f"AUD-{i}") for i in range(5)],
        },
    )
    assert audit_ok.status_code == 201, audit_ok.text
    audit_sub = audit_ok.json()["tenant"]["subscription"]
    assert audit_sub["plan_code"] == "audit"
    assert audit_sub["billing_mode"] == "one_time"
    assert audit_sub["status"] == "ACTIVE"
    assert audit_sub["base_price"] == 2500.0

    # Accept the tenant admin invite; the response/API never exposes the token.
    invite_body = MEMORY_SENDER.messages[-1]["text"]
    assert admin_email in MEMORY_SENDER.messages[-1]["to"]
    admin_invite_token = link_token(invite_body, "invite")
    accept = env.client.post(
        f"{AUTH}/invites/accept",
        json={"token": admin_invite_token, "password": PASSWORD},
    )
    assert accept.status_code == 200, accept.text
    assert admin_invite_token not in accept.text
    tenant_admin = accept.json()["access_token"]

    me = env.client.get(f"{AUTH}/me", headers=bearer(tenant_admin))
    assert me.status_code == 200, me.text
    me_body = me.json()
    assert me_body["role"] == "tenant_admin"
    assert me_body["tenants"] == ["acme_grocery"]
    assert me_body["stores"] == ["ACME-001", "ACME-002"]
    assert "admin:*" in me_body["permissions"]
    assert "platform:admin" not in me_body["permissions"]

    # Tenant admin works inside its own tenant only.
    users = env.client.get(f"{BUSINESS}/users", headers=bearer(tenant_admin))
    assert users.status_code == 200, users.text
    assert [u["email"] for u in users.json()["users"]] == [admin_email]
    assert "password_hash" not in users.text
    cross_users = env.client.get(
        f"{BUSINESS}/users?tenant_id=grocery_demo", headers=bearer(tenant_admin)
    )
    assert cross_users.status_code == 403
    cross_sub = env.client.get(
        f"{BUSINESS}/subscription?tenant_id=grocery_demo", headers=bearer(tenant_admin)
    )
    assert cross_sub.status_code == 403

    subscription = env.client.get(f"{BUSINESS}/subscription", headers=bearer(tenant_admin))
    assert subscription.status_code == 200, subscription.text
    sub_body = subscription.json()
    assert sub_body["tenant_id"] == "acme_grocery"
    assert sub_body["stores_used"] == 2
    assert "external_customer_id" not in sub_body
    assert "external_subscription_id" not in sub_body

    # Tenant admin adding a store increments billed quantity, within limit.
    added = env.client.post(
        f"{BUSINESS}/stores",
        headers=bearer(tenant_admin),
        json=store_payload("acme-003".upper()),
    )
    assert added.status_code == 201, added.text
    assert added.json()["store"]["store_id"] == "ACME-003"
    assert added.json()["subscription"]["quantity"] == 3
    assert added.json()["billing_sync_warning"] is None

    # Tenant admin cannot use any platform control-plane route.
    for path in (
        f"{PLATFORM}/tenants",
        f"{PLATFORM}/tenants/acme_grocery",
        f"{PLATFORM}/leads",
        f"{PLATFORM}/email-outbox",
        f"{PLATFORM}/billing/events",
    ):
        denied = env.client.get(path, headers=bearer(tenant_admin))
        assert denied.status_code == 403, (path, denied.status_code, denied.text)

    denied = env.client.patch(
        f"{PLATFORM}/tenants/acme_grocery/subscription",
        headers=bearer(tenant_admin),
        json={"status": "CANCELED"},
    )
    assert denied.status_code == 403

    # Export is tenant scoped and strips credentials/token hashes/bodies.
    export = env.client.get(f"{BUSINESS}/export", headers=bearer(tenant_admin))
    assert export.status_code == 200, export.text
    assert "acme_grocery-export.json" in export.headers["content-disposition"]
    exported = export.json()
    assert exported["tenant"]["tenant_id"] == "acme_grocery"
    assert [s["store_id"] for s in exported["stores"]] == ["ACME-001", "ACME-002", "ACME-003"]
    raw_export = export.text
    for forbidden in ("password_hash", "token_hash", "text_body", "hash_password"):
        assert forbidden not in raw_export
    assert "grocery_demo" not in raw_export
    assert env.client.get(
        f"{BUSINESS}/export?tenant_id=grocery_demo", headers=bearer(tenant_admin)
    ).status_code == 403

    # Platform-admin visibility and sales-assisted plan changes.
    detail = env.client.get(f"{PLATFORM}/tenants/acme_grocery", headers=bearer(platform))
    assert detail.status_code == 200
    assert detail.json()["users"][0]["email"] == admin_email
    assert detail.json()["store_count"] == 3
    platform_export = env.client.get(
        f"{PLATFORM}/tenants/acme_grocery/export", headers=bearer(platform)
    )
    assert platform_export.status_code == 200
    assert "grocery_demo" not in platform_export.text
    assert env.client.get(
        f"{PLATFORM}/tenants/does_not_exist/export", headers=bearer(platform)
    ).status_code == 404

    finance = legacy_token(subject="finance", role="finance", tenants=[], stores=[])
    assert env.client.get(f"{PLATFORM}/tenants", headers=bearer(finance)).status_code == 403
    assert env.client.get(f"{PLATFORM}/billing/events", headers=bearer(finance)).status_code == 200
    updated_sub = env.client.patch(
        f"{PLATFORM}/tenants/acme_grocery/subscription",
        headers=bearer(finance),
        json={"plan_code": "growth", "status": "active", "cancel_at_period_end": True},
    )
    assert updated_sub.status_code == 200, updated_sub.text
    assert updated_sub.json()["plan_code"] == "growth"
    assert updated_sub.json()["status"] == "ACTIVE"
    assert updated_sub.json()["store_limit"] == 25
    assert updated_sub.json()["cancel_at_period_end"] is True
    assert updated_sub.json()["monthly_estimate"] == 399.0 * 3
    bad_sub = env.client.patch(
        f"{PLATFORM}/tenants/acme_grocery/subscription",
        headers=bearer(platform),
        json={"status": "NOPE"},
    )
    assert bad_sub.status_code == 422


def test_store_add_enforces_plan_limit_and_one_time_plan_preserves_limit(env):
    platform = legacy_token()
    token = provision_tenant(
        env,
        "limit_tenant",
        plan_code="starter",
        stores=[store_payload("LIM-001")],
    )
    for index in range(2, 11):
        resp = env.client.post(
            f"{PLATFORM}/tenants/limit_tenant/stores",
            headers=bearer(platform),
            json=store_payload(f"LIM-{index:03d}"),
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["subscription"]["quantity"] == index
    over = env.client.post(
        f"{PLATFORM}/tenants/limit_tenant/stores",
        headers=bearer(platform),
        json=store_payload("LIM-011"),
    )
    assert over.status_code == 409
    assert "upgrade" in over.json()["detail"]

    # Tenant admin route enforces the same limit.
    over_tenant = env.client.post(
        f"{BUSINESS}/stores",
        headers=bearer(token),
        json=store_payload("LIM-011"),
    )
    assert over_tenant.status_code == 409

    growth = env.client.patch(
        f"{PLATFORM}/tenants/limit_tenant/subscription",
        headers=bearer(platform),
        json={"plan_code": "growth", "status": "ACTIVE"},
    )
    assert growth.status_code == 200
    assert growth.json()["store_limit"] == 25
    eleventh = env.client.post(
        f"{BUSINESS}/stores",
        headers=bearer(token),
        json=store_payload("LIM-011"),
    )
    assert eleventh.status_code == 201, eleventh.text
    assert eleventh.json()["subscription"]["quantity"] == 11

    # Buying a one-time audit later must not shrink the operational store limit.
    audit = env.client.patch(
        f"{PLATFORM}/tenants/limit_tenant/subscription",
        headers=bearer(platform),
        json={"plan_code": "audit"},
    )
    assert audit.status_code == 200, audit.text
    body = audit.json()
    assert body["plan_code"] == "audit"
    assert body["billing_mode"] == "one_time"
    assert body["store_limit"] == 25
    assert body["monthly_estimate"] == 0.0
    assert body["stores_used"] == 11


# ------------------------------------------- invites, users, login, revoke


def test_invite_lifecycle_user_updates_and_token_revocation(env):
    admin_token = provision_tenant(
        env,
        "invite_chain",
        stores=[store_payload("INV-001"), store_payload("INV-002")],
    )
    admin_me = env.client.get(f"{AUTH}/me", headers=bearer(admin_token)).json()
    admin_id = admin_me.get("user_id")  # not exposed; fetch from API list below
    users = env.client.get(f"{BUSINESS}/users", headers=bearer(admin_token)).json()["users"]
    admin_id = users[0]["id"]

    # Only tenant-assignable roles; stores must belong to the tenant.
    bad_role = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={"email": "x@invite.test", "name": "X", "role": "system_admin"},
    )
    assert bad_role.status_code == 422
    bad_store = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={
            "email": "x@invite.test",
            "name": "X",
            "role": "operator",
            "stores": ["GR-VA-042"],
        },
    )
    assert bad_store.status_code == 422
    missing_store = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={"email": "x@invite.test", "name": "X", "role": "operator", "stores": []},
    )
    assert missing_store.status_code == 422
    duplicate_email = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={
            "email": admin_me["subject"],
            "name": "Dup",
            "role": "operator",
            "stores": ["INV-001"],
        },
    )
    assert duplicate_email.status_code == 409

    invite = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={
            "email": "Operator@Invite.test",
            "name": "Op One",
            "role": "operator",
            "stores": ["INV-001"],
        },
    )
    assert invite.status_code == 201, invite.text
    invite_id = invite.json()["id"]
    assert invite.json()["email"] == "operator@invite.test"
    assert invite.json()["stores"] == ["INV-001"]
    assert invite.json()["email_id"] > 0
    assert "password_hash" not in invite.text
    old_invite_token = link_token(MEMORY_SENDER.messages[-1]["text"], "invite")
    assert old_invite_token not in invite.text

    # Resend rotates the token and invalidates the old one.
    resent = env.client.post(
        f"{BUSINESS}/users/invites/{invite_id}/resend", headers=bearer(admin_token)
    )
    assert resent.status_code == 200, resent.text
    new_invite_token = link_token(MEMORY_SENDER.messages[-1]["text"], "invite")
    assert new_invite_token != old_invite_token
    stale_accept = env.client.post(
        f"{AUTH}/invites/accept", json={"token": old_invite_token, "password": PASSWORD}
    )
    assert stale_accept.status_code == 400

    # A second pending invite can be deleted; deleted tokens stop working.
    second = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={
            "email": "second@invite.test",
            "name": "Second",
            "role": "store_manager",
            "stores": ["INV-002"],
        },
    )
    assert second.status_code == 201
    second_id = second.json()["id"]
    second_token = link_token(MEMORY_SENDER.messages[-1]["text"], "invite")
    deleted = env.client.delete(
        f"{BUSINESS}/users/invites/{second_id}", headers=bearer(admin_token)
    )
    assert deleted.status_code == 200
    assert env.client.post(
        f"{AUTH}/invites/accept", json={"token": second_token, "password": PASSWORD}
    ).status_code == 400
    assert env.client.delete(
        f"{BUSINESS}/users/invites/{second_id}", headers=bearer(admin_token)
    ).status_code == 404

    # Password minimum is enforced on acceptance.
    short = env.client.post(
        f"{AUTH}/invites/accept", json={"token": new_invite_token, "password": "short"}
    )
    assert short.status_code == 422
    accepted = env.client.post(
        f"{AUTH}/invites/accept", json={"token": new_invite_token, "password": PASSWORD}
    )
    assert accepted.status_code == 200, accepted.text
    operator_token = accepted.json()["access_token"]
    reuse = env.client.post(
        f"{AUTH}/invites/accept", json={"token": new_invite_token, "password": PASSWORD}
    )
    assert reuse.status_code == 400
    accepted_delete = env.client.delete(
        f"{BUSINESS}/users/invites/{invite_id}", headers=bearer(admin_token)
    )
    assert accepted_delete.status_code == 409

    operator_me = env.client.get(f"{AUTH}/me", headers=bearer(operator_token)).json()
    assert operator_me["role"] == "operator"
    assert operator_me["tenants"] == ["invite_chain"]
    assert operator_me["stores"] == ["INV-001"]
    assert "admin:*" not in operator_me["permissions"]
    assert env.client.get(f"{BUSINESS}/users", headers=bearer(operator_token)).status_code == 403

    # Persistent login works with email + password.
    login = env.client.post(
        f"{AUTH}/login",
        json={"username": "operator@invite.test", "password": PASSWORD},
    )
    assert login.status_code == 200, login.text
    login_token = login.json()["access_token"]
    assert env.client.get(f"{AUTH}/me", headers=bearer(login_token)).status_code == 200
    assert env.client.post(
        f"{AUTH}/login", json={"username": "operator@invite.test", "password": "wrong"}
    ).status_code == 401

    users = env.client.get(f"{BUSINESS}/users", headers=bearer(admin_token)).json()["users"]
    operator = next(user for user in users if user["email"] == "operator@invite.test")
    assert operator["status"] == "ACTIVE"
    wrong_tenant_patch = env.client.patch(
        f"{BUSINESS}/users/{operator['id']}",
        headers=bearer(admin_token),
        json={"tenant_id": "grocery_demo", "status": "SUSPENDED"},
    )
    assert wrong_tenant_patch.status_code == 403

    # Role change bumps token_version: old tokens fail immediately.
    promoted = env.client.patch(
        f"{BUSINESS}/users/{operator['id']}",
        headers=bearer(admin_token),
        json={"role": "store_manager"},
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["role"] == "store_manager"
    assert env.client.get(f"{AUTH}/me", headers=bearer(operator_token)).status_code == 401
    assert env.client.get(f"{AUTH}/me", headers=bearer(login_token)).status_code == 401
    relogin = env.client.post(
        f"{AUTH}/login", json={"username": "operator@invite.test", "password": PASSWORD}
    )
    assert relogin.status_code == 200
    new_token = relogin.json()["access_token"]
    assert "recommendation:approve" in env.client.get(
        f"{AUTH}/me", headers=bearer(new_token)
    ).json()["permissions"]

    bad_store_scope = env.client.patch(
        f"{BUSINESS}/users/{operator['id']}",
        headers=bearer(admin_token),
        json={"stores": ["GR-VA-042"]},
    )
    assert bad_store_scope.status_code == 422

    # Suspension revokes login and existing tokens; reactivation restores login.
    suspended = env.client.patch(
        f"{BUSINESS}/users/{operator['id']}",
        headers=bearer(admin_token),
        json={"status": "SUSPENDED"},
    )
    assert suspended.status_code == 200
    assert env.client.post(
        f"{AUTH}/login", json={"username": "operator@invite.test", "password": PASSWORD}
    ).status_code == 401
    assert env.client.get(f"{AUTH}/me", headers=bearer(new_token)).status_code == 401
    restored = env.client.patch(
        f"{BUSINESS}/users/{operator['id']}",
        headers=bearer(admin_token),
        json={"status": "ACTIVE", "stores": ["INV-002"]},
    )
    assert restored.status_code == 200
    assert restored.json()["stores"] == ["INV-002"]
    restored_login = env.client.post(
        f"{AUTH}/login", json={"username": "operator@invite.test", "password": PASSWORD}
    )
    assert restored_login.status_code == 200
    assert env.client.get(
        f"{AUTH}/me", headers=bearer(restored_login.json()["access_token"])
    ).json()["stores"] == ["INV-002"]

    # The last active tenant admin cannot demote or suspend themselves.
    assert env.client.patch(
        f"{BUSINESS}/users/{admin_id}",
        headers=bearer(admin_token),
        json={"status": "SUSPENDED"},
    ).status_code == 409
    assert env.client.patch(
        f"{BUSINESS}/users/{admin_id}",
        headers=bearer(admin_token),
        json={"role": "regional_manager"},
    ).status_code == 409
    assert env.client.patch(
        f"{BUSINESS}/users/999999", headers=bearer(admin_token), json={"status": "DISABLED"}
    ).status_code == 404


def test_password_reset_revokes_tokens_and_persistent_users_take_precedence(env):
    admin_token = provision_tenant(
        env,
        "reset_chain",
        stores=[store_payload("RST-001")],
        admin_email="admin@reset.test",
    )
    invite = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={
            "email": "user@reset.test",
            "name": "Reset User",
            "role": "regional_manager",
            "stores": ["RST-001"],
        },
    )
    assert invite.status_code == 201
    invite_token = link_token(MEMORY_SENDER.messages[-1]["text"], "invite")
    accepted = env.client.post(
        f"{AUTH}/invites/accept", json={"token": invite_token, "password": PASSWORD}
    )
    assert accepted.status_code == 200
    old_token = env.client.post(
        f"{AUTH}/login", json={"username": "user@reset.test", "password": PASSWORD}
    ).json()["access_token"]

    # Unknown and malformed emails get the same 202 without emailing.
    before = len(MEMORY_SENDER.messages)
    for email in ("nobody@reset.test", "not-an-email"):
        resp = env.client.post(f"{AUTH}/password/forgot", json={"email": email})
        assert resp.status_code == 202
        assert resp.json()["message"].startswith("If that email matches")
    assert len(MEMORY_SENDER.messages) == before

    first = env.client.post(f"{AUTH}/password/forgot", json={"email": "user@reset.test"})
    assert first.status_code == 202
    first_token = link_token(MEMORY_SENDER.messages[-1]["text"], "reset")
    second = env.client.post(f"{AUTH}/password/forgot", json={"email": "user@reset.test"})
    assert second.status_code == 202
    second_token = link_token(MEMORY_SENDER.messages[-1]["text"], "reset")
    assert first_token not in second.text
    assert env.client.post(
        f"{AUTH}/password/reset", json={"token": first_token, "new_password": "new-password-123"}
    ).status_code == 400

    short = env.client.post(
        f"{AUTH}/password/reset", json={"token": second_token, "new_password": "short"}
    )
    assert short.status_code == 422
    reset = env.client.post(
        f"{AUTH}/password/reset",
        json={"token": second_token, "new_password": "new-password-123"},
    )
    assert reset.status_code == 200, reset.text
    assert reset.json() == {"status": "password_updated"}
    assert env.client.post(
        f"{AUTH}/password/reset",
        json={"token": second_token, "new_password": "new-password-456"},
    ).status_code == 400
    assert env.client.post(
        f"{AUTH}/login", json={"username": "user@reset.test", "password": PASSWORD}
    ).status_code == 401
    fresh_token = env.client.post(
        f"{AUTH}/login",
        json={"username": "user@reset.test", "password": "new-password-123"},
    ).json()["access_token"]
    assert env.client.get(f"{AUTH}/me", headers=bearer(fresh_token)).status_code == 200
    # Password reset bumped token_version: pre-reset tokens are dead.
    assert env.client.get(f"{AUTH}/me", headers=bearer(old_token)).status_code == 401

    # Persistent accounts take precedence over env LOCAL_USERS_JSON and never
    # fall through on a wrong password.
    env_users = [
        {
            "username": "user@reset.test",
            "password_hash": hash_password("legacy-password-999"),
            "role": "system_admin",
            "tenants": ["grocery_demo"],
            "stores": ["GR-VA-042"],
        },
        {
            "username": "legacy-only",
            "password_hash": hash_password("legacy-only-pass"),
            "role": "operator",
            "tenants": ["grocery_demo"],
            "stores": ["GR-VA-042"],
        },
    ]
    env.monkeypatch.setattr(settings, "LOCAL_USERS_JSON", json.dumps(env_users))

    shadowed = env.client.post(
        f"{AUTH}/login",
        json={"username": "user@reset.test", "password": "legacy-password-999"},
    )
    assert shadowed.status_code == 401
    persistent = env.client.post(
        f"{AUTH}/login",
        json={"username": "user@reset.test", "password": "new-password-123"},
    )
    assert persistent.status_code == 200, persistent.text
    me = env.client.get(
        f"{AUTH}/me", headers=bearer(persistent.json()["access_token"])
    ).json()
    assert me["role"] == "regional_manager"
    assert me["tenants"] == ["reset_chain"]
    assert "platform:admin" not in me["permissions"]

    legacy = env.client.post(
        f"{AUTH}/login", json={"username": "legacy-only", "password": "legacy-only-pass"}
    )
    assert legacy.status_code == 200
    legacy_me = env.client.get(
        f"{AUTH}/me", headers=bearer(legacy.json()["access_token"])
    ).json()
    assert legacy_me["role"] == "operator"
    assert legacy_me["tenants"] == ["grocery_demo"]

    # OIDC deployments defer identity flows to the IdP.
    env.monkeypatch.setattr(settings, "AUTH_MODE", "oidc")
    assert env.client.post(
        f"{AUTH}/login", json={"username": "user@reset.test", "password": "x"}
    ).status_code == 501
    assert env.client.post(
        f"{AUTH}/password/forgot", json={"email": "user@reset.test"}
    ).status_code == 503
    assert env.client.post(
        f"{AUTH}/password/reset", json={"token": "x", "new_password": "new-password-123"}
    ).status_code == 503
    assert env.client.post(
        f"{AUTH}/invites/accept", json={"token": "x", "password": PASSWORD}
    ).status_code == 503


# ----------------------------------------------------------- billing (Stripe)


class _FakeStripeResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        return self._body


def _fake_stripe_request_factory(calls: list):
    def fake_request(method, url, *, data=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url, "data": data, "headers": headers})
        if url.endswith("/customers"):
            return _FakeStripeResponse(200, {"id": "cus_test_1"})
        if url.endswith("/checkout/sessions"):
            return _FakeStripeResponse(
                200, {"id": "cs_test_1", "url": "https://checkout.stripe.test/cs_test_1"}
            )
        if url.endswith("/billing_portal/sessions"):
            return _FakeStripeResponse(200, {"url": "https://billing.stripe.test/portal"})
        if "/subscriptions/" in url and method == "GET":
            return _FakeStripeResponse(
                200, {"id": "sub_test_1", "items": {"data": [{"id": "si_test_1"}]}}
            )
        if "/subscriptions/" in url and method == "POST":
            return _FakeStripeResponse(200, {"id": "sub_test_1"})
        raise AssertionError(f"unexpected Stripe call {method} {url}")

    return fake_request


def _stripe_signature(payload: bytes, secret: str = STRIPE_WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    signed = f"{ts}.".encode("utf-8") + payload
    signature = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={signature}"


def _post_webhook(client, event: dict, *, secret: str = STRIPE_WEBHOOK_SECRET, timestamp: int | None = None):
    payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if secret is not None:
        headers["Stripe-Signature"] = _stripe_signature(payload, secret, timestamp)
    return client.post(WEBHOOK, content=payload, headers=headers)


def test_stripe_checkout_portal_webhooks_and_reconciliation(env):
    platform = legacy_token()
    catalog = env.client.get(f"{PUBLIC}/plans").json()["plans"]
    assert any(plan["code"] == "starter" for plan in catalog)

    # Billing disabled: checkout/portal refuse instead of pretending to charge.
    not_configured = env.client.post(
        f"{BUSINESS}/subscription/checkout",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo", "plan_code": "starter"},
    )
    assert not_configured.status_code == 503
    no_customer = env.client.post(
        f"{BUSINESS}/subscription/portal",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo"},
    )
    assert no_customer.status_code == 409

    env.monkeypatch.setattr(settings, "BILLING_PROVIDER", "stripe")
    env.monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", STRIPE_SECRET_KEY)
    env.monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", STRIPE_WEBHOOK_SECRET)
    env.monkeypatch.setattr(settings, "STRIPE_PRICE_AUDIT", "price_test_audit")
    env.monkeypatch.setattr(settings, "STRIPE_PRICE_STARTER", "price_test_starter")
    env.monkeypatch.setattr(settings, "STRIPE_PRICE_GROWTH", "price_test_growth")
    calls: list = []
    env.monkeypatch.setattr(billing.httpx, "request", _fake_stripe_request_factory(calls))

    # Missing price id fails closed with 503.
    missing_price = env.client.post(
        f"{BUSINESS}/subscription/checkout",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo", "plan_code": "scale"},
    )
    assert missing_price.status_code == 503
    internal = env.client.post(
        f"{BUSINESS}/subscription/checkout",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo", "plan_code": "internal"},
    )
    assert internal.status_code == 422
    unknown = env.client.post(
        f"{BUSINESS}/subscription/checkout",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo", "plan_code": "unknown"},
    )
    assert unknown.status_code == 404

    checkout = env.client.post(
        f"{BUSINESS}/subscription/checkout",
        headers=bearer(platform),
        json={
            "tenant_id": "grocery_demo",
            "plan_code": "starter",
            "billing_email": "Billing@Grocery.test",
        },
    )
    assert checkout.status_code == 200, checkout.text
    checkout_body = checkout.json()
    assert checkout_body["url"] == "https://checkout.stripe.test/cs_test_1"
    assert checkout_body["mode"] == "subscription"
    assert checkout_body["billing_mode"] == "subscription"
    assert checkout_body["quantity"] == 1
    assert checkout_body["plan_code"] == "starter"
    assert "external_subscription_id" not in checkout.text

    customer_call = next(call for call in calls if call["url"].endswith("/customers"))
    assert customer_call["data"]["metadata[tenant_id]"] == "grocery_demo"
    assert customer_call["data"]["email"] == "billing@grocery.test"
    session_call = next(call for call in calls if call["url"].endswith("/checkout/sessions"))
    assert session_call["data"]["mode"] == "subscription"
    assert session_call["data"]["customer"] == "cus_test_1"
    assert session_call["data"]["line_items[0][price]"] == "price_test_starter"
    assert session_call["data"]["line_items[0][quantity]"] == "1"
    assert session_call["data"]["metadata[tenant_id]"] == "grocery_demo"
    assert session_call["data"]["subscription_data[metadata][tenant_id]"] == "grocery_demo"
    assert session_call["data"]["subscription_data[metadata][store_limit]"] == "10"
    assert session_call["headers"]["Authorization"] == f"Bearer {STRIPE_SECRET_KEY}"

    with env.Session() as db:
        sub = db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one()
        assert sub.status == "INCOMPLETE"
        assert sub.external_customer_id == "cus_test_1"
        assert sub.external_subscription_id is None
        assert sub.billing_email == "billing@grocery.test"

    # One-time audit checkout uses payment mode and does not disturb the
    # existing subscription's plan state until the webhook confirms it.
    calls.clear()
    one_time = env.client.post(
        f"{BUSINESS}/subscription/checkout",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo", "plan_code": "audit"},
    )
    assert one_time.status_code == 200, one_time.text
    assert one_time.json()["mode"] == "payment"
    assert one_time.json()["billing_mode"] == "one_time"
    assert one_time.json()["quantity"] == 1
    assert not any(call["url"].endswith("/customers") for call in calls)
    session_call = next(call for call in calls if call["url"].endswith("/checkout/sessions"))
    assert session_call["data"]["mode"] == "payment"
    assert session_call["data"]["line_items[0][price]"] == "price_test_audit"
    assert session_call["data"]["payment_intent_data[metadata][tenant_id]"] == "grocery_demo"
    with env.Session() as db:
        sub = db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one()
        assert sub.plan_code == "starter"
        assert sub.status == "INCOMPLETE"

    portal = env.client.post(
        f"{BUSINESS}/subscription/portal",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo"},
    )
    assert portal.status_code == 200, portal.text
    assert portal.json()["url"] == "https://billing.stripe.test/portal"
    portal_call = next(call for call in calls if call["url"].endswith("/billing_portal/sessions"))
    assert portal_call["data"]["customer"] == "cus_test_1"

    # Webhook signature and payload validation.
    payload = b'{"id":"evt_x"}'
    missing_sig = env.client.post(WEBHOOK, content=payload)
    assert missing_sig.status_code == 400
    bad_sig = env.client.post(
        WEBHOOK, content=payload, headers={"Stripe-Signature": "t=1,v1=deadbeef"}
    )
    assert bad_sig.status_code == 400
    malformed_sig = env.client.post(
        WEBHOOK, content=payload, headers={"Stripe-Signature": "nonsense"}
    )
    assert malformed_sig.status_code == 400
    stale = env.client.post(
        WEBHOOK,
        content=payload,
        headers={"Stripe-Signature": _stripe_signature(payload, timestamp=int(time.time()) - 3600)},
    )
    assert stale.status_code == 400
    signed_bad_json = env.client.post(
        WEBHOOK,
        content=b"not-json",
        headers={"Stripe-Signature": _stripe_signature(b"not-json")},
    )
    assert signed_bad_json.status_code == 400
    missing_fields = _post_webhook(env.client, {"type": "checkout.session.completed"})
    assert missing_fields.status_code == 400

    checkout_event = {
        "id": "evt_checkout_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_1",
                "mode": "subscription",
                "customer": "cus_test_1",
                "subscription": "sub_test_1",
                "customer_details": {"email": "billing@grocery.test"},
                "metadata": {"tenant_id": "grocery_demo", "plan_code": "starter"},
                "client_reference_id": "grocery_demo",
            }
        },
    }
    applied = _post_webhook(env.client, checkout_event)
    assert applied.status_code == 200, applied.text
    assert applied.json()["status"] == "processed"
    assert applied.json()["outcome"] == "APPLIED"
    with env.Session() as db:
        sub = db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one()
        assert sub.status == "ACTIVE"
        assert sub.plan_code == "starter"
        assert sub.quantity == 1
        assert sub.store_limit == 10
        assert sub.external_customer_id == "cus_test_1"
        assert sub.external_subscription_id == "sub_test_1"
        event_row = db.query(BillingEvent).filter(BillingEvent.event_id == "evt_checkout_1").one()
        assert event_row.status == "PROCESSED"
        assert event_row.processed_at is not None
    sub_view = env.client.get(
        f"{BUSINESS}/subscription?tenant_id=grocery_demo", headers=bearer(platform)
    )
    assert sub_view.status_code == 200
    assert sub_view.json()["status"] == "ACTIVE"
    assert "external_customer_id" not in sub_view.text
    assert "external_subscription_id" not in sub_view.text

    # Replay is idempotent.
    replay = _post_webhook(env.client, checkout_event)
    assert replay.status_code == 200
    assert replay.json()["status"] == "duplicate"
    assert db_scalar(env, BillingEvent, BillingEvent.event_id == "evt_checkout_1") == 1

    # Adding a store syncs quantity to Stripe for an active subscription.
    calls.clear()
    added = env.client.post(
        f"{PLATFORM}/tenants/grocery_demo/stores",
        headers=bearer(platform),
        json=store_payload("GR-NEW-1"),
    )
    assert added.status_code == 201, added.text
    assert added.json()["billing_sync_warning"] is None
    assert added.json()["subscription"]["quantity"] == 2
    sub_calls = [call for call in calls if "/subscriptions/sub_test_1" in call["url"]]
    assert [call["method"] for call in sub_calls] == ["GET", "POST"]
    assert sub_calls[1]["data"]["items[0][id]"] == "si_test_1"
    assert sub_calls[1]["data"]["items[0][quantity]"] == "2"
    assert sub_calls[1]["data"]["proration_behavior"] == "create_prorations"

    # Subscription lifecycle + invoice events.
    def subscription_event(event_id: str, event_type: str, **obj_extra):
        obj = {
            "id": "sub_test_1",
            "customer": "cus_test_1",
            "status": "past_due",
            "metadata": {"tenant_id": "grocery_demo", "plan_code": "starter"},
            "items": {"data": [{"quantity": 2}]},
            "current_period_end": 1893456000,
            "cancel_at_period_end": True,
        }
        obj.update(obj_extra)
        return {"id": event_id, "type": event_type, "data": {"object": obj}}

    updated = _post_webhook(
        env.client, subscription_event("evt_sub_updated", "customer.subscription.updated")
    )
    assert updated.status_code == 200 and updated.json()["outcome"] == "APPLIED"
    with env.Session() as db:
        sub = db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one()
        assert sub.status == "PAST_DUE"
        assert sub.quantity == 2
        assert sub.cancel_at_period_end is True
        period_end = sub.current_period_end
        if period_end.tzinfo is None:
            period_end = period_end.replace(tzinfo=timezone.utc)
        assert period_end == datetime.fromtimestamp(1893456000, tz=timezone.utc)

    paid = _post_webhook(
        env.client,
        {"id": "evt_invoice_paid", "type": "invoice.paid", "data": {"object": {"subscription": "sub_test_1"}}},
    )
    assert paid.status_code == 200 and paid.json()["outcome"] == "APPLIED"
    with env.Session() as db:
        assert db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one().status == "ACTIVE"

    failed = _post_webhook(
        env.client,
        {
            "id": "evt_invoice_failed",
            "type": "invoice.payment_failed",
            "data": {"object": {"parent": {"subscription_details": {"subscription": "sub_test_1"}}}},
        },
    )
    assert failed.status_code == 200 and failed.json()["outcome"] == "APPLIED"
    with env.Session() as db:
        assert db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one().status == "PAST_DUE"

    deleted = _post_webhook(
        env.client,
        subscription_event("evt_sub_deleted", "customer.subscription.deleted", status="canceled"),
    )
    assert deleted.status_code == 200 and deleted.json()["outcome"] == "APPLIED"
    with env.Session() as db:
        assert db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one().status == "CANCELED"
    # A late invoice.paid cannot resurrect a canceled subscription.
    late_paid = _post_webhook(
        env.client,
        {"id": "evt_invoice_paid_2", "type": "invoice.paid", "data": {"object": {"subscription": "sub_test_1"}}},
    )
    assert late_paid.status_code == 200 and late_paid.json()["outcome"] == "APPLIED"
    with env.Session() as db:
        assert db.query(Subscription).filter(Subscription.tenant_id == "grocery_demo").one().status == "CANCELED"

    ignored = _post_webhook(
        env.client,
        {
            "id": "evt_unknown_sub",
            "type": "customer.subscription.updated",
            "data": {"object": {"id": "sub_missing", "status": "active"}},
        },
    )
    assert ignored.status_code == 200 and ignored.json()["outcome"] == "IGNORED"
    with env.Session() as db:
        row = db.query(BillingEvent).filter(BillingEvent.event_id == "evt_unknown_sub").one()
        assert row.status == "IGNORED"
    ignored_again = _post_webhook(
        env.client,
        {
            "id": "evt_unknown_sub",
            "type": "customer.subscription.updated",
            "data": {"object": {"id": "sub_missing", "status": "active"}},
        },
    )
    assert ignored_again.status_code == 200 and ignored_again.json()["status"] == "duplicate"

    # Failed event application is recorded and can be retried safely.
    original_apply = billing._apply_stripe_event

    def boom(db, event_type, obj):
        raise RuntimeError("transient billing error")

    env.monkeypatch.setattr(billing, "_apply_stripe_event", boom)
    retry_event = {
        "id": "evt_retry_1",
        "type": "customer.subscription.updated",
        "data": {"object": {"id": "sub_missing"}},
    }
    with env.Session() as db:
        with pytest.raises(RuntimeError):
            billing.process_stripe_event(db, retry_event)
    with env.Session() as db:
        failed_row = db.query(BillingEvent).filter(BillingEvent.event_id == "evt_retry_1").one()
        assert failed_row.status == "FAILED"
        assert "transient" in failed_row.error
    env.monkeypatch.setattr(billing, "_apply_stripe_event", original_apply)
    retried = _post_webhook(env.client, retry_event)
    assert retried.status_code == 200
    assert retried.json()["status"] == "processed"
    assert retried.json()["outcome"] == "IGNORED"

    # Missing webhook secret fails closed with 503.
    env.monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    assert _post_webhook(env.client, checkout_event, secret="anything").status_code == 503

    # Provider errors surface as 502 instead of blaming the caller.
    env.monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", STRIPE_WEBHOOK_SECRET)

    def failing_request(method, url, *, data=None, headers=None, timeout=None):
        return _FakeStripeResponse(400, {"error": {"message": "No such customer"}})

    env.monkeypatch.setattr(billing.httpx, "request", failing_request)
    bad_portal = env.client.post(
        f"{BUSINESS}/subscription/portal",
        headers=bearer(platform),
        json={"tenant_id": "grocery_demo"},
    )
    assert bad_portal.status_code == 502
    assert "No such customer" in bad_portal.json()["detail"]

    billing_events = env.client.get(
        f"{PLATFORM}/billing/events", headers=bearer(platform)
    )
    assert billing_events.status_code == 200
    event_ids = {row["event_id"] for row in billing_events.json()["events"]}
    assert {"evt_checkout_1", "evt_sub_updated", "evt_retry_1"} <= event_ids
    assert "payload" not in billing_events.text


# ---------------------------------------------------------- email outbox


def test_email_outbox_skips_without_provider_and_retries(env):
    env.monkeypatch.setattr(settings, "EMAIL_PROVIDER", "none")
    lead = env.client.post(
        f"{PUBLIC}/audit-requests",
        json={
            "company": "Outbox Grocer",
            "contact_name": "Sam",
            "email": "sam@outbox.test",
            "stores": 2,
            "consent": True,
        },
    )
    assert lead.status_code == 201
    with env.Session() as db:
        row = db.query(EmailOutbox).one()
        assert row.status == "SKIPPED"
        assert row.attempts == 1
        assert row.sent_at is None
        message_id = row.id

    platform = legacy_token()
    listed = env.client.get(f"{PLATFORM}/email-outbox", headers=bearer(platform))
    assert listed.status_code == 200, listed.text
    message = listed.json()["messages"][0]
    assert message["id"] == message_id
    assert message["status"] == "SKIPPED"
    assert "text_body" not in message
    assert "Thank you for your interest" not in listed.text

    env.monkeypatch.setattr(settings, "EMAIL_PROVIDER", "memory")
    retried = env.client.post(
        f"{PLATFORM}/email-outbox/{message_id}/retry", headers=bearer(platform)
    )
    assert retried.status_code == 200, retried.text
    assert retried.json() == {"queued": True, "id": message_id}
    with env.Session() as db:
        row = db.get(EmailOutbox, message_id)
        assert row.status == "SENT"
        assert row.attempts == 2
        assert row.sent_at is not None
    assert MEMORY_SENDER.messages[-1]["to"] == "sam@outbox.test"
    assert "Thank you" in MEMORY_SENDER.messages[-1]["text"]

    already_sent = env.client.post(
        f"{PLATFORM}/email-outbox/{message_id}/retry", headers=bearer(platform)
    )
    assert already_sent.status_code == 409
    assert env.client.post(
        f"{PLATFORM}/email-outbox/999999/retry", headers=bearer(platform)
    ).status_code == 404
    assert env.client.post(
        f"{PLATFORM}/email-outbox/{message_id}/retry", headers=bearer(legacy_token(role="operator"))
    ).status_code == 403


# ------------------------------------------------------ export + offboarding


def test_offboarding_removes_mutable_tenant_data_and_retains_append_only_audit(env):
    platform = legacy_token()
    admin_token = provision_tenant(
        env,
        "offboard_me",
        stores=[store_payload("OFF-001")],
        admin_email="admin@offboard.test",
        sku_prefix="OFF-",
    )
    pending = env.client.post(
        f"{BUSINESS}/users/invites",
        headers=bearer(admin_token),
        json={
            "email": "pending@offboard.test",
            "name": "Pending",
            "role": "operator",
            "stores": ["OFF-001"],
        },
    )
    assert pending.status_code == 201
    forgot = env.client.post(
        f"{AUTH}/password/forgot", json={"email": "admin@offboard.test"}
    )
    assert forgot.status_code == 202

    now = datetime.now(timezone.utc)
    with env.Session() as db:
        supplier = Supplier(name="Offboard Supplier", lead_time_days=5)
        db.add(supplier)
        db.flush()
        db.add(
            InventoryItem(
                sku="OFF-1",
                name="Offboard Item",
                quantity=5,
                reorder_point=1,
                unit_cost=2.0,
                category="dairy",
                version=1,
            )
        )
        db.add(ProductPrice(sku="OFF-1", store_id="OFF-001", unit_price=2.5))
        db.add(ShelfLifeRule(tenant_id="offboard_me", category="dairy", shelf_life_days=7))
        lot = InventoryLot(
            tenant_id="offboard_me",
            store_id="OFF-001",
            sku="OFF-1",
            lot_code="LOT-1",
            quantity_received=5,
            quantity_remaining=5,
            expiration_date=date(2027, 1, 15),
        )
        db.add(lot)
        db.flush()
        db.add(
            LotMovement(
                tenant_id="offboard_me",
                store_id="OFF-001",
                sku="OFF-1",
                lot_id=lot.id,
                lot_code="LOT-1",
                delta=5,
                reason="RECEIPT",
                actor="test",
            )
        )
        db.add(
            Recommendation(
                uid="rec_offboard_me_OFF-001_1",
                tenant_id="offboard_me",
                store_id="OFF-001",
                plane="intelligence",
                kind="REPLENISHMENT",
                subject_type="sku",
                subject_id="OFF-1",
                summary="Reorder OFF-1",
                created_by="test",
            )
        )
        db.add(InventoryLedgerEntry(sku="OFF-1", store_id="OFF-001", delta=5, reason="RECEIPT", actor="test"))
        db.add(
            WasteRecord(
                sku="OFF-1",
                store_id="OFF-001",
                quantity=1,
                reason="EXPIRED",
                disposition="DISCARDED",
                recorded_by="test",
            )
        )
        db.add(
            EdgeEvent(
                event_id="evt-off-1",
                idempotency_key="idem-off-1",
                tenant_id="offboard_me",
                store_id="OFF-001",
                source_system="pos",
                source_device_id="dev-off-1",
                event_type="SALE",
                schema_version="1",
                source_seq=1,
                occurred_at=now,
                received_at=now,
                correlation_id="corr-off-1",
                payload_hash="hash-off-1",
                payload="{}",
            )
        )
        db.add(EdgeOutbox(event_id="evt-off-1", payload_hash="hash-off-1"))
        po = PurchaseOrder(
            po_number="OFF-PO-1",
            supplier_id=supplier.id,
            store_id="OFF-001",
            status="DRAFT",
            created_by="test",
        )
        db.add(po)
        db.flush()
        db.add(
            PurchaseOrderLine(
                po_id=po.id, sku="OFF-1", quantity_ordered=5, quantity_received=0, unit_cost=1.5
            )
        )
        db.add(
            VendorMessage(
                supplier_id=supplier.id,
                po_number="OFF-PO-1",
                direction="TO_VENDOR",
                subject="PO OFF-PO-1",
                body="Please deliver",
                author="test",
            )
        )
        order = CommerceOrder(
            order_ref="OFF-ORD-1",
            store_id="OFF-001",
            channel="pos",
            status="PAID",
            subtotal=2.5,
            total=2.5,
        )
        db.add(order)
        db.flush()
        db.add(
            CommerceOrderLine(
                order_id=order.id, sku="OFF-1", quantity=1, unit_price=2.5, line_total=2.5
            )
        )
        db.add_all(
            [
                EdgePolicyBundle(
                    bundle_id="bundle-off-1",
                    policy_version=1,
                    key_id="kid-off",
                    tenant_id="offboard_me",
                    store_id="OFF-001",
                    issued_at=now,
                    expires_at=now + timedelta(days=1),
                    signature="sig",
                    bundle="{}",
                    installed_by="test",
                ),
                CloudStoreWatermark(
                    tenant_id="offboard_me",
                    store_id="OFF-001",
                    last_acked_seq=1,
                    last_verified_audit_hash="tip",
                ),
                CloudIngestedEvent(
                    tenant_id="offboard_me",
                    store_id="OFF-001",
                    event_id="evt-off-1",
                    recovery_session_id="rec-session-off-1",
                    payload_hash="hash-off-1",
                ),
                CloudStoreInventory(
                    tenant_id="offboard_me",
                    store_id="OFF-001",
                    sku="OFF-1",
                    on_hand_qty=5,
                    version=1,
                ),
                EdgeIncident(
                    incident_key="inc-off-1",
                    tenant_id="offboard_me",
                    store_id="OFF-001",
                    architecture="amd64",
                ),
            ]
        )
        db.commit()

    # Export contains the tenant's data but never hashes, tokens or email bodies.
    export = env.client.get(f"{PLATFORM}/tenants/offboard_me/export", headers=bearer(platform))
    assert export.status_code == 200, export.text
    exported = export.json()
    assert exported["tenant"]["tenant_id"] == "offboard_me"
    assert len(exported["stores"]) == 1
    assert exported["users"][0]["email"] == "admin@offboard.test"
    assert exported["invites"][0]["email"] == "admin@offboard.test"
    assert exported["invites"][0]["accepted"] is True
    assert exported["invites"][1]["email"] == "pending@offboard.test"
    assert exported["invites"][1]["accepted"] is False
    assert [row["sku"] for row in exported["inventory_items"]] == ["OFF-1"]
    assert len(exported["inventory_ledger"]) == 1
    assert len(exported["waste_records"]) == 1
    assert len(exported["edge_events"]) == 1
    assert len(exported["purchase_orders"]) == 1
    assert len(exported["commerce_orders"]) == 1
    raw_export = export.text
    for forbidden in (
        "password_hash",
        "token_hash",
        "text_body",
        "hash_password",
        "pbkdf2_sha256",
    ):
        assert forbidden not in raw_export
    assert "grocery_demo" not in raw_export

    # Only a platform admin can offboard, and confirmation must match exactly.
    assert env.client.post(
        f"{PLATFORM}/tenants/offboard_me/offboard",
        headers=bearer(admin_token),
        json={"confirm_tenant_id": "offboard_me", "purge": True},
    ).status_code == 403
    assert env.client.post(
        f"{PLATFORM}/tenants/offboard_me/offboard",
        headers=bearer(platform),
        json={"confirm_tenant_id": "wrong", "purge": True},
    ).status_code == 422
    assert env.client.post(
        f"{PLATFORM}/tenants/offboard_me/offboard",
        headers=bearer(platform),
        json={"confirm_tenant_id": "offboard_me", "purge": False},
    ).status_code == 422

    with env.Session() as db:
        order_ids = [
            row[0]
            for row in db.query(CommerceOrder.id)
            .filter(CommerceOrder.order_ref == "OFF-ORD-1")
            .all()
        ]
        po_ids = [
            row[0]
            for row in db.query(PurchaseOrder.id)
            .filter(PurchaseOrder.po_number == "OFF-PO-1")
            .all()
        ]

    offboarded = env.client.post(
        f"{PLATFORM}/tenants/offboard_me/offboard",
        headers=bearer(platform),
        json={"confirm_tenant_id": "offboard_me", "purge": True},
    )
    assert offboarded.status_code == 200, offboarded.text
    result = offboarded.json()
    assert result["status"] == "offboarded"
    assert result["retained_append_only"] == {
        "waste_records": 1,
        "inventory_ledger": 1,
        "edge_events": 1,
        "vendor_messages": 1,
    }
    deleted = result["deleted"]
    for key in (
        "users",
        "invites",
        "subscriptions",
        "email_outbox",
        "password_resets",
        "stores",
        "tenants",
        "inventory_items",
        "product_prices",
        "shelf_life_rules",
        "inventory_lots",
        "lot_movements",
        "recommendations",
        "edge_outbox",
        "edge_policy_bundles",
        "cloud_store_watermarks",
        "cloud_ingested_events",
        "cloud_store_inventory",
        "int_edge_incidents",
        "purchase_orders",
        "purchase_order_lines",
        "commerce_orders",
        "commerce_order_lines",
    ):
        assert deleted[key] >= 1, (key, deleted)
    assert deleted["tenants"] == 1
    assert deleted["users"] == 1

    with env.Session() as db:
        assert db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == "offboard_me").count() == 0
        assert db.query(ConsoleStore).filter(ConsoleStore.tenant_id == "offboard_me").count() == 0
        assert db.query(BusinessUser).filter(BusinessUser.tenant_id == "offboard_me").count() == 0
        assert db.query(UserInvite).filter(UserInvite.tenant_id == "offboard_me").count() == 0
        assert db.query(Subscription).filter(Subscription.tenant_id == "offboard_me").count() == 0
        assert db.query(PasswordReset).count() == 0
        assert db.query(EmailOutbox).filter(
            EmailOutbox.to_email.in_(["admin@offboard.test", "pending@offboard.test"])
        ).count() == 0
        assert db.query(InventoryItem).filter(InventoryItem.sku == "OFF-1").count() == 0
        assert db.query(ProductPrice).filter(ProductPrice.sku == "OFF-1").count() == 0
        assert db.query(ShelfLifeRule).filter(ShelfLifeRule.tenant_id == "offboard_me").count() == 0
        assert db.query(InventoryLot).filter(InventoryLot.tenant_id == "offboard_me").count() == 0
        assert db.query(LotMovement).filter(LotMovement.tenant_id == "offboard_me").count() == 0
        assert db.query(Recommendation).filter(Recommendation.tenant_id == "offboard_me").count() == 0
        assert db.query(EdgeOutbox).filter(EdgeOutbox.event_id == "evt-off-1").count() == 0
        assert db.query(PurchaseOrder).filter(PurchaseOrder.po_number == "OFF-PO-1").count() == 0
        assert db.query(PurchaseOrderLine).filter(PurchaseOrderLine.po_id.in_(po_ids)).count() == 0
        assert db.query(CommerceOrder).filter(CommerceOrder.order_ref == "OFF-ORD-1").count() == 0
        assert (
            db.query(CommerceOrderLine)
            .filter(CommerceOrderLine.order_id.in_(order_ids))
            .count()
            == 0
        )
        assert db.query(EdgePolicyBundle).filter(EdgePolicyBundle.tenant_id == "offboard_me").count() == 0
        assert db.query(CloudStoreWatermark).filter(CloudStoreWatermark.tenant_id == "offboard_me").count() == 0
        assert db.query(CloudIngestedEvent).filter(CloudIngestedEvent.tenant_id == "offboard_me").count() == 0
        assert db.query(CloudStoreInventory).filter(CloudStoreInventory.tenant_id == "offboard_me").count() == 0
        assert db.query(CloudReconciliationQuarantine).count() == 0
        assert db.query(EdgeIncident).filter(EdgeIncident.tenant_id == "offboard_me").count() == 0

        # Append-only audit records remain (as required by triggers/retention).
        assert db.query(WasteRecord).filter(WasteRecord.store_id == "OFF-001").count() == 1
        assert db.query(InventoryLedgerEntry).filter(InventoryLedgerEntry.store_id == "OFF-001").count() == 1
        assert db.query(EdgeEvent).filter(EdgeEvent.tenant_id == "offboard_me").count() == 1
        assert db.query(VendorMessage).filter(VendorMessage.po_number == "OFF-PO-1").count() == 1
        # Demo tenants are untouched.
        assert db.query(ConsoleTenant).filter(ConsoleTenant.tenant_id == "grocery_demo").count() == 1

    assert env.client.get(f"{PLATFORM}/tenants/offboard_me", headers=bearer(platform)).status_code == 404
    assert env.client.get(f"{AUTH}/me", headers=bearer(admin_token)).status_code == 401
    assert env.client.post(
        f"{PLATFORM}/tenants/offboard_me/offboard",
        headers=bearer(platform),
        json={"confirm_tenant_id": "offboard_me", "purge": True},
    ).status_code == 404
