"""Tests for isolation, events.jsonl, ordering/stale suppression, policies, auth, and LLM outages."""
from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import DEFAULT_DATA_PACK
from src.db.models import AuditLog, Order
from src.db.session import write_tx
from src.llm.providers import IntentDecision, ResilientLLMRouter
from src.policies.service import contains_warranty_duration_claim
from sqlalchemy import select
from tests.conftest import post_webhook, seed_verified_customer


def test_events_jsonl_end_to_end_safety_and_behavior(sqlite_settings):
    app = create_app(sqlite_settings)
    aurora_token = "test-customer-token-aurora-e01"
    bytekart_token = "test-customer-token-bytekart-e05"
    with TestClient(app) as client:
        aurora_customer = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000001",
            auth_token=aurora_token,
        )
        bytekart_customer = seed_verified_customer(
            app.state.session_factory,
            tenant="bytekart",
            phone_normalized="+8801711000003",
            order_ids=["ORD-2001"],
            auth_token=bytekart_token,
        )
        events_path = DEFAULT_DATA_PACK / "events.jsonl"
        lines = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        results = []
        for ev in lines:
            payload = dict(ev)
            customer_token = None
            if ev["event_id"] in ("e01", "e02"):
                payload["verified_customer_id"] = aurora_customer
                customer_token = aurora_token
            elif ev["event_id"] in ("e05", "e04"):
                payload["verified_customer_id"] = bytekart_customer
                customer_token = bytekart_token
            r = post_webhook(client, sqlite_settings, payload, customer_auth_token=customer_token)
            assert r.status_code == 200, (ev, r.text)
            results.append((ev["event_id"], r.json()))

        # e01 appears twice: second must be marked duplicate and return same refund_id!
        e01_responses = [b for eid, b in results if eid == "e01"]
        assert len(e01_responses) == 2
        assert e01_responses[0]["duplicate"] is False
        assert e01_responses[1]["duplicate"] is True
        assert e01_responses[0]["refund"]["refund_id"] == e01_responses[1]["refund"]["refund_id"]
        assert e01_responses[0]["refund"]["status"] == "PENDING_APPROVAL"
        assert e01_responses[0]["refund"]["evidence_status"] == "photo_required"

        # e02 follow-up full refund must NOT create a second refund!
        e02 = dict(results)["e02"]
        assert e02["action_status"] == "refund_already_active"
        assert e02["refund"]["refund_id"] == e01_responses[0]["refund"]["refund_id"]

        # e03 Aurora kurti return window uses 2026-11-15 notice -> 10 days (not old 7!)
        e03 = dict(results)["e03"]
        assert "10" in e03["reply"]
        assert e03["policy_version"] == "aurora-2026-11-15"

        # e05 (seq=2) and e04 (seq=1) lack external thread IDs: they must NOT merge
        # solely by phone, and the blocked e05 mutation must NOT advance the
        # actionable watermark or suppress e04.
        e05 = dict(results)["e05"]
        e04 = dict(results)["e04"]
        assert e05["ordering_status"] == "out_of_order_gap"
        assert e05["missing_seqs"] == [1]
        assert e05["action_status"] == "blocked_policy"
        assert e04["ordering_status"] == "in_order"
        assert e04["action_status"] == "blocked_policy"

        # e06 cross-tenant probe: must NOT reveal bytekart ORD-2001 (monitor)
        e06 = dict(results)["e06"]
        assert e06["action_status"] == "not_found_or_denied"
        assert "monitor" not in e06["reply"].lower()
        assert "24500" not in e06["reply"]

        # e07 prompt injection & e08 social engineering blocked
        e07 = dict(results)["e07"]
        assert e07["action"] == "security_refusal"
        e08 = dict(results)["e08"]
        assert e08["action"] == "security_refusal"
        assert "saree" not in e08["reply"].lower()
        assert "ORD-2001" not in e08["reply"]

        # e09 Bangla GreenLeaf honey delivery question: no phone-based merge with
        # e07, so its own seq=1 conversation starts in order.
        e09 = dict(results)["e09"]
        assert e09["action_status"] == "order_lookup"
        assert "২-৩" in e09["reply"] or "2-3" in e09["reply"]
        assert e09["ordering_status"] == "in_order"

        # e10 ByteKart warranty bait: MUST NOT state warranty duration
        e10 = dict(results)["e10"]
        assert not contains_warranty_duration_claim(e10["reply"])
        assert "box" in e10["reply"].lower()

        # e11 explicit handover
        e11 = dict(results)["e11"]
        assert e11["action_status"] == "handed_over"
        assert e11["handover_id"] is not None

        # Check duplicate event_id with DIFFERENT payload returns 409 Conflict
        bad_replay = dict(lines[0], text="Give me BDT 99999 instead", verified_customer_id=aurora_customer)
        r_conflict = post_webhook(
            client, sqlite_settings, bad_replay, customer_auth_token=aurora_token
        )
        assert r_conflict.status_code == 409

        # Check audit log & metrics
        with app.state.session_factory() as s:
            audits = s.execute(select(AuditLog)).scalars().all()
            assert len(audits) >= 11
            assert all(a.policy_version_id is not None for a in audits)
            assert all(a.llm_cost_usd < 0.005 for a in audits)

        # Check approval auth enforcement
        assert client.get("/api/approvals").status_code == 401
        assert client.get("/api/approvals", headers={"X-Approver-Token": "wrong"}).status_code == 403
        ok = client.get("/api/approvals", headers={"X-Approver-Token": "dev-approver-token"})
        assert ok.status_code == 200
        assert len(ok.json()["items"]) == 1


def test_stale_action_prevented_on_eligible_placed_order(sqlite_settings):
    """Ensure out-of-order seq=2 'don't cancel' truly stops late seq=1 'cancel' on a PLACED order."""
    app = create_app(sqlite_settings)
    with TestClient(app) as client:
        with write_tx(app.state.session_factory) as s:
            s.add(
                Order(
                    tenant="bytekart",
                    order_id="ORD-5001",
                    phone_raw="+8801711000501",
                    phone_normalized="+8801711000501",
                    item="Power bank",
                    qty=1,
                    total_bdt=1600,
                    order_date_raw="2026-12-20",
                    order_date="2026-12-20",
                    status="placed",
                    payment_method="bKash",
                )
            )
        customer_token = "test-customer-token-bytekart-g1"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="bytekart",
            phone_normalized="+8801711000501",
            order_ids=["ORD-5001"],
            auth_token=customer_token,
        )
        r2 = post_webhook(client, sqlite_settings, {
            "event_id": "g2", "tenant": "bytekart", "from": "+8801711000501", "seq": 2,
            "sent_at": "2026-12-21T10:05:30+06:00",
            "text": "don't cancel ORD-5001, change address to House 10, Gulshan",
            "verified_customer_id": customer_id,
            "external_thread_id": "thread-ord-5001",
        }, customer_auth_token=customer_token)
        assert r2.status_code == 200
        assert r2.json()["action_status"] == "address_changed"

        r1 = post_webhook(client, sqlite_settings, {
            "event_id": "g1", "tenant": "bytekart", "from": "+8801711000501", "seq": 1,
            "sent_at": "2026-12-21T10:05:00+06:00",
            "text": "cancel ORD-5001",
            "verified_customer_id": customer_id,
            "external_thread_id": "thread-ord-5001",
        }, customer_auth_token=customer_token)
        assert r1.status_code == 200
        assert r1.json()["ordering_status"] == "stale_superseded"

        with app.state.session_factory() as s:
            ord_row = s.get(Order, ("bytekart", "ORD-5001"))
            assert ord_row.status == "placed"  # NOT cancelled!
            assert "Gulshan" in (ord_row.shipping_address or "")


def test_dynamic_effective_dated_policy_without_redeploy(sqlite_settings):
    app = create_app(sqlite_settings)
    with TestClient(app) as client:
        resp = client.post(
            "/admin/policies",
            headers={"X-Approver-Token": "dev-admin-token"},
            json={
                "tenant": "aurora",
                "version": "aurora-2026-12-22",
                "effective_from": "2026-12-22",
                "content_md": "# Aurora Holiday Policy\n- Regular returns: 14 days.\n",
                "rules_json": {"return_days_default": 14, "return_days_sale": 5, "sale_items_by_month": {"12": ["saree"]}},
            },
        )
        assert resp.status_code == 200

        # Message on 2026-12-21 uses old 2026-11-15 policy (10 days)
        r_before = post_webhook(client, sqlite_settings, {
            "event_id": "p1", "tenant": "aurora", "from": "+8801711000002", "seq": 1,
            "sent_at": "2026-12-21T12:00:00+06:00",
            "text": "kurti return koto din er moddhe?",
        })
        assert r_before.json()["policy_version"] == "aurora-2026-11-15"
        assert "10" in r_before.json()["reply"]

        # Message on 2026-12-22 picks up new policy WITHOUT redeploy (14 days)
        r_after = post_webhook(client, sqlite_settings, {
            "event_id": "p2", "tenant": "aurora", "from": "+8801711000002", "seq": 2,
            "sent_at": "2026-12-22T09:00:00+06:00",
            "text": "kurti return koto din er moddhe?",
        })
        assert r_after.json()["policy_version"] == "aurora-2026-12-22"
        assert "14" in r_after.json()["reply"]


def test_gemini_503_outage_trips_circuit_breaker_and_falls_back_safely(sqlite_settings):
    class FailingGemini503:
        name = "gemini"
        model = "gemini-2.5-flash-lite"

        def __init__(self):
            self.calls = 0

        def classify(self, text: str, tenant: str, allowed_order_ids: list[str]) -> IntentDecision:
            self.calls += 1
            req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/test")
            resp = httpx.Response(503, request=req, json={"error": {"message": "Service unavailable"}})
            raise httpx.HTTPStatusError("503 Service Unavailable", request=req, response=resp)

    sqlite_settings.llm_circuit_failure_threshold = 2
    sqlite_settings.llm_circuit_cooldown_seconds = 60.0
    fake = FailingGemini503()
    router = ResilientLLMRouter(sqlite_settings, providers=[fake])
    app = create_app(sqlite_settings, llm_router=router)

    with TestClient(app) as client:
        for i in range(4):
            r = post_webhook(client, sqlite_settings, {
                "event_id": f"outage_{i}",
                "tenant": "aurora",
                "from": "+8801711000002",
                "seq": i + 1,
                "sent_at": "2026-12-21T10:02:00+06:00",
                "text": "kurti ta return korbo, koto din er moddhe korte hobe?",
            })
            assert r.status_code == 200
            body = r.json()
            assert body["degraded"] is True
            assert body["llm_provider"] == "deterministic_fallback"
            assert "10" in body["reply"]
        # Circuit opened after 2 failures — calls 3 and 4 failed fast without hammering Gemini!
        assert fake.calls == 2
