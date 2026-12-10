# Operational Readiness Backlog

Line items required to move VE-JIT from demo staging to an operational business
system. Each item has an owner role, acceptance criteria, and current status.

Status values: `Done`, `In progress`, `Blocked`, `Pending`.
Last reviewed: 2026-12-09.

## P0 — Launch and demo (current)

| ID | Action | Owner | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| OPS-01 | Upgrade Render web service and PostgreSQL to paid plans | Account admin | API never sleeps; Postgres does not expire; `/health/ready` OK after upgrade | Blocked (billing approval) |
| OPS-02 | Rotate the `staging-demo` credential and remove stale copies | Account admin | New `LOCAL_USERS_JSON` saved in Render; login verified; local secret files deleted | In progress (artifact prepared; dashboard paste required) |
| OPS-03 | Automated public-staging smoke monitor | Engineering | `.github/workflows/staging-smoke.yml` runs hourly and fails on unhealthy API/UI/config | Done |
| OPS-04 | Route smoke/deploy failures to a human (email, chat, or pager) | Operations | A failed smoke run notifies the on-call channel within 5 minutes | Pending (destination not chosen) |
| OPS-05 | Automate Vercel UI deploys from CI | Engineering | Repo secret `VERCEL_TOKEN` set; UI deploy workflow succeeds on main | In progress (workflow merged; secret pending) |

## P1 — Security and access

| ID | Action | Owner | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| OPS-06 | Replace shared `LOCAL_USERS_JSON` credentials with OIDC/SSO | Engineering | Console login via IdP; role mapping documented; no shared passwords | Pending |
| OPS-07 | Secrets inventory, vault storage, and rotation | Security | All keys (Render, Vercel, DB) live in a vault; rotation owner and cadence documented; least-privilege scopes | Pending |
| OPS-08 | Restrict database network exposure and rotate DB credentials | Security | Postgres allowlist limited to the API service; credentials rotated and stored in the vault | Pending |
| OPS-09 | Admin audit trail and retention | Security | Who changed what and when is captured; retention period defined; export available | Pending |
| OPS-10 | Security headers and per-environment CORS | Engineering | HSTS/CSP/frame protections verified; `ALLOWED_ORIGINS` matched per environment | Pending |
| OPS-11 | Dependency and container vulnerability scanning | Engineering | Dependabot + `pip-audit`/Trivy run in CI; high findings block release | Pending |
| OPS-12 | Rate limiting and abuse verification | Engineering | Limits hold under load test; alert on sustained 429/5xx spikes | Pending |

## P1 — Data and continuity

| ID | Action | Owner | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| OPS-13 | Postgres backups, PITR, and restore drill | Data owner | Backup schedule set; a restore into a scratch DB succeeds; RPO/RTO documented | Pending |
| OPS-14 | Migration discipline (Alembic, forward-only, rollback plan) | Engineering | Every schema change ships with a migration; deploy runbook includes rollback | Pending |
| OPS-15 | Data retention and purge policy | Data owner | Orders/ledger/telemetry retention windows defined and enforced | Pending |
| OPS-16 | Tenant isolation regression suite | Engineering | Automated tests prove tenants cannot read each other's data | Pending |

## P2 — Reliability and observability

| ID | Action | Owner | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| OPS-17 | Define SLOs and error budgets | Operations | Availability, p95 latency, and order-success targets published | Pending |
| OPS-18 | Error tracking, structured logs, and dashboards | Engineering | Sentry (or equivalent) plus log shipping and one dashboard per plane | Pending |
| OPS-19 | Load test and capacity plan | Engineering | k6 run at expected peak; instance size and autoscaling decided | Pending |
| OPS-20 | Incident response runbook and status page | Operations | Severity levels, on-call rota, comms templates, public status page | Pending |
| OPS-21 | Zero-downtime deploy and rollback drill | Engineering | A bad release is rolled back in under 15 minutes with no data loss | Pending |

## P2 — Change management

| ID | Action | Owner | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| OPS-22 | GitHub Environments with required reviewers for production | Engineering | Production deploys require an approval; secrets scoped per environment | Pending |
| OPS-23 | Blueprint drift policy | Engineering | No console-only changes; `render.yaml` is the source of truth; sync check after edits | Pending |
| OPS-24 | CODEOWNERS and required checks documented | Engineering | Ownership map merged; protected checks match the runbook | Pending |

## P3 — Business operations

| ID | Action | Owner | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| OPS-25 | Tenant onboarding runbook | Operations | Create tenant, stores, price book, and users in one documented flow | Pending |
| OPS-26 | Support tooling | Product | Admin can reset credentials, manage users, and export audit data without SSH | Pending |
| OPS-27 | Billing, entitlements, and usage metering | Product | Plan limits enforced per tenant; usage reportable | Pending |
| OPS-28 | Compliance pack | Legal/Security | DPA, PCI scope statement, privacy policy, and data-residency notes approved | Pending |
| OPS-29 | Public SLA and support hours | Operations | SLA published; support window and escalation path agreed | Pending |
| OPS-30 | Operator and customer documentation | Operations | Deploy, rollback, rotate, restore, and on-call runbooks plus an admin guide | Pending |

## Completed evidence

- **OPS-03** — `.github/workflows/staging-smoke.yml` checks `/health`,
  `/health/ready`, the dashboard and console pages, both `config.js` files, and
  that the static UI points at the staging API. It runs hourly and on demand.
- **Deploy path** — `.github/workflows/deploy-staging.yml` triggers a Render
  deploy after a successful main-branch CI run (verified live on `c01e6ab`).
- **UI deploy path** — `.github/workflows/deploy-staging-vercel.yml` deploys the
  static UI when the `VERCEL_TOKEN` repository secret is configured.
