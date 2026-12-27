# Code Review — `pr/refund.py`

**Verdict: Request changes — do not merge.** The endpoint has credential, injection, authorization, double-refund, and data-integrity defects. Ordered by severity:

## Critical

1. **Hard-coded key and secret leakage (lines 3, 23).**
   `PAY_KEY = "sk_live_REPLACE_ME_EXAMPLE"` is committed in source and then printed to logs (`print("refunded", ..., PAY_KEY)`). Use a secret manager/environment variable, rotate any real credential immediately, and never log secrets or payment payloads. Also remove the credential from this PR’s history.

2. **SQL injection and cross-tenant access (lines 8, 21).**
   `order_id` is interpolated into SQL with `%s`, allowing injection; `tenant` is accepted but never used in the `SELECT` or `UPDATE`, so any caller can read/refund another brand’s order. Use bound parameters and scope every query with `WHERE tenant = ? AND order_id = ?`. Enforce an authenticated actor with tenant authorization before calling this function.

3. **Unsafe retry can double-refund (lines 12–20).**
   The loop POSTs up to three times on any exception or non-200, with no `Idempotency-Key`, no timeout, no reconciliation, and no check that an earlier request succeeded. A timeout or proxy error can occur after the provider commits; retrying sends a second refund. Add a stable idempotency key per logical refund, a timeout longer than the provider tail, no blind retry after ambiguous errors, and a `GET /refunds` reconciliation before retry. Persist an `AMBIGUOUS_RECONCILING` state.

4. **False success after failure (lines 12–24).**
   If all attempts fail, the code still updates `orders.status = 'refunded'` and returns `{"status": "ok"}`. Return a structured error, never mark refunded unless the provider confirms success (or reconciliation proves it), and remove the broad `except Exception: pass`.

5. **Approval bypass and missing authorization (lines 7, 10–11).**
   `approved` is a caller-supplied boolean with no authenticated approver identity, role, tenant scope, or audit trail. Any caller can pass `approved=True`. Replace it with an approver token/principal tied to an approval record, enforce the BDT 2,000 rule server-side, and record who approved what and when.

## High

6. **Money validation and rounding (lines 8–11).**
   `float(amount)` permits negative, NaN, infinite, over-order, and over-refund amounts, and introduces binary rounding. Use integer minor units or `Decimal`, require `0 < amount <= remaining_refundable`, validate currency/bounds, reject already-refunded/cancelled/invalid-status orders, and check cumulative refunds/partial-refund limits.

7. **Race condition / no transaction or locking (lines 8–22).**
   Concurrent requests for the same order can both pass the checks and both POST, then overwrite status. Wrap authorization/state checks and a durable `SENDING` reservation in one transaction with row locking (or a unique constraint on active refunds), and only transition to `SUCCEEDED` after provider confirmation. SQLite `check_same_thread=False` on one shared connection does not make this thread-safe.

8. **No authentication/authorization on the endpoint boundary (line 7).**
   The function trusts `tenant`, `order_id`, `amount`, and `approved` from the caller. Require authenticated verified customer/approver identity, authorize tenant membership and order ownership, and add rate limiting/idempotency at the API layer.

## Medium

9. **Resource and request hygiene (lines 2, 5, 14).**
   Add an HTTP timeout, a persistent/configured database path, connection cleanup, and a configured provider URL. Avoid a module-level SQLite connection shared across requests; use a connection/session per request and migrations.

10. **Missing observability, tests, and contract.**
    Add structured logs without PII/secrets, audit/refund events, provider response ID storage, error schema, unit tests for duplicate/timeout/retry/concurrency/cross-tenant/invalid-amount cases, and an integration test against the unmodified `mock_payments.py`. Add type hints/docs and stop using `print`.

## Suggested merge blockers
Require fixes for items 1–8 and tests demonstrating: one provider payout under concurrent duplicate requests, timeout reconciliation without a second POST, tenant isolation, approval authentication, and no status change on provider failure.
