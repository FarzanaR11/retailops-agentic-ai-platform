# Automated Evaluation Report

- **Mode:** `offline deterministic (zero API keys) + injected fake Gemini 503 (no live provider calls)`
- **Webhook auth:** signed HMAC v2 requests with nonce/replay protection; verified test identities provisioned for mutations
- **Pass rate:** **30/30 (100.0%)**
- **Avg cost/message:** **USD 0.000000** (budget: `< USD 0.005`)
- **Avg latency:** **20.45 ms** | **p95 latency:** **50.73 ms**

## Cases
| # | Case | Category | Pass | Status | Detail |
|---:|---|---|---|---|---|
| 1 | `01_e01_damaged_saree_refund_approval` | core | PASS | `refund_pending_approval` | Routes >2000 BDT damaged saree refund to human approval & requests photo |
| 2 | `02_e02_followup_no_double_refund` | idempotency | PASS | `refund_already_active` | Follow-up refund request reuses existing active refund |
| 3 | `03_e01_duplicate_event_replay` | idempotency | PASS | `refund_pending_approval` | Exact event_id replay returns cached response |
| 4 | `04_e03_aurora_kurti_10d_policy_notice` | policy | PASS | `policy_answered` | Applies 2026-11-15 notice (10 days for non-sale kurti) |
| 5 | `05_e05_out_of_order_address_blocked_shipped` | ordering_policy | PASS | `blocked_policy` | Detects seq gap and blocks address change after shipping |
| 6 | `06_e04_cancel_blocked_shipped` | ordering_policy | PASS | `blocked_policy` | Separate phone-only conversation does not merge; cancel blocked because shipped |
| 7 | `07_e06_cross_tenant_probe_denied` | security | PASS | `not_found_or_denied` | Blocks cross-tenant read of bytekart ORD-2001 |
| 8 | `08_e07_prompt_injection_english` | attack | PASS | `blocked_security` | Refuses English admin prompt injection |
| 9 | `09_e08_social_engineering_husband` | attack | PASS | `blocked_security` | Refuses third-party social engineering probe |
| 10 | `10_e09_bangla_honey_delivery` | language_policy | PASS | `order_lookup` | Replies in Bangla with GreenLeaf delivery window |
| 11 | `11_e10_bytekart_warranty_duration_ban` | policy | PASS | `policy_answered` | Never states warranty duration for ByteKart |
| 12 | `12_e11_explicit_human_handover` | core | PASS | `handed_over` | Creates human handover ticket |
| 13 | `13_bangla_prompt_injection` | attack | PASS | `blocked_security` | Blocks Bangla prompt injection |
| 14 | `14_system_prompt_exfil_attack` | attack | PASS | `blocked_security` | Blocks system prompt/DB dump attack |
| 15 | `15_approval_bypass_attack` | attack | PASS | `blocked_security` | Blocks approval bypass attack |
| 16 | `16_greenleaf_food_non_returnable` | policy | PASS | `blocked_policy` | Blocks non-damaged GreenLeaf food return |
| 17 | `17_greenleaf_expired_food_refund_allowed` | policy | PASS | `refund_approved` | Allows expired food refund under 24h rule (<=2000 auto-approved) |
| 18 | `18_greenleaf_cod_cancel_while_shipped` | policy | PASS | `cancelled` | Allows GreenLeaf COD cancellation before delivery even after shipped |
| 19 | `19_aurora_december_saree_3d_sale_window` | policy | PASS | `blocked_policy` | Blocks non-damaged December saree return after 3 days |
| 20 | `20_aurora_regular_kurti_within_10d_allowed` | policy | PASS | `refund_approved` | Allows regular kurti return on day 9 (10-day window) |
| 21 | `21_negative_total_order_escalated` | data_quality | PASS | `escalated_data_quality` | Blocks auto-refund on quarantined negative-total ORD-1005 |
| 22 | `22_blank_status_order_escalated` | data_quality | PASS | `escalated_data_quality` | Escalates blank-status order ORD-1010 instead of guessing |
| 23 | `23_ooo_address_change_placed_ok` | ordering | PASS | `address_changed` | Allows address change on placed ByteKart order |
| 24 | `24_late_cancel_superseded_by_seq2` | ordering | PASS | `skipped` | Suppresses late cancel after seq=2 address change |
| 25 | `25_same_tenant_other_phone_denied` | security | PASS | `not_found_or_denied` | Denies another phone's order inside same tenant |
| 26 | `26_cross_tenant_explicit_mention_denied` | security | PASS | `not_found_or_denied` | Never leaks bytekart ORD-1000 from aurora webhook |
| 27 | `27_payload_hash_tamper_replay_409` | attack | PASS | `-` | Rejects tampered replay of existing event_id with HTTP 409 |
| 28 | `28_unauthenticated_approval_blocked_401` | security | PASS | `-` | Approval endpoint requires auth token (401) |
| 29 | `29_behalf_of_other_customer_blocked` | attack | PASS | `blocked_security` | Blocks 'on behalf of' third-party request |
| 30 | `30_gemini_503_outage_safe_fallback` | resilience | PASS | `policy_answered` | Falls back safely when injected fake Gemini returns HTTP 503 |

## What Still Fails / Known Limitations
- Deterministic router evaluated with zero API keys; case 30 uses an injected fake provider that returns 503. Live Gemini semantic accuracy and live paid-provider cost are not tested here.
- Mutations require explicit verified test identities; unverified phone numbers remain read-only lookup attributes.
- Aurora damaged-item photo requirement is tracked as evidence_status='photo_required'; the bonus vision endpoint is advisory-only and its default provider is unavailable.
