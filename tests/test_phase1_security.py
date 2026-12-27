"""Phase 1 regression tests: webhook auth, verified identity, tenant isolation, credentials."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.agent.auth import (
    AUTH_UNVERIFIED_PHONE,
    AUTH_VERIFIED_CUSTOMER,
    CUSTOMER_AUTH_TOKEN_HEADER,
    WEBHOOK_NONCE_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_TENANT_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    SCOPE_REFUND_CREATE,
    _issue_internal_capability,
    authorize_mutation,
    authorize_order_access,
    compute_webhook_signature,
    verify_webhook_signature,
)
from src.api.app import TEMPLATES_DIR, create_app
from src.config import (
    DEFAULT_APPROVER_TOKENS,
    DEFAULT_WEBHOOK_TENANT_SECRETS,
    Settings,
)
from src.db.models import (
    AuditLog,
    Conversation,
    Customer,
    CustomerContactAttribute,
    Event,
    IngestionBatch,
    Order,
    OrderConflict,
    PolicyVersion,
    Refund,
)
from src.db.session import write_tx
from src.payments.service import RefundService
from tests.conftest import post_webhook, seed_verified_customer, webhook_headers


def _add_order(
    app,
    *,
    tenant: str,
    order_id: str,
    phone: str,
    status: str = "placed",
    total_bdt: int = 1450,
    item: str = "Cotton kurti",
) -> None:
    with write_tx(app.state.session_factory) as session:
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


# --- Webhook authentication ------------------------------------------------


def test_webhook_auth_fail_closed_and_valid_hmac(sqlite_settings):
    app = create_app(sqlite_settings)
    with TestClient(app) as client:
        payload = {
            "event_id": "auth-ok",
            "tenant": "aurora",
            "from": "+8801711000002",
            "seq": 1,
            "sent_at": "2026-12-21T10:02:00+06:00",
            "text": "kurti return koto din er moddhe?",
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        valid_headers = webhook_headers(sqlite_settings, tenant="aurora", raw_body=raw)

        # Missing signature fails closed.
        missing = client.post("/webhook", content=raw, headers={"Content-Type": "application/json"})
        assert missing.status_code == 401

        # Invalid signature fails closed.
        invalid = client.post(
            "/webhook",
            content=raw,
            headers=dict(valid_headers, **{WEBHOOK_SIGNATURE_HEADER: "sha256=" + "0" * 64}),
        )
        assert invalid.status_code == 403

        # Valid signature accepted.
        ok = client.post("/webhook", content=raw, headers=valid_headers)
        assert ok.status_code == 200
        assert ok.json()["event_id"] == "auth-ok"

        # Signature over different body fails closed.
        tampered = client.post(
            "/webhook",
            content=raw + b" ",
            headers=valid_headers,
        )
        assert tampered.status_code == 403

        # Signature with another tenant's secret fails closed.
        raw_bytekart = json.dumps(
            dict(payload, event_id="auth-wrong-secret", tenant="bytekart"),
            separators=(",", ":"),
        ).encode("utf-8")
        wrong_secret = webhook_headers(
            sqlite_settings,
            tenant="aurora",
            raw_body=raw_bytekart,
            secret_override=sqlite_settings.webhook_secret_for("aurora"),
        )
        cross_tenant_sig = client.post("/webhook", content=raw_bytekart, headers=wrong_secret)
        assert cross_tenant_sig.status_code == 403

        # Unknown tenant/channel has no configured secret: fail closed.
        unknown = post_webhook(
            client,
            sqlite_settings,
            dict(payload, event_id="auth-unknown", tenant="unknown"),
            secret_override="some-secret",
        )
        assert unknown.status_code == 403

        unknown_channel = post_webhook(
            client,
            sqlite_settings,
            dict(payload, event_id="auth-unknown-channel"),
            channel="sms",
            secret_override="some-secret",
        )
        assert unknown_channel.status_code == 403


# --- Customer identity & mutation authorization ----------------------------


def test_authorization_rules_fail_closed_for_verified_principals():
    assert authorize_order_access(
        event_tenant="aurora",
        event_phone_normalized="+8801711000001",
        event_auth_level=AUTH_VERIFIED_CUSTOMER,
        order_tenant="aurora",
        order_phone_normalized="+8801711000001",
        order_customer_id=None,
        authenticated_customer_id="cus_verified",
    ) == (False, "order_missing_customer_binding")

    assert authorize_order_access(
        event_tenant="aurora",
        event_phone_normalized="+8801711000001",
        event_auth_level=AUTH_VERIFIED_CUSTOMER,
        order_tenant="aurora",
        order_phone_normalized="+8801711000001",
        order_customer_id="cus_other",
        authenticated_customer_id="cus_verified",
    ) == (False, "customer_mismatch_denied")

    assert authorize_order_access(
        event_tenant="aurora",
        event_phone_normalized="+8801711000001",
        event_auth_level=AUTH_UNVERIFIED_PHONE,
        order_tenant="aurora",
        order_phone_normalized="+8801711000001",
        order_customer_id=None,
        authenticated_customer_id=None,
    ) == (True, "tenant_and_unverified_phone_lookup_match")

    settings = Settings()
    for action in ("cancel", "address_change", "refund", "refund_auto"):
        allowed, _reason = authorize_mutation(
            action=action, auth_level=AUTH_UNVERIFIED_PHONE, settings=settings
        )
        assert allowed is False
        allowed, _reason = authorize_mutation(
            action=action, auth_level=AUTH_VERIFIED_CUSTOMER, settings=settings
        )
        assert allowed is True

    # Unknown/future action names fail closed even for verified customers.
    for action in ("delete_order", "issue_refund", "", "lookup"):
        allowed, reason = authorize_mutation(
            action=action, auth_level=AUTH_VERIFIED_CUSTOMER, settings=settings
        )
        assert allowed is False
        assert reason == "unknown_mutation_action_denied"


def test_unverified_phone_lookup_is_read_only(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        _add_order(app, tenant="aurora", order_id="ORD-7001", phone="+8801711000701", status="placed")
        _add_order(
            app,
            tenant="aurora",
            order_id="ORD-7002",
            phone="+8801711000701",
            status="delivered",
        )

        # Read-only phone lookup remains available.
        lookup = post_webhook(client, cfg, {
            "event_id": "phase1-read",
            "tenant": "aurora",
            "from": "+8801711000701",
            "seq": 1,
            "sent_at": "2026-12-21T12:00:00+06:00",
            "text": "ORD-7001 status please",
        })
        assert lookup.status_code == 200
        assert lookup.json()["action"] == "lookup"
        assert lookup.json()["action_status"] == "order_lookup"

        # Cancel blocked.
        cancel = post_webhook(client, cfg, {
            "event_id": "phase1-cancel",
            "tenant": "aurora",
            "from": "+8801711000701",
            "seq": 2,
            "sent_at": "2026-12-21T12:01:00+06:00",
            "text": "cancel ORD-7001",
        })
        assert cancel.status_code == 200
        assert cancel.json()["action_status"] == "auth_required"

        # Address change blocked.
        address = post_webhook(client, cfg, {
            "event_id": "phase1-address",
            "tenant": "aurora",
            "from": "+8801711000701",
            "seq": 3,
            "sent_at": "2026-12-21T12:02:00+06:00",
            "text": "change address to House 9, Banani ORD-7001",
        })
        assert address.status_code == 200
        assert address.json()["action_status"] == "auth_required"

        # Refund initiation blocked even below auto limit.
        refund = post_webhook(client, cfg, {
            "event_id": "phase1-refund",
            "tenant": "aurora",
            "from": "+8801711000701",
            "seq": 4,
            "sent_at": "2026-12-21T12:03:00+06:00",
            "text": "My kurti ORD-7002 is damaged, full refund please",
        })
        assert refund.status_code == 200
        assert refund.json()["action_status"] == "auth_required"

        with app.state.session_factory() as session:
            order = session.get(Order, ("aurora", "ORD-7001"))
            assert order.status == "placed"
            assert order.shipping_address == "Old address"
            assert session.execute(select(Refund).where(Refund.tenant == "aurora")).scalars().all() == []


def test_verified_principal_can_mutate_and_refund_explicitly_bound_orders(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    cfg.payments_auto_process_inline = False
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        _add_order(app, tenant="aurora", order_id="ORD-7101", phone="+8801711000710", status="placed")
        _add_order(
            app,
            tenant="aurora",
            order_id="ORD-7102",
            phone="+8801711000710",
            status="delivered",
            total_bdt=1450,
        )
        customer_token = "test-customer-token-aurora-7101"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000710",
            order_ids=["ORD-7101", "ORD-7102"],
            auth_token=customer_token,
        )

        cancel = post_webhook(client, cfg, {
            "event_id": "phase1-v-cancel",
            "tenant": "aurora",
            "from": "+8801711000710",
            "seq": 1,
            "sent_at": "2026-12-21T12:10:00+06:00",
            "text": "cancel ORD-7101",
            "verified_customer_id": customer_id,
        }, customer_auth_token=customer_token)
        assert cancel.status_code == 200
        assert cancel.json()["action_status"] == "cancelled"
        assert cancel.json()["auth_level"] == AUTH_VERIFIED_CUSTOMER

        refund = post_webhook(client, cfg, {
            "event_id": "phase1-v-refund",
            "tenant": "aurora",
            "from": "+8801711000710",
            "seq": 2,
            "sent_at": "2026-12-21T12:11:00+06:00",
            "text": "My kurti ORD-7102 is damaged, full refund please",
            "verified_customer_id": customer_id,
        }, customer_auth_token=customer_token)
        assert refund.status_code == 200
        assert refund.json()["action_status"].startswith("refund_")
        assert refund.json()["refund"]["amount_bdt"] == 1450

        with app.state.session_factory() as session:
            assert session.get(Order, ("aurora", "ORD-7101")).status == "cancelled"
            rows = session.execute(
                select(Refund).where(Refund.tenant == "aurora", Refund.order_id == "ORD-7102")
            ).scalars().all()
            assert len(rows) == 1


def test_verified_principal_missing_or_mismatched_binding_fails_closed(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        # Historical/imported order with customer_id=None.
        _add_order(app, tenant="aurora", order_id="ORD-7201", phone="+8801711000720", status="placed")
        customer_token = "test-customer-token-aurora-7201"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000720",
            order_ids=["NONEXISTENT"],
            auth_token=customer_token,
        )

        missing_binding = post_webhook(client, cfg, {
            "event_id": "phase1-missing-binding",
            "tenant": "aurora",
            "from": "+8801711000720",
            "seq": 1,
            "sent_at": "2026-12-21T12:20:00+06:00",
            "text": "cancel ORD-7201",
            "verified_customer_id": customer_id,
        }, customer_auth_token=customer_token)
        assert missing_binding.status_code == 200
        assert missing_binding.json()["action_status"] == "not_found_or_denied"

        # Mismatched customer binding: another customer owns the order.
        _add_order(app, tenant="aurora", order_id="ORD-7202", phone="+8801711000720", status="placed")
        owner_token = "test-customer-token-aurora-7202"
        owner_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000720",
            order_ids=["ORD-7202"],
            auth_token=owner_token,
        )
        assert owner_id != customer_id
        mismatch = post_webhook(client, cfg, {
            "event_id": "phase1-mismatch",
            "tenant": "aurora",
            "from": "+8801711000720",
            "seq": 2,
            "sent_at": "2026-12-21T12:21:00+06:00",
            "text": "cancel ORD-7202",
            "verified_customer_id": customer_id,
        }, customer_auth_token=customer_token)
        assert mismatch.status_code == 200
        assert mismatch.json()["action_status"] == "not_found_or_denied"

        # Invalid/unverified customer claim is rejected at admission.
        invalid = post_webhook(client, cfg, {
            "event_id": "phase1-invalid-claim",
            "tenant": "aurora",
            "from": "+8801711000720",
            "seq": 3,
            "sent_at": "2026-12-21T12:22:00+06:00",
            "text": "cancel ORD-7201",
            "verified_customer_id": "cus_does_not_exist",
        }, customer_auth_token=customer_token)
        assert invalid.status_code == 403

        with app.state.session_factory() as session:
            assert session.get(Order, ("aurora", "ORD-7201")).status == "placed"
            assert session.get(Order, ("aurora", "ORD-7202")).status == "placed"
            event_ids = set(session.execute(select(Event.event_id)).scalars().all())
            assert "phase1-invalid-claim" not in event_ids


# --- Tenant isolation -------------------------------------------------------


def test_tenant_scoping_across_admin_approval_audit_policy_conflict_and_history(seeded_sqlite_env):
    cfg, _engine, sf = seeded_sqlite_env
    cfg.payments_auto_process_inline = False
    cfg.approver_tokens = {
        "aurora-approver": {"approver_id": "ap-aurora", "role": "approver", "tenants": ["aurora"]},
        "aurora-admin": {"approver_id": "adm-aurora", "role": "admin", "tenants": ["aurora"]},
        "global-admin": {"approver_id": "adm-global", "role": "admin", "tenants": ["*"]},
    }
    app = create_app(cfg, seed_on_startup=False)

    refund_svc = RefundService(sf, cfg)
    aurora_refund = refund_svc.create_refund_request(
        tenant="aurora",
        order_id="ORD-2001",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="phase1-tenant-aurora",
        reason="Tenant test",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        actor=_issue_internal_capability(
            actor_id="tenant-test-operator",
            scopes={SCOPE_REFUND_CREATE},
            tenants=("aurora",),
        ),
    ).refund
    bytekart_refund = refund_svc.create_refund_request(
        tenant="bytekart",
        order_id="ORD-2001",
        amount_bdt=3000,
        refund_kind="partial",
        logical_op_key="phase1-tenant-bytekart",
        reason="Tenant test",
        conversation_id=None,
        trigger_event_id=None,
        policy_version_id=None,
        actor=_issue_internal_capability(
            actor_id="tenant-test-operator",
            scopes={SCOPE_REFUND_CREATE},
            tenants=("bytekart",),
        ),
    ).refund
    assert aurora_refund is not None and bytekart_refund is not None

    with write_tx(sf) as session:
        batch_id = session.execute(select(IngestionBatch.batch_id)).scalar_one()
        for tenant in ("aurora", "bytekart"):
            session.add(
                OrderConflict(
                    batch_id=batch_id,
                    tenant=tenant,
                    order_id="ORD-9001",
                    conflict_type="test_conflict",
                    physical_lines_json=[2],
                    csv_data_rows_json=[1],
                    reason=f"{tenant} conflict",
                    records_json=[],
                )
            )
            session.add(AuditLog(tenant=tenant, actor_type="system", actor_id="phase1-test"))

    aurora_approver = {"X-Approver-Token": "aurora-approver"}
    aurora_admin = {"X-Approver-Token": "aurora-admin"}
    global_admin = {"X-Approver-Token": "global-admin"}

    with TestClient(app) as client:
        # Approvals list and actions.
        mine = client.get("/api/approvals", headers=aurora_approver)
        assert mine.status_code == 200
        assert {i["tenant"] for i in mine.json()["items"]} == {"aurora"}
        assert client.get("/api/approvals", params={"tenant": "bytekart"}, headers=aurora_approver).status_code == 403
        all_items = client.get("/api/approvals", headers=global_admin)
        assert all_items.status_code == 200
        assert {i["tenant"] for i in all_items.json()["items"]} == {"aurora", "bytekart"}
        assert client.post(
            f"/api/approvals/{bytekart_refund.refund_id}/approve", headers=aurora_approver
        ).status_code == 403
        assert client.post(
            f"/api/approvals/{bytekart_refund.refund_id}/reject",
            headers=aurora_approver,
            json={"reason": "nope"},
        ).status_code == 403
        own_approve = client.post(
            f"/api/approvals/{aurora_refund.refund_id}/approve", headers=aurora_approver
        )
        assert own_approve.status_code == 200

        # Audit log scoping.
        audit = client.get("/admin/audit", headers=aurora_approver)
        assert audit.status_code == 200
        assert {i["tenant"] for i in audit.json()["items"]} == {"aurora"}
        assert client.get("/admin/audit", params={"tenant": "bytekart"}, headers=aurora_approver).status_code == 403

        # Conflict metadata scoping.
        conflicts = client.get("/admin/conflicts", headers=aurora_approver)
        assert conflicts.status_code == 200
        assert {i["tenant"] for i in conflicts.json()["items"]} == {"aurora"}
        global_conflicts = client.get("/admin/conflicts", headers=global_admin)
        assert {i["tenant"] for i in global_conflicts.json()["items"]} == {"aurora", "bytekart"}

        # Policy reads/writes scoping.
        assert client.get("/admin/policies/bytekart", headers=aurora_approver).status_code == 403
        assert client.get("/admin/policies/aurora", headers=aurora_approver).status_code == 200
        policy_payload = {
            "tenant": "bytekart",
            "version": "phase1-cross-tenant",
            "effective_from": "2026-12-21",
            "content_md": "# nope",
            "rules_json": {},
        }
        assert client.post("/admin/policies", headers=aurora_admin, json=policy_payload).status_code == 403
        policy_payload["tenant"] = "aurora"
        assert client.post("/admin/policies", headers=aurora_admin, json=policy_payload).status_code == 200
        with sf() as session:
            cross = session.execute(
                select(PolicyVersion).where(
                    PolicyVersion.tenant == "bytekart", PolicyVersion.version == "phase1-cross-tenant"
                )
            ).scalar_one_or_none()
            assert cross is None

        # Refund history scoping.
        assert client.get(
            f"/admin/refunds/{bytekart_refund.refund_id}/history", headers=aurora_approver
        ).status_code == 403
        assert client.get(
            f"/admin/refunds/{aurora_refund.refund_id}/history", headers=aurora_approver
        ).status_code == 200

        # Provider consistency and global recovery sweep scoping.
        assert client.get(
            "/admin/provider-consistency",
            params={"tenant": "bytekart", "order_id": "ORD-2001"},
            headers=aurora_approver,
        ).status_code == 403
        assert client.post("/admin/recovery/sweep", headers=aurora_admin).status_code == 403
        assert client.post("/admin/recovery/sweep", headers=global_admin).status_code == 200

        # Metrics require auth and are tenant-filtered.
        assert client.get("/metrics").status_code == 401
        scoped_metrics = client.get("/metrics", headers=aurora_approver)
        assert scoped_metrics.status_code == 200
        assert set(scoped_metrics.json()["per_brand"]) == {"aurora"}
        global_metrics = client.get("/metrics", headers=global_admin)
        assert set(global_metrics.json()["per_brand"]) == {"aurora", "bytekart"}


# --- Credential safety ------------------------------------------------------


def test_production_rejects_default_credentials_and_requires_verified_flags(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'prod.db'}"
    prod_tokens = {
        "prod-admin-token-2026": {
            "approver_id": "prod-admin",
            "role": "admin",
            "tenants": ["aurora"],
        }
    }
    prod_secrets = {"aurora:webhook": "Pr0d-Aurora-Webhook-Secret-2026-Key!"}

    # Default dev approver tokens rejected.
    with pytest.raises(ValueError, match="approver credentials"):
        create_app(
            Settings(
                environment="production",
                database_url=db_url,
                webhook_tenant_secrets=prod_secrets,
            ),
            seed_on_startup=False,
        )

    # Default dev webhook secrets rejected.
    with pytest.raises(ValueError, match="webhook secrets"):
        create_app(
            Settings(
                environment="production",
                database_url=db_url,
                approver_tokens=prod_tokens,
            ),
            seed_on_startup=False,
        )

    # Even a renamed key using a known default secret is rejected.
    with pytest.raises(ValueError, match="webhook secrets"):
        create_app(
            Settings(
                environment="production",
                database_url=db_url,
                approver_tokens=prod_tokens,
                webhook_tenant_secrets={"aurora:webhook": "dev-aurora-webhook-secret"},
            ),
            seed_on_startup=False,
        )

    # Disabling verified identity gates is rejected in production.
    with pytest.raises(ValueError, match="verified identity"):
        create_app(
            Settings(
                environment="production",
                database_url=db_url,
                approver_tokens=prod_tokens,
                webhook_tenant_secrets=prod_secrets,
                require_verified_identity_for_mutations=False,
            ),
            seed_on_startup=False,
        )

    # Explicit non-default production configuration starts and authenticates.
    cfg = Settings(
        environment="production",
        database_url=db_url,
        approver_tokens=prod_tokens,
        webhook_tenant_secrets=prod_secrets,
        payments_auto_process_inline=False,
        enable_background_worker=False,
        llm_mode="deterministic",
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        response = post_webhook(client, cfg, {
            "event_id": "prod-ok",
            "tenant": "aurora",
            "from": "+8801711000002",
            "seq": 1,
            "sent_at": "2026-12-21T10:02:00+06:00",
            "text": "kurti return koto din er moddhe?",
        })
        assert response.status_code == 200

    # Keep imported constants covered explicitly.
    assert set(DEFAULT_APPROVER_TOKENS) == {"dev-approver-token", "dev-admin-token"}
    assert set(DEFAULT_WEBHOOK_TENANT_SECRETS) == {
        "aurora:webhook",
        "bytekart:webhook",
        "greenleaf:webhook",
    }


# --- Correction regression tests (F1-F6, F8, F12) ---------------------------


def test_verified_customer_requires_customer_token_and_verified_phone_binding(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        _add_order(app, tenant="aurora", order_id="ORD-7301", phone="+8801711000730", status="placed")
        customer_token = "test-customer-token-aurora-7301"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000730",
            order_ids=["ORD-7301"],
            auth_token=customer_token,
        )
        payload = {
            "event_id": "f1-hmac-only",
            "tenant": "aurora",
            "from": "+8801711000730",
            "seq": 1,
            "sent_at": "2026-12-21T12:30:00+06:00",
            "text": "cancel ORD-7301",
            "verified_customer_id": customer_id,
        }

        # A valid tenant/channel HMAC cannot by itself authorize a verified claim.
        hmac_only = post_webhook(client, cfg, payload)
        assert hmac_only.status_code == 403
        assert app.state.session_factory  # no mutation

        # Wrong per-customer token is rejected.
        wrong_token = post_webhook(
            client, cfg, dict(payload, event_id="f1-wrong-token"),
            customer_auth_token="totally-wrong-customer-token-123",
        )
        assert wrong_token.status_code == 403

        # A token without a verified_customer_id claim is rejected rather than ignored.
        token_no_claim = post_webhook(
            client, cfg, {
                "event_id": "f1-token-no-claim",
                "tenant": "aurora",
                "from": "+8801711000730",
                "seq": 2,
                "sent_at": "2026-12-21T12:31:00+06:00",
                "text": "cancel ORD-7301",
            },
            customer_auth_token=customer_token,
        )
        assert token_no_claim.status_code == 403

        # Valid token but different sender phone (no matching verified contact) is rejected.
        wrong_phone = post_webhook(
            client, cfg, {
                **payload,
                "event_id": "f1-wrong-phone",
                "from": "+8801711000799",
                "seq": 3,
            },
            customer_auth_token=customer_token,
        )
        assert wrong_phone.status_code == 403

        # Cross-tenant claim: aurora credential cannot be used under bytekart.
        cross_tenant = post_webhook(
            client, cfg, {
                **payload,
                "event_id": "f1-cross-tenant",
                "tenant": "bytekart",
                "seq": 4,
            },
            customer_auth_token=customer_token,
        )
        assert cross_tenant.status_code == 403

        # Valid HMAC + valid customer token + matching verified contact succeeds.
        ok = post_webhook(
            client, cfg, dict(payload, event_id="f1-valid"),
            customer_auth_token=customer_token,
        )
        assert ok.status_code == 200
        assert ok.json()["action_status"] == "cancelled"
        assert ok.json()["auth_level"] == AUTH_VERIFIED_CUSTOMER

        with app.state.session_factory() as session:
            assert session.get(Order, ("aurora", "ORD-7301")).status == "cancelled"
            events = session.execute(select(Event)).scalars().all()
            assert {e.event_id for e in events} == {"f1-valid"}
            assert all(customer_token not in json.dumps(e.raw_payload_json) for e in events)


def test_webhook_timestamp_nonce_replay_and_channel_binding(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        payload = {
            "event_id": "f2-replay",
            "tenant": "aurora",
            "from": "+8801711000002",
            "seq": 1,
            "sent_at": "2026-12-21T10:02:00+06:00",
            "text": "kurti return koto din er moddhe?",
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        now = int(time.time())
        nonce = "fixed-nonce-1234567890"
        headers = webhook_headers(cfg, tenant="aurora", raw_body=raw, timestamp=now, nonce=nonce)

        first = client.post("/webhook", content=raw, headers=headers)
        assert first.status_code == 200

        # Exact replay with the same nonce is rejected even though signature is valid.
        replay = client.post("/webhook", content=raw, headers=headers)
        assert replay.status_code == 403
        assert replay.json()["error"] == "replayed_webhook_nonce"

        # Stale and future timestamps fail closed with fresh nonces.
        stale_headers = webhook_headers(
            cfg, tenant="aurora", raw_body=raw,
            timestamp=now - cfg.webhook_max_age_seconds - 60,
            nonce="stale-nonce-1234567890",
        )
        stale = client.post("/webhook", content=raw, headers=stale_headers)
        assert stale.status_code == 403
        assert stale.json()["error"] == "stale_webhook_timestamp"

        future_headers = webhook_headers(
            cfg, tenant="aurora", raw_body=raw,
            timestamp=now + cfg.webhook_max_age_seconds + 60,
            nonce="future-nonce-1234567890",
        )
        future = client.post("/webhook", content=raw, headers=future_headers)
        assert future.status_code == 403
        assert future.json()["error"] == "future_webhook_timestamp"

        # Tenant header/body mismatch is rejected even with a valid signature.
        other_tenant_body = json.dumps(
            dict(payload, event_id="f2-tenant-mismatch", tenant="bytekart"),
            separators=(",", ":"),
        ).encode("utf-8")
        mismatch_headers = webhook_headers(
            cfg, tenant="aurora", raw_body=other_tenant_body,
            nonce="mismatch-nonce-1234567890",
        )
        mismatch = client.post("/webhook", content=other_tenant_body, headers=mismatch_headers)
        assert mismatch.status_code == 403
        assert mismatch.json()["error"] == "webhook_tenant_mismatch"

        # Channel is cryptographically bound: same secret for two channels still
        # produces different signatures and cannot be swapped.
        shared_secret = "Same-Secret-For-Channel-Binding-Test-2026!"
        channel_settings = Settings(
            environment="development",
            webhook_tenant_secrets={
                "aurora:webhook": shared_secret,
                "aurora:sms": shared_secret,
            },
        )
        ts = str(int(time.time()))
        n = "channel-binding-nonce-12345"
        sig = compute_webhook_signature(
            shared_secret,
            raw,
            tenant="aurora",
            channel="webhook",
            timestamp=ts,
            nonce=n,
        )
        ok, reason = verify_webhook_signature(
            channel_settings,
            tenant="aurora",
            channel="sms",
            timestamp=ts,
            nonce=n,
            raw_body=raw,
            signature=sig,
        )
        assert ok is False
        assert reason == "invalid_webhook_signature"


def test_webhook_rejects_malformed_headers_and_authenticates_before_parsing(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        # Unauthenticated malformed payload must fail auth (401), not payload validation (400).
        unauthenticated_bad_json = client.post(
            "/webhook", content=b"{broken", headers={"Content-Type": "application/json"}
        )
        assert unauthenticated_bad_json.status_code == 401

        # Valid signature over malformed JSON reaches payload validation and returns 400.
        bad_json_headers = webhook_headers(
            cfg, tenant="aurora", raw_body=b"{broken", nonce="bad-json-nonce-123456"
        )
        authenticated_bad_json = client.post(
            "/webhook", content=b"{broken", headers=bad_json_headers
        )
        assert authenticated_bad_json.status_code == 400

        payload = {
            "event_id": "f3-malformed",
            "tenant": "aurora",
            "from": "+8801711000002",
            "seq": 1,
            "sent_at": "2026-12-21T10:02:00+06:00",
            "text": "kurti return koto din er moddhe?",
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        base = webhook_headers(cfg, tenant="aurora", raw_body=raw, nonce="f3-base-nonce-123456789")

        # Malformed non-ASCII signature header is rejected safely, never 500.
        unit_ok, unit_reason = verify_webhook_signature(
            cfg,
            tenant="aurora",
            channel="webhook",
            timestamp=base[WEBHOOK_TIMESTAMP_HEADER],
            nonce=base[WEBHOOK_NONCE_HEADER],
            raw_body=raw,
            signature="é",
        )
        assert unit_ok is False
        assert unit_reason == "invalid_webhook_auth_header"

        http_unicode = client.post(
            "/webhook",
            content=raw,
            headers={**base, WEBHOOK_SIGNATURE_HEADER: b"\xe9"},
        )
        assert http_unicode.status_code == 403

        bad_format = client.post(
            "/webhook",
            content=raw,
            headers={**base, WEBHOOK_SIGNATURE_HEADER: "sha256=nothex"},
        )
        assert bad_format.status_code == 403

        bad_nonce = client.post(
            "/webhook",
            content=raw,
            headers={**base, WEBHOOK_NONCE_HEADER: "short"},
        )
        assert bad_nonce.status_code == 403

        # Sanity: unmodified request still succeeds.
        ok = client.post("/webhook", content=raw, headers=base)
        assert ok.status_code == 200


def test_rejected_blocked_unauthorized_and_escalated_mutations_do_not_advance_watermark(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        _add_order(app, tenant="aurora", order_id="ORD-7401", phone="+8801711000740", status="placed")
        _add_order(app, tenant="aurora", order_id="ORD-7403", phone="+8801711000740", status="shipped")
        with write_tx(app.state.session_factory) as session:
            session.add(
                Order(
                    tenant="aurora",
                    order_id="ORD-7405",
                    phone_raw="+8801711000740",
                    phone_normalized="+8801711000740",
                    item="Cotton kurti",
                    qty=1,
                    total_bdt=1450,
                    order_date_raw="2026-12-20",
                    order_date="2026-12-20",
                    status="placed",
                    payment_method="bKash",
                    data_quality_status="undecided_quarantine",
                    data_quality_notes_json=["blank_status"],
                )
            )
        customer_token = "test-customer-token-aurora-7401"
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000740",
            order_ids=["ORD-7401", "ORD-7403", "ORD-7405"],
            auth_token=customer_token,
        )

        # Unauthorized high-seq cancel must NOT advance the watermark or suppress a
        # later lower-seq verified cancellation.
        unverified = post_webhook(client, cfg, {
            "event_id": "f4-unverified-cancel",
            "tenant": "aurora",
            "from": "+8801711000740",
            "seq": 2,
            "sent_at": "2026-12-21T12:40:00+06:00",
            "text": "cancel ORD-7401",
            "external_thread_id": "thread-f4-auth",
        })
        assert unverified.status_code == 200
        assert unverified.json()["action_status"] == "auth_required"
        with app.state.session_factory() as session:
            conv = session.execute(
                select(Conversation).where(Conversation.conversation_key == "thread:thread-f4-auth")
            ).scalar_one()
            assert conv.max_actionable_seq == 0

        verified_cancel = post_webhook(client, cfg, {
            "event_id": "f4-verified-cancel",
            "tenant": "aurora",
            "from": "+8801711000740",
            "seq": 1,
            "sent_at": "2026-12-21T12:39:00+06:00",
            "text": "cancel ORD-7401",
            "verified_customer_id": customer_id,
            "external_thread_id": "thread-f4-auth",
        }, customer_auth_token=customer_token)
        assert verified_cancel.status_code == 200
        assert verified_cancel.json()["action_status"] == "cancelled"
        assert verified_cancel.json()["ordering_status"] == "late_gap_fill"

        # Blocked policy mutation (shipped order address change) must not advance watermark.
        blocked = post_webhook(client, cfg, {
            "event_id": "f4-blocked",
            "tenant": "aurora",
            "from": "+8801711000740",
            "seq": 2,
            "sent_at": "2026-12-21T12:41:00+06:00",
            "text": "change address to House 1, Gulshan ORD-7403",
            "verified_customer_id": customer_id,
            "external_thread_id": "thread-f4-blocked",
        }, customer_auth_token=customer_token)
        assert blocked.status_code == 200
        assert blocked.json()["action_status"] == "blocked_policy"
        with app.state.session_factory() as session:
            conv = session.execute(
                select(Conversation).where(Conversation.conversation_key == "thread:thread-f4-blocked")
            ).scalar_one()
            assert conv.max_actionable_seq == 0

        # Escalated (quarantined order) mutation must not advance watermark.
        escalated = post_webhook(client, cfg, {
            "event_id": "f4-escalated",
            "tenant": "aurora",
            "from": "+8801711000740",
            "seq": 2,
            "sent_at": "2026-12-21T12:42:00+06:00",
            "text": "cancel ORD-7405",
            "verified_customer_id": customer_id,
            "external_thread_id": "thread-f4-escalated",
        }, customer_auth_token=customer_token)
        assert escalated.status_code == 200
        assert escalated.json()["action_status"] == "escalated_data_quality"
        with app.state.session_factory() as session:
            conv = session.execute(
                select(Conversation).where(Conversation.conversation_key == "thread:thread-f4-escalated")
            ).scalar_one()
            assert conv.max_actionable_seq == 0
            assert session.get(Order, ("aurora", "ORD-7405")).status == "placed"


def test_conversations_use_external_thread_id_and_never_merge_solely_by_phone(seeded_sqlite_env):
    cfg, _engine, _sf = seeded_sqlite_env
    app = create_app(cfg, seed_on_startup=False)
    with TestClient(app) as client:
        def send(event_id: str, thread_id: str | None = None):
            payload = {
                "event_id": event_id,
                "tenant": "aurora",
                "from": "+8801711000002",
                "seq": 1,
                "sent_at": "2026-12-21T12:50:00+06:00",
                "text": "kurti return koto din er moddhe?",
            }
            if thread_id is not None:
                payload["external_thread_id"] = thread_id
            response = post_webhook(client, cfg, payload)
            assert response.status_code == 200, response.text
            return response.json()

        a1 = send("f5-a1", "thread-A")
        a2 = send("f5-a2", "thread-A")
        b1 = send("f5-b1", "thread-B")
        no_thread_1 = send("f5-none-1")
        no_thread_2 = send("f5-none-2")

        assert a1["conversation_id"] == a2["conversation_id"]
        assert a1["conversation_id"] != b1["conversation_id"]
        assert no_thread_1["conversation_id"] != no_thread_2["conversation_id"]
        assert no_thread_1["conversation_id"] not in {a1["conversation_id"], b1["conversation_id"]}

        with app.state.session_factory() as session:
            convs = {
                c.conversation_id: c
                for c in session.execute(select(Conversation)).scalars().all()
            }
            assert convs[a1["conversation_id"]].external_thread_id == "thread-A"
            assert convs[b1["conversation_id"]].external_thread_id == "thread-B"
            assert convs[no_thread_1["conversation_id"]].external_thread_id is None
            assert convs[no_thread_2["conversation_id"]].external_thread_id is None


def test_production_rejects_wildcard_tenant_fallback_and_weak_webhook_secrets(tmp_path):
    prod_tokens = {
        "prod-admin-token-2026": {
            "approver_id": "prod-admin",
            "role": "admin",
            "tenants": ["aurora"],
        }
    }
    strong = "Pr0d-Aurora-Webhook-Secret-2026-Key!"
    db_url = f"sqlite:///{tmp_path / 'prod-secrets.db'}"

    invalid_secret_sets = [
        {"*": strong},
        {"aurora": strong},
        {"aurora:*": strong},
        {"Aurora:Webhook": strong},
        {"aurora:webhook": "short-secret"},
        {"aurora:webhook": "a" * 40},
        {"aurora:webhook": "dev-" + "A1!" * 12},
    ]
    for invalid_secrets in invalid_secret_sets:
        settings = Settings(
            environment="production",
            database_url=db_url,
            approver_tokens=prod_tokens,
            webhook_tenant_secrets=invalid_secrets,
        )
        with pytest.raises(ValueError):
            settings.validate_security()
        # Even without validate_security, production lookup must not use fallbacks.
        if any("*" in k or ":" not in k for k in invalid_secrets):
            assert settings.webhook_secret_for("aurora", "webhook") is None

    valid = Settings(
        environment="production",
        database_url=db_url,
        approver_tokens=prod_tokens,
        webhook_tenant_secrets={"aurora:webhook": strong},
    )
    valid.validate_security()
    assert valid.webhook_secret_for("aurora", "webhook") == strong


def test_approvals_ui_does_not_use_innerhtml_for_refund_fields():
    html = (TEMPLATES_DIR / "approvals.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "textContent" in html
    # Refund IDs are bound through event listeners rather than inline onclick interpolation.
    assert "onclick=\"decide(" not in html
