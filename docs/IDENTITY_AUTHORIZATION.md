# Identity, Authorization & Transport Defences (Phase 1)

Every API route except `/health` and `/api/v1/auth/login` now requires a
verified bearer token. The old hardcoded demo passwords were removed.

## Modes

### `local` (development / pilot)

Set `AUTH_MODE=local`. Users come from `LOCAL_USERS_JSON` — a JSON array of:

```json
[
  {
    "username": "alice",
    "password_hash": "pbkdf2_sha256$310000$<salt>$<hash>",
    "role": "store_manager",
    "tenants": ["grocery_demo"],
    "stores": ["GR-VA-042"]
  }
]
```

Generate an entry without putting the password in shell history or source:

```bash
python tools/gen_local_user.py alice store_manager grocery_demo --stores GR-VA-042
```

The tool prompts for the password and prints the JSON entry. Store the result
in your secret manager / environment — **never commit it**. With no users
configured, `/login` returns 503 (it does not fall back to demo credentials).

Tokens are HS256, signed with `SECRET_KEY`, carrying `iss`, `aud`, `exp`,
`role`, `tenants` and `stores`. Set a long random `SECRET_KEY` in production.

### Persistent customer users (`AUTH_MODE=local`)

In addition to env users, the commercial control plane stores invited customer
accounts in `business_users` (email login, PBKDF2 password hash, role, tenant
and optional store scope). Invitations and password resets are single-use,
expire, and are stored only as SHA-256 hashes.

- Persistent accounts take precedence over `LOCAL_USERS_JSON` when the email
  exists in `business_users`; a wrong password never falls through to an env
  account.
- Persistent-user tokens carry `vejit_uid` and `vejit_tv` claims. Every request
  re-checks `status == ACTIVE`, the current token version and email, so role
  changes, store-scope changes, suspension/disablement and password resets
  revoke existing tokens immediately.
- `POST /api/v1/auth/invites/accept`, `POST /api/v1/auth/password/forgot` and
  `POST /api/v1/auth/password/reset` are public but rate-limited and available
  only in `local` mode (503 in `oidc`). Forgot-password always returns the same
  generic `202` so account existence is not disclosed.
- Invite acceptance re-validates invited stores against the tenant's current
  stores and rejects stale scopes; the last active tenant admin cannot be
  suspended or demoted.

### `oidc` (production)

Set:

```
AUTH_MODE=oidc
OIDC_ISSUER=https://idp.example.com
OIDC_AUDIENCE=ve-jit-api
OIDC_JWKS_URL=https://idp.example.com/.well-known/jwks.json
OIDC_ROLE_CLAIM=role
OIDC_TENANT_CLAIM=vejit_tenants
OIDC_STORE_CLAIM=vejit_stores
```

Tokens must be RS256, include a `kid` present in the JWKS, and match the
configured issuer and audience. JWKS responses are cached for
`OIDC_JWKS_CACHE_SECONDS`. Sign-in is handled by the IdP; VE-JIT only verifies.

## Roles → permissions

| Role | Permissions |
|---|---|
| `operator` | `read:console`, `sale:create` |
| `store_manager` | + `recommendation:approve` |
| `operations_manager` | + `recommendation:execute` |
| `regional_manager` | approve **and** execute |
| `tenant_admin` | above + `admin:*` **inside its token's tenant only** |
| `sales` | `platform:leads` |
| `finance` | `platform:billing` |
| `system_admin` | all of the above + `admin:*`, `platform:admin` (break-glass; audited) |

Approval and execution are deliberately separated: a `store_manager` can
approve but cannot execute. This enforces the three-plane boundary with an
identity boundary, not just a workflow convention.

Platform permissions are explicit: only `platform:admin`, `platform:leads`
and `platform:billing` can reach back-office/cross-tenant routes. A customer's
`tenant_admin` `admin:*` never becomes a platform permission and cannot cross
tenant boundaries. Tenant admins may only invite or edit tenant-assignable
roles (`tenant_admin`, `operator`, `store_manager`, `operations_manager`,
`regional_manager`).

Unknown roles receive **no** permissions (fail closed).

## Tenant / store scoping

`tenant_id` and `store_id` query parameters still exist for compatibility, but
they are validated against the verified token's `tenants` / `stores` claims.
A caller cannot read another tenant by changing a query parameter. Only a
platform permission (`platform:admin`) bypasses tenant scoping. `admin:*` alone
only unlocks configuration inside the caller's own tenant/store claims.

The `actor` field in approve/execute request bodies is now checked against
`token.sub` and the recorded actor is always `token.sub` — a client can no
longer attribute an action to someone else.

**Claude advisor.** `GET /api/v1/intelligence/claude/status` and
`POST /api/v1/intelligence/claude/advise` require a bearer token with
`read:console` and a tenant/store inside the token claims. Claude is
advisory-only: it has no tools, only persists `PROPOSED` rows for a named
human to approve, and never executes. `ANTHROPIC_API_KEY` is a secret and uses
the same `*_FILE` mount convention (`ANTHROPIC_API_KEY_FILE`);
`CLAUDE_ENABLED=false` disables the advisor, and an unset key fails closed with
503 and no outbound call.

## Transport defences

- **CSRF** (`CSRFMiddleware`): unsafe methods carrying a `Cookie` must present
  an `Origin` in `ALLOWED_ORIGINS`. Bearer-only clients are unaffected. Set
  `CSRF_ENFORCE=false` only for local development.
- **Rate limiting** (`RateLimitMiddleware`): sliding 60s window plus a 10s
  burst guard, keyed by token hash (or client IP). Login has its own lower
  bucket. **The store is in-process** — use a shared Redis-backed limiter when
  running multiple replicas.

## Endpoints

| Route | Auth |
|---|---|
| `POST /api/v1/auth/login` | Public (local mode only); rate-limited |
| `POST /api/v1/auth/invites/accept` | Public (local mode only); rate-limited, single-use token |
| `POST /api/v1/auth/password/forgot` · `POST /api/v1/auth/password/reset` | Public (local mode only); rate-limited, generic forgot response |
| `GET /api/v1/public/plans` · `POST /api/v1/public/audit-requests` | Public; consent required on audit requests |
| `POST /api/v1/billing/stripe/webhook` | Public but requires valid `Stripe-Signature`; idempotent on event id |
| `GET /api/v1/auth/me` | Bearer |
| `/api/v1/intelligence/claude/status`, `/api/v1/intelligence/claude/advise` | Bearer + `read:console`; tenant/store confined to token claims (`403` outside scope); `advise` returns `503` when `ANTHROPIC_API_KEY` is unset |
| `/api/v1/business/*` | Bearer + `admin:*`/billing; confined to token tenant |
| `/api/v1/platform/*` | Bearer + explicit `platform:admin` / `platform:leads` / `platform:billing` |
| All other `/api/v1/*` | Bearer, enforced at router level |
| `/health`, `/ui/*`, `/console/*` | Public (static assets / probes) |

## Verification

```bash
cd backend
python -m pytest tests/test_security_phase1.py -q   # real-JWT auth/RBAC/OIDC/CSRF/rate-limit tests
python -m pytest tests/test_business.py -q          # commercial control-plane tests
python -m pytest -q                                 # full backend suite
```

## Still required for production

This phase closes the identity gap. It does **not** by itself deliver a
distributed rate limiter, secret rotation/HSM integration, or an IdP
configuration — those are deployment responsibilities documented above.
See the full production-readiness list in the project README / release notes.
