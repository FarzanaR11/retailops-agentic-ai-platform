# RetailOps Architecture — Safe Support Agent and Growth Plan

## Current baseline and target
The repository is a FastAPI service with signed webhook ingress, tenant-scoped order/policy data, deterministic-first LLM routing with an opt-in Gemini 2.5 Flash-Lite provider, refund state machine, human approval API/page, audit log, and an additive bonus app. SQLite is the local development store; PostgreSQL is used by concurrency/load tests. Production target: **200 brands, 1,000,000 messages/day (~11.6 msg/s average, 3–5x peak)**, with strict brand/customer isolation and no duplicate money movement.

```mermaid
flowchart LR
  WA[WhatsApp/SMS/Web channels] --> GW[API gateway + HMAC signature/nonce auth]
  GW --> Q[Managed queue: tenant partition key, FIFO per conversation]
  Q --> W[Stateless workers: idempotent event consumer]
  W --> POL[Policy store: versioned effective-dated rules]
  W --> LLM[Router: deterministic first; Gemini 2.5 Flash-Lite opt-in with budget gate]
  W --> DB[(PostgreSQL: tenant-scoped data, event/seq watermarks, refunds, audit)]
  W --> PAY[Payment provider + persistent ledger reconciliation]
  W --> OUT[Reply sender / human handover]
  ADM[Approver UI/API] --> DB
  W --> OBS[Metrics/logs/traces + per-brand alerts]
```

## Data isolation
Every request is authenticated at ingress with a tenant/channel HMAC, timestamp, single-use nonce, and raw-body signature. The signed tenant is authoritative; body tenant mismatch is rejected. Tenant ID is carried on all rows and every query is tenant-scoped; mutations additionally require an explicitly verified customer credential bound to the phone/order. For 200 brands, add PostgreSQL row-level security as defense in depth, per-tenant encryption keys for media/credentials, separate object-storage prefixes, per-brand rate limits, and per-tenant approver tokens. LLM calls receive sanitized text only—never tenant labels, order lists, credentials, or another brand’s data; all LLM output is advisory and re-authorized by domain code.

## Queues, ordering, and duplicate delivery
Messages are keyed by `(tenant, conversation_id)` and ordered by the channel `seq`; PostgreSQL row locks and per-conversation sequence watermarks detect gaps, duplicates, and stale/late messages. Delivery is at-least-once, so consumers are idempotent by unique `(tenant, event_id)` plus payload hash, and stale mutations are suppressed after newer actionable events. At 1M/day, use a managed queue with tenant partition key and FIFO/ordered delivery per conversation, bounded retries with dead-letter queue, lease heartbeats/fencing tokens, and idempotent consumers. Never infer conversation identity from phone alone unless the product explicitly defines that behavior.

## Money and failure handling
Refund state transitions (`DRAFT → APPROVED → SENDING → AMBIGUOUS_RECONCILING → SUCCEEDED`) are persisted before provider calls. A partial unique constraint allows only one active/succeeded refund per tenant/order; provider calls use an idempotency key. Ambiguous timeouts reconcile with provider `GET /refunds`; no blind POST retry. Crash recovery sweeps expired leases on startup. Refunds above BDT 2,000 require an authenticated human approval; unauthenticated/duplicate approvals fail closed. If the LLM is slow/down, a circuit breaker falls back to deterministic routing or safe handover, and customer-facing failure messages say what happens next.

## Model choice and monthly cost assumptions
Deterministic routing handles the common intents at zero incremental model cost. The only paid provider enabled is **Gemini 2.5 Flash-Lite** (`gemini-2.5-flash-lite`), gated by explicit opt-in, API key, positive per-request budget, and configured pricing. Pricing is a versioned configuration snapshot (currently USD 0.10/1M input and 0.40/1M output tokens) and must be verified against current provider rates. Illustrative assumption: 500 input + 80 output tokens per paid message = **USD 0.000082/message**, well below the USD 0.005 budget even if 100% of 30M monthly messages used it (~**USD 2,460/month**). At a realistic 10–20% paid-model share, model cost is ~**USD 246–492/month**. Add illustrative infrastructure assumptions: managed PostgreSQL (USD 300–1,200), queue (USD 100–300), compute/workers (USD 150–600), observability (USD 100–300) → roughly **USD 1,000–3,000/month** total before model spend. These are planning estimates, not live quotes; measure real token usage and enforce per-request and monthly caps.

## Monitoring and rollback
Track per-brand: message volume, paid-model spend/unknown-cost count, p50/p95 latency, failure/fallback rate, queue lag/redeliveries, pending approvals, handovers, and duplicate-payment/anomaly alerts. The bonus dashboard (`/ops/dashboard`, `/api/ops/dashboard`) is the current read-only view; add external alert delivery (PagerDuty/Slack) for production. Canary release, health checks, structured logs with request/event IDs, and audit records (who/what decided, inputs hash, policy version, timestamps) support incident response. Keep migrations expand/contract-compatible. Rollback: redeploy the previous pinned container image via IaC/CI, flip traffic back, keep database migrations backward-compatible, disable paid LLM/auto-refunds via feature flags, and run refund reconciliation. CI must run tests/evaluation and block releases that fail.

## Two choices I am least sure about
1. **Provider strategy:** running deterministic-first with only Gemini 2.5 Flash-Lite for ambiguous messages is cost/safety-efficient, but I have not validated real Bangla/Banglish semantic accuracy or live provider pricing at scale; a second provider/fallback may be needed after measurement.
2. **Queue ownership and ordering semantics:** database row locks/watermarks may suffice at 1M/day with PostgreSQL, but a dedicated FIFO queue per conversation adds operational complexity and ordering tradeoffs; I would validate the simplest design under realistic peak and duplicate-delivery load before committing.
