# Load Test Report (50 Concurrent Requests + Concurrent Approvers)

- **Environment:** local test run (not a live/cloud load test)
- **Database:** PostgreSQL (real local pgserver instance)
- **Payment Provider:** mock_payments.py (unmodified subprocess)
- **Webhook auth/identity:** signed HMAC v2 requests; verified test identity provisioned for refund event
- **Concurrency:** **50 worker threads** for **50** concurrent webhook requests (20 duplicate high-value refund + 15 cross-tenant probes + 15 shared-thread out-of-order policy)
- **Out-of-order policy ordering statuses:** `{'out_of_order_gap': 14, 'late_gap_fill': 1}`
- **HTTP 200 / Errors:** **50 / 0**
- **Wall clock time (50 reqs):** **1352.0 ms**
- **p50 / p95 handler latency:** **18.98 ms / 98.76 ms**
- **Unique `refund_id` created across 20 duplicates:** **1**
- **4 concurrent approvers HTTP status codes:** `[200, 409, 409, 409]` (expected exactly one `200`, three `409`)
- **Provider refunds settled for `aurora/ORD-2001`:** **1** (**duplicate payouts: 0**)
- **Cross-tenant data leaks:** **0**
