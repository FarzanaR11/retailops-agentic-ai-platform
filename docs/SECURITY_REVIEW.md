# Security Review — RetailOps Safe Support Agent

**Review date:** 2026-12-28
**Scope:** Local repository source/config/templates/scripts, tracked secrets and data-pack contents, live `https://retailops-app-production.up.railway.app` read-only routes, Railway environment variable names and safe values (no secret values read/printed), Neon production database counts/schema read-only, reports and tests.
**Out of scope / not performed:** live exploitation, production mutations, paid LLM red-team calls, payment-provider penetration testing, Railway/Neon console security audit, source-code review of third-party dependencies beyond dependency list, or reading untracked private credential files. No credentials or real customer PII were printed or committed.

## 1. Executive summary

No critical/high code-level vulnerability was found in the audited core. The service has a strong safety posture for a take-home: HMAC v2 signed webhook ingress with replay protection, strict tenant/customer isolation, hash-only customer credentials bound to verified phone/order, fail-closed production configuration, human approval above BDT 2,000, an atomic refund state machine with no blind retry on ambiguous timeouts, crash reconciliation, audit logging, and safe LLM fallback with output validation and PII redaction. Offline tests/eval/load/crash/red-team evidence reproduces locally.

The main unresolved risks are **release and operational hardening**, not a demonstrated exploit:

| Severity | Finding | Status |
|---|---|---|
| **Medium** | **Remote CI was red / release not reproducible from GitHub.** Both prior GitHub Actions runs failed at `actions/checkout@v4` on the SHA-256 repository; the then-live Railway deployment was built from the local pre-commit working tree. | **Resolved in final release pass** — repository history reconciled to SHA-256 `main`, `actions/checkout@v7` fixed checkout, required CI jobs green, Railway redeployed from exact green commit. |
| **Medium** | **Unmodified `mock_payments.py` ledger is in-memory.** Container restart wipes provider ledger; local DB state can diverge. The app detects divergence and avoids blind retry, but cannot prove/persist real payouts. This is intentional per assignment but not production-ready. | Accepted limitation; document in client/architecture; use a real provider with persistent ledger/idempotency for production. |
| **Medium** | **No customer enrollment/OTP flow.** Verified-customer credentials are operator-provisioned (one synthetic customer exists in production). If provisioning is mishandled, a customer could be bound to the wrong phone/orders; the app requires matching credential + phone + tenant + order ownership, but enrollment integrity is an operational control. | Accepted limitation; add vetted enrollment/OTP before broader rollout. |
| **Medium** | **No edge rate limiting/WAF and no external alert delivery.** Public `/webhook`, `/api/*`, `/docs` have application auth/HMAC/body limits, but no distributed rate limit or WAF; dashboard alerts are in-app only. A compromised/looping key or traffic flood could consume Neon/Railway/LLM budget. | Residual risk; add gateway rate limits, budget alarms, and external alerting before production scale. |
| **Low** | **Bonus vision is advisory-only and unavailable by default; voice transcription sends audio to Gemini when enabled.** Evidence uploads are validated by size/MIME/signature/container markers, not decoded/scanned; voice audio leaves the service to Gemini under opt-in. | Disclosed honestly in `docs/fde-bonus.md` and README; do not claim live vision or privacy-preserving offline ASR. |
| **Low** | **Public repository includes the take-home assignment PDF, synthetic data pack, and recorded demo artifacts.** Secret scan found no credentials, keys, customer tokens, or real PII; `.env.local`, `.neon`, `neon.ts`, `package*.json`, and local DBs remain ignored/uncommitted. `submission/` is committed but excluded from Docker images. The owner should decide whether the PDF/brand data should remain public. | Owner decision; do not publish private materials. |
| **Low** | **Production has paid LLM/OpenRouter opt-in with shared keys and USD 0.005/request cap.** No per-month cap is enforced in app code (per-request reservation only); cost is recorded as unknown when usage/pricing cannot be verified. Prior live smoke calls and one synthetic transcription incurred small spend. | Monitor usage/billing in provider consoles; rotate keys if exposed; enforce provider-side spend caps. |
| **Low** | **Startup/server config drift:** `railway.toml` config-as-code deprecation warning (valid until 2027-01-01); `src/config.py` error text for unsupported Gemini model still says only 2.5 is supported (cosmetic; protected file not edited). Local Git fetch mismatch was resolved by using the canonical SHA-256 repository history. | Plan Railway migration before deadline. |

## 2. Verified controls (evidence-based)

### Authentication, authorization, and isolation
- **Webhook ingress:** HMAC-SHA256 v2 signature over method/tenant/channel/timestamp/nonce/customer-token/raw body; headers `X-Webhook-Tenant`, `X-Webhook-Channel`, `X-Webhook-Timestamp`, `X-Webhook-Nonce`, `X-Webhook-Signature`, optional `X-Customer-Auth-Token`. Verified timestamp window (`WEBHOOK_MAX_AGE_SECONDS=300` live), durable single-use nonce, signed tenant authoritative, body tenant mismatch rejected (403), replay rejected (403). Tests cover valid/unsigned/tampered/replayed/body-tenant-mismatch cases.
- **Verified customer identity:** phone is an unverified lookup attribute; mutations/refunds require explicit `verified_customer_id` plus a matching active per-customer auth token (hashed at rest) bound to the tenant, verified phone attribute, and order. Tokens shorter than the minimum are rejected. Offline tests confirm unverified phones cannot mutate and cross-customer/tenant claims fail closed. Live production has no default credentials; one synthetic verified customer was explicitly provisioned for voice testing.
- **Approver/admin APIs:** `X-Approver-Token` maps to configured approver/admin roles and tenant scopes; live unauthenticated `/api/approvals`, `/api/ops/dashboard`, `/admin/audit`, `/metrics`, `/api/evidence` return 401. Production validation rejects default/dev approver tokens, default/dev webhook secrets, wildcard/weak production secrets, and disabled verified-identity flags.
- **Tenant isolation:** tenant column on all rows; every query scoped by tenant; cross-tenant order-ID collisions (61 in data pack) remain distinct. Load/eval/red-team tests assert 0 cross-tenant leaks; cross-tenant probe returns neutral denial without leaking the other brand’s order details.

### Money movement and failure safety
- **Human approval:** refunds above BDT 2,000 route to `PENDING_APPROVAL`; `/approvals` page and `/api/approvals/{id}/approve|reject` require approver token. Atomic database locking ensures only one concurrent approver wins; local PostgreSQL load test observed `[200, 409, 409, 409]`.
- **Idempotency/ordering:** exact duplicate `event_id` replays return cached response; tampered replay returns 409; follow-up refunds reuse active refund; stale/out-of-order `seq` mutations are superseded (watermarks per conversation/thread). 20 duplicate requests produced 1 refund and 1 provider payout in load test.
- **Refund state machine:** persisted `DRAFT → APPROVED → SENDING → AMBIGUOUS_RECONCILING → SUCCEEDED` with active/succeeded partial unique constraint per tenant/order and provider idempotency key. Timeouts/connection errors are treated as ambiguous; no blind retry; provider `GET /refunds` reconciliation; lease/expiry recovery on startup. Local SIGKILL-after-provider-commit test reconciled with 1 POST/1 payout; RAM-wipe test flagged divergence rather than double paying.
- **LLM safety/cost:** deterministic router first; paid Gemini requires explicit opt-in, key, positive finite per-request budget, supported model, and positive pricing. Output validated against intent/language/type/order-ID allowlists; sensitive low-confidence/missing-confidence intents downgrade to handover; prompt-injection pre-guard; deterministic fallback/handover on provider failure; ambiguous timeout/connection failures neither retried nor failed over (`LLM_FAILOVER_ON_AMBIGUOUS=false` live). PII redaction covers BD phone patterns, emails, and long card-like digit strings (not a general anonymizer). No LLM-authorized mutation: domain auth/policy/approval remain authoritative.

### Data, uploads, and frontend
- **Secret hygiene:** tracked-file scan found no Google/OpenAI/AWS keys, long bearer secrets, or credentials; Postgres URL matches are CI/infra/test placeholders only. `.env.local` (mode 600) and `.neon` are ignored; `.dockerignore` and `.gitignore` exclude `neon.ts`, `package.json`, `package-lock.json`; `.dockerignore` excludes `submission/`. No secrets printed to logs during audit. Live environment variable **names** and safe non-secret values only were checked.
- **Data cleaning/reporting:** loader rejects invalid row (`bytekart/ORD-1010`), dedupes exact duplicate (`aurora/ORD-1010`), quarantines negative-total/blank-status rows, reports 61 cross-tenant ID collisions; quarantined orders are not eligible for normal mutation automation.
- **Uploads/bonus:** evidence image validation enforces size/MIME/signature/minimal container checks, random IDs, tenant-partitioned storage paths, no client filename path usage, manual review one-shot; voice accepts validated WAV/OGG/MP3/WebM/M4A up to 10 MB live, requires verified customer auth+phone, stores under tenant partition, confirmation required, one-shot confirm; templates use textContent/DOM APIs rather than injecting data into innerHTML, tokens in password fields, no localStorage token persistence.
- **Audit:** audit rows record actor/type, decision/action, inputs hash/content, policy version, provider/fallback metadata, cost fields (nullable when unknown), timestamps; refund history records state transitions. Live Neon read-only counts confirmed audit rows and policy versions.

## 3. Operational and release security checks

| Check | Result |
|---|---|
| Live read-only smoke | `/health` 200 PostgreSQL; `/`, `/docs`, `/openapi.json`, `/approvals`, `/ops/*` 200; protected APIs 401 without token. |
| Live `/ops/voice` | Live HTML byte-matches committed template (21,443 bytes); capabilities expose Gemini `gemini-3.5-flash-lite`, 10 MB max, confirmation required. |
| Live deployment provenance | Final Railway deployment built from the exact clean green GitHub `main` commit; `meta.cliMessage` records the source commit SHA; earlier `c3ee9365...` (pre-commit CLI working-tree deploy) is superseded. |
| Remote CI | **Pass** on final `main`: `actions/checkout@v7` supports SHA-256 repos; required `test-and-evaluate` and `postgres-concurrency` jobs green; eval artifact uploaded. `rollback-check` remains manual dispatch. |
| GitHub repo | Public, default `main`, canonical SHA-256 history preserved (baseline 3 commits + final release commit); local repo reconciled to same history, working tree clean. |
| Neon production state | 0 refunds/refund_events, 9 audit rows, 4 policy versions, 183 orders, 1 synthetic customer/credential, 1 handover, 5 conflicts — unchanged after final redeploy. No production mutation in audit. |
| Demo artifact | Committed `submission/demo.mp4` + narration; local + Drive `demo.mp4` hash match, 174.28 s; excluded from Docker; public Drive folder accessible. No visual frame audit possible (no ffmpeg). |

## 4. Findings detail and recommended actions

### F1 (Medium) — Remote CI red / deployment-to-source mismatch — RESOLVED
**Prior evidence:** GitHub Actions runs `52101710691` (commit `797b136...`) and run `52100216012` (commit `3bb89a3...`) failed at checkout (`couldn't find remote ref`), exit 128; prior live deployment metadata showed manual CLI deploy from pre-commit working tree.
**Root cause:** the repository uses SHA-256 Git object format; `actions/checkout@v4` initialized SHA-1 and could not resolve SHA-256 commit OIDs. Local Git was SHA-1, causing fetch mismatch.
**Remediation completed:** reviewed/committed only intended files (no secrets/private artifacts); moved local repo to canonical SHA-256 `main` history without losing changes (legacy SHA-1 backup outside repo); pushed final release commit; upgraded checkout to `actions/checkout@v7`; required CI jobs passed; redeployed Railway from exact commit; post-deploy read-only smoke and Neon counts verified unchanged. Remaining recommendation: run manual `rollback-check` before any future rollback and keep deployment message/commit linkage recorded.

### F2 (Medium) — In-memory mock payment ledger
**Evidence:** unmodified `mock_payments.py` keeps `DONE`/`KEYS` in process RAM; crash test RAM-wipe shows local DB still `SUCCEEDED` while provider reports 0. The app detects `divergence_detected` and does not retry blindly.
**Impact:** after a provider restart, current system cannot know if money truly paid; production would need provider persistence/idempotency.
**Remediation:** before real money, use a payment provider with durable idempotent ledger + webhook/reconciliation; run periodic provider-consistency checks with human review for divergence; never auto-retry ambiguous payouts.

### F3 (Medium) — Manual customer verification and no rate limiting/WAF/monthly cost cap
**Evidence:** production has one manually created synthetic verified customer; no OTP/enrollment flow; no gateway rate limiting; LLM has per-request cap but no app-level monthly cap; dashboard alerts in-app only.
**Impact:** enrollment mistakes or traffic/credential abuse could expose/alter data or spend budget; slower incident detection.
**Remediation:** add vetted enrollment/OTP + admin review, per-tenant/global rate limits at gateway, provider-side monthly spend caps and billing alerts, external alert webhook/Slack/PagerDuty integration, rotate production keys if ever exposed, limit `/docs`/capability metadata in production if policy requires.

### F4 (Low) — Vision/voice/privacy limits
**Evidence:** default `UnavailableVisionProvider`; vision is advisory-only and does not gate refund approval; voice sends audio to Gemini when opt-in; media validation is signature/container only, not malware/pixel decode.
**Impact:** bonus expectations must remain honest; image/audio uploads require privacy review and malware scanning before production use.
**Remediation:** keep documented limitations; integrate a real vision provider with human/refund gating only after evaluation; add malware scanning/retention policy; disclose audio processing to customers/DPA.

### F5 (Low) — Public materials and metadata
**Evidence:** public GitHub repo contains `FDE take-home assignment.pdf`, synthetic data pack, mock payment file, and committed `submission/{demo.mp4,demo-narration.md}` (6.6 MB video, excluded from Docker). No secrets found.
**Impact:** possible unintended redistribution of assignment/brand material; verify branding/data-use permissions.
**Remediation:** owner decides repo visibility and whether to retain PDF/synthetic data/demo video; keep demo sharing controlled; never commit private materials or real customer data.

## 5. Secret/credential incident readiness

- Never print or commit `.env.local`, `.neon`, `DATABASE_URL`, API keys, approver tokens, webhook secrets, or customer tokens. If a secret is suspected exposed: rotate the provider/approver/webhook secret, review Railway logs for access, invalidate/rotate affected approver tokens, rotate Gemini/OpenRouter keys, and verify Neon connection/role logs — all with owner authorization.
- No credential rotation was performed in this audit (no evidence of exposure found).
- For data-subject/incident response, preserve audit logs, refund histories, and provider reconciliation output; do not delete evidence.
