# LLM Architecture — Cost-Safe Routing and Deterministic Fallback

This document describes the LLM boundary in `src/llm/providers.py`, its configuration in
`src/config.py` / `.env.example`, the audit-cost schema migration in
`src/db/migration.py`, and the safety, privacy, and cost behavior around them.

## Provider selection

| Mode | Behavior |
|---|---|
| No key / no opt-in / budget 0 (default) | Deterministic rule router only. Zero external calls, zero credentials required. |
| `LLM_MODE=deterministic` | Deterministic rule router only, even if provider credentials are present. |
| `LLM_MODE=auto` + explicit paid opt-in | Gemini is enabled only when **all** of these hold: `LLM_PROVIDER=gemini`, a supported `GEMINI_MODEL` (`gemini-2.5-flash-lite` or `gemini-3.5-flash-lite`; the live deployment uses `gemini-3.5-flash-lite`), `LLM_PAID_PROVIDER_OPT_IN=true`, `GEMINI_API_KEY` is non-empty, and `LLM_MAX_COST_PER_REQUEST_USD > 0`. A valid matching positive pricing entry is also required before any billable call. |

- Gemini is the primary external provider; OpenRouter (`OPENROUTER_MODEL`, live default
  `openrouter/free`) can be configured as an explicit secondary fallback on eligible
  failures (`OPENROUTER_FALLBACK_ENABLED=true`, `OPENROUTER_API_KEY`). `Settings.validate_security()`
  rejects unsupported `LLM_MODE`, `LLM_PROVIDER`, and `GEMINI_MODEL` values, and the router
  does not instantiate unsupported providers/models.
- The paid-call preconditions (explicit opt-in, non-empty API key, positive finite budget,
  supported model, valid positive pricing, and per-request estimate within budget) are
  enforced both in router preflight and inside `GeminiProvider.classify()`. Direct
  `GeminiProvider.classify()` calls and explicitly injected providers therefore fail closed
  before any HTTP request if the policy is not satisfied.
- OpenAI / GPT-4o mini is no longer configured or instantiated as an automatic secondary
  provider; OpenRouter is the only secondary integration.
- No provider or model is assumed to have free API access (even `openrouter/free` has a
  configured positive pricing entry for pre-call budget reservation). Enabling a paid provider is an
  explicit operator decision. Zero or negative pricing rates are treated as invalid/unknown
  pricing, not free access.
- Missing opt-in, key, budget, or model pricing fails closed to deterministic operation.

## Failure handling

| Failure | Classification | Retry behavior | Provider failover |
|---|---|---|---|
| HTTP 429 | Retryable (`rate_limited`) | Bounded retries; respects `Retry-After` when within `LLM_MAX_RETRY_AFTER_SECONDS` | Only after retries are exhausted if another provider was explicitly configured |
| HTTP 5xx | Retryable (`http_5xx`) | Bounded retries with exponential backoff | Only after retries are exhausted if another provider was explicitly configured |
| Timeout / connection error | Ambiguous (`timeout` / `connection_error`) | **No automatic retry** because the request may already have reached/billed the provider | **No** |
| HTTP 400/401/403/404 | Non-retryable client/configuration error | No retry | **No provider switch** |
| Malformed provider JSON / invalid fields | Invalid response | No retry | **No provider switch**; safe deterministic fallback |
| Missing/malformed provider usage metadata | Unverifiable cost (`cost_unknown`) | No retry | **No provider switch**; safe deterministic fallback preserves unknown cost/usage attribution |
| Actual cost exceeds per-request budget after a paid response | `budget_exceeded` | No retry | **No provider switch**; deterministic fallback preserves incurred cost/usage |
| Circuit open after repeated failures | `circuit_open` | Skipped until cooldown | Deterministic fallback |

- Retries are capped in code (at most 3 retries / 4 total attempts per provider even if
  `LLM_MAX_RETRIES` is set higher).
- `LLM_TIMEOUT_SECONDS` is passed to `httpx` as a per-operation timeout
  (connect/read/write/pool), not as one aggregate wall-clock deadline across all retry
  attempts and waits. Total request latency can therefore exceed one timeout value.
- Ambiguous timeout/connection failures are neither retried nor failed over, preventing
  an automatic second billable classification call after an ambiguous first attempt.
- 429/5xx retries are **best effort**. There is no provider idempotency key or
  exactly-once billing guarantee: if a provider bills a request that returned 429/5xx,
  the retry can duplicate that charge.
- Unexpected programming errors are not caught or relabeled as provider outages.
- After provider failure, the router falls back to deterministic classification. If the
  deterministic result is still `unknown` while the provider is unavailable, it routes to
  safe human handover rather than guessing.

## Security and privacy

- **Transport auth:** the Gemini API key is sent in the `x-goog-api-key` header; it is not
  placed in the URL query string.
- **Prompt data:** the sanitized customer message and the classification schema are sent.
  Brand/tenant labels, `allowed_order_ids`, order lists, and credentials are not sent.
  Order IDs, addresses, or other identifiers that appear in the customer message itself
  may still be sent unless redacted below; this is not a general anonymization guarantee.
- **PII redaction:** specific Bangladesh phone-number patterns, email addresses, and
  long/payment-card-like digit sequences are redacted before external calls. Arbitrary
  international phone numbers, names, addresses, and other identifiers are not covered by
  the redactor. Input is bounded by `LLM_MAX_INPUT_CHARS`.
- **Untrusted output:** every provider response is validated against an explicit intent
  allowlist (`lookup`, `cancel`, `address_change`, `refund`, `policy_question`, `handover`,
  `security_refusal`, `unknown`), language allowlist (`bn`, `banglish`, `en`), strict
  field types, order-ID format, bounded amount/address fields, and confidence range.
  Invalid or malformed output falls back deterministically or safe handover as described
  below.
- **No LLM-authorized mutations:** LLM decisions are advisory only. Tenant isolation,
  customer/order authorization, policy gates, identity verification, and mutation approval
  remain enforced in the RetailOps domain layer (`src/agent/service.py`,
  `src/agent/auth.py`, `src/policies/service.py`). A provider returning another tenant's
  order ID still fails authorization.
- **Confidence guard:** for sensitive mutation intents (`cancel`, `address_change`,
  `refund`), a provider decision with **missing/null confidence, invalid confidence, or
  confidence below `LLM_MIN_CONFIDENCE` is downgraded to `handover`** rather than being
  returned as a mutation intent. Confidence equal to `LLM_MIN_CONFIDENCE` is accepted.
  Non-sensitive low-confidence classifications are not downgraded. Deterministic rule
  classification remains subject to the same domain authorization/approval controls.
- **Injection pre-guard:** explicit prompt-injection and third-party social-engineering
  patterns are classified deterministically without any provider call. Pattern coverage
  is not exhaustive; domain authorization and output validation remain the safety
  boundary.
- **Human handover:** explicit handover phrases are covered in English, Bangla, and
  Banglish (`HANDOVER_PHRASES` in `src/llm/providers.py`). Unknown deterministic requests
  resolve to read-only/clarification behavior and never mutate orders.

## Cost accounting

- Fixed/approximate per-message provider cost constants were removed.
- Actual token usage is captured from the provider response (`usageMetadata`:
  `promptTokenCount`, `candidatesTokenCount`, `totalTokenCount`). Cost is computed from
  those prompt/candidate counts using a versioned pricing configuration
  (`LLM_PRICING_VERSION` + `LLM_PRICING_JSON`, defaulting to a documented configuration
  snapshot in `src/config.py`). Default rates are configuration values and must be
  verified by the operator against current provider pricing; they are not a live-verified
  quote. Additional provider-billed token categories outside these fields would require
  extending this accounting.
- Missing/invalid response usage (or missing/invalid model pricing) produces
  `cost_usd = None`, `cost_known = false`, and status `unknown_usage` / `unknown_pricing`;
  the system records unknown cost rather than inventing a number.
- Missing/invalid model pricing on the normal router path blocks the paid call **before**
  it is made (`pricing_unknown`) and returns deterministic fallback with `cost_usd = 0.0`,
  `cost_known = true` because no provider call occurred.
- **Per-request budget gate:** before a billable provider call, the router computes a
  conservative upper bound from the full sanitized prompt's UTF-8 byte length plus
  framing overhead (`PROMPT_TOKEN_OVERHEAD`) for input tokens and
  `LLM_MAX_OUTPUT_TOKENS` for output tokens. It multiplies that one-attempt estimate by
  the maximum allowed attempts (`min(3, LLM_MAX_RETRIES) + 1`) and reserves the sum
  across any explicitly configured billable providers. The estimate assumes a tokenizer
  token consumes at least one UTF-8 byte and that fixed overhead covers provider framing;
  it is a conservative design bound, not a provider-certified tokenizer guarantee. If
  pricing is unknown/invalid or the reservation exceeds `LLM_MAX_COST_PER_REQUEST_USD`,
  the paid call is not made and deterministic fallback is used. The budget is per request,
  not a cumulative cross-request or daily cap.
- After a successful paid response, the actual reported cost is checked against the
  budget. If usage is missing/malformed, the cost cannot be verified against a hard
  budget, so the paid decision is rejected with `cost_unknown` rather than silently
  accepted. If reported actual cost exceeds the budget, it is rejected with
  `budget_exceeded`. In both cases the deterministic fallback preserves known incurred
  actual cost/token counts/pricing version/provider/model attribution, or records unknown
  cost (`cost_usd = NULL`, `cost_known = false`) with the incurred provider/model and
  cost status (`incurred_cost_status`, e.g. `unknown_usage`) when usage was unknown.
  Neither post-call check can undo a charge that already occurred, and missing provider
  usage means the exact incurred amount may remain unknowable.
- API responses expose cost fields (`cost_usd`, `cost_known`), token counts,
  `pricing_version`, `fallback_from`, retry fields (`llm_attempts`, `retried_errors`) when
  present on a provider decision, and incurred attribution fields (`incurred_provider`,
  `incurred_model`, `incurred_cost_usd`, `incurred_cost_known`, `incurred_cost_status`)
  when a paid response was rejected. Audit `decision_json` records the same
  cost/token/pricing/fallback/incurred fields plus `llm_attempts` and `retried_errors`
  (values may be null when not applicable). Retry attempts/errors are provider-decision
  metadata and are not attached to deterministic fallback decisions that never received
  a provider response.
- `/metrics` reports known-cost totals and message counts separately from unknown-cost
  message counts; unknown `NULL` costs are never aggregated as zero and are excluded from
  the known-cost average.

## Database compatibility and migration

`AuditLog.llm_cost_usd` is nullable so unknown cost can be stored as `NULL` rather than
invented as `0.0`. `Base.metadata.create_all()` creates the nullable column only for new
databases and **does not alter existing tables**.

`src/db/migration.py` explicitly inspects, plans, applies, and verifies the audit-log
compatibility change alongside earlier Phase 1 migrations:

- `inspect_migration_state()` detects `audit_log` existence, `llm_cost_usd` nullability,
  row/null counts, and missing audit indexes. It also detects missing base tables and
  missing expected `conversations` columns.
- **SQLite dry-run/verify:** `scripts/migrate_db.py` uses a read-only SQLite engine
  (`build_engine(..., read_only=True)` opens the existing file with SQLite URI
  `mode=ro` and enables `PRAGMA query_only=ON`; it cannot create a missing database or
  write). `build_engine()` itself does not change `journal_mode` on connect; WAL is
  configured only by application/database initialization (`init_db()`). Dry-run and
  verify therefore do not change the database file, persist a journal-mode change, or
  create WAL sidecars.
- **SQLite:** a legacy `audit_log.llm_cost_usd NOT NULL` table is rebuilt transactionally
  because SQLite cannot `DROP NOT NULL` directly. Existing rows, all column names/types/
  defaults/nullability flags (except `llm_cost_usd`), the primary key, and explicitly
  created SQLite indexes (those present in `sqlite_master` with a non-null `sql`
  definition) are copied/recreated. Triggers, table-level `CHECK`/`UNIQUE` constraints,
  foreign keys, implicit autoindexes, and `WITHOUT ROWID` are **not** reconstructed by this
  rebuild; the current `audit_log` schema has none of those. Historical explicit `0.0`
  values remain `0.0`; only genuinely unknown costs are written as `NULL`.
- **PostgreSQL:** `ALTER TABLE audit_log ALTER COLUMN llm_cost_usd DROP NOT NULL` is used
  when needed (a missing column is added nullable), and expected indexes are ensured.
- `verify_migration()` checks that all base tables exist, all expected `conversation`
  columns and constraints/indexes are present, `audit_log` exists, `llm_cost_usd` is
  nullable, audit indexes are present, keys are backfilled uniquely, and foreign keys are
  checked (SQLite via `PRAGMA foreign_key_check`; PostgreSQL via catalog-discovered FK
  queries that fail closed on query errors). PostgreSQL verification and audit-log
  nullability migration are covered by unit tests and a PostgreSQL-marked test using the
  local `pgserver` fixture; still run the explicit migration against a backed-up
  PostgreSQL database before relying on it in production.

The migration is never invoked automatically by `init_db()` or application import.
Existing deployments must run it explicitly before writing unknown-cost rows:

```bash
python scripts/migrate_db.py --dry-run
python scripts/migrate_db.py --apply
python scripts/migrate_db.py --verify
```

## Deterministic fallback

`DeterministicRuleRouter` remains zero-cost and zero-key and preserves Bangla, Banglish,
and English handling. It covers order lookup, cancellation, address changes, refunds,
policy questions, security refusals, and expanded human-handover phrases. Unknown requests
resolve to read-only/clarification/handover behavior and cannot authorize mutations.

## Testing

The offline suite `tests/test_llm_routing.py` covers:

- Gemini success, header auth, PII redaction, and no tenant/order-list leakage
- Conservative UTF-8 byte-based budget estimation, max-attempt reservation, and
  post-call over-budget incurred-cost preservation (response and audit)
- Unknown usage/pricing accounting, rejection of unverifiable paid responses to safe
  fallback with unknown cost preserved, and `/metrics` known-cost vs unknown-cost counts
- Invocation-boundary provider gates (opt-in, key, budget, positive pricing, model
  allowlist) for direct calls and explicit provider injection
- 429 retry with nonzero and HTTP-date `Retry-After`, bounded 5xx retries, and the
  maximum-attempt cap
- Timeout/connection ambiguity with no duplicate provider call or failover
- 400/401/403/404 without retry and a two-provider test proving no failover
- No API keys / no opt-in / no budget → deterministic-only
- Malformed provider output → safe fallback
- Missing/null/invalid/below-threshold confidence downgraded for cancel,
  address_change, and refund; threshold-boundary behavior
- Legacy pre-change `audit_log.llm_cost_usd NOT NULL` SQLite schema migration preserving
  rows, columns, primary key, indexes, and historical `0.0`
- SQLite dry-run/verify read-only behavior (journal mode, file bytes, no sidecars,
  missing-file refusal), engine construction vs init-time WAL separation, and migration
  verification of missing base tables/expected conversation columns
- Real PostgreSQL (marked test, local `pgserver`) migration verification, FK queries,
  and audit-log nullability migration
- Prompt injection, cross-tenant/order-ID manipulation, and LLM non-authorization
- Human handover in Bangla, Banglish, and English

No live API calls or paid usage are required for the offline suite.
