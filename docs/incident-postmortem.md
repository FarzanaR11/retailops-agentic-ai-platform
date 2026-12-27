# Incident Postmortem — Duplicate Refunds (18 Dec 2026)

## Summary
On 18 December 2026 between 02:02 and 02:27 (+06:00), the old worker system refunded **12 orders twice**. The duplicate/extra payout was **BDT 16,510**; total money paid across both copies was **BDT 33,020**. Evidence: `FDE data pack/fde-data-pack/incident/report.txt` and `worker.log`.

| Orders refunded twice | Amount per refund (BDT) | Trigger in `worker.log` |
|---|---:|---|
| ORD-3004, ORD-3013, ORD-3022, ORD-3031, ORD-3040, ORD-3049, ORD-3058 | 820, 1600, 1450, 1900, 820, 820, 1450 (**subtotal 8,860**) | `payment.error ReadTimeout after=5s` then `payment.request ... attempt=2`; provider completes slow requests about 8s after receiving them |
| ORD-3007, ORD-3020, ORD-3033, ORD-3046, ORD-3059 | 1900, 1600, 1900, 1600, 650 (**subtotal 7,650**) | Same message received by a second worker after the 30s visibility timeout while the first worker was still in a 41s LLM call; both workers requested payment |

The affected messages were `m504/m513/m522/m531/m540/m549/m558` (timeout retries) and `m507/m520/m533/m546/m559` (redelivered messages). `ORD-3007`, `ORD-3020`, `ORD-3033`, `ORD-3046`, and `ORD-3059` each have two `queue.receive` lines and two successful payment requests; the timeout orders each have attempt 1 timing out at 5s and attempt 2 succeeding—while the provider still completed attempt 1.

## Root causes (all)
1. **Queue lease shorter than work:** visibility timeout was 30s, but LLM calls reached 41s. Workers did not heartbeat/extend the lease, so the queue redelivered the message to another worker. The first worker kept running after lease expiry.
2. **Blind payment retry after timeout:** the client had a 5s HTTP timeout while the provider answers slow requests after about 8s and still completes them. A `ReadTimeout` was treated as failure and retried without checking the provider ledger or using an idempotency key.
3. **No end-to-end idempotency/fencing:** two workers (or retry attempt 2) could both move money for the same order/message. There was no order-level single-refund constraint, provider `Idempotency-Key`, or reconciliation before retry; queue acknowledgement happened after payment.
4. **No provider-reconciliation path for ambiguous outcomes:** a timeout was not recorded as ambiguous “money may have moved” state; the system retried as if nothing had happened.

## Immediate fix
Pause automatic refund workers. Reconcile the provider ledger for all 12 orders to identify duplicate provider refund IDs, stop further retries, and arrange recovery/communication for affected customers. Disable automatic retry after payment timeout until timeout/idempotency controls are deployed.

## Change that stops recurrence
Use a durable per-tenant/order/refund state machine with a unique active/succeeded refund constraint and an `Idempotency-Key` per logical refund. Extend queue visibility/lease to exceed p99 work time, heartbeat leases, and use fencing tokens/atomic compare-and-swap so an expired worker cannot commit or acknowledge. Set payment HTTP timeout above the provider’s slow tail (and bound total latency), never blind-retry ambiguous timeouts, and reconcile with `GET /refunds` before any retry. Add duplicate-payment and redelivery alerts plus a routine reconciliation job. Verify with concurrent-duplicate, SIGKILL-mid-refund, and slow-provider tests; see `reports/load_test_report.md` and `reports/crash_test_report.md`.
