# RetailOps Architecture — Safe Support Agent and Growth Plan

## Current deployed baseline and target
The repository is a FastAPI service with signed webhook ingress, tenant-scoped order/policy data, deterministic-first LLM routing with opt-in **Gemini 3.5 Flash-Lite** primary and opt-in **OpenRouter `openrouter/free`** fallback, a durable refund state machine, human approval API/page, audit log, and an additive bonus app. The live service runs on Railway (`retailops-app-production.up.railway.app`) with Neon PostgreSQL and a supervised unmodified `mock_payments.py` on a private loopback port; SQLite remains the zero-dependency local development store. Production target: **200 brands, 1,000,000 messages/day (~11.6 msg/s average, 3–5x peak)**, with strict brand/customer isolation and no duplicate money movement.

```mermaid
flowchart LR
  WA[WhatsApp/SMS/Web channels] --> GW[API gateway + HMAC signature/nonce auth]
  GW --> Q[Managed queue: tenant partition key, FIFO per conversation]
  Q --> W[Stateless workers: idempotent event consumer]
  W --> POL[Policy store: versioned effective-dated rules]
  W --> LLM[Router: deterministic first; Gemini 3.5 Flash-Lite opt-in + budget gate; OpenRouter fallback on eligible failures]
  W --> DB[(PostgreSQL: tenant-scoped data, event/seq watermarks, refunds, audit)]
  W --> PAY[Payment provider + persistent ledger reconciliation]
  W --> OUT[Reply sender / human handover]
  ADM[Approver UI/API + /ops dashboard] --> DB
  W --> OBS[Metrics/logs/traces + per-brand alerts]
```

## Data isolation
Every request is authenticated at ingress with a tenant/channel HMAC, timestamp, single-use nonce, and raw-body signature. The signed tenant is authoritative; body tenant mismatch is rejected. Tenant ID is carried on all rows and every query is tenant-scoped; mutations additionally require an explicitly verified customer credential bound to the phone/order. For 200 brands, add PostgreSQL row-level security as defense in depth, per-tenant encryption keys for media/credentials, separate object-storage prefixes, per-brand rate limits, and per-tenant approver tokens. LLM calls receive sanitized text only—never tenant labels, order lists, credentials, or another brand’s data; all LLM output is advisory and re-authorized by domain code.

## Queues, ordering, and duplicate delivery
Messages are keyed by `(tenant, conversation_id)` and ordered by the channel `seq`; PostgreSQL row locks and per-conversation sequence watermarks detect gaps, duplicates, and stale/late messages. Delivery is at-least-once, so consumers are idempotent by unique `(tenant, event_id)` plus payload hash, and stale mutations are suppressed after newer actionable events. At 1M/day, use a managed queue with tenant partition key and FIFO/ordered delivery per conversation, bounded retries with dead-letter queue, lease heartbeats/fencing tokens, and idempotent consumers. Never infer conversation identity from phone alone unless the product explicitly defines that behavior.

## Money and failure handling
Refund state transitions (`DRAFT → APPROVED → SENDING → AMBIGUOUS_RECONCILING → SUCCEEDED`) are persisted before provider calls. A partial unique constraint allows only one active/succeeded refund per tenant/order; provider calls use an idempotency key. Ambiguous timeouts reconcile with provider `GET /refunds`; no blind POST retry. Crash recovery sweeps expired leases on startup. Refunds above BDT 2,000 require an authenticated human approval; unauthenticated/duplicate approvals fail closed. If the LLM is slow/down, a circuit breaker falls back to deterministic routing or safe handover, and customer-facing failure messages say what happens next. Verified locally with 50 concurrent requests, concurrent approvers, and SIGKILL mid-refund recovery.

## Model choice and monthly cost assumptions
Deterministic routing handles common intents at zero incremental model cost. Paid providers are opt-in behind explicit flags, API keys, positive per-request budget, and configured pricing: **Gemini 3.5 Flash-Lite** (`gemini-3.5-flash-lite`) primary and **OpenRouter** (`openrouter/free`) only as a fallback on eligible HTTP 429/5xx after retries. Pricing is a versioned configuration snapshot (default planning values USD 0.10/1M input and USD 0.40/1M output tokens); operators must verify current provider rates and set `LLM_PRICING_JSON`; unverifiable cost is recorded as unknown, not zero. Illustrative assumption: 500 input + 80 output tokens per paid message = **USD 0.000082/message**, well below the USD 0.005 budget even if 100% of 30M monthly messages used it (~**USD 2,460/month**). At a realistic 10–20% paid-model share, model cost is ~**USD 246–492/month**. Add planning infrastructure ranges: managed PostgreSQL (USD 300–1,200), queue (USD 100–300), compute/workers (USD 150–600), observability (USD 100–300) → roughly **USD 1,000–3,000/month** total before model spend. These are estimates, not quotes; enforce per-request and monthly caps.

## Monitoring and rollback
Track per-brand: message volume, paid-model spend/unknown-cost count, p50/p95 latency, failure/fallback rate, queue lag/redeliveries, pending approvals, handovers, and duplicate-payment/anomaly alerts. The bonus dashboard (`/ops/dashboard`, `/api/ops/dashboard`) is the current read-only view with severity-sorted alerts; add external alert delivery (PagerDuty/Slack) for production. Canary release, health checks, structured logs with request/event IDs, and audit records (who/what decided, inputs hash, policy version, timestamps) support incident response. Keep migrations expand/contract-compatible. Rollback: redeploy the previous pinned container image via IaC/CI, flip traffic back, keep database migrations backward-compatible, disable paid LLM/auto-refunds via feature flags, and run refund reconciliation. CI runs tests/evaluation and blocks releases that fail; the final release workflow uses `actions/checkout@v7` for the SHA-256 repository and required GitHub Actions jobs are green on the deployed `main` commit.

## Two choices I am least sure about
1. **Provider strategy:** deterministic-first with Gemini 3.5 Flash-Lite primary and OpenRouter fallback is cost/safety-efficient, but real Bangla/Banglish semantic accuracy, fallback model quality, and current provider pricing at scale have not been validated with a large live corpus; I would measure on a sampled traffic set before committing.
2. **Queue ownership and ordering semantics:** database row locks/watermarks may suffice at 1M/day with PostgreSQL, but a dedicated FIFO queue per conversation adds operational complexity and ordering tradeoffs; I would validate the simplest design under realistic peak and duplicate-delivery load before committing.
