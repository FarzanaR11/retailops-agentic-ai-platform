# Two-Week Team Plan — Two Junior Engineers

**Goal:** ship a safe, observable first version for three brands without treating the head of operations’ “everything next week” as the acceptance bar.

## Ownership

| Engineer | Primary ownership | Deliverables |
|---|---|---|
| **Engineer A — Trusted ingress & data** | Tenant auth, verified identity, order ingestion, policy versioning, webhook/API, audit | Signed webhook tests, data-cleaning validation, tenant-isolation tests, policy-version audit report, approval API authorization |
| **Engineer B — Money & operations** | Refund state machine, payment-provider integration/reconciliation, crash recovery, evaluation/load evidence | Idempotent refund flow, mock-payments timeout/429 tests, SIGKILL recovery test, 50-concurrent load report, per-brand metrics/alerts baseline |
| **Shared** | Deployment/CI, documentation, demo | IaC, CI gate that runs evaluation and blocks failing releases, rollback runbook, README, ≤5-minute video |

## Two-week schedule

- **Days 1–2:** Pair on the data pack and incident log; agree on invariants (one active/succeeded refund per tenant/order, tenant-scoped queries, no blind payment retry); write failing regression tests first.
- **Days 3–5:** A builds/validates signed ingress, verified-identity gates, policy versions, approval auth/audit. B implements refund state machine with idempotency key, ambiguous-timeout reconciliation, and provider ledger check.
- **Days 6–8:** Integrate; run provider-outage, duplicate-delivery, concurrent-approver, and crash-recovery tests. Add CI + deploy manifest and rollback.
- **Days 9–10:** Final evaluation/load runs saved as reports, README verification on a clean machine (<10 minutes), manual smoke test, demo video, client message, and handover notes.

## What we will not build in two weeks
- Live vision/transcription providers or automatic refund gating from photos/voice (keep injectable interfaces and honest “unavailable → manual text/review” fallback).
- Custom OTP/enrollment UI, multi-region/high-availability, provider-agnostic LLM marketplace, or full 200-brand/1M-message scaling infrastructure.
- Autonomous refunds above BDT 2,000, external alert delivery beyond the dashboard baseline, or a broad UI redesign.
- Rewriting working modules; only fix safety/evidence gaps.

## Review and checking strategy
- Small PRs (≤400 lines), one reviewer required; money/auth/recovery changes get a second pair review before merge.
- Tests required for every behavior change; CI runs the full offline suite and evaluation and blocks merge/release on failure.
- Daily 15-minute risk review; weekly demo against the incident scenarios; reviewer checklist covers tenant isolation, idempotency, failure messages, auditability, secret handling, and rollback.
- Never merge your own PR; escalate unresolved safety questions to the lead. Keep a running “known limitations” list so client communication stays factual.
