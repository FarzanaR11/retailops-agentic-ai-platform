"""Phase 1 acceptance blocker remediation tests (B1-B4)."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from src.agent.auth import (
    AUTH_VERIFIED_CUSTOMER,
    SCOPE_POLICY_PUBLISH,
    SCOPE_REFUND_APPROVE,
    SCOPE_REFUND_AUTO_APPROVE,
    SCOPE_REFUND_CREATE,
    SCOPE_REFUND_PROCESS,
    SCOPE_REFUND_REJECT,
    SCOPE_REFUND_SWEEP,
    ActorPrincipal,
    InternalCapability,
    VerifiedCustomerActor,
    WebhookIngressAuthorization,
    authorize_webhook_ingress,
    compute_webhook_signature,
    issue_operator_capability,
    verify_approver_token,
)
from src.agent.service import SupportAgentService, _is_successful_sensitive_mutation
from src.api.app import create_app
from src.db.migration import migrate_database, verify_migration
from src.db.models import (
    Conversation,
    CustomerCredential,
    Event,
    Order,
    Refund,
    new_id,
)
from src.db.session import build_engine, init_db, write_tx
from src.payments.service import RefundService
from src.policies.service import publish_policy, seed_policies
from src.ingestion.loader import ingest_orders_into_db
from tests.conftest import post_webhook, seed_verified_customer


def _add_order(
    app_or_sf,
    *,
    tenant: str,
    order_id: str,
    phone: str,
    status: str = "placed",
    total_bdt: int = 1450,
    item: str = "Cotton kurti",
) -> None:
    sf = app_or_sf.state.session_factory if hasattr(app_or_sf, "state") else app_or_sf
    with write_tx(sf) as session:
        session.add(
            Order(
                tenant=tenant,
                order_id=order_id,
                phone_raw=phone,
                phone_normalized=phone,
                item=item,
                qty=1,
                total_bdt=total_bdt,
                order_date_raw="2026-12-20",
                order_date="2026-12-20",
                status=status,
                payment_method="bKash",
                shipping_address="Old address",
            )
        )


def _create_cap(tenant: str = "aurora", *, auto: bool = True, actor_id: str = "test-operator"):
    scopes = {SCOPE_REFUND_CREATE}
    if auto:
        scopes.add(SCOPE_REFUND_AUTO_APPROVE)
    from src.agent.auth import _issue_internal_capability

    return _issue_internal_capability(actor_id=actor_id, scopes=scopes, tenants=(tenant,))


# --- B1: watermark correctness ---------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("cancelled", True),
        ("address_changed", True),
        ("refund_succeeded", True),
        # Non-terminal/unsuccessful refund outcomes must NOT advance watermark.
        ("refund_pending_approval", False),
        ("refund_approved", False),
        ("refund_queued", False),
        ("refund_draft", False),
        ("refund_sending", False),
        ("refund_retry_scheduled", False),
        ("refund_ambiguous_reconciling", False),
        ("refund_needs_manual_review", False),
        ("refund_failed_terminal", False),
        ("refund_failed", False),
        ("refund_rejected", False),
        ("refund_already_active", False),
        ("refund_already_completed", False),
        ("refund_auto_pending_approval", False),
        ("refund_auto_approved", False),
        ("refund_auto_queued", False),
        ("refund_auto_sending", False),
        ("refund_auto_retry_scheduled", False),
        ("refund_auto_ambiguous_reconciling", False),
        ("refund_auto_needs_manual_review", False),
        ("refund_auto_failed_terminal", False),
        ("refund_auto_rejected", False),
        ("refund_something_unrecognized", False),
        ("blocked_policy", False),
        ("auth_required", False),
    ],
)
def test_b1_watermark_only_allows_explicit_terminal_success(status, expected):
    assert _is_successful_sensitive_mutation(status) is expected


def test_b1_pending_refund_does_not_suppress_lower_sequence_mutation(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    cfg.payments_auto_process_inline = False
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        phone = "+8801711000810"
        _add_order(
            app,
            tenant="aurora",
            order_id="ORD-8101",
            phone=phone,
            status="delivered",
            total_bdt=6800,
        )
        _add_order(app, tenant="aurora", order_id="ORD-8102", phone=phone, status="placed")
        token = "test-customer-token-aurora-b1-pending"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized=phone,
            order_ids=["ORD-8101", "ORD-8102"],
            auth_token=token,
        )

        pending = post_webhook(
            client,
            cfg,
            {
                "event_id": "b1-pending-high",
                "tenant": "aurora",
                "from": phone,
                "seq": 2,
                "sent_at": "2026-12-21T12:00:00+06:00",
                "text": "partial refund BDT 3000 damaged kurti ORD-8101",
                "verified_customer_id": customer_id,
                "external_thread_id": "thread-b1-pending",
            },
            customer_auth_token=token,
        )
        assert pending.status_code == 200
        assert pending.json()["action_status"] == "refund_pending_approval"
        with app.state.session_factory() as session:
            ref = session.execute(
                select(Refund).where(Refund.tenant == "aurora", Refund.order_id == "ORD-8101")
            ).scalar_one()
            assert ref.status == "PENDING_APPROVAL"
            conv = session.execute(
                select(Conversation).where(Conversation.conversation_key == "thread:thread-b1-pending")
            ).scalar_one()
            assert conv.max_actionable_seq == 0

        lower = post_webhook(
            client,
            cfg,
            {
                "event_id": "b1-lower-cancel",
                "tenant": "aurora",
                "from": phone,
                "seq": 1,
                "sent_at": "2026-12-21T11:59:00+06:00",
                "text": "cancel ORD-8102",
                "verified_customer_id": customer_id,
                "external_thread_id": "thread-b1-pending",
            },
            customer_auth_token=token,
        )
        assert lower.status_code == 200
        assert lower.json()["action_status"] == "cancelled"
        assert lower.json()["ordering_status"] == "late_gap_fill"
        with app.state.session_factory() as session:
            assert session.get(Order, ("aurora", "ORD-8102")).status == "cancelled"
            conv = session.execute(
                select(Conversation).where(Conversation.conversation_key == "thread:thread-b1-pending")
            ).scalar_one()
            assert conv.max_actionable_seq == 1


def test_b1_auto_refund_approved_but_unprocessed_does_not_suppress_lower_sequence(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    cfg.payments_auto_process_inline = False
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        phone = "+8801711000811"
        _add_order(
            app,
            tenant="aurora",
            order_id="ORD-8111",
            phone=phone,
            status="delivered",
            total_bdt=1450,
        )
        _add_order(app, tenant="aurora", order_id="ORD-8112", phone=phone, status="placed")
        token = "test-customer-token-aurora-b1-auto"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized=phone,
            order_ids=["ORD-8111", "ORD-8112"],
            auth_token=token,
        )

        auto_queued = post_webhook(
            client,
            cfg,
            {
                "event_id": "b1-auto-high",
                "tenant": "aurora",
                "from": phone,
                "seq": 2,
                "sent_at": "2026-12-21T12:10:00+06:00",
                "text": "full refund damaged kurti ORD-8111",
                "verified_customer_id": customer_id,
                "external_thread_id": "thread-b1-auto",
            },
            customer_auth_token=token,
        )
        assert auto_queued.status_code == 200
        # Auto-approved (below limit) but NOT processed/SUCCEEDED -> queued status.
        assert auto_queued.json()["action_status"] == "refund_approved"
        with app.state.session_factory() as session:
            ref = session.execute(
                select(Refund).where(Refund.tenant == "aurora", Refund.order_id == "ORD-8111")
            ).scalar_one()
            assert ref.status == "APPROVED"
            conv = session.execute(
                select(Conversation).where(Conversation.conversation_key == "thread:thread-b1-auto")
            ).scalar_one()
            assert conv.max_actionable_seq == 0

        lower = post_webhook(
            client,
            cfg,
            {
                "event_id": "b1-auto-lower",
                "tenant": "aurora",
                "from": phone,
                "seq": 1,
                "sent_at": "2026-12-21T12:09:00+06:00",
                "text": "cancel ORD-8112",
                "verified_customer_id": customer_id,
                "external_thread_id": "thread-b1-auto",
            },
            customer_auth_token=token,
        )
        assert lower.status_code == 200
        assert lower.json()["action_status"] == "cancelled"
        assert lower.json()["ordering_status"] == "late_gap_fill"


# --- B2: RefundService.create_refund_request authorization -----------------


def test_b2_create_refund_requires_verified_actor_and_rejects_caller_assertions(seeded_sqlite_env):
    cfg, _engine, sf = seeded_sqlite_env
    phone = "+8801711000820"
    _add_order(sf, tenant="aurora", order_id="ORD-8201", phone=phone, total_bdt=3000)
    _add_order(sf, tenant="aurora", order_id="ORD-8202", phone="+8801711000821", total_bdt=1450)
    token = "test-customer-token-aurora-b2"
    customer_id = seed_verified_customer(
        sf,
        tenant="aurora",
        phone_normalized=phone,
        order_ids=["ORD-8201"],
        auth_token=token,
    )
    svc = RefundService(sf, cfg)

    def request(order_id: str, key: str, *, actor=None):
        return svc.create_refund_request(
            tenant="aurora",
            order_id=order_id,
            amount_bdt=500,
            refund_kind="partial",
            logical_op_key=key,
            reason="B2 authorization test",
            conversation_id=None,
            trigger_event_id=None,
            policy_version_id=None,
            actor=actor,
        )

    # Legacy caller-supplied identity/approval assertions are ignored, not trusted.
    spoofed = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-8201",
        amount_bdt=500,
        refund_kind="partial",
        logical_op_key="b2-spoof",
        reason="spoofed flags",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        auth_level=AUTH_VERIFIED_CUSTOMER,
        force_approval=False,
        actor_type="verified_customer",
        actor_id=customer_id,
    )
    assert spoofed.outcome == "unauthorized"
    assert spoofed.refund is None

    # Missing actor, wrong customer token, wrong customer/order binding, forged capability.
    assert request("ORD-8201", "b2-none").outcome == "unauthorized"
    wrong_token = VerifiedCustomerActor(
        tenant="aurora", customer_id=customer_id, auth_token="wrong-customer-token-123456"
    )
    assert request("ORD-8201", "b2-wrong-token", actor=wrong_token).outcome == "unauthorized"
    valid_actor = VerifiedCustomerActor(tenant="aurora", customer_id=customer_id, auth_token=token)
    assert request("ORD-8202", "b2-other-order", actor=valid_actor).outcome == "unauthorized"
    forged_cap = _create_cap("aurora")
    object.__setattr__(forged_cap, "tenants", ("bytekart",))
    assert request("ORD-8201", "b2-wrong-tenant", actor=forged_cap).outcome == "unauthorized"
    assert request("ORD-8201", "b2-other-tenant", actor=_create_cap("bytekart")).outcome == "unauthorized"

    with sf() as session:
        assert session.execute(select(Refund).where(Refund.tenant == "aurora", Refund.order_id == "ORD-8201")).scalars().all() == []

    # Verified customer actor bound to the order can obtain auto-approval <= limit.
    approved = request("ORD-8201", "b2-valid", actor=valid_actor)
    assert approved.outcome == "created_approved"
    assert approved.refund is not None
    assert approved.refund.status == "APPROVED"
    assert approved.refund.approved_by is None
    with sf() as session:
        audit = session.execute(
            select(Event).where(Event.event_id == "never")
        ).scalars().all()
        assert audit == []

    # Internal capability with create only cannot auto-approve even when under limit.
    pending = request("ORD-8201", "b2-create-only-pending", actor=_create_cap("aurora", auto=False))
    # Active refund on ORD-8201 already blocks; use a fresh order to verify pending.
    _add_order(sf, tenant="aurora", order_id="ORD-8203", phone="+8801711000822", total_bdt=1450)
    pending = request("ORD-8203", "b2-create-only-pending-2", actor=_create_cap("aurora", auto=False))
    assert pending.outcome == "created_pending_approval"
    assert pending.refund is not None and pending.refund.status == "PENDING_APPROVAL"


# --- B3: internal service authorization boundaries -------------------------


def test_b3_approve_reject_and_process_require_verified_actors(seeded_sqlite_env, payment_sim):
    cfg, _engine, sf = seeded_sqlite_env
    cfg.payments_auto_process_inline = False
    cfg.approver_tokens = {
        "aurora-approver": {"approver_id": "ap-aurora", "role": "approver", "tenants": ["aurora"]},
        "global-admin": {"approver_id": "adm-global", "role": "admin", "tenants": ["*"]},
    }
    svc = RefundService(sf, cfg)
    pending_aurora = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="b3-aurora",
        reason="B3 approval test",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        actor=_create_cap("aurora"),
    ).refund
    pending_bytekart = svc.create_refund_request(
        tenant="bytekart",
        order_id="ORD-2001",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="b3-bytekart",
        reason="B3 approval test",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        actor=_create_cap("bytekart"),
    ).refund
    assert pending_aurora and pending_bytekart

    # Old caller-supplied approver id / wildcard tenant list is not proof.
    outcome, _, _ = svc.approve_refund(
        refund_id=pending_aurora.refund_id, approver_id="ops-1", allowed_tenants=("*",)
    )
    assert outcome == "forbidden"
    outcome, _, _ = svc.reject_refund(
        refund_id=pending_aurora.refund_id,
        approver_id="ops-1",
        allowed_tenants=("*",),
        reason="nope",
    )
    assert outcome == "forbidden"

    # Forged principal (no server-minted token fingerprint) is rejected.
    forged = ActorPrincipal(approver_id="evil-admin", role="admin", tenants=("*",))
    assert svc.approve_refund(refund_id=pending_aurora.refund_id, actor=forged)[0] == "forbidden"
    assert svc.reject_refund(refund_id=pending_aurora.refund_id, actor=forged, reason="nope")[0] == "forbidden"
    with sf() as session:
        assert session.get(Refund, pending_aurora.refund_id).status == "PENDING_APPROVAL"
        assert session.get(Refund, pending_bytekart.refund_id).status == "PENDING_APPROVAL"

    aurora_principal = verify_approver_token(cfg, x_approver_token="aurora-approver")
    # Cross-tenant principal cannot decide bytekart refund.
    assert svc.approve_refund(refund_id=pending_bytekart.refund_id, actor=aurora_principal)[0] == "forbidden"
    # Authorized own-tenant approval succeeds.
    outcome, approved, _ = svc.approve_refund(refund_id=pending_aurora.refund_id, actor=aurora_principal)
    assert outcome == "approved"
    assert approved is not None and approved.status == "APPROVED"
    assert approved.approved_by == "ap-aurora"

    # process_refund requires explicit process capability scoped to the refund tenant.
    assert svc.process_refund(approved.refund_id, worker_id="spoofed-worker") is None
    wrong_scope = _create_cap("aurora", auto=True)
    assert svc.process_refund(approved.refund_id, actor=wrong_scope) is None
    from src.agent.auth import _issue_internal_capability

    wrong_tenant_proc = _issue_internal_capability(
        actor_id="worker", scopes={SCOPE_REFUND_PROCESS}, tenants=("bytekart",)
    )
    assert svc.process_refund(approved.refund_id, actor=wrong_tenant_proc) is None
    assert len(payment_sim.done) == 0
    with sf() as session:
        assert session.get(Refund, approved.refund_id).status == "APPROVED"

    good_proc = _issue_internal_capability(
        actor_id="worker", scopes={SCOPE_REFUND_PROCESS}, tenants=("aurora",)
    )
    processed = svc.process_refund(approved.refund_id, actor=good_proc)
    assert processed is not None and processed.status == "SUCCEEDED"
    assert len(payment_sim.done) == 1

    # Authorized rejection via verified principal still works on a pending refund.
    _add_order(sf, tenant="aurora", order_id="ORD-2003", phone="+8801711000830", total_bdt=5000)
    pending_reject = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2003",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="b3-reject",
        reason="B3 reject test",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        actor=_create_cap("aurora"),
    ).refund
    assert pending_reject is not None
    outcome, rejected, _ = svc.reject_refund(
        refund_id=pending_reject.refund_id, actor=aurora_principal, reason="denied"
    )
    assert outcome == "rejected"
    assert rejected is not None and rejected.status == "REJECTED"
    assert rejected.rejected_by == "ap-aurora"


def test_b3_sweep_publish_and_webhook_service_boundaries(seeded_sqlite_env, payment_sim):
    cfg, _engine, sf = seeded_sqlite_env
    cfg.payments_auto_process_inline = False
    app = create_app(cfg, seed_on_startup=False)
    refund_svc = RefundService(sf, cfg)
    created = refund_svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2002",
        amount_bdt=1450,
        refund_kind="full",
        logical_op_key="b3-sweep",
        reason="B3 sweep test",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        actor=_create_cap("aurora"),
    ).refund
    assert created is not None

    # Direct sweep calls without an explicit wildcard internal capability do nothing.
    assert refund_svc.sweep_pending_refunds(worker_id="spoof") == []
    from src.agent.auth import _issue_internal_capability

    assert (
        refund_svc.sweep_pending_refunds(
            actor=_issue_internal_capability(
                actor_id="tenant-worker", scopes={SCOPE_REFUND_SWEEP}, tenants=("aurora",)
            )
        )
        == []
    )
    assert len(payment_sim.done) == 0
    worker_cap = _issue_internal_capability(
        actor_id="bg-worker", scopes={SCOPE_REFUND_SWEEP}, tenants=("*",)
    )
    processed_ids = refund_svc.sweep_pending_refunds(actor=worker_cap)
    assert processed_ids == [created.refund_id]
    assert len(payment_sim.done) == 1

    # publish_policy requires an admin-issued capability scoped to the tenant.
    admin_principal = verify_approver_token(cfg, x_approver_token="dev-admin-token")
    approver_principal = verify_approver_token(cfg, x_approver_token="dev-approver-token")
    with sf() as session:
        with pytest.raises(PermissionError):
            publish_policy(
                session,
                tenant="aurora",
                version="b3-unauthorized",
                effective_from="2026-12-21",
                content_md="# nope",
                rules_json={},
                published_by="spoof",
            )
        with pytest.raises(PermissionError):
            publish_policy(
                session,
                tenant="aurora",
                version="b3-forged",
                effective_from="2026-12-21",
                content_md="# nope",
                rules_json={},
                actor=InternalCapability(
                    actor_id="forged",
                    scopes=frozenset({SCOPE_POLICY_PUBLISH}),
                    tenants=("aurora",),
                    _mac="invalid-mac",
                ),
            )
        with pytest.raises(PermissionError):
            publish_policy(
                session,
                tenant="aurora",
                version="b3-wrong-tenant",
                effective_from="2026-12-21",
                content_md="# nope",
                rules_json={},
                actor=_issue_internal_capability(
                    actor_id="ops", scopes={SCOPE_POLICY_PUBLISH}, tenants=("bytekart",)
                ),
            )
    with pytest.raises(PermissionError):
        issue_operator_capability(
            cfg,
            approver_principal,
            scopes={SCOPE_POLICY_PUBLISH},
            tenants=["aurora"],
        )
    policy_actor = issue_operator_capability(
        cfg,
        admin_principal,
        scopes={SCOPE_POLICY_PUBLISH},
        tenants=["aurora"],
    )
    with write_tx(sf) as session:
        pv = publish_policy(
            session,
            tenant="aurora",
            version="b3-authorized",
            effective_from="2026-12-21",
            content_md="# allowed",
            rules_json={},
            actor=policy_actor,
        )
        assert pv.published_by == "platform-admin-1"

    # Direct SupportAgentService.handle_webhook requires a verified ingress proof.
    agent_svc = app.state.agent_service
    payload = {
        "event_id": "b3-direct-no-auth",
        "tenant": "aurora",
        "from": "+8801711000002",
        "seq": 1,
        "sent_at": "2026-12-21T12:00:00+06:00",
        "text": "ORD-2001 er status ki?",
        "external_thread_id": "thread-b3-direct",
    }
    code, body = agent_svc.handle_webhook(payload)
    assert code == 401
    assert body["error"] == "webhook_ingress_authentication_required"
    forged_ingress = WebhookIngressAuthorization(
        tenant="aurora", channel="webhook", nonce="nonce1234567890", _mac="bad"
    )
    code, body = agent_svc.handle_webhook(payload, authorization=forged_ingress)
    assert code == 403
    assert body["error"] == "invalid_webhook_ingress_authorization"
    with sf() as session:
        assert session.execute(
            select(Event).where(Event.event_id == "b3-direct-no-auth")
        ).scalars().all() == []

    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time()))
    nonce = "valid-ingress-nonce-123456"
    sig = compute_webhook_signature(
        cfg.webhook_secret_for("aurora", "webhook"),
        raw,
        tenant="aurora",
        channel="webhook",
        timestamp=ts,
        nonce=nonce,
    )
    ok, _reason, proof = authorize_webhook_ingress(
        cfg,
        tenant="aurora",
        channel="webhook",
        timestamp=ts,
        nonce=nonce,
        raw_body=raw,
        signature=sig,
    )
    assert ok and proof is not None
    code, body = agent_svc.handle_webhook(
        payload, external_channel="webhook", authorization=proof
    )
    assert code == 200, body
    assert body["event_id"] == "b3-direct-no-auth"
    # Proof is bound to the signed tenant; mismatching body tenant is rejected.
    mismatched = dict(payload, event_id="b3-direct-mismatch", tenant="bytekart")
    code, body = agent_svc.handle_webhook(
        mismatched, external_channel="webhook", authorization=proof
    )
    assert code == 403
    assert body["error"] == "webhook_ingress_tenant_mismatch"


# --- B4: isolated old-schema migration ------------------------------------


OLD_CUSTOMERS_DDL = """
CREATE TABLE customers (
    customer_id VARCHAR(64) NOT NULL,
    tenant VARCHAR(64) NOT NULL,
    identity_status VARCHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (customer_id)
);
"""

OLD_CONVERSATIONS_DDL = """
CREATE TABLE conversations (
    conversation_id VARCHAR(64) NOT NULL,
    tenant VARCHAR(64) NOT NULL,
    external_channel VARCHAR(32) NOT NULL,
    lookup_phone_raw VARCHAR(64) NOT NULL,
    lookup_phone_normalized VARCHAR(32) NOT NULL,
    authenticated_customer_id VARCHAR(64),
    auth_level VARCHAR(40) NOT NULL,
    status VARCHAR(32) NOT NULL,
    last_contiguous_seq INTEGER NOT NULL,
    max_seen_seq INTEGER NOT NULL,
    max_actionable_seq INTEGER NOT NULL,
    version INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (conversation_id),
    CONSTRAINT uq_conv_tenant_channel_lookup UNIQUE (tenant, external_channel, lookup_phone_normalized),
    FOREIGN KEY(authenticated_customer_id) REFERENCES customers (customer_id)
);
"""

OLD_EVENTS_DDL = """
CREATE TABLE events (
    id INTEGER NOT NULL,
    tenant VARCHAR(64) NOT NULL,
    event_id VARCHAR(128) NOT NULL,
    conversation_id VARCHAR(64) NOT NULL,
    seq INTEGER NOT NULL,
    payload_hash VARCHAR(64) NOT NULL,
    raw_payload_json JSON NOT NULL,
    sent_at VARCHAR(64),
    received_at DATETIME NOT NULL,
    ordering_status VARCHAR(40) NOT NULL,
    processing_status VARCHAR(40) NOT NULL,
    auth_level VARCHAR(40) NOT NULL,
    response_json JSON,
    PRIMARY KEY (id),
    CONSTRAINT uq_events_tenant_event_id UNIQUE (tenant, event_id),
    CONSTRAINT uq_events_conv_seq UNIQUE (conversation_id, seq),
    FOREIGN KEY(conversation_id) REFERENCES conversations (conversation_id)
);
"""


def test_b4_old_schema_migration_dry_run_backfill_and_verification(tmp_path):
    db_path = tmp_path / "legacy_old_schema.db"
    raw = sqlite3.connect(db_path)
    raw.executescript(OLD_CUSTOMERS_DDL + OLD_CONVERSATIONS_DDL + OLD_EVENTS_DDL)
    raw.execute(
        "INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "conv_old_1",
            "aurora",
            "webhook",
            "+8801711000001",
            "+8801711000001",
            None,
            "unverified_channel_phone",
            "open",
            1,
            1,
            0,
            1,
            "2026-12-01 10:00:00",
            "2026-12-01 10:00:00",
        ),
    )
    raw.execute(
        "INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "conv_old_2",
            "aurora",
            "webhook",
            "+8801711000002",
            "+8801711000002",
            None,
            "unverified_channel_phone",
            "open",
            1,
            1,
            0,
            1,
            "2026-12-01 10:05:00",
            "2026-12-01 10:05:00",
        ),
    )
    raw.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            1,
            "aurora",
            "legacy-event-1",
            "conv_old_1",
            1,
            "hash1",
            "{}",
            "2026-12-01T10:00:00+06:00",
            "2026-12-01 10:00:00",
            "in_order",
            "processed",
            "unverified_channel_phone",
            None,
        ),
    )
    raw.commit()
    raw.close()

    engine = build_engine(f"sqlite:///{db_path}")
    try:
        before_verify = verify_migration(engine)
        assert before_verify["ok"] is False

        dry = migrate_database(engine, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["applied"] is False
        assert dry["before"]["legacy_conversation_rows"] == 2
        assert "external_thread_id" in dry["before"]["missing_conversation_columns"]
        assert "conversation_key" in dry["before"]["missing_conversation_columns"]
        assert "uq_conv_tenant_channel_lookup" in dry["before"]["old_conversation_constraints"]
        assert "customer_credentials" in dry["before"]["missing_security_tables"]
        # Dry-run changed nothing.
        with engine.connect() as conn:
            cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(conversations)").fetchall()]
            assert "conversation_key" not in cols
            security_tables = {
                r[0]
                for r in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "customer_credentials" not in security_tables
            assert "webhook_nonces" not in security_tables

        applied = migrate_database(engine, dry_run=False)
        assert applied["applied"] is True
        assert applied["backfilled_legacy_keys"] == 2
        assert applied["verification"]["ok"] is True
        assert applied["after"]["old_conversation_constraints"] == []
        assert applied["after"]["new_conversation_constraint_present"] is True
        assert applied["after"]["missing_security_tables"] == []

        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT conversation_id, lookup_phone_normalized, external_thread_id, conversation_key "
                    "FROM conversations ORDER BY conversation_id"
                )
            ).all()
            assert rows == [
                ("conv_old_1", "+8801711000001", None, "legacy:conv_old_1"),
                ("conv_old_2", "+8801711000002", None, "legacy:conv_old_2"),
            ]
            assert conn.execute(text("SELECT COUNT(*) FROM events")).scalar_one() == 1
            security_tables = {
                r[0]
                for r in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert {"customer_credentials", "webhook_nonces"}.issubset(security_tables)

        # Old phone-based uniqueness is gone: same tenant/channel/phone can coexist
        # when the conversation key is distinct.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO conversations (conversation_id, tenant, external_channel, "
                    "external_thread_id, conversation_key, lookup_phone_raw, lookup_phone_normalized, "
                    "authenticated_customer_id, auth_level, status, last_contiguous_seq, max_seen_seq, "
                    "max_actionable_seq, version, created_at, updated_at) VALUES "
                    "(:cid, 'aurora', 'webhook', :tid, :key, '+8801711000001', '+8801711000001', "
                    "NULL, 'unverified_channel_phone', 'open', 0, 0, 0, 1, '2026-12-02', '2026-12-02')"
                ),
                {"cid": new_id("conv"), "tid": "thread-new", "key": "thread:thread-new"},
            )
        # New conversation-key uniqueness is enforced.
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO conversations (conversation_id, tenant, external_channel, "
                        "external_thread_id, conversation_key, lookup_phone_raw, lookup_phone_normalized, "
                        "authenticated_customer_id, auth_level, status, last_contiguous_seq, max_seen_seq, "
                        "max_actionable_seq, version, created_at, updated_at) VALUES "
                        "(:cid, 'aurora', 'webhook', :tid, 'legacy:conv_old_1', '+8801711000999', "
                        "'+8801711000999', NULL, 'unverified_channel_phone', 'open', 0, 0, 0, 1, "
                        "'2026-12-02', '2026-12-02')"
                    ),
                    {"cid": new_id("conv"), "tid": "thread-dup"},
                )

        # Migration is idempotent and verification remains green.
        again = migrate_database(engine, dry_run=False)
        assert again["applied"] is False
        assert again["verification"]["ok"] is True
        assert verify_migration(engine)["ok"] is True
    finally:
        engine.dispose()
