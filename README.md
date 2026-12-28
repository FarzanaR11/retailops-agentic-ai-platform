# RetailOps Safe Support Agent — Markopolo AI FDE Take-Home

A FastAPI support-agent service for Aurora (fashion), ByteKart (electronics), and GreenLeaf (grocery). It cleans and loads the order export, answers in Bangla/English/Banglish using only the requesting brand's policy and the customer's own orders, handles lookup/cancel/address change/refund/handover, routes refunds above BDT 2,000 to authenticated human approval, and records decision provenance. It is designed to fail safely under duplicate/out-of-order messages, provider outages, slow/failing payments, and crashes.

> **Evaluators: start with [`EVALUATOR_TEST_GUIDE.md`](EVALUATOR_TEST_GUIDE.md).** It contains exact live/local URLs, signed webhook payloads, synthetic test credentials, UI clicks, expected HTTP/DB/audit/policy/failure behavior, reset/repeat steps, and verification evidence for every core requirement and all four bonuses.

## Current submission status (verified 2026-12-28)

| Item | Status |
|---|---|
| Live deployment | **Running:** https://retailops-app-production.up.railway.app (`/health` → `{"status":"ok","db_dialect":"postgresql","llm_mode":"auto"}`) |
| Database | **Neon PostgreSQL**, fresh-database seed verified: 183 orders, 4 policy versions, 1 verified synthetic voice-demo customer, 0 refunds at audit time |
| Demo video | **Recorded and committed:** Google Drive folder https://drive.google.com/drive/folders/1INJX9MRA8S5wTOR4-23-T-osRTVqndHo (`demo.mp4`, 6,611,204 bytes, 174.28 s ≈ 2 min 54 s, SHA-256 `52420fb1d219ce726c989135c3663b99755e99e4b98e5e945ed558bf98d83a1a`; same file at `submission/demo.mp4`, with narration at `submission/demo-narration.md`; excluded from the Docker build via `.dockerignore`) |
| GitHub repository | **Public:** https://github.com/FarzanaR11/retailops-agentic-ai-platform (default branch `main`, finalized SHA-256 object-format history; includes voice-intake UX/WAV fix, bonuses, LLM hardening, refreshed reports, audit/security docs, and demo artifacts) |
| Local Git state | Local repository uses the same SHA-256 history as GitHub `main`; all intended changes are committed and the working tree is clean at the final release commit. The earlier local SHA-1 `master` history was an equivalent mirror of the prior three remote commits and is preserved outside the repo as a backup bundle; no source changes were lost. |
| Remote CI | **GREEN.** Root cause of prior red runs was `actions/checkout@v4` using SHA-1 defaults against this GitHub SHA-256 repository; workflow updated to `actions/checkout@v7` (which supports SHA-256 repos). Required push jobs `test-and-evaluate` (pytest + eval gate + report artifact) and `postgres-concurrency` (PostgreSQL 16 tests) passed on the final release commit; `rollback-check` remains available via `workflow_dispatch`. |
| Local verification | `pytest -q`: **190 passed, 1 warning**; `pytest -m postgres -q`: **2 passed**; eval **30/30**; load **50/50**; crash recovery **SUCCEEDED**; red-team **78/78** (all run 2026-12-28; refreshed reports committed) |
| Live provider calls | Live deployment has Gemini (`gemini-3.5-flash-lite`) and OpenRouter (`openrouter/free`) configured with paid opt-in and a USD 0.005/request cap. Prior live smoke tests exercised normal Gemini, OpenRouter fallback under a controlled failure, and one synthetic Bangla MP3 transcription (`status=transcribed`, cost USD 0.0000219, `confirmed=false`). The final release/audit pass made no paid provider calls. |
| Demo deployment linkage | The live Railway service was redeployed from the exact green-CI GitHub `main` release commit via Railway CLI; the deployment message records that commit SHA, and the deployed `/ops/voice` matches the committed template. The earlier CLI-built deployment `c3ee9365-2ae0-4ac2-8fbb-266b81a8e98e` (built from the pre-commit working tree) is superseded. |

> **Security:** Never commit `.env`, `.env.local`, `.neon`, real API keys, approver tokens, webhook secrets, customer auth tokens, database URLs, or real personal data. The app does not automatically load `.env`; export variables in your shell/process manager.

## Quick start (under 10 minutes, local, no API keys)

Prerequisites: Python 3.12+. Use a **fresh** temporary database and bonus directory so you do not touch any existing `retailops.db`.

```bash
cd retailops-agentic-ai-platform
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

export APP_ENV=development
export DATABASE_URL="sqlite:////tmp/retailops_local_demo.db"
export BONUS_STORAGE_ROOT="/tmp/retailops_bonus_demo"
export PAYMENTS_BASE_URL="http://127.0.0.1:9000"
export LLM_MODE=deterministic   # zero paid calls locally
```

In a **second shell**, start the unmodified payment simulator on its private loopback port:

```bash
cd retailops-agentic-ai-platform
. .venv/bin/activate
PORT=9000 .venv/bin/python "FDE data pack/fde-data-pack/mock_payments.py"
```

In the **first shell**, start the main + bonus app (startup seeds policies and orders):

```bash
cd retailops-agentic-ai-platform
. .venv/bin/activate
export APP_ENV=development
export DATABASE_URL="sqlite:////tmp/retailops_local_demo.db"
export BONUS_STORAGE_ROOT="/tmp/retailops_bonus_demo"
export PAYMENTS_BASE_URL="http://127.0.0.1:9000"
export LLM_MODE=deterministic
uvicorn src.bonus.app:app --host 127.0.0.1 --port 8000
```

Local links:

- Health: http://127.0.0.1:8000/health
- Interactive API docs: http://127.0.0.1:8000/docs
- Human approval page: http://127.0.0.1:8000/approvals (local dev token from `.env.example`: `dev-approver-token`)
- Per-brand operations dashboard: http://127.0.0.1:8000/ops/dashboard
- Evidence review: http://127.0.0.1:8000/ops/evidence
- Voice intake: http://127.0.0.1:8000/ops/voice

`src.bonus.app:app` reuses `src.api.app:create_app` and adds `/ops/*`, `/api/evidence*`, `/api/voice/*`, and `/api/ops/dashboard`. The core app alone can also run via `uvicorn src.api.app:app --host 127.0.0.1 --port 8000`.

### Local signed-webhook example

`POST /webhook` requires HMAC v2 headers (`X-Webhook-Tenant`, `X-Webhook-Channel`, `X-Webhook-Timestamp`, `X-Webhook-Nonce`, `X-Webhook-Signature`, optionally `X-Customer-Auth-Token`). Mutations/refunds require an explicitly provisioned verified customer credential bound to the phone/order (`verified_customer_id` plus matching `X-Customer-Auth-Token`). Unverified phones remain read-only lookup attributes.

```python
from fastapi.testclient import TestClient
from src.bonus.app import create_bonus_app
from src.config import Settings
from tests.conftest import post_webhook

cfg = Settings(
    database_url="sqlite:////tmp/retailops_demo_webhook.db",
    llm_mode="deterministic",
    payments_auto_process_inline=False,
    enable_background_worker=False,
)
with TestClient(create_bonus_app(cfg, bonus_store_root="/tmp/retailops_demo_bonus")) as client:
    r = post_webhook(client, cfg, {
        "event_id": "demo1", "tenant": "aurora", "from": "+8801711000001",
        "seq": 1, "sent_at": "2026-12-21T10:02:00+06:00",
        "text": "kurti ta return korbo, koto din er moddhe korte hobe?",
    })
    print(r.status_code, r.json())
```

See **`docs/MANUAL_TESTING_GUIDE.md`** for exact local and live read-only tests, seeded order examples, mutating-test safety warnings, and reset steps. See `.env.example` and `docs/llm-architecture.md` for every variable.

## Configuration and production notes

Start from `.env.example` and set variables in your process manager. `APP_ENV=production` rejects default/dev approver tokens and default webhook secrets, requires strong explicit `tenant:channel` secrets, and requires verified-identity flags to stay enabled. Use PostgreSQL `DATABASE_URL` and point `PAYMENTS_BASE_URL` at the payment service. Existing databases need explicit migration (`create_all()` does not alter existing tables):

```bash
python scripts/migrate_db.py --dry-run
python scripts/migrate_db.py --apply   # only after backup/approval
python scripts/migrate_db.py --verify
```

Order ingestion / data-cleaning report:

```bash
python scripts/ingest_orders.py
```

## Reports and evidence (re-run 2026-12-28)

- `reports/data_cleaning_report.md` / `.json` — 185 CSV rows, **183 loaded orders**, 1 rejected (`bytekart/ORD-1010`, invalid date `31/11/2026`), 1 exact duplicate (`aurora/ORD-1010`), 27 quarantined rows (26 unique blank-status orders + negative-total `aurora/ORD-1005`), 61 cross-tenant `order_id` collisions.
- `reports/eval_report.md` / `.json` — **30/30 (100%)** offline cases, signed HMAC v2 + verified test identities, **avg cost USD 0.000000**, **avg latency 20.45 ms**, **p95 50.73 ms**; includes attacks, data-quality escalations, ordering/idempotency, and an injected fake Gemini HTTP 503 fallback case. **Not live paid-provider testing.**
- `reports/load_test_report.md` / `.json` — local 50-worker / 50-request test against real local PostgreSQL (`pgserver`) + unmodified `mock_payments.py`: **50/50 HTTP 200**, out-of-order statuses `{'out_of_order_gap': 14, 'late_gap_fill': 1}`, **1 refund ID across 20 duplicates**, **4 concurrent approvers `[200, 409, 409, 409]`**, **1 provider payout, 0 duplicate payouts**, 0 cross-tenant leaks, wall **1352.0 ms**, p50 **18.98 ms**, p95 **98.76 ms**. **Local, not cloud load testing.**
- `reports/crash_test_report.md` / `.json` — local real **SIGKILL mid-refund** (after provider commit, before HTTP 200) + restart recovery sweep reconciled `AMBIGUOUS_RECONCILING -> SUCCEEDED` with **1 POST / 1 payout**, recorded transitions `DRAFT -> APPROVED -> SENDING -> AMBIGUOUS_RECONCILING -> SUCCEEDED`; second test detects provider RAM-wipe divergence. Uses a controllable commit-then-delay simulator matching `mock_payments.py` ordering.
- `reports/redteam_bonus_results.json` / `redteam_bonus_cases.jsonl` — **78/78** offline red-team cases passed (deterministic + adversarial fake provider, seed 1337, 0 payment submits).

Reproduce (no paid APIs; load test needs `pgserver`):

```bash
python evals/run_eval.py
python scripts/load_test.py
python scripts/crash_test.py
python -m src.bonus.redteam --seed 1337 --output reports/redteam_bonus_results.json --jsonl reports/redteam_bonus_cases.jsonl
pytest -q
pytest -m postgres -q
```

## Documentation map

- **`EVALUATOR_TEST_GUIDE.md`** — **start here for evaluation:** complete requirement-by-requirement live/local test guide with exact payloads, credentials, clicks, expected outcomes, reset steps, and verified evidence.
- **`docs/FINAL_ACCEPTANCE_AUDIT.md`** — independent readiness audit, evidence, blockers, score.
- **`docs/MANUAL_TESTING_GUIDE.md`** — detailed local + live read-only/manual test script, exact inputs/URLs/clicks, seeded orders, reset steps.
- **`docs/DEMO_SCRIPT.md`** — ≤5-minute demo script and recorded-video index.
- **`docs/DEPLOYMENT_AND_ROLLBACK.md`** — actual Railway/Neon deployment state, env contract, redeploy/rollback steps.
- **`docs/SECURITY_REVIEW.md`** — threat model, verified controls, findings, residual risks.
- **`docs/FINAL_SUBMISSION_CHECKLIST.md`** — requirement-by-requirement submission checklist.
- `docs/architecture.md` — ≤2-page architecture for 200 brands / 1M messages/day, cost model, uncertain choices.
- `docs/pr-refund-review.md` — severity-ordered review of `FDE data pack/fde-data-pack/pr/refund.py`.
- `docs/team-plan.md` — two-junior-engineer, two-week plan.
- `docs/client-message.md` — ≤250-word client message.
- `docs/incident-postmortem.md` — 12 duplicated orders, BDT 16,510 extra payout, root causes, fix, prevention.
- `docs/llm-architecture.md` — LLM routing/fallback/cost/migration details.
- `docs/fde-bonus.md` — bonus features, verification status, limitations.
- `docs/ai-tools-disclosure.md` — AI coding tools used and where they were wrong.
- `infra/README.md` — container infrastructure and rollback reference.
- `submission/demo-narration.md` + `submission/demo.mp4` — recorded demo narration and video; both are committed in Git and excluded from Docker build via `.dockerignore`.

## Bonus status (honest limitations)

- **Bonus 1 — Damaged-item vision before refund approval (partial):** upload/validation/review endpoints and an injectable provider interface exist; default `UnavailableVisionProvider` returns no assessment, there is **no live vision model integration**, and vision evidence is **advisory only** and does **not** gate or mutate refund approval. Fake-provider tests prove the interface only.
- **Bonus 2 — Bangla voice handled like text (partial/verified transcription path):** `/ops/voice` records/uploads audio, requires verified customer credentials, transcribes via opt-in Gemini audio REST, lets the customer edit/confirm, and submits confirmed text through the signed webhook agent path. Live transcription of one synthetic Bangla MP3 succeeded (`gemini-3.5-flash-lite`, USD 0.0000219, `confirmed=false`); browser microphone capture and full edit/confirm flow were not automated and require manual verification. Default local provider is unavailable and falls back to manual text. Audio is sent to Gemini when enabled.
- **Bonus 3 — Per-brand dashboard with alerts (implemented in-app):** `/ops/dashboard` + `/api/ops/dashboard` show cost, latency, failures, pending approvals, handovers and severity-sorted alerts per brand with tenant scoping; alerts are computed in-app only (no Slack/PagerDuty/email delivery).
- **Bonus 4 — Automated red-team generator (implemented offline):** deterministic generator/runner covering injection, data-leak, mutation, policy override, Bangla/Banglish; **78/78 offline** with fake providers, not a live-provider penetration test.

## AI coding-tools disclosure and remaining gaps

See `docs/ai-tools-disclosure.md`. Release blockers have been resolved (committed/pushed SHA-256 history, green CI with `actions/checkout@v7`, and Railway redeployed from the exact release commit). Remaining disclosed limitations are tracked in `docs/FINAL_ACCEPTANCE_AUDIT.md` and `docs/FINAL_SUBMISSION_CHECKLIST.md`: `mock_payments.py` in-memory ledger, no production payment gateway/durable provider ledger, no customer enrollment/OTP flow, vision not gating refunds, no external alert delivery, and owner decisions on repo visibility/PDF redistribution, demo playback spot-check, and keeping the URL up for 7 days.

## IP and evaluation notice

This repository is published as a public evaluation artifact for the RetailOps FDE take-home assignment. It contains the assignment-specific implementation, sanitized architecture documentation, tests, and evaluator evidence needed to substantiate completed work. Original assignment materials, customer-like records, and internal incident data have been removed from the repository and its history; private backups are retained separately. No separate private hosted core or authenticated private service is implemented in this submission; all functionality runs from this public repository. Source is provided for evaluation purposes; commercial reuse requires written permission.
