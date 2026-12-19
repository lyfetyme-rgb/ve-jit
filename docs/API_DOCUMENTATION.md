# API Documentation

## Health
- `GET /health`
- `GET /health/live`
- `GET /health/ready`

## Inventory
- `GET /api/v1/inventory`
- `POST /api/v1/inventory`
- `PATCH /api/v1/inventory/{sku}`

## Queue
- `GET /api/v1/queue/recommendation`

## IoT
- `POST /api/v1/iot/normalize`

## Analytics
- `POST /api/v1/analytics/summary`

## JIT
- `GET /api/v1/jit/demo`
- `POST /api/v1/jit/emit-demo-event`

## Assurance
- `GET /api/v1/assurance/bengal/status` — static capability metadata (method/protocol version, modes, observation-only)
- `POST /api/v1/assurance/bengal/analyze` — redacted threat-mode assessment summary
- `POST /api/v1/assurance/bengal/eval` — fixed-corpus T&E metrics (confusion counts, F1, AUC, Wilson bounds); optional `min_f1`

## Three planes
Full contracts and examples: `docs/THREE_PLANES.md`.
Planes: `docs/THREE_PLANES.md`. Edge: `docs/EDGE_ARCHITECTURE.md`.
- `GET /api/v1/planes` — plane registry and governance rule
- `GET /api/v1/planes/{plane_id}` — `commerce` | `operations` | `intelligence`

## Edge (Vendarix)
Full contracts and examples: `docs/EDGE_ARCHITECTURE.md`.
- `GET /api/v1/edge/status` — continuity state + value + outbox depth + approved skills
- `GET /api/v1/edge/continuity/score` · `POST /api/v1/edge/continuity/transition`
- `GET /api/v1/edge/recovery/status` · `POST /api/v1/edge/recovery/connectivity-check` · `POST /api/v1/edge/recovery/hash-verification`
- `POST /api/v1/edge/recovery/watermark-replay` · `POST /api/v1/edge/recovery/cloud-ack` · `POST /api/v1/edge/recovery/reconcile` (ordered steps; ONLINE only after a completed session)
- `POST /api/v1/edge/devices/heartbeat` · `GET /api/v1/edge/devices`
- `POST /api/v1/edge/ingest` — adapter → manifest → fabric → outbox
- `GET /api/v1/edge/events` · `GET /api/v1/edge/events/{event_id}` · `POST /api/v1/edge/events/{event_id}/reconcile`
- `GET /api/v1/edge/outbox` · `GET /api/v1/edge/outbox/deltas` · `POST /api/v1/edge/outbox/drain` (honest dry-run unless `CLOUD_SYNC_URL` is set)
- `GET /api/v1/edge/checkpoints`
- `GET /api/v1/edge/policy/rules` · `POST /api/v1/edge/policy/rules` · `POST /api/v1/edge/policy/seed-defaults`
- `GET /api/v1/edge/skills` · `POST /api/v1/edge/skills/{name}/run`
- `GET /api/v1/edge/event-types`
- `GET /api/v1/edge/policy/keys` · `POST /api/v1/edge/policy/keys` · `POST /api/v1/edge/policy/keys/{kid}/activate` · `POST /api/v1/edge/policy/keys/{kid}/retire`
- `GET /api/v1/edge/policy/bundle` · `POST /api/v1/edge/policy/bundle/install` (Ed25519 verification + monotonic version enforced; flips the hard safety gate to bundle verification)

## Cloud
- `POST /api/v1/cloud/policy/bundles/sign` (requires `CLOUD_SIGNER_TOKEN` + `POLICY_SIGNING_KEY`; header `x-cloud-signer-token`)
- `POST /api/v1/cloud/recovery/sessions` — event-level ingestion: hash-chain continuity, batch idempotency (dedup ledger), aggregate SALE apply with CAS, quarantine-first HITL routing
- `POST /api/v1/cloud/edge-sync/watermark-replay` — batch-level fast path for sync-go-classified deltas: locked watermark row, idempotent retry short-circuit, per-event dedup, `COMMUTE_APPLY` with CAS + negative guard, `QUARANTINE` with deterministic `quar_<session>_<sku>` quarantine ids
- `GET /api/v1/cloud/watermarks` · `GET /api/v1/cloud/quarantine` · `POST /api/v1/cloud/quarantine/{quarantine_id}/resolve` (decision: `APPROVED_APPLY` | `REJECTED_VOID`; legacy `apply`/`discard` accepted)
- `POST /api/v1/cloud/inventory/seed` · `GET /api/v1/cloud/inventory`

## Commerce
- `POST /api/v1/commerce/prices` · `GET /api/v1/commerce/prices` · `GET /api/v1/commerce/prices/evaluate`
- `POST /api/v1/commerce/promotions` · `GET /api/v1/commerce/promotions`
- `POST /api/v1/commerce/loyalty/members` · `GET /api/v1/commerce/loyalty/members/{member_number}`
- `POST /api/v1/commerce/orders` · `GET /api/v1/commerce/orders` · `GET /api/v1/commerce/orders/{order_ref}`
- `GET /api/v1/commerce/orders/{order_ref}/receipt` · `POST /api/v1/commerce/orders/{order_ref}/cancel`
- `POST /api/v1/commerce/pos/transactions` (idempotent POS entry point)
- `POST /api/v1/commerce/ecommerce/orders` · `GET /api/v1/commerce/pos/status`

## Operations
- `GET /api/v1/operations/ledger` · `POST /api/v1/operations/adjustments` · `POST /api/v1/operations/waste`
- `POST /api/v1/operations/suppliers` · `GET /api/v1/operations/suppliers` · `GET /api/v1/operations/suppliers/{id}`
- `POST /api/v1/operations/purchase-orders` · `GET /api/v1/operations/purchase-orders` · `GET /api/v1/operations/purchase-orders/{po_number}`
- `POST /api/v1/operations/purchase-orders/{po_number}/approve` (approver ≠ creator)
- `POST /api/v1/operations/purchase-orders/{po_number}/cancel`
- `POST /api/v1/operations/receiving` (receive against approved PO; restocks + ledger)
- `POST /api/v1/operations/transfers` · `GET /api/v1/operations/transfers` · `POST /api/v1/operations/transfers/{ref}/ship` · `POST /api/v1/operations/transfers/{ref}/receive`
- `POST /api/v1/operations/vendors/{supplier_id}/messages` · `GET /api/v1/operations/vendors/{supplier_id}/messages`
- `POST /api/v1/operations/recommendations/{uid}/execute` (executes APPROVED intelligence recommendations only)
- `GET /api/v1/operations/actions` (authorized-action audit ledger)

## Intelligence
- `POST /api/v1/intelligence/forecast/demand`
- `GET /api/v1/intelligence/anomalies` (`?create_recommendations=true` to persist PROPOSED recommendations)
- `GET /api/v1/intelligence/shelf-availability`
- `GET /api/v1/intelligence/workforce-guidance`
- `GET /api/v1/intelligence/suppliers/{supplier_id}/scorecard`
- `GET /api/v1/intelligence/waste/summary`
- `GET /api/v1/intelligence/recommendations` · `POST /api/v1/intelligence/recommendations`
- `GET /api/v1/intelligence/recommendations/{uid}` · `POST /api/v1/intelligence/recommendations/{uid}/approve` · `POST /api/v1/intelligence/recommendations/{uid}/reject`
- `GET /api/v1/intelligence/summary`
- `GET /api/v1/intelligence/claude/status` - Claude advisor readiness (no secrets; bearer + `read:console`)
- `POST /api/v1/intelligence/claude/advise` - grounded, tenant/store-scoped Claude advice; persists only `PROPOSED` recommendations, never approves or executes; `503` when `ANTHROPIC_API_KEY` is unset. See `docs/CLAUDE_ADVISOR.md`

Claude proposals use the same lifecycle as every other recommendation: a named human approves, then Operations executes via `POST /api/v1/operations/recommendations/{uid}/execute` (or the Store Console proxy). The advisor has no tools and receives no customer PII; upstream key and secrets stay in the API environment only.

## Auth and self-service
Public in `AUTH_MODE=local` only (503 in OIDC mode). Tokens and reset/invite links are rate-limited; invite and reset tokens are single-use and stored hashed.
- `POST /api/v1/auth/login` — legacy env user or persistent invited user (email); persistent users take precedence and never fall through to env entries
- `POST /api/v1/auth/invites/accept` — `{token, password}`; creates the account and returns a token
- `POST /api/v1/auth/password/forgot` — generic `202` whether or not the email matches
- `POST /api/v1/auth/password/reset` — `{token, new_password}`; bumps token version (old tokens stop working)
- `GET /api/v1/auth/me` — bearer; returns role, permissions, tenants, stores

## Commercial control plane
Plans live in `backend/app/business/plans.py`; billing and email fail closed when their providers are not configured. See `docs/PRODUCTION_READINESS.md` and `docs/IDENTITY_AUTHORIZATION.md`.
- **Public** — `GET /api/v1/public/plans`; `POST /api/v1/public/audit-requests` (consent required; queues lead notification + acknowledgment)
- **Webhook** — `POST /api/v1/billing/stripe/webhook` (no bearer; requires valid `Stripe-Signature` header, replays idempotent on event id)
- **Tenant admin (`admin:*` within token tenant)** — `GET /api/v1/business/subscription` · `POST /api/v1/business/subscription/checkout` · `POST /api/v1/business/subscription/portal` · `GET /api/v1/business/users` · `POST /api/v1/business/users/invites` · `POST /api/v1/business/users/invites/{id}/resend` · `DELETE /api/v1/business/users/invites/{id}` · `PATCH /api/v1/business/users/{id}` · `POST /api/v1/business/stores` · `GET /api/v1/business/export`
- **Platform (`platform:admin`, except leads=`platform:leads`, billing=`platform:billing`)** — `GET/POST /api/v1/platform/tenants` · `GET /api/v1/platform/tenants/{id}` · `POST /api/v1/platform/tenants/{id}/stores` · `PATCH /api/v1/platform/tenants/{id}/subscription` · `GET /api/v1/platform/tenants/{id}/export` · `POST /api/v1/platform/tenants/{id}/offboard` · `GET /api/v1/platform/leads` · `PATCH /api/v1/platform/leads/{id}` · `GET /api/v1/platform/email-outbox` · `POST /api/v1/platform/email-outbox/{id}/retry` · `GET /api/v1/platform/billing/events`
- **Offboarding** — explicit `{confirm_tenant_id, purge: true}`; purges mutable/PII tenant rows, retains append-only audit rows (`inventory_ledger`, `waste_records`, `edge_events`, `vendor_messages`) and platform billing webhook logs. Exports never include password/token hashes or email bodies.
