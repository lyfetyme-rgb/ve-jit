# Production Readiness

This document tracks the four phases from the readiness review.

## Phase 1 — Identity and access ✅ (code complete)

Bearer auth (local HS256 / OIDC JWKS RS256), RBAC with approval/execution
separation, token-derived tenant/store scoping, token-bound actor, CSRF origin
checks, rate limiting. See `docs/IDENTITY_AUTHORIZATION.md`.

## Phase 2 — Infrastructure ✅ (code complete; deployment is yours)

- Secrets can be supplied via `*_FILE` mounts (`SECRET_KEY_FILE`,
  `POLICY_SIGNING_KEY_FILE`, `PAYMENT_PSP_TOKEN_FILE`, ...).
- `RATE_LIMIT_BACKEND=redis` gives a shared limiter across replicas; `memory`
  is the development fallback.
- `infrastructure/kubernetes/production/` overlay: 3 replicas, rolling update,
  non-root security context, resource limits, probes, ConfigMap and Secret
  references. **Set `DATABASE_URL` to managed PostgreSQL** — the base manifest's
  SQLite value is not valid with multiple replicas.
- Optional Postgres driver: `backend/requirements-postgres.txt`.

## Phase 3 — Integrations ✅ (boundary complete; vendors are external)

- Retailer loading is config-driven: `config/retailers.demo.json`,
  `RETAILER_CONFIG`, `tools/load_retailers.py`. No retailer names in code.
- Payment authorization boundary: `app/integrations/payments.py` with a no-op
  demo adapter and a tokenized PSP adapter. Cardholder data is rejected before
  parsing; only an opaque token is forwarded.
- The C++/Go sidecars and the verified recovery flow are unchanged.

## Phase 4 — Assurance and rollout ✅ (artifacts complete; certification external)

- Load harness: `tools/load_test.py` (p50/p95/p99, rps, errors).
- Alerts: `infrastructure/monitoring/alerts.yaml`.
- Runbook: `docs/RUNBOOK.md`; staged rollout: `docs/ROLLOUT_PLAN.md`.
- Honest scope gap list: `docs/PCI_GAP_ASSESSMENT.md`.

## Still external (cannot be completed in code)

| Item | Owner |
|---|---|
| Managed Postgres, Redis, vault and TLS ingress | Your platform team |
| OIDC tenant configuration | Your IdP admin |
| PCI DSS assessment / QSA | Qualified assessor |
| Retailer API contracts and trademark permission | Legal / vendor relations |
| PSP merchant account and credentials | Your payment team |
| Hardware/EMV certification | Device vendor |

## Commercial control plane

The commercial backend supports selling and operating the hosted product
around the three planes: public plans and consent-based audit-request intake,
platform tenant provisioning with plan/store limits, persistent tenant users
and single-use invites, password resets, Stripe checkout/portal and
signature-verified idempotent webhooks, transactional email outbox, tenant
export and append-only-safe offboarding. It does not change the rule that
Commerce owns customer transactions, Operations executes authorized actions
and Intelligence only recommends.

### Configuration

| Setting | Purpose |
|---|---|
| `PUBLIC_APP_URL` | Base URL used in invite and password-reset links (e.g. the Vercel console origin) |
| `SALES_EMAIL` | Receives new audit-request notifications; blank still stores the lead and sends the submitter acknowledgment |
| `EMAIL_PROVIDER` | `none` (default; rows kept as `SKIPPED`), `smtp` or `resend`; `memory` is tests-only |
| `EMAIL_FROM`, `SMTP_*`, `RESEND_API_KEY` | Deliverability credentials; secrets can use `*_FILE` mounts (`SMTP_PASSWORD_FILE`, `RESEND_API_KEY_FILE`) |
| `BILLING_PROVIDER` | `none` (sales-assisted invoices) or `stripe` |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Stripe API + webhook signing secrets (never commit; `*_FILE` supported) |
| `STRIPE_PRICE_AUDIT`, `STRIPE_PRICE_PILOT` | One-time Checkout price IDs (`mode=payment`) |
| `STRIPE_PRICE_STARTER`, `STRIPE_PRICE_GROWTH`, `STRIPE_PRICE_SCALE` | Recurring per-store price IDs (`mode=subscription`); quantity = active store count |
| `MIN_PASSWORD_LENGTH` | Invite/password-reset minimum, floor 8 (default 12) |
| `INVITE_TTL_DAYS`, `PASSWORD_RESET_TTL_MINUTES` | Token lifetimes |

Checkout and portal fail closed (`503`/`409`) when Stripe is not configured
or a price ID is missing; email delivery records `SKIPPED` and can be retried
from the platform outbox. The Stripe webhook endpoint is
`POST /api/v1/billing/stripe/webhook` (subscribe to `checkout.session.completed`,
`customer.subscription.updated`, `customer.subscription.deleted`,
`invoice.paid`, `invoice.payment_failed`). Webhook replays are idempotent on
event id; failed applications are logged for safe retry.

### Plans, data and retention

- Plans are code in `backend/app/business/plans.py`; public catalog excludes
  `internal`. One-time plans (`audit`, `pilot`) preserve an existing tenant's
  operational store allowance; subscription checkouts leave paid state
  untouched until the webhook confirms payment.
- Tenant admins (`tenant_admin`) have `admin:*` only within their token's
  tenant; platform routes require explicit `platform:admin`,
  `platform:leads` or `platform:billing` permissions.
- Offboarding removes mutable/PII rows (tenant config, stores, users, invites,
  resets, outbox, subscriptions, lots, orders, projections) and retains
  append-only audit rows (`inventory_ledger`, `waste_records`, `edge_events`,
  `vendor_messages`) plus billing webhook logs, consistent with database
  triggers.
- Migration `0004_business_control_plane.sqlite.sql` mirrors the ORM models
  for SQLite installs; PostgreSQL creates the same tables at startup via
  `Base.metadata.create_all`.

### Still external

| Item | Owner |
|---|---|
| Email provider account and sender-domain verification | Your operations team |
| Stripe merchant account, products/prices and webhook secret | Your finance team |
| Privacy notice / terms for lead consent and retention | Legal |
| Managed Postgres backup/retention policy before customer data | Your platform team |

## Governed Claude advisor (Intelligence plane)

Claude (Anthropic Messages API) is an optional advisor for one tenant/store.
It receives a scoped snapshot (inventory, 28-day velocity, 14-day expiration
risk, 30-day waste totals, active supplier terms; no customer PII), has no
tools, and never executes. Model output is validated defensively and only
saved as `PROPOSED` recommendations through governance; a named human approves
and Operations executes. See `docs/CLAUDE_ADVISOR.md`.

### Configuration

| Setting | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Secret; set only in the API environment or an `ANTHROPIC_API_KEY_FILE` mount (never Git or Vercel) |
| `CLAUDE_ENABLED` | `true` by default; set `false` to disable without removing the key |
| `CLAUDE_MODEL` | Model ID (default `claude-sonnet-5-5`); `ANTHROPIC_VERSION` default `2026-10-21`; `ANTHROPIC_API_BASE` default `https://api.anthropic.com` |
| `CLAUDE_MAX_TOKENS`, `CLAUDE_TIMEOUT_SECONDS`, `CLAUDE_CONTEXT_MAX_SKUS`, `CLAUDE_MAX_RECOMMENDATIONS` | Response, timeout and context caps (defaults 2048, 30s, 40 SKUs, 5 proposals) |

Unset key or disabled advisor returns `503` on advise with no outbound call;
the status route reports readiness without secrets. Upstream failures map to
502/503/504 and never echo the key. Tests mock Anthropic HTTP; no network.

## Verification gates

- `python -m pytest` — full backend suite
- `python tools/scan_secrets.py` — must report PASS
- `python tools/load_retailers.py <catalog> --db <url>` — idempotent load
- `python tools/load_test.py --url <base> --duration 30 --concurrency 10`
- Four CI checks on every PR: `test`, `sync-go`, `hardware-adapter`, `typescript`
