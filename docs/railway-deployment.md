# Railway Trial Deployment Guide (`flat-union-58020592` Neon Free)

**Status:** Deployment configuration prepared locally. **Not yet deployed** (waiting for explicit deployment approval).

## Target Architecture (Zero-Card / $0 Target)
- **Compute & HTTPS:** Railway **Trial** (30-day one-time `$5` credit, no credit card; up to `2 vCPU` / `1 GB` RAM per service). *Do NOT upgrade to Hobby (`$5/mo`, requires card).*
- **Container entrypoint:** `python scripts/supervise.py` (launches unmodified `FDE data pack/fde-data-pack/mock_payments.py` on internal `PORT=9000` + `uvicorn src.bonus.app:app` on Railway's assigned `$PORT`; restarts container if either process exits).
- **Database:** Existing Neon Free project **`flat-union-58020592`** (`org-small-hill-44976902`, branch `production`, endpoint `ep-plain-sunset-brmto07c`, region `aws-ap-southeast-1`). **Confirmed pinned to `0.25 CU` min / `0.25 CU` max** (`42 CU-hrs` per 7 days at 24/7 polling — fits inside `100 CU-hr/mo` Free quota).
- **Persistent media storage:** Railway persistent volume (`0.5 GB`) mounted at **`/app/bonus_data`** (`BONUS_STORAGE_ROOT=/app/bonus_data`).
- **Brands served:** `aurora`, `bytekart`, `greenleaf`.
- **LLM default:** `LLM_MODE=deterministic` (`$0`, zero paid calls).

## Billing & Quota Summary (7 Days / 168 hrs, Verified Docs)
- **Railway Trial:** RAM (~`0.15–0.25 GB`), CPU (~`0.02–0.05 vCPU`), `0.5 GB` volume, light egress → estimated **`~$0.50–$1.00`** out of `$5.00` credit (pauses at `$0`, no card charges).
- **Neon Free (`0.25 CU` pinned):** `168 × 0.25 = 42 CU-hrs` (42% of `100 CU-hr/mo` cap), `< 20 MB` storage (`<< 1 GB` cap).
- **Inherent free-tier caveats:**
  - No uptime SLA on Trial/Free tiers; ongoing **Free plan** (after Trial) enforces mandatory idle sleep after ~5–10 min of no outbound traffic.
  - Unmodified `mock_payments.py` stores `DONE`/`KEYS` in RAM — any container restart/redeploy resets its ledger while Neon PostgreSQL preserves durable refund history (divergence detection halts blind retries).

## Required Environment Variables (Set in Railway → Service → Variables)

See `infra/railway.service.env.example`. Never commit real values.

| Variable | Value | Notes |
|---|---|---|
| `APP_ENV` | `production` | Enables `validate_security()` fail-closed checks |
| `DATABASE_URL` | *(from `.env.local` — never paste in Git/chat)* | Existing Neon project `flat-union-58020592` pooled Postgres URL (`sslmode=require`) |
| `PAYMENTS_INTERNAL_PORT` | `9000` | Internal port only; **do NOT expose publicly** |
| `PAYMENTS_BASE_URL` | `http://127.0.0.1:9000` | Loopback to supervised unmodified `mock_payments.py` |
| `PAYMENTS_HTTP_TIMEOUT_SECONDS` | `15.0` | Exceeds `mock_payments.py` 12s post-commit delay |
| `BONUS_STORAGE_ROOT` | `/app/bonus_data` | Matches mounted Railway persistent volume |
| `APPROVER_TOKENS_JSON` | *(freshly generated strong JSON)* | Dev tokens are rejected in `APP_ENV=production` |
| `WEBHOOK_TENANT_SECRETS_JSON` | *(fresh strong `aurora:webhook`, `bytekart:webhook`, `greenleaf:webhook` secrets, ≥32 chars, mixed classes)* | Wildcards and `dev-` prefixes are rejected |
| `WEBHOOK_MAX_AGE_SECONDS` | `300` | Replay window for HMAC v2 timestamps |
| `REQUIRE_VERIFIED_IDENTITY_FOR_MUTATIONS` | `true` | Mandatory in production |
| `REQUIRE_VERIFIED_IDENTITY_FOR_AUTO_REFUNDS` | `true` | Mandatory in production |
| `ENABLE_BACKGROUND_WORKER` | `true` | Runs crash-recovery sweep on startup & loop |
| `RECOVERY_INTERVAL_SECONDS` | `2.0` | Preserved verbatim (safe because Neon max is `0.25 CU`) |
| `REFUND_LEASE_SECONDS` | `30` | Exceeds `PAYMENTS_HTTP_TIMEOUT_SECONDS` |
| `LLM_MODE` | `deterministic` | `$0` safe default; set `auto` + opt-in + budget to enable Gemini primary + OpenRouter fallback |
| `LLM_PROVIDER` | `gemini` | Default primary provider (`gemini-2.5-flash-lite`) |
| `LLM_PAID_PROVIDER_OPT_IN` | `false` | Must be `true` to enable external LLM calls |
| `LLM_MAX_COST_PER_REQUEST_USD` | `0.0` | Set positive cap (e.g. `0.005`) before enabling live calls; shared across primary + fallback |
| `GEMINI_API_KEY` | *(encrypted Railway secret)* | Primary LLM key; **never commit or log** |
| `OPENROUTER_API_KEY` | *(encrypted Railway secret)* | Secondary fallback key (`openrouter/free`); **never commit or log** |
| `OPENROUTER_MODEL` | `openrouter/free` | Fallback router model |
| `OPENROUTER_FALLBACK_ENABLED` | `true` | Secondary only; activated on eligible failures behind Gemini |
| `LLM_FAILOVER_ON_AMBIGUOUS` | `false` | Default `false` prevents duplicate billing on timeout/connection; set `true` only if prioritizing availability |
| `LLM_PRICING_JSON` | *(explicit positive rates)* | Include `openrouter/free` rate for pre-call budget reservation when enabling OpenRouter |

Generate strong secrets locally (prints only to your private terminal — pipe/copy straight into Railway Variables, never commit):

```bash
python3 -c "import secrets, json; mk=lambda: secrets.token_urlsafe(32)+'!A1'; print(json.dumps({'aurora:webhook':mk(),'bytekart:webhook':mk(),'greenleaf:webhook':mk()}))"
python3 -c "import secrets, json; print(json.dumps({secrets.token_urlsafe(24)+'!A1':{'approver_id':'prod-ops-lead-1','role':'approver','tenants':['*']}, secrets.token_urlsafe(24)+'!B2':{'approver_id':'prod-platform-admin-1','role':'admin','tenants':['*']}}))"
```

## Deployment Steps (Run Only After Approval)
1. Install Railway CLI (`npm i -g @railway/cli`) and log in (`railway login`, no credit card).
2. Create 1 new project on Railway **Trial** and link the repo (`railway init`).
3. Attach persistent volume: `railway volume add --mount-path /app/bonus_data` (0.5 GB on Free/Trial).
4. Set all encrypted environment variables from the table above (using Neon `flat-union-58020592` `DATABASE_URL` privately).
5. Deploy (`railway up`); Railway uses `railway.toml` + `Dockerfile` (`python scripts/supervise.py`).
6. Confirm public domain routes **only** to `$PORT` (never port `9000`).

## Post-Deploy Verification Checklist
- [ ] `GET https://<url>/health` returns HTTP `200` with `"db_dialect": "postgresql"`.
- [ ] `GET https://<url>/docs`, `/approvals`, `/ops/dashboard`, `/ops/evidence`, `/ops/voice` return HTTP `200`.
- [ ] `GET https://<url>/api/ops/dashboard` returns `401` without token and `200` with strong approver token showing `aurora`, `bytekart`, `greenleaf`.
- [ ] Restart container in Railway → verify Neon tables/rows persist and `/app/bonus_data` volume persists.
- [ ] Verify logs show `[supervise] payment simulator ready; starting FastAPI app` and zero secret leakage.
- [ ] Check Neon Console (`flat-union-58020592`) confirms compute stays at `0.25 CU` and monitor burn rate over the first 24 hours.

## Rollback Procedure
See `infra/README.md` and `.github/workflows/ci.yml` (`workflow_dispatch` `rollback-check` job).
