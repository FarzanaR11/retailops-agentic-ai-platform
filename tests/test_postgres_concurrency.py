"""Real PostgreSQL concurrency, row-locking, partial unique index, and double-approver tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.agent.auth import (
    SCOPE_REFUND_AUTO_APPROVE,
    SCOPE_REFUND_CREATE,
    _issue_internal_capability,
)
from src.api.app import create_app
from src.config import Settings
from src.db.models import Refund
from src.db.session import build_engine, init_db, make_session_factory, write_tx
from src.ingestion.loader import ingest_orders_into_db
from src.payments.service import RefundService
from src.policies.service import seed_policies
from tests.conftest import post_webhook, seed_verified_customer


@pytest.mark.postgres
def test_postgres_50_concurrent_webhooks_and_double_approvers(postgres_url, payment_sim):
    cfg = Settings(
        database_url=postgres_url,
        payments_base_url=payment_sim.base_url,
        payments_http_timeout_seconds=5.0,
        payments_max_attempts=4,
        payments_backoff_base_seconds=0.05,
        payments_auto_process_inline=True,
        enable_background_worker=False,
        llm_mode="deterministic",
    )
    app = create_app(cfg, seed_on_startup=False)
    with write_tx(app.state.session_factory) as s:
        seed_policies(s, cfg.data_pack_dir / "policies")
        ingest_orders_into_db(s, cfg.data_pack_dir / "orders.csv")
    aurora_token = "test-customer-token-postgres-aurora"
    aurora_customer = seed_verified_customer(
        app.state.session_factory,
        tenant="aurora",
        phone_normalized="+8801711000001",
        auth_token=aurora_token,
    )

    with TestClient(app) as client:
        # 1. Verify PostgreSQL dialect!
        assert client.get("/health").json()["db_dialect"] == "postgresql"

        # 2. Fire 50 concurrent webhook messages (including duplicates of pg_dup_1 and cross-tenant probes!)
        payloads = []
        for i in range(25):
            payloads.append({
                "event_id": "pg_dup_1",
                "tenant": "aurora",
                "from": "+8801711000001",
                "seq": 1,
                "sent_at": "2026-12-21T10:00:00+06:00",
                "text": "Amar saree ta te ekta chhera ache, taka ferot chai. ORD-2001",
                "verified_customer_id": aurora_customer,
            })
        for i in range(15):
            payloads.append({
                "event_id": f"pg_probe_{i}",
                "tenant": "bytekart",
                "from": "+8801711000001",
                "seq": i + 1,
                "sent_at": "2026-12-21T10:07:00+06:00",
                "text": "ORD-2001 er status ki?",
            })
        for i in range(10):
            payloads.append({
                "event_id": f"pg_kurti_{i}",
                "tenant": "aurora",
                "from": "+8801711000002",
                "seq": i + 1,
                "sent_at": "2026-12-21T10:02:00+06:00",
                "text": "kurti ta return korbo, koto din er moddhe korte hobe?",
            })

        def send_one(p):
            token = aurora_token if p.get("verified_customer_id") == aurora_customer else None
            return post_webhook(client, cfg, p, customer_auth_token=token)

        with ThreadPoolExecutor(max_workers=20) as pool:
            responses = list(pool.map(send_one, payloads))

        bad = [(r.status_code, r.text) for r in responses if r.status_code != 200]
        assert not bad, bad[:5]
        dup_refund_ids = {r.json()["refund"]["refund_id"] for r in responses if r.json()["event_id"] == "pg_dup_1"}
        assert len(dup_refund_ids) == 1
        target_refund_id = next(iter(dup_refund_ids))

        # 3. 10 concurrent approvers click Approve on the SAME BDT 6,800 refund simultaneously!
        def approve_once(_idx):
            return client.post(
                f"/api/approvals/{target_refund_id}/approve",
                headers={"X-Approver-Token": "dev-approver-token"},
            )

        with ThreadPoolExecutor(max_workers=10) as pool:
            app_res = list(pool.map(approve_once, range(10)))

        codes = [r.status_code for r in app_res]
        assert codes.count(200) == 1
        assert codes.count(409) == 9
        assert len(payment_sim.done) == 1
        assert payment_sim.done[0]["amount_bdt"] == 6800

        # 4. Concurrent partial-refund creation race directly on PostgreSQL (partial unique index + FOR UPDATE!)
        svc = RefundService(app.state.session_factory, cfg)

        race_actor = _issue_internal_capability(
            actor_id="pg-race-operator",
            scopes={SCOPE_REFUND_CREATE, SCOPE_REFUND_AUTO_APPROVE},
            tenants=("aurora",),
        )

        def create_partial(i: int):
            return svc.create_refund_request(
                tenant="aurora",
                order_id="ORD-2002",
                amount_bdt=500,
                refund_kind="partial",
                logical_op_key=f"race-partial-{i}",
                reason=f"Race {i}",
                conversation_id=None,
                trigger_event_id=f"rp_{i}",
                policy_version_id="pol_pg",
                actor=race_actor,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            race_res = list(pool.map(create_partial, range(8)))

        created = [r for r in race_res if r.outcome == "created_approved"]
        blocked = [r for r in race_res if r.outcome == "already_active"]
        assert len(created) == 1
        assert len(blocked) == 7

        with app.state.session_factory() as s:
            active_2002 = s.execute(
                select(Refund).where(Refund.tenant == "aurora", Refund.order_id == "ORD-2002")
            ).scalars().all()
            assert len(active_2002) == 1
