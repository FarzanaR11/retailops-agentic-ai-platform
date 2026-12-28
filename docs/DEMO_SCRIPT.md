# Demo Script (≤ 5 Minutes) and Recorded-Video Index

**Target:** ≤ 5 minutes, showing the running system and one real failure case. **Recorded video:** `submission/demo.mp4` (committed in repository; excluded from Docker build) and shared Google Drive `demo.mp4`.

## 1. Recorded video verified by the audit

| Property | Verified value |
|---|---|
| Google Drive folder | `https://drive.google.com/drive/folders/1INJX9MRA8S5wTOR4-23-T-osRTVqndHo` (shared `demo.mp4`, id `10GVEixbSCzxljsn7Vpnjvgc3cOl5ZCVU`) |
| Local file | `submission/demo.mp4`, 6,611,204 bytes, MP4 `isom`, duration **174.28 s** (~2 min 54 s, under 5 min) |
| Integrity | Local and Drive-downloaded SHA-256 match: `52420fb1d219ce726c989135c3663b99755e99e4b98e5e945ed558bf98d83a1a` |
| Narration/script | `submission/demo-narration.md`; AI-generated English TTS (`en-US-AriaNeural` via `edge-tts`) with burned-in English subtitles |
| Audit scope | File size/duration/hash and narration were verified. The audit environment lacked `ffmpeg`/`ffprobe`, so frames were **not** independently re-watched; scene content below is per the narration/script and should be spot-checked by the owner before submission. |

### Recorded scene outline (per narration)

1. **0:00–~0:20 Introduction & live landing page** — live Railway URL `GET /`, Neon PostgreSQL, supervised unmodified `mock_payments.py`, signed webhook/auth boundaries.
2. **~0:20–~0:35 Health & OpenAPI** — live `GET /health` (`status: ok`, `postgresql`, `llm_mode: auto`) and `/docs`.
3. **~0:35–~1:25 Part A: normal operation with real Gemini** — one HMAC-signed live `POST /webhook` (Aurora kurti return-window question) using a synthetic sender; real Gemini `gemini-3.5-flash-lite`; response includes 10-day regular / 3-day sale policy answer, cost about USD 0.0000066, `degraded:false`, no refund executed.
4. **~1:25–~1:55 Per-brand dashboard** — live `/ops/dashboard` authenticated with masked approver token; Aurora/ByteKart/GreenLeaf metrics, tracked cost/latency/failures/pending approvals/alerts; GreenLeaf handover alert visible.
5. **~1:55–~2:20 Approvals & advisory evidence** — live `/approvals` (0 unintended demo refunds; atomic approval protection explained), `/ops/evidence` explicitly advisory-only, voice noted as not claimed live-operational in the recording.
6. **~2:20–~3:20 Part B: controlled failure case** — Gemini provider injected with HTTP 503 (`httpx.MockTransport` on `GeminiProvider` only); no production traffic altered; resilient router records eligible `http_5xx` and fails over to a **real OpenRouter `openrouter/free` HTTPS call**; extracts refund intent/damaged claim/order `ORD-2002` with 0.95 confidence, cost 0, `degraded:true`, `fallback_from` recorded; no refund executed.
7. **~3:20–~3:30 Summary** — live on Railway/Neon, per-brand observability, real Gemini normal path, real OpenRouter failover under controlled Gemini 503, no secrets/PII/destructive refunds shown.

**Honesty notes for the owner:** the video was recorded before the later live synthetic Bangla transcription test and therefore says live voice transcription is not claimed as operational; `docs/fde-bonus.md` now records that one live synthetic MP3 transcribed successfully (`confirmed=false`). Do not edit or re-upload the video to imply broader live voice/vision coverage. The demo does not show a real payment refund mutation; it shows normal operation, approval queue, dashboard, and a controlled provider-failure fallback.

## 2. If re-recording live (≤ 5 min outline)

Record only what you actually execute. Never show secrets/tokens/phone PII; mask token fields. Keep mutations local unless production mutations are explicitly approved.

1. **0:00–0:40 — Running system:** open `https://retailops-app-production.up.railway.app/health`, `/docs`, `/` (or local `http://127.0.0.1:8000/health`).
2. **0:40–1:40 — Core behavior:** send a signed lookup/policy message and a cross-tenant probe/injection; show policy version, tenant-scoped denial, verified-customer gate. Local only for mutating refund flows.
3. **1:40–2:30 — Approval & concurrency:** show `/approvals` pending refund above BDT 2,000 and explain atomic double-approval protection (`[200,409,409,409]` in local PostgreSQL load test).
4. **2:30–3:40 — Failure case (choose one):**
   - **LLM outage:** `evals/run_eval.py` case 30 injected Gemini 503 → `degraded:true`, deterministic fallback answer, cost USD 0. Also acceptable: show controlled real OpenRouter fallback as in the existing recording.
   - **Payment ambiguity/crash:** show `reports/crash_test_report.md` real local SIGKILL after provider commit before HTTP 200 → restart reconciliation `AMBIGUOUS_RECONCILING → SUCCEEDED`, 1 POST/1 payout; note provider RAM-wipe divergence detection.
5. **3:40–4:40 — Bonus workflows + evidence:** local `/ops/dashboard`, `/ops/evidence` (advisory-only), `/ops/voice` (confirmation-gated); summarize `eval_report` 30/30, `load_test_report` 50/50 with 0 duplicate payouts, red-team 78/78 offline.
6. **4:40–5:00 — Close:** live URL, repo, honest limitations (vision partial, no external alerting, mock provider in-memory, no customer enrollment/OTP). Must stay strictly under 5:00.

## 3. Submission evidence checklist

- [x] Git repository exists with commit history and remote URL — **public** `https://github.com/FarzanaR11/retailops-agentic-ai-platform`; final release commit includes voice fix, audit/docs, reports, and demo artifacts; local/remote SHA-256 `main` clean.
- [x] `README.md` local quick start (<10 min, fresh SQLite/zero API keys) documented and exercised during audit.
- [x] Live HTTPS URL up and checked read-only on 2026-12-28 — `https://retailops-app-production.up.railway.app`; **owner must keep it up 7 days**.
- [x] `reports/data_cleaning_report.md` — 185 rows / 183 loaded / 1 rejected / 1 exact duplicate / 27 quarantined / 61 cross-tenant ID collisions.
- [x] `reports/eval_report.md` — 30/30 offline, avg cost USD 0.000000, avg latency 20.45 ms, p95 50.73 ms (non-live paid-provider scope).
- [x] `reports/load_test_report.md` — 50 concurrent local PostgreSQL, 50/50 HTTP 200, 1 refund/20 duplicates, `[200,409,409,409]` concurrent approvers, 1 payout/0 duplicates.
- [x] `reports/crash_test_report.md` — real local SIGKILL mid-refund recovery + provider RAM-wipe divergence detection.
- [x] `reports/redteam_bonus_results.json` / `redteam_bonus_cases.jsonl` — 78/78 offline cases, seed 1337.
- [x] Part B and incident docs: `docs/architecture.md`, `docs/pr-refund-review.md`, `docs/team-plan.md`, `docs/client-message.md` (250 words), `docs/incident-postmortem.md`, `docs/ai-tools-disclosure.md`.
- [x] Required audit/release docs: `docs/FINAL_ACCEPTANCE_AUDIT.md`, `docs/MANUAL_TESTING_GUIDE.md`, `docs/DEPLOYMENT_AND_ROLLBACK.md`, `docs/SECURITY_REVIEW.md`, `docs/FINAL_SUBMISSION_CHECKLIST.md`.
- [x] Infrastructure/CI files present: `Dockerfile`, `railway.toml`, `requirements-prod.txt`, `scripts/supervise.py`, `infra/docker-compose.yml`, `infra/README.md`, `.github/workflows/ci.yml`.
- [x] Recorded demo video (≤5 min) exists and verified by hash/duration — Drive folder above; committed `submission/demo.mp4` + narration; excluded from Docker.
- [x] **Remote CI green** — `actions/checkout@v7` fixed SHA-256 checkout; required `test-and-evaluate` and `postgres-concurrency` jobs pass on final `main`.
- [x] **Commit/push audit fixes and voice fix to GitHub** — committed/pushed intentionally to `main`; secrets/local artifacts excluded.
- [x] **Redeploy/pin Railway from committed revision** — live service redeployed from exact green commit; deployment message records source SHA; post-deploy read-only checks pass.
- [x] Zero secrets / `.env.local` / `.neon` / local DBs committed — verified during audit and final commit; `.gitignore`/`.dockerignore` exclude local artifacts.
