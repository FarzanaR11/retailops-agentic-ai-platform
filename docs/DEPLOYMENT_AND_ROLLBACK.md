# Deployment and Rollback — RetailOps Safe Support Agent

**Last verified:** 2026-12-28 (final release pass: committed/pushed SHA-256 history, green CI, Railway redeployed from the exact green `main` commit, read-only post-deploy checks; no production mutation and no paid provider call).
**Live URL:** `https://retailops-app-production.up.railway.app`
**Repository/Git note:** GitHub `main` uses SHA-256 Git object format. The local repository was reconciled to the same canonical history; the final release commit contains the voice-intake UX/WAV fix, bonuses, refreshed reports, docs, and `submission/` artifacts. The live deployment was built from that clean commit (no uncommitted working-tree code). See `railway deployment list --json` / `railway status --json` for the current deployment ID, image digest, and metadata message containing the source commit SHA.

## 1. Current live state (verified read-only)

| Component | Verified state |
|---|---|
| Compute | Railway service `retailops-app`, status **Online**, region `iad`, project `01754c01-3cb7-45f1-b83d-ec109b80142f`, service `bbc59740-0b53-46b5-80af-c42c211ca577`, plan `trial`. |
| Active deployment | Final release deployment from the exact green GitHub `main` commit, status **SUCCESS**; `meta.cliMessage` records the source commit SHA, `meta.cliCaller="opencode"` (`railway status --json` / `railway deployment list --json` show the deployment ID and image digest). Superseded pre-release deployment `c3ee9365-2ae0-4ac2-8fbb-266b81a8e98e` (built from the then-uncommitted working tree) and older removed records `8ee12a78`, `05883b5b`, `67492f56` are not the active release. |
| Volume | `retailops-app-volume` mounted at `/app/bonus_data` (matches `BONUS_STORAGE_ROOT`), ~32 MB used / 500 MB at audit time. |
| Database | Neon PostgreSQL via `DATABASE_URL`. Verified read-only counts: 183 orders, 4 policy versions (`aurora-2026-03-01`, `aurora-2026-11-15`, `bytekart-2026-10-10`, `greenleaf-2026-09-01`), 9 audit rows (deterministic 4, Gemini 2, OpenRouter fallback 3), 9 events, 9 conversations, 1 handover, 5 order conflicts, 1 ingestion batch, 3 webhook nonces, 1 synthetic verified customer/credential/contact attribute (for voice demo), 0 refunds/refund_events. |
| Health | `GET /health` → `200 {"status":"ok","db_dialect":"postgresql","llm_mode":"auto"}`. |
| Routes smoke-checked | `/`, `/health`, `/docs`, `/openapi.json`, `/approvals`, `/ops/dashboard`, `/ops/evidence`, `/ops/voice`, `/api/voice/capabilities` → 200. Unauthenticated `/api/ops/dashboard`, `/api/approvals`, `/admin/audit`, `/metrics`, `/api/evidence` → 401 `{"detail":"Missing approver credentials"}`. |
| LLM/auth config | `APP_ENV=production`, `LLM_MODE=auto`, `GEMINI_MODEL=gemini-3.5-flash-lite`, `OPENROUTER_MODEL=openrouter/free`, `OPENROUTER_FALLBACK_ENABLED=true`, `LLM_FAILOVER_ON_AMBIGUOUS=false`, `LLM_PAID_PROVIDER_OPT_IN=true`, `LLM_MAX_COST_PER_REQUEST_USD=0.005`, `AUTO_REFUND_LIMIT_BDT=2000`, `ENABLE_BACKGROUND_WORKER=true`, `RECOVERY_INTERVAL_SECONDS=2.0`, `REFUND_LEASE_SECONDS=30`, `WEBHOOK_MAX_AGE_SECONDS=300`. Secret values and tokens are not recorded here. |
| Container entrypoint | `python scripts/supervise.py`: starts unmodified `FDE data pack/fde-data-pack/mock_payments.py` on internal port `9000` and `uvicorn src.bonus.app:app` on Railway `$PORT`; restarts container if either process exits. Only `$PORT` is exposed publicly. |
| Config-as-code | `railway.toml` + `Dockerfile` present. Railway CLI previously displayed a config-as-code deprecation notice (must migrate before 2027-01-01; not a current failure). |

**Approval boundary:** Future deployments, Railway variable/billing changes, and production mutations still require explicit owner approval. This document records the released state and the rollback/procedure reference.

## 2. Environment contract

Start from `.env.example` and set values in the platform secret manager; never commit `.env`, `.env.local`, `.neon`, or real tokens/keys.

| Variable | Production requirement / current safe value | Notes |
|---|---|---|
| `APP_ENV` | `production` | Enables fail-closed `validate_security()` checks. |
| `DATABASE_URL` | Neon PostgreSQL URL (secret) | Existing Neon project `flat-union-58020592` from prior setup; pooler URL with TLS. Never print/log. |
| `PAYMENTS_INTERNAL_PORT` | `9000` | Internal loopback only. |
| `PAYMENTS_BASE_URL` | `http://127.0.0.1:9000` | Supervised unmodified `mock_payments.py`. |
| `PAYMENTS_HTTP_TIMEOUT_SECONDS` | `15.0` | Exceeds simulator’s 12 s post-commit delay. |
| `BONUS_STORAGE_ROOT` | `/app/bonus_data` | Must match the persistent volume mount. |
| `APPROVER_TOKENS_JSON` | Strong generated JSON (secret) | Production rejects default/dev tokens; use distinct approver/admin IDs and per-tenant scopes where possible. |
| `WEBHOOK_TENANT_SECRETS_JSON` | Strong `tenant:channel` JSON ≥32 chars (secret) | Production rejects defaults, wildcards, and weak secrets. |
| `WEBHOOK_MAX_AGE_SECONDS` | `300` | Replay timestamp window. |
| `REQUIRE_VERIFIED_IDENTITY_FOR_MUTATIONS` | `true` | Mandatory in production. |
| `REQUIRE_VERIFIED_IDENTITY_FOR_AUTO_REFUNDS` | `true` | Mandatory in production. |
| `ENABLE_BACKGROUND_WORKER` | `true` | Crash-recovery sweep and retry loop. |
| `RECOVERY_INTERVAL_SECONDS` | `2.0` | Keep within Neon Free compute/billing limits; do not raise without owner approval. |
| `REFUND_LEASE_SECONDS` | `30` | Must exceed payment HTTP timeout. |
| `LLM_MODE` | `auto` live; `deterministic` local default | `deterministic` is the zero-cost emergency setting. |
| `LLM_PROVIDER` | `gemini` | Primary provider. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Supported: `gemini-2.5-flash-lite`, `gemini-3.5-flash-lite`. |
| `GEMINI_API_KEY` | Secret | Never expose in docs/logs. |
| `OPENROUTER_API_KEY` | Secret | Secondary fallback only. |
| `OPENROUTER_MODEL` | `openrouter/free` | Fallback model. |
| `OPENROUTER_FALLBACK_ENABLED` | `true` | Secondary activated only on eligible failures. |
| `LLM_FAILOVER_ON_AMBIGUOUS` | `false` | Do not fail over on timeout/connection ambiguity (prevents duplicate billing). |
| `LLM_PAID_PROVIDER_OPT_IN` | `true` live | Must be explicitly set; local default off. |
| `LLM_MAX_COST_PER_REQUEST_USD` | `0.005` | Shared per-request cap across primary + fallback. |
| `LLM_PRICING_JSON` | Positive rates for enabled models | Defaults exist for `gemini-2.5-flash-lite`, `gemini-3.5-flash-lite`, `openrouter/free`; verify against current provider pricing. |
| `VOICE_TRANSCRIPTION_*` | Optional; not explicitly set live | Live voice uses `GEMINI_API_KEY` + model/opt-in fallback; see `docs/fde-bonus.md`. |
| `REFERENCE_NOW_ISO` | Optional; local default `2026-12-21T10:30:00+06:00` | Do not hardcode future production time; policies are effective-dated. |

Neon project `flat-union-58020592` was previously pinned to a small compute ceiling (documented as 0.25 CU min/max). This audit read data only and did **not** change Neon billing, autoscaling, branches, or compute settings. Re-confirm the current Neon plan/compute limits in the console before any traffic increase.

## 3. Fresh deploy procedure (owner approval required)

1. Review and commit intended changes locally; ensure `.env.local`, `.neon`, `neon.ts`, `package.json`, `package-lock.json`, local DBs, and secrets remain ignored/uncommitted. `submission/` is tracked in Git but excluded from the Docker build by `.dockerignore`. Push to `main` and wait for **green** GitHub Actions jobs (`test-and-evaluate` and `postgres-concurrency`; the repo is SHA-256 object format, so keep `actions/checkout@v7` or newer). Confirm the working tree is clean at the exact commit SHA being deployed.
2. In Railway, confirm only service `retailops-app` and volume `retailops-app-volume` (`/app/bonus_data`) are targeted. Do not expose port 9000 or upgrade billing.
3. Confirm variables from table above are present (names only; never print values in logs).
4. Deploy from the clean committed revision with the Railway CLI (`railway up --message "green commit <full SHA>"`) or connect the repository, and record the new deployment ID, image digest, and source commit message.
5. Run read-only post-deploy checks (Section 4) before any traffic or mutation.
6. If a paid provider call is enabled, confirm `LLM_MAX_COST_PER_REQUEST_USD=0.005`, `LLM_PAID_PROVIDER_OPT_IN=true`, and that pricing entries are positive; consider starting with `LLM_MODE=deterministic` and enabling `auto` only during an approved test window.

## 4. Post-deploy verification (read-only)

```bash
BASE="https://retailops-app-production.up.railway.app"
curl -sS "$BASE/health"
for p in / /docs /openapi.json /approvals /ops/dashboard /ops/evidence /ops/voice /api/voice/capabilities; do
  curl -sS -o /dev/null -w "$p %{http_code}\n" "$BASE$p"
done
for p in /api/ops/dashboard /api/approvals /admin/audit /metrics /api/evidence; do
  curl -sS -o /dev/null -w "$p %{http_code}\n" "$BASE$p"
done
```

Expected: `/health` 200 JSON with `db_dialect:"postgresql"`; HTML/API docs routes 200; protected APIs 401 without a token. If an owner-supplied approver token is available, verify `GET /api/ops/dashboard` shows `aurora`, `bytekart`, `greenleaf` and scoped tokens cannot read other tenants. Do not approve refunds, post webhooks, or call voice endpoints on production during smoke checks unless separately approved.

## 5. Rollback and emergency controls

1. **Disable paid LLM calls first if cost/behavior is suspect:** set `LLM_MODE=deterministic` (and/or `LLM_PAID_PROVIDER_OPT_IN=false`) in Railway Variables, then redeploy the previously pinned image or restart service with approval. Deterministic routing keeps lookup/policy/safety behavior at zero provider cost.
2. **Stop automatic payment processing if refund anomalies occur:** set `ENABLE_BACKGROUND_WORKER=false` (or redeploy the last known-good deployment). Do not edit refund rows manually; use read-only inspection and `/admin/refunds/{refund_id}/history` with an admin token. Preserve state for reconciliation.
3. **Redeploy previous artifact:** in Railway, select the previous successful deployment/image digest (the final release deployment supersedes `c3ee9365...`, which was built from the pre-release working tree) or redeploy the last green `main` commit. The active release is reproducible from GitHub `main`; roll back at the container/deployment level only with owner approval and record the restored deployment ID/digest/commit.
4. **Feature flags:** `LLM_FAILOVER_ON_AMBIGUOUS=false`, `OPENROUTER_FALLBACK_ENABLED`, `AUTO_REFUND_LIMIT_BDT=2000`, verified-identity flags. Production startup fails closed if verified-identity flags are disabled or dev defaults are used.
5. **Database changes:** migrations must be expand/contract-compatible; run `scripts/migrate_db.py --dry-run` then `--apply` only after a Neon backup/snapshot and owner approval. This audit made no migrations. `create_all()` does not alter existing tables.
6. **Volume/files:** evidence/voice metadata lives under `BONUS_STORAGE_ROOT` (`/app/bonus_data`); rollback does not roll back volume files. Do not delete the volume or production data.
7. **Post-rollback checks:** `/health` 200, protected APIs 401 unauth, read-only Neon query confirms expected row counts, and background worker/recovery logs show no repeated payment retries or secret leakage. Preserve logs and note the deployment ID/digest.
8. **CI/rollback evidence:** `.github/workflows/ci.yml` includes SQLite tests/eval gate plus PostgreSQL job and a manual `rollback-check` job. `actions/checkout` was upgraded to `v7` for SHA-256 repository support; required push jobs are green on the final `main` commit. The manual rollback job can be run via `workflow_dispatch` with a `rollback_ref` before any future rollback.

## 6. Known deployment limitations

- `mock_payments.py` is in-memory; container restart/redeploy wipes its ledger. PostgreSQL preserves refund state, and divergence detection flags inconsistency, but the system cannot prove a payout after provider RAM loss without a persistent production payment ledger.
- Railway Trial/Neon Free have no uptime SLA; 7-day public uptime is an owner obligation after submission. Neon Free may idle-sleep depending on project plan/settings; verify console.
- No external alert delivery (dashboard alerts are in-app only), no WAF/rate-limit layer, no secret-rotation automation.
- Repository is public and contains the assignment PDF, synthetic data pack, and recorded demo artifacts; owner should confirm redistribution/visibility policy. `submission/` is excluded from Docker images to keep runtime images lean.
