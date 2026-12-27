# Infrastructure & Rollback Reference

This directory provides reproducible container infrastructure without embedding secrets or provisioning paid resources:

- `docker-compose.yml`: Local/staging production-parity stack (PostgreSQL 16 + supervised FastAPI + unmodified `mock_payments.py` + persistent `/app/bonus_data` volume).
- `railway.service.env.example`: Complete environment variable contract for Railway Trial + Neon project `flat-union-58020592`.
- Root `railway.toml`: Railway build/deploy/healthcheck/restart manifest.

## Rollback Procedure
1. **Application rollback (Railway):** Open Railway → Service → Deployments → select the last healthy deployment → **Redeploy** (or via CLI: `railway redeploy` / roll back to previous image tag).
2. **Database safety:** Keep migrations expand/contract-compatible (`scripts/migrate_db.py --dry-run` before `--apply`). Never drop columns/tables in the same release as app changes.
3. **Emergency stop for risky paths:** Set `LLM_MODE=deterministic`, `LLM_PAID_PROVIDER_OPT_IN=false`, and (if needed) `ENABLE_BACKGROUND_WORKER=false` in Railway Variables, then redeploy.
4. **Post-rollback verification:** Check `GET /health`, authenticated `GET /api/ops/dashboard`, and `GET /admin/provider-consistency` for any pending/ambiguous refunds before re-enabling traffic.
5. **Note on `mock_payments.py`:** Unmodified `mock_payments.py` keeps state in RAM. Any container restart/rollback resets its in-memory ledger while Neon PostgreSQL preserves durable refund history (divergence detection flags missing settled IDs rather than double-paying).
