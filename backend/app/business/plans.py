"""Commercial plan catalog.

Prices mirror the go-to-market offer: a paid audit, a paid pilot, then a
per-store monthly subscription with an implementation fee. Plans are code, not
database rows, so a pricing change is reviewable in git. Actual money movement
is delegated to the billing provider (Stripe) or handled manually for early
design-partner contracts.

No values here are secrets. Stripe price IDs come from environment settings so
test and production catalogs can differ.
"""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    description: str
    billing_mode: str  # subscription | one_time
    base_price: float
    price_per_store: float
    currency: str
    store_limit: int
    trial_days: int
    implementation_fee: float
    duration_days: int | None
    features: tuple[str, ...]
    public: bool = True


PLANS: dict[str, Plan] = {
    "audit": Plan(
        code="audit",
        name="Operations Audit",
        description="Read-only waste, expiry and replenishment baseline for one chain.",
        billing_mode="one_time",
        base_price=2500.0,
        price_per_store=0.0,
        currency="USD",
        store_limit=5,
        trial_days=0,
        implementation_fee=0.0,
        duration_days=21,
        features=(
            "Read-only data review",
            "Waste and expiry baseline",
            "Replenishment opportunity map",
            "Prioritized 90-day action plan",
        ),
    ),
    "pilot": Plan(
        code="pilot",
        name="Governed Pilot",
        description="One to three stores running governed replenishment and freshness workflows.",
        billing_mode="one_time",
        base_price=7500.0,
        price_per_store=0.0,
        currency="USD",
        store_limit=3,
        trial_days=0,
        implementation_fee=0.0,
        duration_days=30,
        features=(
            "Up to three stores",
            "Guided onboarding",
            "Approve-then-execute governance",
            "Shelf-life and waste tracking",
            "Pilot review and rollout plan",
        ),
    ),
    "starter": Plan(
        code="starter",
        name="Starter",
        description="For independent grocers and specialty chains getting started.",
        billing_mode="subscription",
        base_price=0.0,
        price_per_store=499.0,
        currency="USD",
        store_limit=10,
        trial_days=30,
        implementation_fee=5000.0,
        duration_days=None,
        features=(
            "Up to 10 stores",
            "Shelf-life rules and FEFO",
            "Waste logging and audit trail",
            "Governed recommendations",
            "Email support",
        ),
    ),
    "growth": Plan(
        code="growth",
        name="Growth",
        description="For multi-store operators standardizing replenishment.",
        billing_mode="subscription",
        base_price=0.0,
        price_per_store=399.0,
        currency="USD",
        store_limit=25,
        trial_days=30,
        implementation_fee=7500.0,
        duration_days=None,
        features=(
            "Up to 25 stores",
            "Everything in Starter",
            "Regional approval routing",
            "Expiration risk reporting",
            "Priority support",
        ),
    ),
    "scale": Plan(
        code="scale",
        name="Scale",
        description="For larger regional chains with integration requirements.",
        billing_mode="subscription",
        base_price=0.0,
        price_per_store=299.0,
        currency="USD",
        store_limit=100,
        trial_days=30,
        implementation_fee=15000.0,
        duration_days=None,
        features=(
            "Up to 100 stores",
            "Everything in Growth",
            "Integration planning",
            "Dedicated onboarding",
        ),
    ),
    "internal": Plan(
        code="internal",
        name="Internal / Demo",
        description="Non-billable staging and demonstration tenant.",
        billing_mode="subscription",
        base_price=0.0,
        price_per_store=0.0,
        currency="USD",
        store_limit=1000,
        trial_days=0,
        implementation_fee=0.0,
        duration_days=None,
        features=("Demo data",),
        public=False,
    ),
}

DEFAULT_EXISTING_TENANT_PLAN = "internal"


def get_plan(code: str) -> Plan:
    plan = PLANS.get((code or "").strip().lower())
    if plan is None:
        from app.business.errors import BusinessError

        raise BusinessError(404, f"Unknown plan {code!r}")
    return plan


def store_price_setting(plan: Plan) -> str:
    return f"STRIPE_PRICE_{plan.code.upper()}"


def plan_to_dict(plan: Plan) -> dict:
    data = asdict(plan)
    data["features"] = list(plan.features)
    return data


def public_plans() -> list[dict]:
    return [plan_to_dict(plan) for plan in PLANS.values() if plan.public]
