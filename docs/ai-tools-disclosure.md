# AI Coding-Tools Disclosure

- **Tool used in the final submission pass:** OpenCode coding agent (DeepSeek V4.1 Flash 1214 Free) for the read-only audit, repair of `evals/run_eval.py`, `scripts/load_test.py`, and `scripts/crash_test.py`, generation of local reports, and creation of README/Part B/postmortem documentation.
- **History limitation:** the earlier application implementation was already present as uncommitted files with no Git history; the repository does not contain a reliable record of earlier assistant/tool usage. Do not infer tools that are not documented.
- **Where AI was wrong or stale, and what was corrected:**
  1. Eval/load/crash scripts posted unsigned `/webhook` requests and omitted verified customer identities required by the current HMAC/identity gates. They were updated to sign requests and provision explicit test identities.
  2. The evaluation expected an older ordering behavior for `e04` and lacked a shared thread identity for the late-cancel case; expectations were aligned with the tested conversation/watermark behavior.
  3. The crash script captured `len(sim.done)` after simulating a provider RAM wipe, producing a misleading zero payout count; it now captures payout/POST counts before the wipe.
  4. The real `mock_payments.py` integration test expected a single inline call to settle despite the provider’s deliberate transient 429/500 responses; it was updated to drive scheduled retries like the recovery worker while still asserting exactly one provider payout.
  5. Prior documentation was missing README/Part B/incident/video/disclosure deliverables, and the bonus documentation contained a stale proposed integration patch. Current docs explicitly state that the bonus app is separate, default vision/transcription providers are unavailable, vision evidence is advisory-only, and external alert delivery is not wired.
- **Human/owner responsibilities:** review every claim, configure real production credentials/providers, verify live deployment/load behavior, record the demo video, and decide whether to push the repository. No live Gemini, vision, transcription, payment-provider, or cloud calls were made in this pass.
