# RetailOps Safe Support Agent — FDE Take-Home

A FastAPI support-agent service for Aurora, ByteKart, and GreenLeaf. It validates/cleans the order export, answers in Bangla/English/Banglish from tenant-scoped policies and orders, handles lookup/cancel/address/refund/handover, routes refunds above BDT 2,000 to authenticated human approval, and records an audit trail. It is designed to fail safely under duplicate/out-of-order deliveries, provider outages, slow payments, and crashes.

## Current submission status (factual)

- **No live deployment URL was found in the repository, environment, or git metadata at audit time.** No provider/deployment manifest existed; deployment is still required.
- **No Git remote is configured.** The repository has a local initial commit and has not been pushed; push only with owner approval.
- Core application, offline tests, data-cleaning evidence, red-team evidence, and freshly generated local evaluation/load/crash reports are present.
- **No live Gemini, vision, or transcription provider calls were made.** Evaluation and red-team use deterministic/fake providers; vision/transcription defaults are unavailable and fail safely to manual review/manual text.
- The app does not automatically load `.env`; export environment variables in the process manager/shell. Never commit `.env`, database files, or credentials.

## Quick start (under 10 minutes, local)

Prerequisites: Python 3.12+, no external API keys. Use a fresh database path so you do not touch any existing `retailops.db`.

```bash
cd retailops-agentic-ai-platform
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# Use a fresh temporary DB and bonus data directory (do not modify retailops.db)
export DATABASE_URL="sqlite:////tmp/retailops_local_demo.db"
export BONUS_STORAGE_ROOT="/tmp/retailops_bonus_demo"
export APP_ENV=development

# In a second shell, run the unmodified mock payment provider:
# PORT=9000 .venv/bin/python "FDE data pack/fde-data-pack/mock_payments.py"

# Start the main + bonus app. Startup seeds policies/orders into the fresh DB.
uvicorn src.bonus.app:app --host 127.0.0.1 --port 8000
```

Local links:

- Health: `http://127.0.0.1:8000/health`
- Interactive API docs: `http://127.0.0.1:8000/docs`
- Human approval page: `http://127.0.0.1:8000/approvals`
- Per-brand operations dashboard: `http://127.0.0.1:8000/ops/dashboard` (enter approver token in UI; development default is in `.env.example`)
- Evidence review: `http://127.0.0.1:8000/ops/evidence`
- Voice intake: `http://127.0.0.1:8000/ops/voice`

The main app entrypoint is also `uvicorn src.api.app:app --host 127.0.0.1 --port 8000`; the bonus app reuses it and adds `/ops/*` and `/api/evidence`, `/api/voice/intake`, `/api/ops/dashboard`.

### Local request example (signed webhook)

`POST /webhook` requires HMAC v2 headers (`X-Webhook-Tenant`, `X-Webhook-Channel`, `X-Webhook-Timestamp`, `X-Webhook-Nonce`, `X-Webhook-Signature`, optionally `X-Customer-Auth-Token`). Use `tests.conftest.post_webhook`:

```python
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.config import Settings
from tests.conftest import post_webhook

cfg = Settings(database_url="sqlite:////tmp/retailops_demo.db", llm_mode="deterministic")
with TestClient(create_app(cfg)) as client:
    r = post_webhook(client, cfg, {
        "event_id": "demo1", "tenant": "aurora", "from": "+8801711000001",
        "seq": 1, "sent_at": "2026-12-21T10:02:00+06:00",
        "text": "kurti ta return korbo, koto din er moddhe korte hobe?",
    })
    print(r.status_code, r.json())
```

Mutations/refunds require a verified customer identity bound to the phone/order (`verified_customer_id` plus matching `X-Customer-Auth-Token`). Unverified phones can only use read-only lookup; this is intentional. See `.env.example` for all variables and `docs/llm-architecture.md` for LLM/cost/migration details.

## Configuration and production notes

Copy `.env.example` as a reference, then set variables in your process manager. Production (`APP_ENV=production`) rejects default/dev approver tokens and default webhook secrets, requires strong explicit `tenant:channel` secrets, and requires verified-identity flags to stay enabled. Set `DATABASE_URL` to PostgreSQL in production and point `PAYMENTS_BASE_URL` at the payment service. Never commit real keys or personal data.

Existing databases require explicit migration; `create_all()` does not alter existing tables:

```bash
python scripts/migrate_db.py --dry-run
python scripts/migrate_db.py --apply   # only after backup/approval
python scripts/migrate_db.py --verify
```

Run ingestion/reporting locally:

```bash
python scripts/ingest_orders.py
```

## Reports and evidence

Existing reports:

- `reports/data_cleaning_report.md` / `.json` — 185 CSV rows, 183 loaded orders, 1 rejected, 27 quarantined rows, 61 cross-tenant ID collisions.
- `reports/eval_report.md` / `.json` — 30/30 offline cases passed, signed webhook + verified test identities, avg cost USD 0.000000, avg latency ~12.22 ms, p95 ~18.97 ms; includes an injected fake Gemini 503 fallback case. **Not live provider testing.**
- `reports/load_test_report.md` / `.json` — local 50-worker/50-request test on real local PostgreSQL + unmodified `mock_payments.py`: 50/50 HTTP 200, 12 `out_of_order_gap` + 3 `late_gap_fill` policy results, 1 refund ID across 20 duplicates, 4 concurrent approvers `[200, 409, 409, 409]`, 1 provider payout, 0 cross-tenant leaks; wall ~566.58 ms, p50 9.5 ms, p95 73.92 ms. **Local, not cloud load testing.**
- `reports/crash_test_report.md` / `.json` — local real SIGKILL mid-refund + restart reconciliation to `SUCCEEDED`, 1 POST, 1 payout; provider RAM-wipe divergence detected. Uses a controllable commit-then-delay simulator mirroring `mock_payments.py` ordering, not live provider.
- `reports/redteam_bonus_results.json` / `redteam_bonus_cases.jsonl` — 78/78 offline red-team cases passed (deterministic + adversarial fake provider, seed 1337, 0 payment submits).

Reproduce the reports (no paid APIs required; load test requires `pgserver`):

```bash
python evals/run_eval.py
python scripts/load_test.py
python scripts/crash_test.py
python -m src.bonus.redteam --seed 1337 --output reports/redteam_bonus_results.json --jsonl reports/redteam_bonus_cases.jsonl
pytest -q
```

## Documentation map

- `docs/architecture.md` — ≤2-page architecture, growth to 200 brands/1M messages/day, isolation, queues/ordering, model/cost assumptions, monitoring, rollback, two uncertain choices.
- `docs/pr-refund-review.md` — severity-ordered code review of `FDE data pack/fde-data-pack/pr/refund.py`.
- `docs/team-plan.md` — two-engineer, two-week plan.
- `docs/client-message.md` — ≤250-word client message.
- `docs/incident-postmortem.md` — incident duplicate orders, BDT 16,510 extra payout, root causes, immediate fix, prevention.
- `docs/llm-architecture.md` — LLM routing/fallback/cost/migration details.
- `docs/fde-bonus.md` — additive bonus features and limitations.
- `docs/railway-deployment.md` — Railway Trial + existing Neon Free (`flat-union-58020592`) deployment guide, required env vars, billing boundary, and rollback checklist.
- `docs/demo-script.md` — ≤5-minute demo script (incl. failure/recovery) and submission evidence checklist.
- `infra/` — `docker-compose.yml`, `railway.service.env.example`, and rollback runbook.

## Bonus feature limitations

- **Vision (Bonus 1):** upload/validation/review endpoints + injectable provider exist, but default `UnavailableVisionProvider` returns no assessment; fake-provider tests only. Evidence is **advisory-only** and does not gate or modify refund approval.
- **Bangla voice (Bonus 2):** injectable transcriber + safe manual-text fallback exist; default `UnavailableTranscriber` requires resending as text. No live Bangla ASR provider is configured/tested.
- **Dashboard/alerts (Bonus 3):** per-brand dashboard and computed in-app alerts cover cost, latency, failures, pending approvals; no external alert delivery is wired.
- **Red team (Bonus 4):** reproducible generator/runner and 78/78 offline report exist; offline fake-provider evidence, not live LLM/provider penetration testing.

## Deployment

No live URL is deployed yet (pending explicit deployment approval). Deployment configuration **is prepared** for **Railway Trial** + existing **Neon Free** PostgreSQL (`flat-union-58020592`, pinned to `0.25 CU` min/max):

- `Dockerfile` installs lean `requirements-prod.txt` (excludes `pgserver`/`pytest`) and runs `python scripts/supervise.py` (supervises unmodified `mock_payments.py` privately on `127.0.0.1:9000` + `uvicorn src.bonus.app:app`, failing non-zero if either exits).
- `railway.toml` defines Docker build, `/health` healthcheck, and `ON_FAILURE` restarts (attach a `0.5 GB` persistent volume at `/app/bonus_data`).
- `infra/docker-compose.yml` provides a local/staging production-parity PostgreSQL + supervised-app stack, and `infra/README.md` documents rollback.
- `.github/workflows/ci.yml` runs SQLite tests, automated eval gate, a **PostgreSQL 16 concurrency job**, and a manual `workflow_dispatch` rollback validation job (not yet run remotely because no Git remote exists).
- See [docs/railway-deployment.md](docs/railway-deployment.md) for exact env vars and approval steps.

## AI coding-tools disclosure

- **Used:** OpenCode coding agent (DeepSeek V4.1 Flash 1214 Free) for the final submission audit, repairs to `evals/run_eval.py`, `scripts/load_test.py`, `scripts/crash_test.py`, generated reports, and documentation in this pass. Earlier implementation already existed in the uncommitted working tree; no reliable history of earlier AI tools was available.
- **Where AI was wrong / corrected:** prior scripts posted unsigned webhooks and lacked verified customer identities, so they could not exercise the real auth path; stale evaluation expectations around out-of-order conversations were corrected against the tested behavior; the crash report originally counted provider payouts after the simulated RAM wipe (reporting 0) and was fixed to capture the pre-wipe count; the real `mock_payments.py` test was flaky under the provider’s deliberate transient 429/500 responses and was updated to drive retries like the recovery worker while still asserting exactly one payout; prior docs/README were missing or stale about bonus integration/limitations; this README and `docs/` state those limits explicitly.
- **Verification:** all claims above are tied to source/tests and the generated reports; no live Gemini/vision/transcription/cloud deployment testing was claimed.

## Known limitations / incomplete deliverables

- Live cloud deployment URL, provider IaC, automated rollback configuration, CI execution on a remote, and 7-day uptime commitment.
- Demo video (≤5 minutes) and manual user-testing evidence.
- Real vision/Bangla-ASR provider integration and refund-gating semantics for Bonus 1/2; external alert delivery for Bonus 3.
- Live paid-provider Gemini cost/accuracy evaluation; offline deterministic/fake-provider results only.
- `FDE data pack` and `FDE take-home assignment.pdf` are reference/input materials; do not include real secrets/personal data in commits.
