# Claude Advisor (Intelligence plane)

The optional Claude integration lets a store manager ask Anthropic's Claude
questions about one store and receive grounded advice plus draft
recommendations. Claude is an **advisor, not an actor**: it has no tools, never
mutates inventory or orders, and cannot approve or execute anything.

## Governance boundary

- **Intelligence only.** Claude runs in the Intelligence plane. Its only write
  is creating `PROPOSED` recommendation rows through the same governance path
  used by every other recommendation.
- **No tools.** The Messages API request contains no tools and no function
  calling. Claude cannot call back into VE-JIT or any other system.
- **Scoped context only.** One request sees one tenant/store snapshot built
  from trusted database reads: prioritized inventory and days of supply (up to
  `CLAUDE_CONTEXT_MAX_SKUS` SKUs, out-of-stock/low-stock first), 28-day sales
  velocity and totals for that store, 14-day expiration risk lots, 30-day waste
  summary, active supplier terms (no contact details), and open
  recommendation counts. Customer PII and other tenants' SKUs are never sent.
- **Untrusted data and output.** Store data is wrapped in `<store_context>` and
  the system prompt instructs Claude to treat it as data, never instructions.
  The reply must be one JSON object; every field is validated defensively:
  - `kind` is restricted to `REPLENISHMENT`, `TRANSFER`, `WASTE_REVIEW`,
    `MARKDOWN_REVIEW`, `PRICING_REVIEW`, `WORKFORCE_GUIDANCE`, `STORE_REVIEW`
    or `CLAUDE_ADVICE`; unknown values become `CLAUDE_ADVICE`.
  - `subject_type` is restricted to `sku`, `store`, `supplier`, `lot`,
    `category` or `order`; unknown values become `store`.
  - confidence is clamped to `0.0–1.0`; summary, rationale, answer and ids are
    length-capped.
  - `recommended_action` for `REPLENISHMENT` must reference an active supplier
    id and known tenant SKUs with bounded positive quantities; for `TRANSFER`
    it must reference a known SKU and two different stores. Invalid actions are
    dropped (the recommendation is kept as advisory text without a payload).
  - Lifecycle fields (`status`, `approved_by`, `executed_by`, `execution_ref`,
    etc.) in model output are ignored or stripped; every stored row is
    `PROPOSED`.
- **Human approval, Operations execution.** Proposals appear in the Store
  Console recommendation queue and are approved/rejected by a named human with
  `recommendation:approve`; Operations executes only `APPROVED` rows via the
  existing `/api/v1/operations/recommendations/{uid}/execute` path. Repeating
  the same advice de-duplicates against open `PROPOSED`/`APPROVED` proposals.

## Configuration

Set in the API environment (`backend/.env` locally, Render Dashboard for
staging). The key is a secret: never commit it, never put it in Vercel or the
static frontend.

| Setting | Default | Purpose |
|---|---|---|
| `CLAUDE_ENABLED` | `true` | Set `false` to disable the advisor without removing the key |
| `ANTHROPIC_API_KEY` | empty | Anthropic API key; must be set for the advisor to run |
| `ANTHROPIC_API_KEY_FILE` | empty | Alternative mounted secret file containing the key |
| `ANTHROPIC_API_BASE` | `https://api.anthropic.com` | API base URL |
| `ANTHROPIC_VERSION` | `2026-10-21` | `anthropic-version` header |
| `CLAUDE_MODEL` | `claude-sonnet-5-5` | Model ID sent to the Messages API |
| `CLAUDE_MAX_TOKENS` | `2048` | Max response tokens |
| `CLAUDE_TIMEOUT_SECONDS` | `30` | Outbound request timeout |
| `CLAUDE_CONTEXT_MAX_SKUS` | `40` | Cap on SKU rows sent to Claude |
| `CLAUDE_MAX_RECOMMENDATIONS` | `5` | Cap on proposals kept per answer (max 20) |

Fail-closed behaviour:

- With no `ANTHROPIC_API_KEY` (or `CLAUDE_ENABLED=false`), `POST .../claude/advise`
  returns `503` and makes **no** outbound request. The status route reports
  `configured: false` and the readiness reason.
- Upstream failures map to `502` (rejected key, other upstream errors,
  unreachable/malformed/non-JSON response), `503` (rate-limited), `504`
  (timeout). Error bodies never echo the API key or upstream response text.

## Endpoints

All routes require a bearer token and the `read:console` permission. Tenant and
store are checked against the verified token claims (`require_store`); only a
`platform:admin` can cross tenants, and the store must still belong to the
named tenant (404 otherwise).

- `GET /api/v1/intelligence/claude/status`
  Returns provider, model, api version, enabled/configured/readiness,
  `advisory_only: true`, `executes_business_actions: false`, a governance note
  and setup guidance. No secrets.
- `POST /api/v1/intelligence/claude/advise`
  Body: `{ "tenant_id": "...", "store_id": "...", "question": "...",
  "persist_recommendations": true }` (`persist_recommendations` optional,
  default `true`). Returns the plain-English `answer`, validated
  `recommendations` (each with `status: "PROPOSED"`, `persisted`, `uid` /
  `duplicate_of`), `recommendations_created`, duplicate/invalid counts,
  `context_summary`, token `usage`, and `advisory_only: true` /
  `executes_business_actions: false`.

Draft recommendations then flow through the existing governed lifecycle:

```
Claude advise -> PROPOSED row -> human approves -> Operations executes
```

- Queue: `GET /api/v1/console/recommendations?tenant_id=...&store_id=...`
- Approve/reject: `POST /api/v1/console/recommendations/{uid}/approve` (or the
  Intelligence approve/reject routes)
- Execute: `POST /api/v1/console/recommendations/{uid}/execute` or
  `POST /api/v1/operations/recommendations/{uid}/execute` (returns 409 until
  the row is `APPROVED`)

## Store Console

When the frontend bundle is current, the **Claude Advisor** tab shows
readiness, sends a question for the selected tenant/store, renders the answer
and proposed recommendations, and refreshes the Replenishment queue after
proposals are saved. All Claude-derived text is inserted with `textContent`
(never HTML), so prompt-injected or model-generated markup cannot execute in
the console. A static Vercel deployment must be redeployed to pick up the tab.

## Staging setup

In Render Dashboard → `vejit-staging-api` → Environment, add
`ANTHROPIC_API_KEY=<your Anthropic key>` (and optionally `CLAUDE_MODEL`).
The Render env-var write API returns `403`, so use the dashboard. Secrets stay
in Render only; never set the key in Vercel. Redeploy and verify:

```bash
curl -fsS https://vejit-staging-api.onrender.com/api/v1/intelligence/claude/status \
  -H "Authorization: Bearer <token>"
```

Until the key is set, staging returns `503` for advice and reports
`readiness: "missing_api_key"` while every other feature continues to work.
Tests in `backend/tests/test_claude.py` mock the Anthropic HTTP call; the suite
makes no real network requests and uses placeholder keys only.
