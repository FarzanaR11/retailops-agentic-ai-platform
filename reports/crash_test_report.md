# Crash Recovery Test Report

- **Environment:** local test run (temporary SQLite DB; not live/cloud)
- **Payment provider:** ControllablePaymentServer (commit-then-delayed-response simulator mirroring mock_payments.py order)
- **Webhook auth/identity:** signed HMAC v2 request with explicitly verified test identity

## 1. Application SIGKILL mid-refund (provider stays up)
- **Killed PID:** `391848` via `SIGKILL` **after** provider commit and **before** HTTP 200 reached the app.
- **POST `/refund` calls sent total:** **1** (zero blind retries!)
- **Provider refunds committed total:** **1** (duplicate payout: **False**)
- **Status after restart & recovery sweep:** **`SUCCEEDED`** (`ever_ambiguous=True`)
- **Provider refund ID reconciled:** `bf3ec24d70e148f2b4bf8fafe6b64e9b`
- **Recorded transitions:** `DRAFT -> APPROVED -> SENDING -> AMBIGUOUS_RECONCILING -> SUCCEEDED`

## 2. Payment-provider restart (in-memory simulator limitation)
- **Result:** `divergence_detected`
- **Local settled count:** 1 | **Provider count after wipe:** 0
- **Missing IDs detected:** `['bf3ec24d70e148f2b4bf8fafe6b64e9b']`
- **Takeaway:** `mock_payments.py` stores state in RAM (`DONE`, `KEYS`). If the simulator restarts, its ledger is erased; production requires a persistent payment-provider ledger for durable reconciliation across provider restarts.
