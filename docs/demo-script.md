# Demo Script (≤ 5 Minutes) & Submission Evidence Checklist

*Record this live against the deployed Railway URL (or note clearly if recorded locally before deployment).*

## Timing Breakdown (4 min 45 sec target)

### 0:00–0:45 — Problem, Architecture & Safety Boundaries
- Show `GET /health` (`db_dialect: postgresql`) and `GET /docs`.
- Explain the three brands (**Aurora**, **ByteKart**, **GreenLeaf**), Bangla/English/Banglish support, HMAC v2 signed webhook + nonce replay protection, and why phone numbers are lookup attributes (never authenticated identity).
- Mention `scripts/supervise.py` supervising unmodified `mock_payments.py` privately on `127.0.0.1:9000` alongside FastAPI + recovery worker.

### 0:45–1:45 — Core Happy Path & Multi-Brand Isolation
- Send a signed Aurora lookup (`ORD-2001`), ByteKart high-value damaged refund (`ORD-1027`, BDT 7,050 → `PENDING_APPROVAL`), and GreenLeaf wrong-item report (`ORD-2003` → `handed_over`).
- Show a cross-tenant probe (`bytekart` asking for `ORD-2001` with Aurora's phone) returning a neutral denial with zero data leaked.
- Show English prompt injection refused (`security_refusal`).

### 1:45–2:30 — Human Approval & Concurrency Protection
- Open `/approvals`, sign in with approver token, show the pending refund above BDT 2,000.
- Mention atomic double-approval protection (`[200, 409, 409, 409]` in `reports/load_test_report.md` across 4 concurrent approvers on real PostgreSQL).

### 2:30–3:45 — Required Failure & Recovery Case (pick one live)
- **Recommended live demo (LLM outage fallback):** Trigger simulated Gemini 503/timeout case → show `degraded: true`, `llm_provider: "deterministic_fallback"`, `fallback_from`, `cost_usd: 0.0`, and valid policy answer still returned.
- **Alternative live/recorded demo (payment timeout & crash recovery):** Walk through `reports/crash_test_report.md` showing real `SIGKILL` after provider commit before HTTP 200 → restart → recovery sweep reconciles `SENDING -> AMBIGUOUS_RECONCILING -> SUCCEEDED` via `GET /refunds` with **1 POST** and **1 payout**, and note the in-memory `mock_payments.py` RAM-wipe divergence detection.

### 3:45–4:45 — Unified Per-Brand Dashboard & Bonus Workflows
- Open `/ops/dashboard` → enter approver token → show independent cards for **Aurora**, **ByteKart**, and **GreenLeaf** (cost with `incurred_cost_usd` & `unknown` vs `0`, latency excluding `llm_provider="none"`, failures incl. `FAILED_TERMINAL` refunds, pending approvals, and severity-sorted alerts).
- Briefly show `/ops/voice` (mic/upload → editable transcript → confirm; honestly note unavailable default without API key/opt-in) and `/ops/evidence` (advisory-only manual review).
- Close with key reports (`eval_report.md`: 30/30, `load_test_report.md`: 50 concurrent / 0 dupes, `redteam_bonus_results.json`: 78/78).

---

## Submission Evidence Checklist
- [ ] Clean Git repository with commit history and remote URL (check PDF redistribution preference → private repo recommended if including `FDE take-home assignment.pdf`).
- [ ] `README.md` verified to run locally in `< 10` minutes.
- [ ] Live HTTPS URL (kept up 7 days) — **PENDING approval to deploy to Railway Trial**.
- [ ] `reports/data_cleaning_report.md` (185 CSV rows, 183 loaded, 1 rejected, 27 quarantined).
- [ ] `reports/eval_report.md` (30/30 offline cases, avg cost `$0.000000`).
- [ ] `reports/load_test_report.md` (50 concurrent, real PostgreSQL, unmodified `mock_payments.py`, 0 duplicate payouts).
- [ ] `reports/crash_test_report.md` (real `SIGKILL` mid-refund recovery + provider RAM-wipe limitation).
- [ ] `reports/redteam_bonus_results.json` (78/78 offline red-team cases).
- [ ] Part B & Incident docs: `docs/architecture.md`, `docs/pr-refund-review.md`, `docs/team-plan.md`, `docs/client-message.md`, `docs/incident-postmortem.md`, `docs/ai-tools-disclosure.md`.
- [ ] Infrastructure & CI: `Dockerfile`, `railway.toml`, `requirements-prod.txt`, `scripts/supervise.py`, `infra/docker-compose.yml`, `infra/README.md`, `.github/workflows/ci.yml` (includes PostgreSQL job + rollback check).
- [ ] Recorded demo video (≤ 5 minutes) — **PENDING recording**.
- [ ] Zero secrets / `.env.local` / `.neon` / `retailops.db` committed.
