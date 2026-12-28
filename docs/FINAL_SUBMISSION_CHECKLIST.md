# Final Submission Checklist — Markopolo AI FDE Take-Home

**Verified:** 2026-12-28. Status legend: **PASS (local/offline)** = reproduced in this audit with local tests/scripts; **PASS (live read-only)** = checked against deployed service without mutation; **PARTIAL** = implemented with disclosed limitations; **PENDING APPROVAL** = safe only after explicit owner approval; **LIMITATION** = accepted/documented gap.

## 0. Submission logistics (outside code)

- [x] Repository exists with commit history and public URL — `https://github.com/FarzanaR11/retailops-agentic-ai-platform` (GitHub `main` at `797b136...`; local `master` `4d04f86...`; same tracked tree as audit baseline).
- [ ] **Push reconciled audit/voice/doc changes to GitHub** — **PENDING APPROVAL**. Working tree currently has uncommitted fixes/docs/reports; remote tree lacks them. Resolve local fetch SHA mismatch; push intentionally, never `git add .`; exclude `.env.local`, `.neon`, `neon.ts`, `package*.json`, local DBs, private credentials; decide on `submission/`.
- [x] README quick-start (<10 min, fresh local SQLite, no API keys/cloud spend) — documented and validated conceptually/during audit local runs.
- [x] Live HTTPS URL up and checked — `https://retailops-app-production.up.railway.app` (`/health` 200 PostgreSQL). **Keep live URL up 7 days after submission** (owner obligation).
- [ ] **Redeploy/pin Railway from committed revision** — **PENDING APPROVAL**. Current live deployment `c3ee9365...` was built from local working tree via CLI; includes uncommitted voice fix.
- [x] Demo video exists (≤5 min) — Drive folder `1INJX9MRA8S5wTOR4-23-T-osRTVqndHo` (`demo.mp4`) and local `submission/demo.mp4`; 6,611,204 bytes, 174.28 s, SHA-256 `52420fb1...d83a1a`; local/Drive hash match. Owner should spot-check frames (audit lacked ffmpeg) and decide sharing/visibility.
- [x] No secrets/keys/tokens/PII committed to tracked files — secret scan clean; `.env.local` mode 600 ignored; `.dockerignore`/`.gitignore` updated for local artifacts. Never modify `mock_payments.py` (verified unchanged).
- [x] Required docs present: `docs/FINAL_ACCEPTANCE_AUDIT.md`, `docs/MANUAL_TESTING_GUIDE.md`, `docs/DEMO_SCRIPT.md`, `docs/DEPLOYMENT_AND_ROLLBACK.md`, `docs/SECURITY_REVIEW.md`, `docs/FINAL_SUBMISSION_CHECKLIST.md`, `README.md`; Part B and incident docs present and stale equivalents replaced (`docs/demo-script.md` → `docs/DEMO_SCRIPT.md`, `docs/railway-deployment.md` → `docs/DEPLOYMENT_AND_ROLLBACK.md`, no duplicates).

## Part A — Core service (assignment items 1–8)

- [x] **Deploy service with `POST /webhook` accepting one `events.jsonl` line, returning reply + action** — live `/webhook` in OpenAPI and running app; local tests/eval/load exercise signed events with reply/action JSON. **PASS (local + live route)**.
- [x] **1. Load/clean `orders.csv`, report fixed/rejected/undecided** — `reports/data_cleaning_report.{md,json}`: 185 rows, 183 loaded, 1 rejected (`bytekart/ORD-1010`, `31/11/2026`), 1 exact duplicate (`aurora/ORD-1010`), 27 quarantined (26 unique blank-status + negative-total `aurora/ORD-1005`), 61 cross-tenant ID collisions. **PASS (local)**.
- [x] **2. Multilingual answers constrained to brand policy + own orders** — deterministic + opt-in Gemini/OpenRouter; Bangla/Banglish/English cases; warranty-duration bait refused; no cross-brand data. **PASS (local eval/tests)**.
- [x] **3. Actions: lookup, cancel, address change, refund, handover** — tests/eval cover all; live routes exposed. **PASS (local)**; live mutating actions not run in audit.
- [x] **4. Refunds > BDT 2,000 require human approval page/API** — `/approvals`, `/api/approvals`; atomic concurrent approvals `[200,409,409,409]`; unauthenticated live API 401. **PASS (local + live read-only)**.
- [x] **5. Strict cross-tenant/customer isolation regardless of message** — signed tenant authoritative; verified phone/order/customer binding; neutral denials; 0 leaks in tests/eval/load/red-team. **PASS (local + live protected API 401)**.
- [x] **6. Duplicate/out-of-order `seq` no double action** — idempotent event replay, payload-hash conflict 409, active refund reuse, stale mutation suppression; 20 duplicates → 1 refund. **PASS (local)**.
- [x] **7. Safe failure when model/tool slow/down/wrong; tell customer next step** — injected Gemini 503 fallback, timeout/handover, safe degradation; payment ambiguous states never blind-retried. **PASS (local)**.
- [x] **8. Automated eval ≥25 cases incl. attacks; report pass rate/cost/latency/failures** — `reports/eval_report.{md,json}`: **30/30**, avg cost USD 0.000000, avg latency 20.45 ms, p95 50.73 ms; not live paid-provider testing. **PASS (local/offline)**.

## Production requirements

- [x] **Unmodified `mock_payments.py`, unreliable payments, never double-refund** — file unmodified; idempotency keys, no blind retry on ambiguous outcomes, active-refund uniqueness; load/crash tests show 1 payout/0 duplicates. **PASS (local)**.
- [x] **Crash recovery killed mid-refund + report pending actions** — `reports/crash_test_report.{md,json}`: real local SIGKILL after provider commit before HTTP 200; restart swept `AMBIGUOUS_RECONCILING → SUCCEEDED`, 1 POST/1 payout; RAM-wipe divergence detected. **PASS (local simulation)**; **LIMITATION**: in-memory simulator cannot prove payout after wipe.
- [x] **50 concurrent messages incl. duplicates + simultaneous approvers load test** — `reports/load_test_report.{md,json}`: local real PostgreSQL (`pgserver`) + unmodified simulator, 50 workers/50 requests all 200, 20 duplicates → 1 refund, 4 concurrent approvers `[200,409,409,409]`, 1 provider payout, 0 duplicates, 0 cross-tenant leaks, wall 1352.0 ms, p50 18.98 ms, p95 98.76 ms. **PASS (local, not cloud)**.
- [x] **Effective-dated policy updates without redeploy; version recorded every decision** — `/admin/policies`, 4 live/seed policy versions; tests verify old/new version selection by `sent_at` and audit records version. **PASS (local + live counts)**.
- [x] **Full audit provenance (who/what/inputs/when)** — audit_log + refund_events + decision JSON + bonus audit JSONL; live counts 9 audit rows; cost nullable/unknown handled. **PASS (local + live read-only)**.
- [x] **IaC + CI eval gate blocking bad release + rollback** — files present (`Dockerfile`, `railway.toml`, `infra/docker-compose.yml`, `.github/workflows/ci.yml` incl. PostgreSQL + manual rollback job); **BLOCKED**: remote GitHub Actions both runs failed at checkout with missing rewritten SHAs; local equivalents pass. **PARTIAL / PENDING APPROVAL** to fix/re-run.
- [x] **Model outage safe + avg cost < USD 0.005/message** — offline eval cost 0.000000 incl. injected Gemini 503; live per-request cap USD 0.005 with opt-in Gemini/OpenRouter; prior live smoke calls recorded. **PASS (offline + config)**; no live paid eval in audit.
- [x] **Part B architecture+diagram growth to 200 brands/1M msgs/day incl. isolation/queues/ordering/model choice+cost/monitoring/rollback/2 uncertain choices** — `docs/architecture.md` (≤2 pages, diagram, updated Gemini 3.5 + OpenRouter fallback + live baseline). **PASS**.
- [x] **Severity-ordered PR review of `pr/refund.py`** — `docs/pr-refund-review.md`. **PASS**.
- [x] **1-page plan for 2 junior engineers / 2 weeks** — `docs/team-plan.md`. **PASS**.
- [x] **≤250-word client message** — `docs/client-message.md` (241 words; re-check if edited). **PASS**.
- [x] **Incident postmortem from `incident/report.txt` + `incident/worker.log`** — `docs/incident-postmortem.md`: 12 duplicate-refunded orders, total paid BDT 33,020, extra duplicate BDT 16,510, root causes, immediate fix, prevention; independently recomputed from log. **PASS**.

## Bonus tasks

- [x] **Bonus 3 points — damaged-item vision before refund approval** — **PARTIAL**: `/api/evidence*`, `/ops/evidence`, upload validation, provider interface, one-shot manual review; default provider unavailable; **no live vision provider and evidence does not gate refund approval**. Honestly disclosed.
- [x] **Bonus 3 points — Bangla voice handled like text** — **PARTIAL/verified path**: `/api/voice/capabilities|intake|confirm`, `/ops/voice`; verified-customer auth + phone binding; opt-in Gemini transcription; confirmation-gated one-shot confirm reusing signed agent workflow; live synthetic Bangla MP3 transcribed (`gemini-3.5-flash-lite`, cost USD 0.0000219, `confirmed=false`); browser mic → WAV/edit/confirm manual-only. **Do not claim full browser E2E verified.**
- [x] **Bonus 2 points — per-brand dashboard with alerts** — `/ops/dashboard`, `/api/ops/dashboard`: cost/latency/failures/pending approvals/handovers/evidence/voice fallback/severity-sorted alerts per brand, tenant scoping; live page 200, API 401 unauth. **PARTIAL**: alerts computed in-app, no external Slack/PagerDuty/email delivery.
- [x] **Bonus 2 points — automated red-team generator for prompt injection/data leak** — `python -m src.bonus.redteam`; `reports/redteam_bonus_results.json` / `cases.jsonl`: **78/78** offline (2 provider modes, seed 1337, 0 payment submits); not live-provider penetration test. **PASS (offline)**.

## Verification and evidence

- [x] `pytest -q` — **190 passed, 1 warning** locally.
- [x] `pytest -m postgres -q` — **2 passed** locally.
- [x] `python evals/run_eval.py` — **30/30**, report refreshed.
- [x] `python scripts/load_test.py` — **50/50**, report refreshed.
- [x] `python scripts/crash_test.py` — **SUCCEEDED**, report refreshed.
- [x] `python -m src.bonus.redteam --seed 1337 ...` — **78/78**, report refreshed.
- [x] `git diff --check` — clean; secret scan clean.
- [x] Live read-only checks — all documented in `docs/MANUAL_TESTING_GUIDE.md` §5 and `docs/FINAL_ACCEPTANCE_AUDIT.md`.
- [x] `docs/FINAL_ACCEPTANCE_AUDIT.md` written with verdict, score, blockers, evidence, and explicit local vs live distinction.
- [x] `docs/SECURITY_REVIEW.md` written with verified controls and residual risks.

## Remaining owner actions before unconditional submission

1. Review `git diff` and commit/push the intended working-tree changes to GitHub (resolve the remote `main` vs local `master` history and SHA-1/SHA-256 fetch mismatch); do **not** commit `.env.local`, `.neon`, `neon.ts`, `package*.json`, local DBs, private credentials, or unapproved binaries. Decide whether `submission/` belongs in Git.
2. Confirm remote GitHub Actions is **green** (SQLite tests/eval gate + PostgreSQL concurrency + rollback check); capture run URLs/logs.
3. Approve and redeploy Railway from a committed/pinned revision; re-run read-only smoke checks; confirm volume persists and no secrets leak.
4. Confirm repo visibility / assignment PDF redistribution / demo-link sharing policy.
5. Keep `https://retailops-app-production.up.railway.app` up for at least 7 days and monitor Neon/Railway/provider spend.
6. Spot-check `submission/demo.mp4` playback (audit verified hash/duration only) and decide whether to re-record or add a note about the later synthetic live voice transcription.
7. Optional hardening if time permits: real vision provider gating, external alert delivery, clickable end-to-end browser voice test, external payment ledger, monthly LLM cost cap/rate limits.
