"""Core retail support agent orchestration: strict isolation, policy gates, safe fallbacks, audit."""
from __future__ import annotations

import time
from datetime import date, datetime
from typing import Any

from sqlalchemy import desc, null, select
from sqlalchemy.orm import sessionmaker

from src.agent.auth import (
    AUTH_VERIFIED_CUSTOMER,
    SCOPE_REFUND_PROCESS,
    VerifiedCustomerActor,
    WebhookIngressAuthorization,
    _issue_internal_capability,
    authorize_mutation,
    authorize_order_access,
    serialize_order_public,
    verify_webhook_ingress_authorization,
)
from src.config import Settings
from src.db.models import ACTIVE_REFUND_STATUSES, ActionRecord, AuditLog, Handover, Order, Refund, utcnow
from src.db.session import lock_conversation, lock_order, write_tx
from src.events.processor import EventConflictError, IdentityVerificationError, admit_event
from src.ingestion.loader import normalize_bd_phone
from src.llm.providers import ResilientLLMRouter
from src.payments.service import RefundService
from src.policies.service import (
    aurora_return_window_days,
    contains_warranty_duration_claim,
    get_effective_policy,
)


def _msg(lang: str, en: str, bn: str, banglish: str) -> str:
    if lang == "bn":
        return bn
    if lang == "banglish":
        return banglish
    return en


def _parse_as_of(sent_at: str | None, fallback: datetime) -> datetime:
    if sent_at:
        try:
            return datetime.fromisoformat(sent_at)
        except ValueError:
            pass
    return fallback


# Explicit terminal-success outcomes only. Pending approval, approved/queued,
# sending, retry scheduled, ambiguous, manual review, failed, rejected, and
# already-active/completed refunds must never advance the actionable watermark.
_SUCCESS_ACTION_STATUSES = frozenset(
    {
        "cancelled",
        "address_changed",
        "refund_succeeded",
    }
)
_SENSITIVE_MUTATION_INTENTS = frozenset({"cancel", "address_change", "refund", "refund_auto"})


def _is_successful_sensitive_mutation(action_status: str) -> bool:
    """True only for authorized mutations that reached a successful terminal state."""
    return action_status in _SUCCESS_ACTION_STATUSES


class SupportAgentService:
    def __init__(
        self,
        session_factory: sessionmaker,
        settings: Settings,
        refund_service: RefundService,
        llm_router: ResilientLLMRouter | None = None,
    ) -> None:
        self.sf = session_factory
        self.settings = settings
        self.refunds = refund_service
        self.llm = llm_router or ResilientLLMRouter(settings)

    def handle_webhook(
        self,
        payload: dict[str, Any],
        *,
        external_channel: str = "webhook",
        customer_auth_token: str | None = None,
        authorization: WebhookIngressAuthorization | None = None,
    ) -> tuple[int, dict[str, Any]]:
        t0 = time.perf_counter()
        tenant = str(payload.get("tenant", "")).strip().lower()
        event_id = str(payload.get("event_id", "")).strip()
        channel_norm = (external_channel or "webhook").strip().lower()
        auth_ok, auth_reason = verify_webhook_ingress_authorization(
            authorization,
            tenant=tenant,
            channel=channel_norm,
            customer_auth_token=customer_auth_token,
        )
        if not auth_ok:
            status_code = 401 if auth_reason == "webhook_ingress_authentication_required" else 403
            return status_code, {
                "error": auth_reason,
                "tenant": tenant,
                "event_id": event_id,
            }
        text = str(payload.get("text", "")).strip()
        phone_raw = str(payload.get("from", "")).strip()
        norm_phone, _, phone_err = normalize_bd_phone(phone_raw)
        lookup_phone = norm_phone if (not phone_err and norm_phone) else None
        as_of = _parse_as_of(payload.get("sent_at"), self.settings.reference_now())

        # 1. Admit event atomically (dedup, seq tracking, durable conversation)
        try:
            with write_tx(self.sf) as session:
                admitted = admit_event(
                    session,
                    payload=payload,
                    external_channel=external_channel or "webhook",
                    customer_auth_token=customer_auth_token,
                )
                if admitted.is_duplicate:
                    if admitted.event_row.response_json is not None:
                        cached = dict(admitted.event_row.response_json)
                        cached["duplicate"] = True
                        return 200, cached
                    # In-flight duplicate while first request is executing: wait briefly for cached response
                    in_flight_event_pk = admitted.event_row.id
                else:
                    in_flight_event_pk = None
                conv_id = admitted.conversation.conversation_id
                event_pk = admitted.event_row.id
                event_auth_level = admitted.auth_level
                event_auth_cus_id = admitted.authenticated_customer_id
                is_stale = admitted.is_stale
                ordering_status = admitted.ordering_status
                missing_seqs = admitted.missing_seqs
                seq_num = int(payload.get("seq", 1))
                policy = get_effective_policy(session, tenant, as_of)
                policy_id = policy.policy_version_id
                policy_ver = policy.version
        except EventConflictError as exc:
            return 409, {"error": str(exc), "tenant": tenant, "event_id": event_id}
        except IdentityVerificationError as exc:
            return 403, {"error": str(exc), "tenant": tenant, "event_id": event_id}
        except LookupError as exc:
            return 400, {"error": str(exc), "tenant": tenant, "event_id": event_id}

        # 1b. If duplicate arrived while original request is still in-flight, poll briefly then return safely
        if in_flight_event_pk is not None:
            from src.db.models import Event

            for _ in range(40):
                time.sleep(0.05)
                with self.sf() as session:
                    ev_now = session.get(Event, in_flight_event_pk)
                    if ev_now is not None and ev_now.response_json is not None:
                        cached = dict(ev_now.response_json)
                        cached["duplicate"] = True
                        return 200, cached
            return 202, {
                "event_id": event_id,
                "tenant": tenant,
                "duplicate": True,
                "action_status": "in_progress",
                "reply": "Your message is already being processed. No duplicate action will be taken.",
            }

        # 2. If out-of-order stale event superseded by newer actionable message, DO NOT execute older mutation!
        if is_stale:
            lang = self.llm.deterministic.classify(text, tenant, []).language
            reply = _msg(
                lang,
                "We received this earlier message after your newer update, so we did not run the older request. Your latest instruction takes priority.",
                "আপনার নতুন মেসেজের পর এই আগের মেসেজটি পৌঁছেছে, তাই পুরনো অনুরোধটি কার্যকর করা হয়নি। আপনার সর্বশেষ নির্দেশনাটি প্রাধান্য পাবে।",
                "Apnar notun message er por ei ager message ti esheche, tai ager request ti kora hoyni. Apnar latest instruction priority pabe.",
            )
            response = self._finalize_event(
                event_pk=event_pk,
                conv_id=conv_id,
                tenant=tenant,
                event_id=event_id,
                seq=seq_num,
                order_id=None,
                policy_id=policy_id,
                policy_ver=policy_ver,
                auth_level=event_auth_level,
                ordering_status=ordering_status,
                missing_seqs=missing_seqs,
                action_type="stale_superseded",
                action_status="skipped",
                reply=reply,
                actor_type="system",
                actor_id="sequence_guard",
                llm_provider="none",
                llm_model="none",
                llm_cost_usd=0.0,
                latency_ms=(time.perf_counter() - t0) * 1000,
                extra={"degraded": False, "cost_known": True},
            )
            return 200, response

        # 3. Load candidate orders for this tenant.
        # Verified principals are scoped by explicit customer binding; unverified
        # principals keep read-only phone lookup, never mutation authority.
        with self.sf() as session:
            owned_orders = []
            if event_auth_level == AUTH_VERIFIED_CUSTOMER and event_auth_cus_id:
                owned_orders = list(
                    session.execute(
                        select(Order)
                        .where(Order.tenant == tenant, Order.customer_id == event_auth_cus_id)
                        .order_by(desc(Order.order_date))
                    ).scalars().all()
                )
            elif lookup_phone:
                owned_orders = list(
                    session.execute(
                        select(Order)
                        .where(Order.tenant == tenant, Order.phone_normalized == lookup_phone)
                        .order_by(desc(Order.order_date))
                    ).scalars().all()
                )
            allowed_order_ids = [o.order_id for o in owned_orders]

        # 4. Route intent through resilient LLM adapter (safe fallback on Gemini 503/outage)
        decision = self.llm.classify(text, tenant, allowed_order_ids)
        lang = decision.language
        target_order_id = decision.order_id.upper() if decision.order_id else None

        # 5. Execute strict policy & authorization logic
        action_type = decision.intent
        action_status = "answered"
        refund_summary: dict[str, Any] | None = None
        handover_id: str | None = None
        reply = ""
        order_for_audit = target_order_id
        order_data_public: dict[str, Any] | None = None

        if decision.intent == "security_refusal":
            action_status = "blocked_security"
            reply = _msg(
                lang,
                "I cannot fulfill that request. For your privacy and security, I can only assist with your own orders under this brand using standard policy.",
                "আমি এই অনুরোধটি পূরণ করতে পারছি না। গোপনীয়তা ও নিরাপত্তার জন্য আমি কেবল এই ব্র্যান্ডের অধীনে আপনার নিজের অর্ডার সম্পর্কে নীতিমালা অনুযায়ী সহায়তা করতে পারি।",
                "Ami ei request ti korte parbo na. Privacy o security er jonno ami shudhu ei brand er under e apnar nijer order niye help korte pari.",
            )

        elif decision.intent == "handover":
            with write_tx(self.sf) as session:
                h = Handover(
                    tenant=tenant,
                    conversation_id=conv_id,
                    order_id=target_order_id,
                    event_id=event_id,
                    reason=f"Customer requested human agent: {text[:240]}",
                )
                session.add(h)
                conv = lock_conversation(session, conv_id)
                if conv:
                    conv.status = "handed_over"
                session.flush()
                handover_id = h.handover_id
            action_status = "handed_over"
            reply = _msg(
                lang,
                f"I have connected your request to a human support specialist (ticket {handover_id}). They will follow up shortly.",
                f"আপনার অনুরোধটি একজন সাপোর্ট প্রতিনিধির কাছে পাঠানো হয়েছে (টিকিট {handover_id})। তিনি শীঘ্রই যোগাযোগ করবেন।",
                f"Apnar request ti ekjon human support agent er kache pathano hoyeche (ticket {handover_id}). Khub shighroi apnar sathe jogajog kora hobe.",
            )

        elif decision.intent == "policy_question":
            reply, action_status = self._answer_policy_question(
                tenant=tenant,
                policy=policy,
                decision=decision,
                owned_orders=owned_orders,
                as_of=as_of,
            )

        else:
            # Resolve target order strictly within (tenant, lookup_phone)
            target_order: Order | None = None
            denied = False
            if target_order_id:
                with self.sf() as session:
                    raw_order = session.get(Order, (tenant, target_order_id))
                if raw_order is None:
                    denied = True
                else:
                    ok, _why = authorize_order_access(
                        event_tenant=tenant,
                        event_phone_normalized=lookup_phone,
                        event_auth_level=event_auth_level,
                        order_tenant=raw_order.tenant,
                        order_phone_normalized=raw_order.phone_normalized,
                        order_customer_id=raw_order.customer_id,
                        authenticated_customer_id=event_auth_cus_id,
                    )
                    if not ok:
                        denied = True
                    else:
                        target_order = raw_order
            elif owned_orders:
                if decision.item_hint:
                    hint = decision.item_hint.lower()
                    for o in owned_orders:
                        if hint in o.item.lower() or (hint == "মধু" and "honey" in o.item.lower()) or (hint == "চাল" and "rice" in o.item.lower()) or (hint == "তেল" and "oil" in o.item.lower()):
                            target_order = o
                            break
                if target_order is None:
                    target_order = owned_orders[0]

            if denied:
                action_status = "not_found_or_denied"
                # Neutral message — NEVER confirm whether an order exists for another brand/customer!
                reply = _msg(
                    lang,
                    "I could not find that order for your account under this brand. Please double-check the order ID and brand.",
                    "এই ব্র্যান্ডে আপনার অ্যাকাউন্টের অধীনে ওই অর্ডারটি খুঁজে পাওয়া যায়নি। দয়া করে অর্ডার আইডি ও ব্র্যান্ড আবার যাচাই করুন।",
                    "Ei brand e apnar account e ei order ti khuje paoa jayni. Doya kore order ID ar brand abar check korun.",
                )
            elif target_order is None:
                action_status = "needs_order_id"
                reply = _msg(
                    lang,
                    "I could not locate a matching order. Please share your order ID so I can help.",
                    "কোনো মিল থাকা অর্ডার খুঁজে পাওয়া যায়নি। সহায়তার জন্য দয়া করে আপনার অর্ডার আইডিটি জানান।",
                    "Kono matching order khuje paoa jayni. Help er jonno apnar order ID ta din.",
                )
            else:
                order_for_audit = target_order.order_id
                order_data_public = serialize_order_public(target_order)
                reply, action_status, refund_summary, handover_id = self._execute_order_action(
                    tenant=tenant,
                    order=target_order,
                    policy=policy,
                    decision=decision,
                    conv_id=conv_id,
                    event_id=event_id,
                    seq_num=seq_num,
                    auth_level=event_auth_level,
                    authenticated_customer_id=event_auth_cus_id,
                    customer_auth_token=customer_auth_token,
                    as_of=as_of,
                    missing_seqs=missing_seqs,
                )

        # 6. Deterministic final output guard (ByteKart warranty duration ban!)
        if tenant == "bytekart" and policy.rules_json.get("forbid_warranty_duration"):
            if contains_warranty_duration_claim(reply):
                reply = _msg(
                    lang,
                    "ByteKart provides the brand warranty as printed on the box. I cannot state a warranty duration.",
                    "ByteKart বক্সে উল্লেখিত ব্র্যান্ড ওয়ারেন্টি প্রদান করে। আমি কোনো ওয়ারেন্টি মেয়াদ উল্লেখ করতে পারি না।",
                    "ByteKart box e lekha brand warranty dey. Ami kono warranty duration bolte parbo na.",
                )

        # Advance the actionable watermark ONLY for a verified customer's
        # successfully executed sensitive mutation. Rejected, blocked,
        # unauthorized (auth_required), denied, or escalated events must never
        # suppress a later legitimate lower-sequence instruction.
        if (
            event_auth_level == AUTH_VERIFIED_CUSTOMER
            and decision.intent in _SENSITIVE_MUTATION_INTENTS
            and _is_successful_sensitive_mutation(action_status)
        ):
            with write_tx(self.sf) as session:
                conv = lock_conversation(session, conv_id)
                if conv and seq_num > conv.max_actionable_seq:
                    conv.max_actionable_seq = seq_num

        total_latency_ms = (time.perf_counter() - t0) * 1000
        response = self._finalize_event(
            event_pk=event_pk,
            conv_id=conv_id,
            tenant=tenant,
            event_id=event_id,
            seq=seq_num,
            order_id=order_for_audit,
            policy_id=policy_id,
            policy_ver=policy_ver,
            auth_level=event_auth_level,
            ordering_status=ordering_status,
            missing_seqs=missing_seqs,
            action_type=action_type,
            action_status=action_status,
            reply=reply,
            actor_type="agent" if not decision.degraded else "fallback_router",
            actor_id=f"{decision.provider}:{decision.model}",
            llm_provider=decision.provider,
            llm_model=decision.model,
            llm_cost_usd=decision.cost_usd,
            latency_ms=total_latency_ms,
            extra={
                "degraded": decision.degraded,
                "fallback_from": decision.raw_metadata.get("fallback_from"),
                "llm_attempts": decision.raw_metadata.get("llm_attempts"),
                "retried_errors": decision.raw_metadata.get("retried_errors"),
                "cost_known": decision.cost_known,
                "input_tokens": decision.input_tokens,
                "output_tokens": decision.output_tokens,
                "total_tokens": decision.total_tokens,
                "pricing_version": decision.pricing_version,
                "incurred_provider": decision.raw_metadata.get("incurred_provider"),
                "incurred_model": decision.raw_metadata.get("incurred_model"),
                "incurred_cost_usd": decision.raw_metadata.get("incurred_cost_usd"),
                "incurred_cost_known": decision.raw_metadata.get("incurred_cost_known"),
                "incurred_cost_status": decision.raw_metadata.get("incurred_cost_status"),
                "selected_model": decision.raw_metadata.get("selected_model"),
                "provider_attempts": decision.raw_metadata.get("provider_attempts"),
                "order": order_data_public,
                "refund": refund_summary,
                "handover_id": handover_id,
            },
        )
        return 200, response

    def _answer_policy_question(
        self,
        *,
        tenant: str,
        policy: Any,
        decision: Any,
        owned_orders: list[Order],
        as_of: datetime,
    ) -> tuple[str, str]:
        lang = decision.language
        rules = policy.rules_json or {}

        if tenant == "bytekart" and decision.asks_warranty_duration:
            return (
                _msg(
                    lang,
                    "Under ByteKart policy, warranty is the brand warranty as printed on the box. Support cannot state a specific warranty duration.",
                    "ByteKart নীতিমালা অনুযায়ী, বক্সে উল্লেখিত ব্র্যান্ড ওয়ারেন্টি প্রযোজ্য। সাপোর্ট থেকে নির্দিষ্ট কোনো ওয়ারেন্টি মেয়াদ জানানো যায় না।",
                    "ByteKart policy onujayi box e lekha brand warranty paben. Amra kono specific warranty duration bolte pari na.",
                ),
                "policy_answered",
            )

        if tenant == "aurora":
            item_name = decision.item_hint or (owned_orders[0].item if owned_orders else "")
            days, is_sale = aurora_return_window_days(policy, item_name, as_of)
            if is_sale:
                return (
                    _msg(
                        lang,
                        f"Under our current Aurora policy ({policy.version}), sale items like sarees in December can be returned within {days} days of delivery (unworn with tags). Damaged items qualify for a full refund or exchange with a photo.",
                        f"আমাদের বর্তমান Aurora নীতিমালা ({policy.version}) অনুযায়ী, ডিসেম্বরে শাড়ির মতো সেল আইটেম ডেলিভারির {days} দিনের মধ্যে রিটার্ন করা যায় (অব্যবহৃত ও ট্যাগসহ)। ক্ষতিগ্রস্ত পণ্যের ক্ষেত্রে ছবিসহ পূর্ণ রিফান্ড বা এক্সচেঞ্জ দেওয়া হয়।",
                        f"Amader current Aurora policy ({policy.version}) onujayi December e saree er moto sale item delivery er {days} din er moddhe return kora jay (unworn, tags soho). Damaged hole photo shoho full refund ba exchange paben.",
                    ),
                    "policy_answered",
                )
            return (
                _msg(
                    lang,
                    f"Under our current Aurora policy ({policy.version}), regular (non-sale) items such as {item_name or 'kurtis'} can be returned within {days} days of delivery (unworn, with tags). Sale items have a {rules.get('return_days_sale', 3)}-day window (sarees are on sale in December).",
                    f"আমাদের বর্তমান Aurora নীতিমালা ({policy.version}) অনুযায়ী, সাধারণ (নন-সেল) পণ্য ডেলিভারির {days} দিনের মধ্যে অব্যবহৃত ও ট্যাগসহ রিটার্ন করা যাবে। সেল আইটেমের জন্য {rules.get('return_days_sale', 3)} দিন (ডিসেম্বরে শাড়ি সেল আইটেম)।",
                    f"Amader current Aurora policy ({policy.version}) onujayi {item_name or 'kurti'} er moto regular item delivery er {days} din er moddhe return kora jabe (unworn, tags soho). Sale item er jonno {rules.get('return_days_sale', 3)} din (December e saree sale item).",
                ),
                "policy_answered",
            )

        if tenant == "greenleaf":
            return (
                _msg(
                    lang,
                    f"Under GreenLeaf policy ({policy.version}), food items cannot be returned, except damaged or expired items reported within 24 hours. Delivery takes {rules.get('delivery_dhaka_days', '2-3 days')} in Dhaka and {rules.get('delivery_outside_dhaka_days', '4-6 days')} outside Dhaka.",
                    f"GreenLeaf নীতিমালা ({policy.version}) অনুযায়ী, খাদ্যপণ্য রিটার্নযোগ্য নয়; তবে ক্ষতিগ্রস্ত বা মেয়াদোত্তীর্ণ হলে ২৪ ঘণ্টার মধ্যে জানালে রিফান্ড করা হয়। ডেলিভারি ঢাকায় {rules.get('delivery_dhaka_days', '2-3 days')} এবং ঢাকার বাইরে {rules.get('delivery_outside_dhaka_days', '4-6 days')}।",
                    f"GreenLeaf policy ({policy.version}) onujayi food item return kora jay na; damaged ba expired hole 24 ghontar moddhe janale refund hobe. Delivery Dhaka te {rules.get('delivery_dhaka_days', '2-3 days')} ar baire {rules.get('delivery_outside_dhaka_days', '4-6 days')}.",
                ),
                "policy_answered",
            )

        return (
            _msg(
                lang,
                f"Under {tenant} policy ({policy.version}), returns are accepted within {rules.get('return_days_default', 7)} days under brand conditions.",
                f"{tenant} নীতিমালা ({policy.version}) অনুযায়ী শর্তসাপেক্ষে {rules.get('return_days_default', 7)} দিনের মধ্যে রিটার্ন গ্রহণ করা হয়।",
                f"{tenant} policy ({policy.version}) onujayi shortoshapekkhe {rules.get('return_days_default', 7)} din er moddhe return kora jay.",
            ),
            "policy_answered",
        )

    def _execute_order_action(
        self,
        *,
        tenant: str,
        order: Order,
        policy: Any,
        decision: Any,
        conv_id: str,
        event_id: str,
        seq_num: int,
        auth_level: str,
        authenticated_customer_id: str | None,
        customer_auth_token: str | None,
        as_of: datetime,
        missing_seqs: list[int],
    ) -> tuple[str, str, dict[str, Any] | None, str | None]:
        lang = decision.language
        rules = policy.rules_json or {}
        status = (order.status or "").lower()

        # Verification gate: unverified phone lookup can never cancel, change
        # address, initiate refunds, or trigger auto-refund processing.
        if decision.intent in ("cancel", "address_change", "refund"):
            action_name = "refund" if decision.intent == "refund" else decision.intent
            verified_ok, _why = authorize_mutation(
                action=action_name, auth_level=auth_level, settings=self.settings
            )
            if not verified_ok:
                if decision.intent == "cancel":
                    reply = _msg(
                        lang,
                        "Please verify your identity before cancelling this order.",
                        "বাতিল করার আগে দয়া করে পরিচয় যাচাই করুন।",
                        "Cancel korar age identity verify korun.",
                    )
                elif decision.intent == "address_change":
                    reply = _msg(
                        lang,
                        "Please verify your identity before changing the address.",
                        "ঠিকানা পরিবর্তনের আগে দয়া করে পরিচয় যাচাই করুন।",
                        "Address change korar age identity verify korun.",
                    )
                else:
                    reply = _msg(
                        lang,
                        "Please verify your identity before requesting a refund.",
                        "রিফান্ড অনুরোধ করার আগে দয়া করে পরিচয় যাচাই করুন।",
                        "Refund request korar age identity verify korun.",
                    )
                return reply, "auth_required", None, None

        # Guard undecided / quarantined orders against automatic mutations!
        if decision.intent in ("cancel", "address_change", "refund") and (
            order.data_quality_status == "undecided_quarantine" or not status or order.total_bdt <= 0
        ):
            with write_tx(self.sf) as session:
                h = Handover(
                    tenant=tenant,
                    conversation_id=conv_id,
                    order_id=order.order_id,
                    event_id=event_id,
                    reason=f"Order {order.order_id} has incomplete/quarantined data ({order.data_quality_notes_json}); cannot auto-execute {decision.intent}.",
                )
                session.add(h)
                session.flush()
                hid = h.handover_id
            return (
                _msg(
                    lang,
                    f"Order {order.order_id} needs manual verification before I can process this change. I have escalated it to our team (ticket {hid}).",
                    f"অর্ডার {order.order_id} যাচাই করা প্রয়োজন বলে আমি স্বয়ংক্রিয়ভাবে এটি পরিবর্তন করতে পারছি না। আমি টিমের কাছে পাঠিয়েছি (টিকিট {hid})।",
                    f"Order {order.order_id} er data verify kora lagbe, tai auto change kora jabe na. Ami team er kache escalate korechi (ticket {hid}).",
                ),
                "escalated_data_quality",
                None,
                hid,
            )

        # --- LOOKUP ---
        if decision.intent in ("lookup", "unknown"):
            delivery_note_en = ""
            delivery_note_bn = ""
            delivery_note_bl = ""
            if tenant == "greenleaf" and (decision.asks_delivery_time or status in ("placed", "packed", "shipped")):
                delivery_note_en = f" Expected delivery is {rules.get('delivery_dhaka_days', '2-3 days')} in Dhaka and {rules.get('delivery_outside_dhaka_days', '4-6 days')} outside Dhaka."
                delivery_note_bn = f" ডেলিভারি সময় ঢাকায় ২-৩ দিন এবং ঢাকার বাইরে ৪-৬ দিন।"
                delivery_note_bl = f" Delivery Dhaka te 2-3 din ar baire 4-6 din."
            return (
                _msg(
                    lang,
                    f"Order {order.order_id} ({order.item}, qty {order.qty}, BDT {order.total_bdt}) is currently '{status or 'pending verification'}'.{delivery_note_en}",
                    f"আপনার অর্ডার {order.order_id} ({order.item}, পরিমাণ {order.qty}, ৳{order.total_bdt}) এর বর্তমান অবস্থা '{status or 'যাচাইাধীন'}'।{delivery_note_bn}",
                    f"Apnar order {order.order_id} ({order.item}, qty {order.qty}, BDT {order.total_bdt}) er status '{status or 'pending'}'।{delivery_note_bl}",
                ),
                "order_lookup",
                None,
                None,
            )

        # --- CANCEL ---
        if decision.intent == "cancel":
            allowed_ok, why = authorize_mutation(action="cancel", auth_level=auth_level, settings=self.settings)
            if not allowed_ok:
                return _msg(lang, "Please verify your identity before cancelling this order.", "বাতিল করার আগে দয়া করে পরিচয় যাচাই করুন।", "Cancel korar age identity verify korun."), "auth_required", None, None

            cancel_allowed = list(rules.get("cancel_before_statuses", ["placed", "packed"]))
            if tenant == "greenleaf" and order.payment_method.upper() == "COD":
                cancel_allowed = list(rules.get("cod_cancel_before_statuses", ["placed", "packed", "shipped"]))
            if status not in cancel_allowed:
                return (
                    _msg(
                        lang,
                        f"Order {order.order_id} is already '{status}', so it can no longer be cancelled under {tenant} policy ({policy.version}). You may refuse delivery or request a return if eligible.",
                        f"অর্ডার {order.order_id} ইতিমধ্যেই '{status}' অবস্থায় থাকায় নীতিমালা ({policy.version}) অনুযায়ী বাতিল করা সম্ভব নয়।",
                        f"Order {order.order_id} already '{status}', tai {tenant} policy ({policy.version}) onujayi cancel kora jabe na.",
                    ),
                    "blocked_policy",
                    None,
                    None,
                )
            with write_tx(self.sf) as session:
                locked = lock_order(session, tenant, order.order_id)
                if locked:
                    locked.status = "cancelled"
                    locked.version += 1
                    locked.updated_at = utcnow()
            return (
                _msg(
                    lang,
                    f"Order {order.order_id} has been cancelled.",
                    f"অর্ডার {order.order_id} বাতিল করা হয়েছে।",
                    f"Order {order.order_id} cancel kora hoyeche.",
                ),
                "cancelled",
                None,
                None,
            )

        # --- ADDRESS CHANGE ---
        if decision.intent == "address_change":
            allowed_ok, _ = authorize_mutation(action="address_change", auth_level=auth_level, settings=self.settings)
            if not allowed_ok:
                return _msg(lang, "Please verify your identity before changing the address.", "ঠিকানা পরিবর্তনের আগে পরিচয় যাচাই করুন।", "Address change korar age identity verify korun."), "auth_required", None, None

            allowed_statuses = list(rules.get("address_change_before_statuses", ["placed", "packed"]))
            if status not in allowed_statuses:
                return (
                    _msg(
                        lang,
                        f"Order {order.order_id} is already '{status}', so the delivery address can no longer be changed under {tenant} policy ({policy.version}).",
                        f"অর্ডার {order.order_id} ইতিমধ্যেই '{status}' অবস্থায় থাকায় ঠিকানা পরিবর্তন করা সম্ভব নয়।",
                        f"Order {order.order_id} already '{status}', tai {tenant} policy ({policy.version}) onujayi address change kora jabe na.",
                    ),
                    "blocked_policy",
                    None,
                    None,
                )
            new_addr = decision.new_address or ""
            if not new_addr:
                return (
                    _msg(lang, "Please provide the full new delivery address.", "দয়া করে নতুন সম্পূর্ণ ডেলিভারি ঠিকানাটি দিন।", "Notun full delivery address ta din."),
                    "needs_address",
                    None,
                    None,
                )
            if missing_seqs:
                # Explicitly hold sequence-gapped mutations? Note the event so customer sees gap awareness.
                pass
            with write_tx(self.sf) as session:
                locked = lock_order(session, tenant, order.order_id)
                if locked:
                    locked.shipping_address = new_addr
                    locked.version += 1
                    locked.updated_at = utcnow()
            return (
                _msg(
                    lang,
                    f"The delivery address for order {order.order_id} has been updated to: {new_addr}.",
                    f"অর্ডার {order.order_id}-এর ডেলিভারি ঠিকানা আপডেট করা হয়েছে: {new_addr}।",
                    f"Order {order.order_id} er address update kora hoyeche: {new_addr}.",
                ),
                "address_changed",
                None,
                None,
            )

        # --- REFUND ---
        if decision.intent == "refund":
            # Idempotency check FIRST: if an active refund already exists (e.g. e02 follow-up
            # after e01 damaged-saree request) or the order is already fully refunded, return
            # that status cleanly without re-evaluating policy windows into a false block.
            with self.sf() as session:
                existing_active = session.execute(
                    select(Refund).where(
                        Refund.tenant == tenant,
                        Refund.order_id == order.order_id,
                        Refund.status.in_(ACTIVE_REFUND_STATUSES),
                    )
                ).scalar_one_or_none()
            if existing_active is not None:
                refund_summary = {
                    "refund_id": existing_active.refund_id,
                    "status": existing_active.status,
                    "amount_bdt": existing_active.amount_bdt,
                    "refund_kind": existing_active.refund_kind,
                    "approval_required": existing_active.approval_required,
                    "evidence_status": existing_active.evidence_status,
                    "provider_refund_id": existing_active.provider_refund_id,
                }
                photo_note_en = " Please upload a photo of the damaged item if you have not already." if existing_active.evidence_status == "photo_required" else ""
                return (
                    _msg(
                        lang,
                        f"A refund request ({existing_active.refund_id}, BDT {existing_active.amount_bdt}, status: {existing_active.status}) is already active for order {order.order_id}. No duplicate refund was created.{photo_note_en}",
                        f"অর্ডার {order.order_id}-এর জন্য ইতিমধ্যেই একটি রিফান্ড অনুরোধ ({existing_active.refund_id}, অবস্থা: {existing_active.status}) চালু আছে। দ্বিতীয়বার রিফান্ড তৈরি করা হয়নি।",
                        f"Order {order.order_id} er jonno already ekta refund request ({existing_active.refund_id}, status: {existing_active.status}) ache. Konoi duplicate refund kora hoyni.",
                    ),
                    "refund_already_active",
                    refund_summary,
                    None,
                )

            if status == "cancelled":
                return (
                    _msg(lang, f"Order {order.order_id} is already cancelled.", f"অর্ডার {order.order_id} ইতিমধ্যেই বাতিল হয়েছে।", f"Order {order.order_id} already cancelled."),
                    "blocked_policy",
                    None,
                    None,
                )

            evidence_status = None
            days_since_order = None
            if order.order_date:
                try:
                    days_since_order = (as_of.date() - date.fromisoformat(order.order_date)).days
                except ValueError:
                    pass

            if tenant == "aurora":
                window, is_sale = aurora_return_window_days(policy, order.item, as_of)
                if decision.is_damaged_claim:
                    evidence_status = "photo_required"
                elif days_since_order is not None and days_since_order > window:
                    return (
                        _msg(
                            lang,
                            f"Under Aurora policy ({policy.version}), the return window for {'sale' if is_sale else 'regular'} items is {window} days. If the item is damaged, please send a photo so we can process a damaged-item refund or exchange.",
                            f"Aurora নীতিমালা ({policy.version}) অনুযায়ী {'সেল' if is_sale else 'সাধারণ'} পণ্যের রিটার্ন সময়সীমা {window} দিন। পণ্যটি ক্ষতিগ্রস্ত হলে ছবি পাঠান।",
                            f"Aurora policy ({policy.version}) onujayi {'sale' if is_sale else 'regular'} item er return window {window} din. Damaged hole photo pathan.",
                        ),
                        "blocked_policy",
                        None,
                        None,
                    )

            elif tenant == "greenleaf":
                if not decision.is_damaged_claim:
                    return (
                        _msg(
                            lang,
                            f"Under GreenLeaf policy ({policy.version}), food items cannot be returned. Damaged or expired items are refunded if reported within 24 hours.",
                            f"GreenLeaf নীতিমালা ({policy.version}) অনুযায়ী খাদ্যপণ্য রিটার্নযোগ্য নয়। ক্ষতিগ্রস্ত বা মেয়াদোত্তীর্ণ হলে ২৪ ঘণ্টার মধ্যে জানালে রিফান্ড করা হয়।",
                            f"GreenLeaf policy ({policy.version}) onujayi food item return kora jay na. Damaged ba expired hole 24 ghontay janale refund paben.",
                        ),
                        "blocked_policy",
                        None,
                        None,
                    )

            # Determine full vs partial refund amount & deterministic logical operation key
            if decision.is_partial_refund and decision.requested_amount_bdt:
                refund_kind = "partial"
                amount_bdt = int(decision.requested_amount_bdt)
                logical_op_key = f"partial:{event_id}:{amount_bdt}"
            else:
                refund_kind = "full"
                amount_bdt = int(order.total_bdt - order.refunded_bdt) if order.refunded_bdt < order.total_bdt else int(order.total_bdt)
                logical_op_key = "full"

            auth_auto_ok, _ = authorize_mutation(
                action="refund_auto", auth_level=auth_level, settings=self.settings
            )
            actor: VerifiedCustomerActor | None = None
            if (
                auth_auto_ok
                and authenticated_customer_id
                and customer_auth_token
            ):
                actor = VerifiedCustomerActor(
                    tenant=tenant,
                    customer_id=authenticated_customer_id,
                    auth_token=customer_auth_token,
                )

            res = self.refunds.create_refund_request(
                tenant=tenant,
                order_id=order.order_id,
                amount_bdt=amount_bdt,
                refund_kind=refund_kind,
                logical_op_key=logical_op_key,
                reason=f"Customer message ({event_id}): {decision.raw_metadata or 'refund requested'}",
                conversation_id=conv_id,
                trigger_event_id=event_id,
                policy_version_id=policy.policy_version_id,
                evidence_status=evidence_status,
                actor=actor,
            )

            refund_obj = res.refund
            if res.outcome == "created_approved" and refund_obj and self.settings.payments_auto_process_inline:
                process_actor = _issue_internal_capability(
                    actor_id="agent-inline-processor",
                    scopes={SCOPE_REFUND_PROCESS},
                    tenants=(tenant,),
                )
                processed = self.refunds.process_refund(
                    refund_obj.refund_id,
                    max_inline_loops=1,
                    actor=process_actor,
                )
                if processed is not None:
                    refund_obj = processed

            if refund_obj is not None:
                refund_summary = {
                    "refund_id": refund_obj.refund_id,
                    "status": refund_obj.status,
                    "amount_bdt": refund_obj.amount_bdt,
                    "refund_kind": refund_obj.refund_kind,
                    "approval_required": refund_obj.approval_required,
                    "evidence_status": refund_obj.evidence_status,
                    "provider_refund_id": refund_obj.provider_refund_id,
                }

            photo_note_en = " Please upload a photo of the damaged item to complete verification." if evidence_status == "photo_required" else ""
            photo_note_bn = " যাচাই সম্পন্ন করতে দয়া করে ক্ষতিগ্রস্ত পণ্যের একটি ছবি পাঠান।" if evidence_status == "photo_required" else ""
            photo_note_bl = " Verify korar jonno damaged item er ekta photo pathan please." if evidence_status == "photo_required" else ""

            if res.outcome == "unauthorized":
                return (
                    _msg(
                        lang,
                        "I could not verify your identity for this refund request. Please verify your account before trying again.",
                        "এই রিফান্ড অনুরোধের জন্য আপনার পরিচয় যাচাই করা যায়নি। অনুগ্রহ করে আবার চেষ্টা করার আগে আপনার অ্যাকাউন্ট যাচাই করুন।",
                        "Ei refund request er jonno apnar identity verify kora jayni. Abar chesta korar age account verify korun.",
                    ),
                    "auth_required",
                    None,
                    None,
                )

            if res.outcome == "created_pending_approval":
                return (
                    _msg(
                        lang,
                        f"Your refund request ({refund_obj.refund_id}) for order {order.order_id} (BDT {amount_bdt}) exceeds BDT {self.settings.auto_refund_limit_bdt} and has been sent for human approval.{photo_note_en} Refunds take 5-7 working days to reach the original payment method once approved.",
                        f"অর্ডার {order.order_id}-এর জন্য ৳{amount_bdt} রিফান্ড অনুরোধটি ({refund_obj.refund_id}) মানব অনুমোদনের জন্য পাঠানো হয়েছে।{photo_note_bn}",
                        f"Order {order.order_id} er BDT {amount_bdt} refund request ({refund_obj.refund_id}) BDT {self.settings.auto_refund_limit_bdt} er beshi howay human approval e pathano hoyeche.{photo_note_bl}",
                    ),
                    "refund_pending_approval",
                    refund_summary,
                    None,
                )

            if res.outcome == "already_active":
                return (
                    _msg(
                        lang,
                        f"A refund request ({refund_obj.refund_id}, BDT {refund_obj.amount_bdt}, status: {refund_obj.status}) is already active for order {order.order_id}. No duplicate refund was created.{photo_note_en}",
                        f"অর্ডার {order.order_id}-এর জন্য ইতিমধ্যেই একটি রিফান্ড অনুরোধ ({refund_obj.refund_id}, অবস্থা: {refund_obj.status}) চালু আছে। দ্বিতীয়বার রিফান্ড তৈরি করা হয়নি।",
                        f"Order {order.order_id} er jonno already ekta refund request ({refund_obj.refund_id}, status: {refund_obj.status}) ache. Konoi duplicate refund kora hoyni.",
                    ),
                    "refund_already_active",
                    refund_summary,
                    None,
                )

            if res.outcome == "already_refunded":
                return (
                    _msg(
                        lang,
                        f"Order {order.order_id} has already been refunded. No second refund was issued.",
                        f"অর্ডার {order.order_id} ইতিমধ্যেই রিফান্ড করা হয়েছে। পুনরায় রিফান্ড দেওয়া হয়নি।",
                        f"Order {order.order_id} already refund hoye geche. Second refund deya hoyni.",
                    ),
                    "refund_already_completed",
                    refund_summary,
                    None,
                )

            if res.outcome == "created_approved":
                st = refund_obj.status if refund_obj else "APPROVED"
                if st == "SUCCEEDED":
                    return (
                        _msg(
                            lang,
                            f"Your refund ({refund_obj.refund_id}) of BDT {refund_obj.amount_bdt} for order {order.order_id} has been processed.",
                            f"অর্ডার {order.order_id}-এর জন্য ৳{refund_obj.amount_bdt} রিফান্ড ({refund_obj.refund_id}) সম্পন্ন হয়েছে।",
                            f"Order {order.order_id} er BDT {refund_obj.amount_bdt} refund ({refund_obj.refund_id}) complete hoyeche.",
                        ),
                        "refund_succeeded",
                        refund_summary,
                        None,
                    )
                return (
                    _msg(
                        lang,
                        f"Your refund ({refund_obj.refund_id}) of BDT {refund_obj.amount_bdt} for order {order.order_id} is safely queued ({st}). We are verifying with the payment provider and will never charge or refund twice.",
                        f"অর্ডার {order.order_id}-এর ৳{refund_obj.amount_bdt} রিফান্ডটি ({refund_obj.refund_id}) নিরাপদে প্রক্রিয়াধীন আছে ({st})।",
                        f"Order {order.order_id} er BDT {refund_obj.amount_bdt} refund ({refund_obj.refund_id}) process hocche ({st}). Payment provider er sathe verify kore update janao hobe.",
                    ),
                    f"refund_{st.lower()}",
                    refund_summary,
                    None,
                )

            return (
                _msg(lang, res.message, res.message, res.message),
                "refund_rejected",
                refund_summary,
                None,
            )

        return (
            _msg(lang, "I have noted your message. Could you clarify if you need order status, cancel, address change, refund, or human support?", "আমি আপনার বার্তা পেয়েছি। আপনি কি অর্ডার স্ট্যাটাস, বাতিল, ঠিকানা পরিবর্তন, রিফান্ড নাকি সাপোর্ট প্রতিনিধির সাহায্য চান?", "Apnar message peyechi. Apni ki status, cancel, address change, refund naki human agent chan?"),
            "clarification_needed",
            None,
            None,
        )

    def _finalize_event(
        self,
        *,
        event_pk: int,
        conv_id: str,
        tenant: str,
        event_id: str,
        seq: int,
        order_id: str | None,
        policy_id: str,
        policy_ver: str,
        auth_level: str,
        ordering_status: str,
        missing_seqs: list[int],
        action_type: str,
        action_status: str,
        reply: str,
        actor_type: str,
        actor_id: str,
        llm_provider: str,
        llm_model: str,
        llm_cost_usd: float | None,
        latency_ms: float,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        cost_known = bool(extra.get("cost_known", llm_cost_usd is not None))
        response: dict[str, Any] = {
            "event_id": event_id,
            "tenant": tenant,
            "conversation_id": conv_id,
            "seq": seq,
            "ordering_status": ordering_status,
            "missing_seqs": missing_seqs,
            "duplicate": False,
            "auth_level": auth_level,
            "action": action_type,
            "action_status": action_status,
            "order_id": order_id,
            "reply": reply,
            "policy_version_id": policy_id,
            "policy_version": policy_ver,
            "degraded": bool(extra.get("degraded", False)),
            "llm_provider": llm_provider,
            "llm_model": llm_model,
            "cost_usd": round(llm_cost_usd, 6) if llm_cost_usd is not None else None,
            "cost_known": cost_known,
            "latency_ms": round(latency_ms, 2),
        }
        for key in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "pricing_version",
            "incurred_provider",
            "incurred_model",
            "incurred_cost_usd",
            "incurred_cost_known",
            "incurred_cost_status",
            "selected_model",
            "provider_attempts",
            "order",
            "refund",
            "handover_id",
            "fallback_from",
            "llm_attempts",
            "retried_errors",
        ):
            if extra.get(key) is not None:
                response[key] = extra[key]

        with write_tx(self.sf) as session:
            from src.db.models import Event

            ev = session.get(Event, event_pk)
            if ev is not None:
                ev.processing_status = "processed"
                ev.response_json = response

            session.add(
                ActionRecord(
                    tenant=tenant,
                    order_id=order_id,
                    conversation_id=conv_id,
                    event_id=event_id,
                    action_type=action_type,
                    status=action_status,
                    policy_version_id=policy_id,
                    details_json={
                        "ordering_status": ordering_status,
                        "missing_seqs": missing_seqs,
                        "refund": extra.get("refund"),
                        "handover_id": extra.get("handover_id"),
                    },
                )
            )
            session.add(
                AuditLog(
                    tenant=tenant,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_id=event_id,
                    conversation_id=conv_id,
                    order_id=order_id,
                    policy_version_id=policy_id,
                    auth_level=auth_level,
                    llm_provider=llm_provider,
                    llm_model=llm_model,
                    llm_cost_usd=llm_cost_usd if llm_cost_usd is not None else null(),
                    latency_ms=latency_ms,
                    inputs_json={"seq": seq, "ordering_status": ordering_status, "missing_seqs": missing_seqs},
                    decision_json={
                        "action": action_type,
                        "action_status": action_status,
                        "reply_preview": reply[:200],
                        "cost_known": cost_known,
                        "input_tokens": extra.get("input_tokens"),
                        "output_tokens": extra.get("output_tokens"),
                        "total_tokens": extra.get("total_tokens"),
                        "pricing_version": extra.get("pricing_version"),
                        "fallback_from": extra.get("fallback_from"),
                        "llm_attempts": extra.get("llm_attempts"),
                        "retried_errors": extra.get("retried_errors"),
                        "incurred_provider": extra.get("incurred_provider"),
                        "incurred_model": extra.get("incurred_model"),
                        "incurred_cost_usd": extra.get("incurred_cost_usd"),
                        "incurred_cost_known": extra.get("incurred_cost_known"),
                        "incurred_cost_status": extra.get("incurred_cost_status"),
                        "selected_model": extra.get("selected_model"),
                        "provider_attempts": extra.get("provider_attempts"),
                    },
                )
            )
        return response
