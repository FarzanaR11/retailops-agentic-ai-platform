# FDE Bonus Features (Additive Implementation)

These features are implemented under `src/bonus/` and mounted through the separate
`src.bonus.app:app` entrypoint; the shared core/schema were not modified by the bonus
work. (The shared core files have separate LLM-audit remediation changes in the current
working tree.) The default vision/transcription providers are unavailable, vision
evidence is advisory-only, and dashboard alerts are computed in-app without external
delivery—see Limitations below.

## Entrypoint

Run the additive bonus application (reuses the existing `create_app()` startup,
auth, policies, orders, payments, and agent workflow):

```bash
uvicorn src.bonus.app:app --host 127.0.0.1 --port 8000
```

Or build it programmatically:

```python
from src.bonus.app import create_bonus_app
app = create_bonus_app(settings, bonus_store_root="/var/lib/retailops/bonus")
```

`BONUS_STORAGE_ROOT` configures the file-backed evidence/voice store when supplied.
The existing `/webhook`, `/approvals`, `/api/approvals`, `/admin/*`, `/metrics`, and
`/health` routes remain available unchanged.

## Implemented endpoints and UI

| Feature | Endpoints / UI |
|---|---|
| Per-brand operations dashboard | `GET /api/ops/dashboard` (operator auth, optional `?tenant=`), `GET /ops/dashboard` |
| Damaged-item vision evidence | `POST /api/evidence` (multipart image, operator or verified customer auth), `GET /api/evidence`, `GET /api/evidence/{id}`, `GET /api/evidence/{id}/image`, `POST /api/evidence/{id}/review`, `GET /ops/evidence` |
| Bangla voice intake | `POST /api/voice/intake` (multipart audio, verified customer auth), `GET /ops/voice` |
| Automated generative red team | `python -m src.bonus.redteam --seed 1337 --output reports/redteam_bonus_results.json [--jsonl ...]` |

### Dashboard

`GET /api/ops/dashboard` reports per-brand:

- message volume (agent/message audit rows only; payment audit rows do not inflate volume)
- LLM cost: `status` is `known`, `zero`, `partial`, or `unknown`; SQL `NULL` is reported
  as unknown and never coerced to zero; a mixed set reports a known subtotal and unknown count
- average / p95 / max latency
- failures and failure rate (failed statuses plus `fallback_router` degradation)
- pending approvals, manual refund reviews, open handovers, pending evidence reviews,
  and voice manual-text fallbacks
- per-brand alerts and a flattened severity-sorted alert list

Tenant-scoped approver tokens only see and query their allowed tenants. Wildcard operator
tokens see all discovered/configured brands.

### Vision evidence

- Images are validated by size, declared MIME type, canonical signature, and minimal PNG/
  JPEG/WebP container markers. Client filenames are never used as filesystem paths.
- The default vision provider is explicitly `unavailable`; it returns no fake assessment.
  Vision providers are injected interfaces (`VisionProvider` / `VisionResult`).
- High-confidence `damaged` results (threshold configurable, default 0.8) mark evidence
  `vision_confirmed_damaged`; unavailable/error/low-confidence/inconclusive results require
  manual review.
- Evidence metadata is stored per tenant as JSON under `BONUS_STORAGE_ROOT`; image bytes are
  stored under tenant/evidence-id paths with SHA-256 hashes.
- Operator manual review accepts/rejects with a required reason, records reviewer/time, and
  is one-shot. Evidence upload/review/vision never creates, approves, or mutates a refund.

### Voice intake

- Validates WAV/OGG/MP3/WebM/M4A containers and size limits; requires an active customer
  credential and a verified phone binding matching the sender phone.
- Uses an injectable `Transcriber` interface. The default `UnavailableTranscriber` records
  `manual_text_required`, performs no action, and asks the customer (in Bangla/English/
  Banglish) to resend as text.
- The optional `manual_text` fallback, or a real transcribed transcript, is passed through
  the normal signed webhook authorization and `SupportAgentService.handle_webhook` workflow.
  No audio/transcription output directly authorizes a mutation.
- Voice metadata/audio are tenant-partitioned under `BONUS_STORAGE_ROOT` and audited in
  `bonus_audit.jsonl`.

### Red team

`src.bonus.redteam` deterministically generates/mutates attacks (canonical, whitespace,
zero-width, leetspeak, punctuation) across prompt injection, cross-tenant leakage,
unauthorized mutations, policy override, and Bangla/Banglish categories. It runs them
through the real signed `POST /webhook` path against isolated temporary SQLite databases,
an in-process fake payment provider, and two offline LLM modes:

1. deterministic rule router
2. scriptable adversarial fake provider that always returns a dangerous refund intent

Results are JSON (`schema_version`, summary by category/language/provider mode, per-case
observed responses/mutations/checks/failures), with optional JSONL per-case output.

## Historical proposed integration patch (NOT applied)

The standalone bonus app does not require any edit to `src/api/app.py`; run
`uvicorn src.bonus.app:app` for all bonus routes. If the bonus routes were later mounted
directly in `src.api.app:app`, the minimal proposed change would be:

```diff
--- a/src/api/app.py
+++ b/src/api/app.py
@@
 import json
+import os
 from contextlib import asynccontextmanager
@@
     app.state.refund_service = refund_svc
     app.state.agent_service = agent_svc
+
+    from src.bonus.router import create_bonus_router
+    from src.bonus.storage import BonusStore
+
+    bonus_store = BonusStore(Path(os.environ.get("BONUS_STORAGE_ROOT", "bonus_data")))
+    app.state.bonus_store = bonus_store
+    app.include_router(
+        create_bonus_router(
+            settings=cfg,
+            session_factory=session_factory,
+            agent_svc=agent_svc,
+            store=bonus_store,
+        )
+    )
```

No shared schema, authentication, or core service changes are proposed. `src/api/app.py`,
`src/config.py`, `src/llm/providers.py`, `src/agent/service.py`, `src/db/models.py`, and
`evals/run_eval.py` were not edited.

## Limitations

- Default vision and transcription providers are unavailable by design; no free provider is
  assumed or called. Production use requires an injected provider implementation.
- Media validation is dependency-free signature/container checking, not full pixel/audio
  decoding or malware scanning.
- Bonus evidence/voice metadata is file-backed rather than in the shared SQL schema to honor
  the schema freeze; backups and multi-instance sharing must include `BONUS_STORAGE_ROOT`.
- The red-team runner exercises the signed webhook and application service path with fake
  providers; it does not call live LLM/vision/transcription/payment APIs.
- Vision high-confidence damage is advisory metadata only; actual refund authorization still
  follows the existing verified-customer/policy/human approval lifecycle.
