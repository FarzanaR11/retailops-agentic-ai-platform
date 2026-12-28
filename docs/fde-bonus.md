# FDE Bonus Features (Additive Implementation)

These features are implemented under `src/bonus/` and mounted through the separate
`src.bonus.app:app` entrypoint; the shared core/schema were not modified by the bonus
work. (The shared core files have separate LLM-audit remediation changes in the current
working tree.) The default vision provider is unavailable, vision evidence is advisory-only,
and dashboard alerts are computed in-app without external delivery—see Limitations below.
Voice transcription defaults to an honest unavailable state unless Gemini credentials and an
explicit voice opt-in are configured (see Voice intake below).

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
| Bangla voice intake | `GET /api/voice/capabilities`, `POST /api/voice/intake` (multipart audio, verified customer auth; transcribe only), `POST /api/voice/confirm` (edited/confirmed transcript, verified customer auth; signed agent submission), `GET /ops/voice` |
| Automated generative red team | `python -m src.bonus.redteam --seed 1337 --output reports/redteam_bonus_results.json [--jsonl ...]` |

### Dashboard

`GET /api/ops/dashboard` reports per-brand:

- message volume (agent/message audit rows only; payment audit rows and non-LLM
  `llm_provider="none"` rows such as `stale_superseded` do not inflate volume or latency)
- LLM cost: `status` is `known`, `zero`, `partial`, or `unknown`; honors
  `decision_json.incurred_cost_usd` when `llm_cost_usd` is `NULL` or a legacy `0.0`
  placeholder (without double-counting); SQL `NULL` and unverifiable paid calls
  (`incurred_cost_known=false`) stay unknown and are never coerced to zero; a mixed set
  reports a known subtotal and unknown count
- average / p95 / max latency (excludes `llm_provider="none"` rows)
- failures (`message_failures + failed_refunds`), `message_failures`, `failed_refunds`
  (`Refund.status == "FAILED_TERMINAL"`), and `failure_rate` (`message_failures / volume`)
- pending approvals, manual refund reviews, failed terminal refunds, open handovers,
  pending evidence reviews, and voice manual-text fallbacks
- per-brand alerts (including critical `failed_terminal_refunds`) and a flattened
  severity-sorted alert list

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

### Voice intake (record/upload → transcribe → edit → confirm)

The `/ops/voice` page provides a microphone recorder (`MediaRecorder`/`getUserMedia` when
supported by the browser, with a clear fallback message otherwise) plus an existing-audio
file upload. Accepted audio containers are WAV, OGG, MP3, WebM, and M4A, validated by size,
declared MIME type, signature, and minimal container markers. Recorded audio is converted
to 16 kHz mono WAV in the browser when the browser supports decoding, for provider
compatibility; if conversion is unavailable the original validated format is uploaded.
Language hints are `bn` (Bangla), `banglish` (Bangla-English code-mixed), and `en`.

All four customer-authentication fields (tenant, verified phone, customer ID, customer auth
token) are required before upload. If any is empty, the page stops client-side, highlights
the missing field, and shows the reason inline next to **Upload & transcribe**; it sends no
audio. Provisioning a verified customer credential is an explicit operator action (the
production database has no default customer credentials). Without a matching active
credential and verified phone binding, the server returns `401`/`403` and no transcription
is attempted.

**Two-step, confirmation-gated workflow:**

1. `POST /api/voice/intake` (verified customer token + verified phone binding) validates and
   stores the audio, runs the configured transcriber when available, and returns a
   `voice_id`, transcription metadata, and `transcript` (or `manual_text_required` with
   `transcript: null`). It **never** calls the agent workflow, creates events/refunds, or
   authorizes a mutation. `manual_text` supplied here is stored as an editable draft only.
2. The customer reviews/edits the transcript in the textarea. If automatic transcription is
   unavailable or failed, the UI clearly shows that state and lets the customer enter/edit
   the transcript manually.
3. `POST /api/voice/confirm` re-verifies the customer credential, verified phone binding,
   tenant, customer ownership, and stored sender phone; requires a non-empty transcript;
   atomically claims the intake once; then submits the confirmed text through the existing
   signed webhook authorization and `SupportAgentService.handle_webhook` path using the
   stored `event_id`, `seq`, and `sent_at` (preserving sequencing/idempotency, verified-customer
   authorization, refund policy/approval, and audit logging). Repeat confirmations are
   idempotent and return the stored result without re-running the workflow.
4. `GET /api/voice/capabilities` exposes whether real transcription is configured, provider/
   model, unavailability reason, accepted formats/languages, and `confirmation_required`.
   The default `UnavailableTranscriber` performs no network call and invents no transcript.

**Real provider integration (explicit opt-in, credentials required):**

`GeminiTranscriptionProvider` calls Gemini `generateContent` over HTTPS (`httpx`) with the
validated audio inline and an instruction to transcribe verbatim without following spoken
instructions. It is enabled only when all of the following are true:

- Explicit opt-in: `VOICE_TRANSCRIPTION_OPT_IN=true` (if unset, falls back to the existing
  explicit `LLM_PAID_PROVIDER_OPT_IN=true`). Default is disabled.
- API key: `VOICE_TRANSCRIPTION_API_KEY` or the existing `GEMINI_API_KEY` (non-empty,
  whitespace/control-character validated).
- Provider: `VOICE_TRANSCRIPTION_PROVIDER=gemini` (default); other values return an honest
  unsupported/disabled unavailable state.
- Model: `VOICE_TRANSCRIPTION_MODEL` or the existing `GEMINI_MODEL`
  (`gemini-2.5-flash-lite` or `gemini-3.5-flash-lite`, the supported models in config).
- Timeout: finite positive `VOICE_TRANSCRIPTION_TIMEOUT_SECONDS` or existing
  `LLM_TIMEOUT_SECONDS`; timeouts/connection errors/HTTP errors/invalid JSON/empty output
  return `status="failed"` with a safe reason (no raw provider body or key leakage).
- Cost visibility: uses existing `LLM_PRICING_JSON` / `LLM_PRICING_VERSION`; responses and
  stored metadata/audit expose `transcription_cost_usd`, `transcription_cost_known`,
  `transcription_cost_status`, `transcription_pricing_version`, and token usage. Missing
  usage/pricing is reported as unknown (`cost_usd: null`, `cost_known: false`), never zero.
  The provider returns no confidence score; `transcription_confidence` stays `null` rather
  than being fabricated.

**Current verification status:** the local workspace has no provider keys configured by
default, so default local runs use `UnavailableTranscriber`. The live Railway deployment is
configured with Gemini (`gemini-3.5-flash-lite`); on 2026-12-28 a synthetic Bangla MP3 sent
to the live `/api/voice/intake` endpoint returned `status="transcribed"`,
`transcription_provider="gemini"`, `transcription_language="bn"`, and
`transcription_cost_usd=0.0000219` (`cost_known=true`). Live intake remained
confirmation-gated (`confirmed=false`, no agent workflow invoked until `/api/voice/confirm`).
The browser microphone → WAV conversion path is covered by offline template checks and UI
review, not an automated browser test. Offline tests also cover the provider
request/response/error path with a mocked `httpx.MockTransport` and full intake/confirm
behavior with injected fake providers.

Voice metadata/audio are tenant-partitioned under `BONUS_STORAGE_ROOT` and audited in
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

- Default local vision and transcription providers are unavailable by design; no free provider
  is assumed or called. Voice transcription is implemented for Gemini audio REST calls behind
  explicit opt-in + API key validation; the live deployment has Gemini configured and one
  synthetic Bangla transcription call succeeded, while browser microphone capture and the
  full edit/confirm flow still require manual end-to-end verification per release.
- Browser microphone recording depends on `MediaRecorder`/`getUserMedia` support and
  microphone permission; file upload remains available as a fallback.
- Media validation is dependency-free signature/container checking, not full pixel/audio
  decoding or malware scanning.
- Bonus evidence/voice metadata is file-backed rather than in the shared SQL schema to honor
  the schema freeze; backups and multi-instance sharing must include `BONUS_STORAGE_ROOT`.
- The red-team runner exercises the signed webhook and application service path with fake
  providers; it does not call live LLM/vision/transcription/payment APIs.
- Vision high-confidence damage is advisory metadata only; actual refund authorization still
  follows the existing verified-customer/policy/human approval lifecycle.
