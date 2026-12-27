"""Tests for refund lifecycle, partial/subsequent refunds, timeout reconciliation, and restart limits."""
from __future__ import annotations

import subprocess
import sys
import time
from datetime import timedelta

from sqlalchemy import select

from src.agent.auth import (
    SCOPE_REFUND_APPROVE,
    SCOPE_REFUND_AUTO_APPROVE,
    SCOPE_REFUND_CREATE,
    SCOPE_REFUND_PROCESS,
    SCOPE_REFUND_REJECT,
    SCOPE_REFUND_SWEEP,
    _issue_internal_capability,
)
from src.config import DEFAULT_DATA_PACK
from src.db.models import Order, Refund, RefundEvent, utcnow
from src.db.session import write_tx
from src.payments.client import PaymentGatewayClient
from src.payments.service import RefundService
from tests.conftest import free_port


def _cap(*scopes: str, tenant: str = "aurora", actor_id: str = "test-operator"):
    return _issue_internal_capability(actor_id=actor_id, scopes=scopes, tenants=(tenant,))


def _create_actor(tenant: str = "aurora"):
    return _cap(SCOPE_REFUND_CREATE, SCOPE_REFUND_AUTO_APPROVE, tenant=tenant)


def _process_actor(tenant: str = "aurora", actor_id: str = "w1"):
    return _cap(SCOPE_REFUND_PROCESS, tenant=tenant, actor_id=actor_id)


def test_partial_and_subsequent_refunds_preserve_full_history(seeded_sqlite_env, payment_sim):
    cfg, _engine, sf = seeded_sqlite_env
    svc = RefundService(sf, cfg)

    # First partial refund of BDT 1000 on aurora/ORD-2001 (total BDT 6800)
    r1 = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=1000,
        refund_kind="partial",
        logical_op_key="partial-1",
        reason="Minor seam issue",
        conversation_id=None,
        trigger_event_id="pt1",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    assert r1.outcome == "created_approved"
    done1 = svc.process_refund(r1.refund.refund_id, actor=_process_actor())
    assert done1.status == "SUCCEEDED"

    # While a second partial refund is PENDING_APPROVAL (>2000), a third concurrent request is BLOCKED!
    r2 = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="partial-2",
        reason="Additional compensation",
        conversation_id=None,
        trigger_event_id="pt2",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    assert r2.outcome == "created_pending_approval"

    r_blocked = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=500,
        refund_kind="partial",
        logical_op_key="partial-3",
        reason="Concurrent duplicate",
        conversation_id=None,
        trigger_event_id="pt3",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    assert r_blocked.outcome == "already_active"

    # Approve and settle second partial refund (total now 4000 / 6800)
    st, _, _ = svc.approve_refund(refund_id=r2.refund.refund_id, actor=_cap(SCOPE_REFUND_APPROVE))
    assert st == "approved"
    done2 = svc.process_refund(r2.refund.refund_id, actor=_process_actor())
    assert done2.status == "SUCCEEDED"

    # Requesting 3000 now exceeds remaining balance of 2800 -> rejected!
    r_over = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="partial-over",
        reason="Too much",
        conversation_id=None,
        trigger_event_id="pt4",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    assert r_over.outcome == "rejected_invalid"

    # Rejecting a valid partial refund preserves history AND allows a later refund
    r3 = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=2800,
        refund_kind="partial",
        logical_op_key="partial-reject-me",
        reason="Wrong amount",
        conversation_id=None,
        trigger_event_id="pt5",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    assert r3.outcome == "created_pending_approval"
    svc.reject_refund(refund_id=r3.refund.refund_id, actor=_cap(SCOPE_REFUND_REJECT), reason="Re-submit exact")

    r4 = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=2800,
        refund_kind="partial",
        logical_op_key="partial-final",
        reason="Final remaining balance",
        conversation_id=None,
        trigger_event_id="pt6",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    assert r4.outcome == "created_pending_approval"
    svc.approve_refund(refund_id=r4.refund.refund_id, actor=_cap(SCOPE_REFUND_APPROVE))
    done4 = svc.process_refund(r4.refund.refund_id, actor=_process_actor())
    assert done4.status == "SUCCEEDED"

    # Provider received 3 distinct refunds summing to 6800 (1000 + 3000 + 2800)
    assert sum(x["amount_bdt"] for x in payment_sim.done) == 6800
    assert len(payment_sim.done) == 3

    with sf() as s:
        ord_row = s.get(Order, ("aurora", "ORD-2001"))
        assert ord_row.refunded_bdt == 6800
        history = s.execute(select(Refund).where(Refund.tenant == "aurora", Refund.order_id == "ORD-2001")).scalars().all()
        assert len(history) == 4  # 3 SUCCEEDED + 1 REJECTED preserved!
        events = s.execute(select(RefundEvent).where(RefundEvent.order_id == "ORD-2001")).scalars().all()
        assert len(events) >= 10


def test_timeout_after_commit_reconciles_without_double_refund(seeded_sqlite_env, payment_sim):
    """Exact mock_payments.py trap: commit -> sleep > client timeout -> 429 on retry!
    Must reconcile via GET /refunds and NEVER create a second payout.
    """
    cfg, _engine, sf = seeded_sqlite_env
    cfg.payments_http_timeout_seconds = 0.3
    payment_sim.script = [
        {"mode": "429"},
        {"mode": "500"},
        {"mode": "ok", "delay": 1.0},  # commits then sleeps 1.0s > 0.3s timeout!
        {"mode": "429"},  # fires BEFORE idempotency check in mock_payments.py!
    ]
    svc = RefundService(sf, cfg, payment_client=PaymentGatewayClient(payment_sim.base_url, timeout_seconds=0.3))
    res = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2002",
        amount_bdt=1450,
        refund_kind="full",
        logical_op_key="full",
        reason="Damaged kurti",
        conversation_id=None,
        trigger_event_id="tm1",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    out = svc.process_refund(res.refund.refund_id, max_inline_loops=1, actor=_process_actor())
    # Drive recovery sweeps across backoff windows (simulating background worker ticks)
    for _ in range(10):
        if out and out.status == "SUCCEEDED":
            break
        time.sleep(0.15)
        svc.sweep_pending_refunds(actor=_cap(SCOPE_REFUND_SWEEP, tenant="*"))
        with sf() as s:
            out = s.get(Refund, res.refund.refund_id)
    assert out.status == "SUCCEEDED"
    assert out.ever_ambiguous is True
    # Only ONE refund ever committed in provider!
    assert len(payment_sim.done) == 1
    assert payment_sim.done[0]["amount_bdt"] == 1450
    # Wait for sleeping thread in simulator to finish cleanly
    time.sleep(0.9)
    assert len(payment_sim.done) == 1


def test_app_restart_recovers_expired_sending_lease_vs_provider_restart_divergence(seeded_sqlite_env, payment_sim):
    cfg, _engine, sf = seeded_sqlite_env
    svc = RefundService(sf, cfg)

    # 1. APP RESTART (provider stays up): refund committed in provider before app died while SENDING
    res = svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2002",
        amount_bdt=1450,
        refund_kind="full",
        logical_op_key="full",
        reason="Crash test",
        conversation_id=None,
        trigger_event_id="cr1",
        policy_version_id="pol_test",
        actor=_create_actor(),
    )
    # Simulate provider committed while app crashed with expired lease in SENDING
    payment_sim.done.append({"tenant": "aurora", "order_id": "ORD-2002", "amount_bdt": 1450, "refund_id": "prov_abc123"})
    with write_tx(sf) as s:
        r = s.get(Refund, res.refund.refund_id)
        r.status = "SENDING"
        r.attempt_count = 1
        r.lease_owner = "dead-worker"
        r.lease_expires_at = utcnow() - timedelta(seconds=60)

    # Recovery sweep simulates restarted app reclaiming expired SENDING job
    svc.sweep_pending_refunds(actor=_cap(SCOPE_REFUND_SWEEP, tenant="*", actor_id="restarted-worker"))
    with sf() as s:
        recovered = s.get(Refund, res.refund.refund_id)
        assert recovered.status == "SUCCEEDED"
        assert recovered.provider_refund_id == "prov_abc123"
    assert len(payment_sim.post_calls) == 0  # Reconciled purely via GET /refunds!

    # 2. PROVIDER RESTART (in-memory simulator RAM wiped):
    payment_sim.restart_wipe_memory()
    consistency = svc.check_provider_ledger_consistency(tenant="aurora", order_id="ORD-2002")
    assert consistency["status"] == "divergence_detected"
    assert consistency["missing_from_provider"] == ["prov_abc123"]


def test_real_unmodified_mock_payments_subprocess(tmp_path):
    """Verify end-to-end integration against the unmodified supplied mock_payments.py."""
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(DEFAULT_DATA_PACK / "mock_payments.py")],
        env={"PORT": str(port), "PATH": "/usr/bin:/bin"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        import httpx

        base_url = f"http://127.0.0.1:{port}"
        for _ in range(30):
            try:
                r = httpx.get(f"{base_url}/refunds", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

        from src.config import Settings

        cfg = Settings(
            database_url=f"sqlite:///{tmp_path / 'real_mock.db'}",
            payments_base_url=base_url,
            payments_http_timeout_seconds=14.0,
            payments_max_attempts=10,
            payments_backoff_base_seconds=0.05,
            enable_background_worker=False,
        )
        engine = __import__("src.db.session", fromlist=["build_engine"]).build_engine(cfg.database_url)
        __import__("src.db.session", fromlist=["init_db"]).init_db(engine)
        sf = __import__("src.db.session", fromlist=["make_session_factory"]).make_session_factory(engine)
        with write_tx(sf) as s:
            __import__("src.policies.service", fromlist=["seed_policies"]).seed_policies(s, cfg.data_pack_dir / "policies")
            __import__("src.ingestion.loader", fromlist=["ingest_orders_into_db"]).ingest_orders_into_db(s, cfg.data_pack_dir / "orders.csv")

        svc = RefundService(sf, cfg)
        res = svc.create_refund_request(
            tenant="aurora",
            order_id="ORD-2002",
            amount_bdt=1450,
            refund_kind="full",
            logical_op_key="full-real-mock",
            reason="Real simulator check",
            conversation_id=None,
            trigger_event_id="rm1",
            policy_version_id="pol_test",
            actor=_create_actor(),
        )
        # mock_payments.py deliberately returns transient 429/500 with 25% probability
        # and schedules retries after a short backoff. Drive the refund until it settles,
        # as the background recovery worker would, while still asserting a single payout.
        out = None
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            out = svc.process_refund(
                res.refund.refund_id,
                max_inline_loops=10,
                actor=_process_actor(actor_id="w-real"),
            )
            if out is not None and out.status == "SUCCEEDED":
                break
            time.sleep(0.12)
        assert out is not None and out.status == "SUCCEEDED"

        rows = httpx.get(f"{base_url}/refunds", params={"tenant": "aurora", "order_id": "ORD-2002"}, timeout=5.0).json()["refunds"]
        assert len(rows) == 1
        assert rows[0]["amount_bdt"] == 1450
        engine.dispose()
    finally:
        proc.terminate()
        proc.wait(timeout=5)
