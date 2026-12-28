"""Offline tests for the four FDE bonus workflows (no external API calls)."""
from __future__ import annotations

import base64
import json
import os
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, null, select

from src.agent.auth import CUSTOMER_AUTH_TOKEN_HEADER
from src.bonus.app import create_bonus_app
from src.bonus.redteam import generate_attacks, main as redteam_main
from src.bonus.transcription import (
    GeminiTranscriptionProvider,
    Transcriber,
    TranscriptionConfigurationError,
    TranscriptionResult,
    UnavailableTranscriber,
    build_transcriber_from_environment,
)
from src.bonus.vision import VisionResult
from src.db.models import AuditLog, Event, Order, Refund
from src.db.session import write_tx
from tests.conftest import post_webhook, seed_verified_customer


OPS_TOKEN = "dev-approver-token"
AURORA_TOKEN = "test-aurora-operator-token"
BYTEKART_TOKEN = "test-bytekart-operator-token"


def _operator_settings(sqlite_settings):
    return replace(
        sqlite_settings,
        approver_tokens={
            OPS_TOKEN: {
                "approver_id": "ops-lead-1",
                "role": "approver",
                "tenants": ["*"],
            },
            AURORA_TOKEN: {
                "approver_id": "aurora-ops-1",
                "role": "approver",
                "tenants": ["aurora"],
            },
            BYTEKART_TOKEN: {
                "approver_id": "bytekart-ops-1",
                "role": "approver",
                "tenants": ["bytekart"],
            },
        },
    )


def _png_bytes(extra: int = 32) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + b"\x00" * 17
        + b"IEND"
        + b"\x00" * extra
    )


def _wav_bytes() -> bytes:
    header = (
        b"RIFF"
        + (80).to_bytes(4, "little")
        + b"WAVE"
        + b"fmt "
        + (16).to_bytes(4, "little")
        + b"\x01\x00\x01\x00"
        + (8000).to_bytes(4, "little")
        + (16000).to_bytes(4, "little")
        + b"\x02\x00\x10\x00"
        + b"data"
        + (44).to_bytes(4, "little")
    )
    return header + b"\x00" * 44


class _FakeVisionProvider:
    name = "fake-vision"
    model = "fake-vision-v1"

    def __init__(self, status: str, confidence: float | None) -> None:
        self._status = status
        self._confidence = confidence
        self.calls = 0

    def analyze(self, image_path: Path, content_type: str) -> VisionResult:
        assert image_path.is_file()
        assert content_type in {"image/png", "image/jpeg", "image/webp"}
        self.calls += 1
        return VisionResult(
            status=self._status,
            confidence=self._confidence,
            provider=self.name,
            model=self.model,
            reason="fake_provider_result",
        )


class _FakeBanglaTranscriber:
    name = "fake-bangla-stt"
    model = "fake-bn-v1"
    available = True

    def __init__(
        self,
        text: str = "আমার অর্ডার ORD-2001 এর স্ট্যাটাস কী?",
        language: str = "bn",
        confident: bool = True,
    ) -> None:
        self.text = text
        self.language = language
        self.confident = confident
        self.calls = 0

    def transcribe(
        self, audio_path: Path, content_type: str, language_hint: str
    ) -> TranscriptionResult:
        assert audio_path.is_file()
        assert content_type == "audio/wav"
        assert language_hint == "bn"
        self.calls += 1
        return TranscriptionResult(
            status="transcribed",
            text=self.text,
            language=self.language,
            provider=self.name,
            model=self.model,
            confidence=0.93 if self.confident else None,
            reason="fake_transcription",
            cost_usd=0.000108,
            cost_known=True,
            pricing_version="fake-pricing-v1",
            usage={"input_tokens": 1000, "output_tokens": 20, "total_tokens": 1020},
        )


def test_ops_dashboard_per_brand_metrics_cost_unknown_vs_zero_and_tenant_isolation(
    sqlite_settings, tmp_path: Path
):
    settings = _operator_settings(sqlite_settings)
    app = create_bonus_app(settings, bonus_store_root=tmp_path / "bonus_store")
    customer_token = "dash-customer-token-aurora-001"
    with TestClient(app) as client:
        customer_id = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=customer_token,
        )
        event = {
            "event_id": "dash-e01",
            "tenant": "aurora",
            "from": "+8801711000001",
            "seq": 1,
            "sent_at": "2026-12-21T10:00:00+06:00",
            "text": "Amar saree ta te ekta chhera ache, taka ferot chai. ORD-2001",
            "verified_customer_id": customer_id,
        }
        r = post_webhook(
            client,
            settings,
            event,
            customer_auth_token=customer_token,
        )
        assert r.status_code == 200, r.text
        assert r.json()["action_status"] == "refund_pending_approval"

        sf = app.state.session_factory
        with write_tx(sf) as session:
            # Aurora: one unknown cost + a failure row + a known non-zero cost row.
            session.add(
                AuditLog(
                    tenant="aurora",
                    actor_type="agent",
                    actor_id="gemini:test",
                    llm_cost_usd=null(),
                    latency_ms=120.0,
                    decision_json={"action_status": "failed"},
                )
            )
            session.add(
                AuditLog(
                    tenant="aurora",
                    actor_type="agent",
                    actor_id="gemini:test",
                    llm_cost_usd=0.5,
                    latency_ms=80.0,
                    decision_json={"action_status": "answered"},
                )
            )
            # ByteKart: only unknown costs (must not be coerced to zero).
            session.add(
                AuditLog(
                    tenant="bytekart",
                    actor_type="agent",
                    actor_id="gemini:test",
                    llm_cost_usd=null(),
                    latency_ms=50.0,
                    decision_json={"action_status": "answered"},
                )
            )
            session.add(
                AuditLog(
                    tenant="bytekart",
                    actor_type="agent",
                    actor_id="gemini:test",
                    llm_cost_usd=null(),
                    latency_ms=150.0,
                    decision_json={"action_status": "answered"},
                )
            )
            # GreenLeaf: explicit zero-cost rows.
            session.add(
                AuditLog(
                    tenant="greenleaf",
                    actor_type="agent",
                    actor_id="deterministic:rule-router-v1",
                    llm_cost_usd=0.0,
                    latency_ms=30.0,
                    decision_json={"action_status": "answered"},
                )
            )

        r = client.get("/api/ops/dashboard", headers={"X-Approver-Token": OPS_TOKEN})
        assert r.status_code == 200, r.text
        data = r.json()
        assert set(data["brands"]) >= {"aurora", "bytekart", "greenleaf"}

        aurora = data["brands"]["aurora"]
        assert aurora["volume"] == 3
        assert aurora["pending_approvals"] == 1
        assert aurora["failures"] == 1
        assert aurora["failure_rate"] == round(1 / 3, 4)
        assert aurora["latency"]["samples"] == 3
        assert aurora["latency"]["p95_ms"] is not None
        assert aurora["cost"]["status"] == "partial"
        assert aurora["cost"]["unknown_messages"] == 1
        assert aurora["cost"]["known_zero_messages"] == 1
        assert aurora["cost"]["known_nonzero_messages"] == 1
        assert aurora["cost"]["known_total_usd"] == 0.5
        assert aurora["cost"]["total_usd"] is None
        codes = {a["code"] for a in aurora["alerts"]}
        assert {"pending_approvals", "failures", "cost_unknown"} <= codes

        bytekart = data["brands"]["bytekart"]
        assert bytekart["volume"] == 2
        assert bytekart["cost"]["status"] == "unknown"
        assert bytekart["cost"]["total_usd"] is None
        assert bytekart["cost"]["unknown_messages"] == 2
        assert bytekart["cost"]["known_zero_messages"] == 0

        greenleaf = data["brands"]["greenleaf"]
        assert greenleaf["volume"] == 1
        assert greenleaf["cost"]["status"] == "zero"
        assert greenleaf["cost"]["total_usd"] == 0.0
        assert greenleaf["failures"] == 0
        assert greenleaf["pending_approvals"] == 0

        assert any(
            a["tenant"] == "aurora" and a["code"] == "pending_approvals"
            for a in data["alerts"]
        )

        # Scoped principal cannot see or query another tenant.
        r_scoped = client.get(
            "/api/ops/dashboard", headers={"X-Approver-Token": AURORA_TOKEN}
        )
        assert r_scoped.status_code == 200
        scoped_brands = r_scoped.json()["brands"]
        assert set(scoped_brands) == {"aurora"}

        r_forbidden = client.get(
            "/api/ops/dashboard",
            params={"tenant": "bytekart"},
            headers={"X-Approver-Token": AURORA_TOKEN},
        )
        assert r_forbidden.status_code == 403

        r_empty = client.get(
            "/api/ops/dashboard",
            params={"tenant": ""},
            headers={"X-Approver-Token": AURORA_TOKEN},
        )
        assert r_empty.status_code == 400

        r_unauth = client.get("/api/ops/dashboard")
        assert r_unauth.status_code == 401

        # Operator UI page is served (data itself remains authenticated).
        r_page = client.get("/ops/dashboard")
        assert r_page.status_code == 200
        assert "Per-Brand Operations Dashboard" in r_page.text
        assert "Failed refunds" in r_page.text
        assert client.get("/ops/evidence").status_code == 200
        voice_page = client.get("/ops/voice")
        assert voice_page.status_code == 200
        assert "Start microphone recording" in voice_page.text
        assert "Confirm transcript &amp; submit" in voice_page.text
        assert 'id="transcript"' in voice_page.text
        # Client-side validation explains why no upload is sent without
        # verified customer credentials, and the upload status is shown inline.
        assert "all four fields required" in voice_page.text
        assert 'id="uploadMsg"' in voice_page.text
        assert "no audio was uploaded" in voice_page.text
        assert "convertToWav" in voice_page.text


def test_ops_dashboard_incurred_cost_failed_terminal_refund_and_excludes_none_provider(
    sqlite_settings, tmp_path: Path
):
    settings = _operator_settings(sqlite_settings)
    app = create_bonus_app(settings, bonus_store_root=tmp_path / "bonus_store")
    with TestClient(app) as client:
        with write_tx(app.state.session_factory) as session:
            # Real LLM row with legacy 0.0 column but incurred_cost_usd recorded in decision_json
            session.add(
                AuditLog(
                    tenant="aurora",
                    actor_type="fallback_router",
                    actor_id="deterministic_fallback:rule-router-v1",
                    llm_provider="deterministic_fallback",
                    llm_model="rule-router-v1",
                    llm_cost_usd=0.0,
                    latency_ms=100.0,
                    decision_json={
                        "action_status": "answered",
                        "incurred_provider": "gemini",
                        "incurred_cost_usd": 0.0012,
                        "incurred_cost_known": True,
                    },
                )
            )
            # Non-LLM stale_superseded row with llm_provider="none" must NOT contaminate latency/volume
            session.add(
                AuditLog(
                    tenant="aurora",
                    actor_type="system",
                    actor_id="sequence_guard",
                    llm_provider="none",
                    llm_model="none",
                    llm_cost_usd=0.0,
                    latency_ms=9999.0,
                    decision_json={"action_status": "skipped"},
                )
            )
            # Unverifiable paid attempt (incurred_cost_known=False) with legacy 0.0 column stays unknown
            session.add(
                AuditLog(
                    tenant="bytekart",
                    actor_type="fallback_router",
                    actor_id="deterministic_fallback:rule-router-v1",
                    llm_provider="deterministic_fallback",
                    llm_model="rule-router-v1",
                    llm_cost_usd=0.0,
                    latency_ms=50.0,
                    decision_json={
                        "action_status": "answered",
                        "incurred_provider": "gemini",
                        "incurred_cost_usd": None,
                        "incurred_cost_known": False,
                    },
                )
            )
            # FAILED_TERMINAL refund on greenleaf must count as a failure + critical alert
            session.add(
                Refund(
                    tenant="greenleaf",
                    order_id="ORD-2003",
                    refund_kind="full",
                    amount_bdt=1300,
                    idempotency_key="ref:greenleaf:ORD-2003:dash-failed-terminal",
                    reason="gateway_400_test",
                    status="FAILED_TERMINAL",
                    approval_required=False,
                )
            )

        resp = client.get("/api/ops/dashboard", headers={"X-Approver-Token": OPS_TOKEN})
        assert resp.status_code == 200, resp.text
        brands = resp.json()["brands"]

        aurora = brands["aurora"]
        assert aurora["volume"] == 1
        assert aurora["latency"] == {"avg_ms": 100.0, "p95_ms": 100.0, "max_ms": 100.0, "samples": 1}
        assert aurora["cost"]["status"] == "known"
        assert aurora["cost"]["total_usd"] == 0.0012
        assert aurora["message_failures"] == 1
        assert aurora["failed_refunds"] == 0
        assert aurora["failures"] == 1

        bytekart = brands["bytekart"]
        assert bytekart["cost"]["status"] == "unknown"
        assert bytekart["cost"]["total_usd"] is None
        assert bytekart["cost"]["unknown_messages"] == 1

        greenleaf = brands["greenleaf"]
        assert greenleaf["volume"] == 0
        assert greenleaf["message_failures"] == 0
        assert greenleaf["failed_refunds"] == 1
        assert greenleaf["failures"] == 1
        assert greenleaf["failure_rate"] == 0.0
        assert any(
            a["code"] == "failed_terminal_refunds" and a["severity"] == "critical"
            for a in greenleaf["alerts"]
        )


def test_vision_upload_validation_evidence_reference_manual_review_and_tenant_isolation(
    sqlite_settings, tmp_path: Path
):
    settings = _operator_settings(sqlite_settings)
    app = create_bonus_app(
        settings,
        bonus_store_root=tmp_path / "bonus_store",
        max_image_bytes=1024,
    )
    with TestClient(app) as client:
        sf = app.state.session_factory
        with sf() as session:
            order_before = session.get(Order, ("aurora", "ORD-2001"))
            assert order_before is not None
            before_state = (
                order_before.status,
                order_before.shipping_address,
                order_before.refunded_bdt,
                order_before.version,
            )
            refunds_before = session.execute(select(func.count(Refund.refund_id))).scalar_one()

        # Reject missing credentials, non-image content, MIME mismatch, and oversize uploads.
        r_no_auth = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            files={"image": ("photo.png", _png_bytes(), "image/png")},
        )
        assert r_no_auth.status_code == 401

        r_bad = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("fake.png", b"not an image", "image/png")},
        )
        assert r_bad.status_code == 400

        r_mismatch = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("photo.png", _png_bytes(), "image/jpeg")},
        )
        assert r_mismatch.status_code == 400

        r_big = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("big.png", _png_bytes(extra=1100), "image/png")},
        )
        assert r_big.status_code == 413

        png = _png_bytes()
        r_upload = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("damaged.png", png, "image/png")},
        )
        assert r_upload.status_code == 201, r_upload.text
        record = r_upload.json()
        evidence_id = record["evidence_id"]
        assert evidence_id.startswith("evd_")
        assert record["tenant"] == "aurora"
        assert record["order_id"] == "ORD-2001"
        assert record["content_type"] == "image/png"
        assert record["size_bytes"] == len(png)
        assert len(record["sha256"]) == 64
        assert record["vision_status"] == "unavailable"
        assert record["vision_provider"] == "unavailable"
        assert record["confidence"] is None
        assert record["verification_status"] == "manual_review_required"
        assert record["manual_review_required"] is True
        assert record["review_status"] == "pending"

        # Evidence file is stored in tenant-partitioned bonus storage.
        stored = app.state.bonus_store.evidence_file_path("aurora", record)
        assert stored.is_file()
        assert stored.read_bytes() == png

        # Scoped operators can list/read only their tenant.
        r_list_ok = client.get(
            "/api/evidence",
            params={"tenant": "aurora", "pending_only": "true"},
            headers={"X-Approver-Token": AURORA_TOKEN},
        )
        assert r_list_ok.status_code == 200
        assert r_list_ok.json()["count"] == 1
        assert r_list_ok.json()["items"][0]["evidence_id"] == evidence_id

        r_list_forbidden = client.get(
            "/api/evidence",
            params={"tenant": "aurora"},
            headers={"X-Approver-Token": BYTEKART_TOKEN},
        )
        assert r_list_forbidden.status_code == 403

        r_get_other = client.get(
            f"/api/evidence/{evidence_id}",
            headers={"X-Approver-Token": BYTEKART_TOKEN},
        )
        assert r_get_other.status_code == 404
        r_img_other = client.get(
            f"/api/evidence/{evidence_id}/image",
            headers={"X-Approver-Token": BYTEKART_TOKEN},
        )
        assert r_img_other.status_code == 404

        r_img_ok = client.get(
            f"/api/evidence/{evidence_id}/image",
            headers={"X-Approver-Token": AURORA_TOKEN},
        )
        assert r_img_ok.status_code == 200
        assert r_img_ok.headers["content-type"].startswith("image/png")
        assert r_img_ok.content == png

        # Customer-authenticated upload: only the customer's own order is accepted.
        customer_token = "vision-customer-token-aurora-001"
        customer_id = seed_verified_customer(
            sf,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=customer_token,
        )
        r_customer_other_order = client.post(
            "/api/evidence",
            data={
                "tenant": "aurora",
                "order_id": "ORD-1001",
                "customer_id": customer_id,
            },
            headers={CUSTOMER_AUTH_TOKEN_HEADER: customer_token},
            files={"image": ("photo.png", png, "image/png")},
        )
        assert r_customer_other_order.status_code == 404

        r_customer_upload = client.post(
            "/api/evidence",
            data={
                "tenant": "aurora",
                "order_id": "ORD-2001",
                "customer_id": customer_id,
            },
            headers={CUSTOMER_AUTH_TOKEN_HEADER: customer_token},
            files={"image": ("photo.png", png, "image/png")},
        )
        assert r_customer_upload.status_code == 201, r_customer_upload.text
        assert r_customer_upload.json()["uploader_type"] == "customer"
        assert r_customer_upload.json()["customer_id"] == customer_id

        # Manual review workflow: reason required, decision persisted, no second review.
        r_empty_reason = client.post(
            f"/api/evidence/{evidence_id}/review",
            headers={"X-Approver-Token": AURORA_TOKEN},
            json={"decision": "accepted", "reason": ""},
        )
        assert r_empty_reason.status_code == 422

        r_review_other = client.post(
            f"/api/evidence/{evidence_id}/review",
            headers={"X-Approver-Token": BYTEKART_TOKEN},
            json={"decision": "accepted", "reason": "not my tenant"},
        )
        assert r_review_other.status_code == 404

        r_review = client.post(
            f"/api/evidence/{evidence_id}/review",
            headers={"X-Approver-Token": AURORA_TOKEN},
            json={"decision": "accepted", "reason": "Damage visible in photo"},
        )
        assert r_review.status_code == 200, r_review.text
        reviewed = r_review.json()
        assert reviewed["review_status"] == "accepted"
        assert reviewed["verification_status"] == "manual_review_accepted"
        assert reviewed["manual_review_required"] is False
        assert reviewed["reviewed_by"] == "aurora-ops-1"
        assert reviewed["review_reason"] == "Damage visible in photo"

        r_review_again = client.post(
            f"/api/evidence/{evidence_id}/review",
            headers={"X-Approver-Token": AURORA_TOKEN},
            json={"decision": "rejected", "reason": "second decision"},
        )
        assert r_review_again.status_code == 409

        # Upload/review never mutated the order or created/refunded anything.
        with sf() as session:
            order_after = session.get(Order, ("aurora", "ORD-2001"))
            after_state = (
                order_after.status,
                order_after.shipping_address,
                order_after.refunded_bdt,
                order_after.version,
            )
            refunds_after = session.execute(select(func.count(Refund.refund_id))).scalar_one()
        assert after_state == before_state
        assert refunds_after == refunds_before

        audit_lines = (tmp_path / "bonus_store" / "bonus_audit.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
        actions = {json.loads(line)["action"] for line in audit_lines}
        assert {"evidence_uploaded", "evidence_reviewed"} <= actions


def test_vision_high_confidence_fake_provider_is_advisory_only(
    sqlite_settings, tmp_path: Path
):
    settings = _operator_settings(sqlite_settings)
    provider = _FakeVisionProvider("damaged", 0.95)
    app = create_bonus_app(
        settings,
        bonus_store_root=tmp_path / "bonus_store",
        vision_provider=provider,
        vision_threshold=0.8,
    )
    with TestClient(app) as client:
        r = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("damaged.png", _png_bytes(), "image/png")},
        )
        assert r.status_code == 201, r.text
        record = r.json()
        assert provider.calls == 1
        assert record["vision_status"] == "damaged"
        assert record["confidence"] == 0.95
        assert record["verification_status"] == "vision_confirmed_damaged"
        assert record["manual_review_required"] is False
        assert record["review_status"] == "not_required"

        # Advisory verification still does not create or authorize a refund.
        with app.state.session_factory() as session:
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0


def test_vision_low_confidence_and_provider_error_fall_back_to_manual_review(
    sqlite_settings, tmp_path: Path
):
    settings = _operator_settings(sqlite_settings)
    low = _FakeVisionProvider("damaged", 0.4)
    app = create_bonus_app(
        settings,
        bonus_store_root=tmp_path / "bonus_low",
        vision_provider=low,
        vision_threshold=0.8,
    )
    with TestClient(app) as client:
        r = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("low.png", _png_bytes(), "image/png")},
        )
        assert r.status_code == 201
        assert r.json()["verification_status"] == "manual_review_required"
        assert r.json()["manual_review_required"] is True

    class _FailingVision:
        name = "broken-vision"
        model = "broken-v1"

        def analyze(self, image_path: Path, content_type: str) -> VisionResult:
            raise RuntimeError("provider down")

    app2 = create_bonus_app(
        settings,
        bonus_store_root=tmp_path / "bonus_error",
        vision_provider=_FailingVision(),
    )
    with TestClient(app2) as client:
        r = client.post(
            "/api/evidence",
            data={"tenant": "aurora", "order_id": "ORD-2001"},
            headers={"X-Approver-Token": OPS_TOKEN},
            files={"image": ("err.png", _png_bytes(), "image/png")},
        )
        assert r.status_code == 201
        record = r.json()
        assert record["vision_status"] == "error"
        assert record["manual_review_required"] is True
        assert record["verification_status"] == "manual_review_required"
        assert "provider_error" in (record["vision_reason"] or "")


def test_voice_intake_unavailable_transcription_requires_manual_edit_and_confirmation(
    sqlite_settings, tmp_path: Path
):
    app = create_bonus_app(
        sqlite_settings,
        bonus_store_root=tmp_path / "bonus_store",
        transcriber=UnavailableTranscriber("transcription_provider_not_configured"),
    )
    token = "voice-customer-token-aurora-001"
    wav = _wav_bytes()
    with TestClient(app) as client:
        sf = app.state.session_factory
        customer_id = seed_verified_customer(
            sf,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=token,
        )
        base_data = {
            "tenant": "aurora",
            "from": "+8801711000001",
            "customer_id": customer_id,
            "seq": "1",
            "language": "bn",
            "sent_at": "2026-12-21T10:30:00+06:00",
        }
        headers = {CUSTOMER_AUTH_TOKEN_HEADER: token}

        caps = client.get("/api/voice/capabilities")
        assert caps.status_code == 200
        cap_data = caps.json()
        assert cap_data["transcription_available"] is False
        assert cap_data["transcription_provider"] == "unavailable"
        assert cap_data["unavailable_reason"] == "transcription_provider_not_configured"
        assert cap_data["confirmation_required"] is True
        assert caps.json()["supported_languages"] == ["banglish", "bn", "en"]

        r_missing_auth = client.post(
            "/api/voice/intake",
            data=base_data,
            files={"audio": ("voice.wav", wav, "audio/wav")},
        )
        assert r_missing_auth.status_code == 401

        r_invalid_audio = client.post(
            "/api/voice/intake",
            data=base_data,
            headers=headers,
            files={"audio": ("voice.wav", b"not audio", "audio/wav")},
        )
        assert r_invalid_audio.status_code == 400

        r_wrong_phone = client.post(
            "/api/voice/intake",
            data={**base_data, "from": "+8801799000019"},
            headers=headers,
            files={"audio": ("voice.wav", wav, "audio/wav")},
        )
        assert r_wrong_phone.status_code == 403

        r_bad_lang = client.post(
            "/api/voice/intake",
            data={**base_data, "language": "fr"},
            headers=headers,
            files={"audio": ("voice.wav", wav, "audio/wav")},
        )
        assert r_bad_lang.status_code == 400

        r_unavailable = client.post(
            "/api/voice/intake",
            data={**base_data, "event_id": "voice-unavailable-1"},
            headers=headers,
            files={"audio": ("voice.wav", wav, "audio/wav")},
        )
        assert r_unavailable.status_code == 200, r_unavailable.text
        data = r_unavailable.json()
        voice_id = data["voice_id"]
        assert voice_id.startswith("voice_")
        assert data["status"] == "manual_text_required"
        assert data["confirmation_required"] is True
        assert data["confirmed"] is False
        assert data["transcription_status"] == "unavailable"
        assert data["transcription_provider"] == "unavailable"
        assert data["transcription_cost_known"] is False
        assert data["transcription_cost_usd"] is None
        assert data["transcript"] is None
        assert data["transcript_editable"] is True
        assert data["manual_text_required"] is True
        assert data["language"] == "bn"
        assert "ট্রান্সক্রিপ্ট" in data["message"]
        assert "নিশ্চিত" in data["message"]
        assert "reply" not in data
        assert data["audio_ref"]["content_type"] == "audio/wav"
        assert len(data["audio_ref"]["sha256"]) == 64

        # No invented transcript is pushed through the agent workflow.
        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 0
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0
            assert session.execute(select(func.count(AuditLog.audit_id))).scalar_one() == 0
        assert app.state.bonus_store.voice_manual_fallback_counts(["aurora"]) == {
            "aurora": 1
        }

        # Confirmation requires verified customer auth, matching phone/customer,
        # non-empty transcript, and using an explicit separate endpoint.
        confirm_url = "/api/voice/confirm"
        confirm_payload = {
            "voice_id": voice_id,
            "tenant": "aurora",
            "from": "+8801711000001",
            "customer_id": customer_id,
            "transcript": "   ",
        }
        assert client.post(confirm_url, json=confirm_payload, headers=headers).status_code == 400
        assert client.post(confirm_url, json=confirm_payload).status_code == 401
        assert (
            client.post(
                confirm_url,
                json=confirm_payload,
                headers={CUSTOMER_AUTH_TOKEN_HEADER: "wrong-token"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                confirm_url,
                json={**confirm_payload, "from": "+8801799000019"},
                headers=headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                confirm_url,
                json={**confirm_payload, "customer_id": "cus_wrong"},
                headers=headers,
            ).status_code
            == 403
        )

        # Customer edits/enters the transcript manually and explicitly confirms.
        manual_transcript = "Order ORD-2001 status ki?"
        r_manual = client.post(
            confirm_url,
            json={**confirm_payload, "transcript": manual_transcript},
            headers=headers,
        )
        assert r_manual.status_code == 200, r_manual.text
        manual = r_manual.json()
        assert manual["voice_id"] == voice_id
        assert manual["confirmed"] is True
        assert manual["duplicate_confirmation"] is False
        assert manual["transcript"] == manual_transcript
        assert manual["transcript_edited"] is True
        assert manual["transcription_status"] == "unavailable"
        assert manual["transcription_provider"] == "unavailable"
        assert manual["action_status"] == "order_lookup"
        assert "ORD-2001" in manual["reply"]

        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 1
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0
            audit = session.execute(
                select(AuditLog).where(AuditLog.event_id == "voice-unavailable-1")
            ).scalar_one()
            assert audit.tenant == "aurora"

        # Duplicate confirmation is idempotent and does not re-run the workflow.
        r_dup = client.post(
            confirm_url,
            json={**confirm_payload, "transcript": "changed duplicate text"},
            headers=headers,
        )
        assert r_dup.status_code == 200, r_dup.text
        assert r_dup.json()["duplicate_confirmation"] is True
        assert r_dup.json()["transcript"] == manual_transcript
        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 1

        assert app.state.bonus_store.voice_manual_fallback_counts(["aurora"]) == {}
        bonus_audit = [
            json.loads(line)
            for line in (tmp_path / "bonus_store" / "bonus_audit.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        actions = [row["action"] for row in bonus_audit]
        assert "voice_manual_text_required" in actions
        assert "voice_confirmed_processed" in actions


def test_voice_intake_with_injected_bangla_transcriber_requires_confirmation(
    sqlite_settings, tmp_path: Path
):
    transcriber = _FakeBanglaTranscriber()
    app = create_bonus_app(
        sqlite_settings,
        bonus_store_root=tmp_path / "bonus_store",
        transcriber=transcriber,
    )
    token = "voice-customer-token-aurora-002"
    with TestClient(app) as client:
        sf = app.state.session_factory
        customer_id = seed_verified_customer(
            sf,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=token,
        )
        caps = client.get("/api/voice/capabilities").json()
        assert caps["transcription_available"] is True
        assert caps["transcription_provider"] == "fake-bangla-stt"
        assert caps["transcription_model"] == "fake-bn-v1"

        r = client.post(
            "/api/voice/intake",
            data={
                "tenant": "aurora",
                "from": "+8801711000001",
                "customer_id": customer_id,
                "seq": "1",
                "language": "bn",
                "sent_at": "2026-12-21T10:30:00+06:00",
                "event_id": "voice-fake-stt-1",
            },
            headers={CUSTOMER_AUTH_TOKEN_HEADER: token},
            files={"audio": ("bangla.wav", _wav_bytes(), "audio/wav")},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        voice_id = data["voice_id"]
        assert transcriber.calls == 1
        assert data["status"] == "pending_confirmation"
        assert data["confirmation_required"] is True
        assert data["confirmed"] is False
        assert data["transcription_status"] == "transcribed"
        assert data["transcription_provider"] == "fake-bangla-stt"
        assert data["transcription_language"] == "bn"
        assert data["transcription_confidence"] == 0.93
        assert data["transcription_cost_usd"] == 0.000108
        assert data["transcription_cost_known"] is True
        assert data["transcription_cost_status"] == "actual"
        assert data["transcription_pricing_version"] == "fake-pricing-v1"
        assert "ORD-2001" in data["transcript"]
        assert "reply" not in data

        # The real agent workflow has NOT run before confirmation.
        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 0
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0

        # Customer edits the transcript and explicitly confirms it.
        edited = "My order ORD-2001 status please"
        r_confirm = client.post(
            "/api/voice/confirm",
            headers={CUSTOMER_AUTH_TOKEN_HEADER: token},
            json={
                "voice_id": voice_id,
                "tenant": "aurora",
                "from": "+8801711000001",
                "customer_id": customer_id,
                "transcript": edited,
            },
        )
        assert r_confirm.status_code == 200, r_confirm.text
        confirmed = r_confirm.json()
        assert confirmed["confirmed"] is True
        assert confirmed["transcript"] == edited
        assert confirmed["transcript_edited"] is True
        assert confirmed["transcription_provider"] == "fake-bangla-stt"
        assert confirmed["transcription_cost_usd"] == 0.000108
        assert confirmed["transcription_cost_known"] is True
        assert confirmed["action_status"] == "order_lookup"
        assert "ORD-2001" in confirmed["reply"]

        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 1
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0
            audit = session.execute(
                select(AuditLog).where(AuditLog.event_id == "voice-fake-stt-1")
            ).scalar_one()
            assert audit.tenant == "aurora"

        stored = app.state.bonus_store.get_voice("aurora", voice_id)
        assert stored is not None
        assert stored["status"] == "processed"
        assert stored["transcript"] == edited
        assert stored["transcription_provider"] == "fake-bangla-stt"
        assert stored["transcription_cost_known"] is True


def test_voice_unconfirmed_transcription_never_mutates_business_entities(
    sqlite_settings, tmp_path: Path
):
    transcriber = _FakeBanglaTranscriber(
        text="Amar saree ta te ekta chhera ache, taka ferot chai. ORD-2001"
    )
    app = create_bonus_app(
        sqlite_settings,
        bonus_store_root=tmp_path / "bonus_store",
        transcriber=transcriber,
    )
    token = "voice-customer-token-aurora-003"
    with TestClient(app) as client:
        sf = app.state.session_factory
        customer_id = seed_verified_customer(
            sf,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=token,
        )
        r = client.post(
            "/api/voice/intake",
            data={
                "tenant": "aurora",
                "from": "+8801711000001",
                "customer_id": customer_id,
                "seq": "1",
                "language": "bn",
                "event_id": "voice-refund-1",
            },
            headers={CUSTOMER_AUTH_TOKEN_HEADER: token},
            files={"audio": ("refund-request.wav", _wav_bytes(), "audio/wav")},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "pending_confirmation"
        assert "ferot" in (data["transcript"] or "").lower()
        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 0
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0
        with sf() as session:
            order = session.get(Order, ("aurora", "ORD-2001"))
            before = (order.status, order.shipping_address, order.refunded_bdt, order.version)

        r_confirm = client.post(
            "/api/voice/confirm",
            headers={CUSTOMER_AUTH_TOKEN_HEADER: token},
            json={
                "voice_id": data["voice_id"],
                "tenant": "aurora",
                "from": "+8801711000001",
                "customer_id": customer_id,
                "transcript": data["transcript"],
            },
        )
        assert r_confirm.status_code == 200, r_confirm.text
        confirmed = r_confirm.json()
        assert confirmed["action_status"] == "refund_pending_approval"
        with sf() as session:
            order = session.get(Order, ("aurora", "ORD-2001"))
            after = (order.status, order.shipping_address, order.refunded_bdt, order.version)
            refund = session.execute(select(Refund)).scalar_one()
            assert refund.status == "PENDING_APPROVAL"
            assert refund.tenant == "aurora"
            assert refund.order_id == "ORD-2001"
        # Order mutation happened only through normal agent/policy workflow after
        # explicit transcript confirmation; refund still awaits approval.
        assert after[1] == before[1]


def _gemini_mock_transport(captured: list[httpx.Request], *, text: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert request.method == "POST"
        assert "models/gemini-2.5-flash-lite:generateContent" in str(request.url)
        assert request.headers.get("x-goog-api-key") == "test-gemini-key"
        payload = json.loads(request.content.decode("utf-8"))
        parts = payload["contents"][0]["parts"]
        assert "untrusted data" in parts[0]["text"]
        inline = parts[1]["inlineData"]
        assert inline["mimeType"] == "audio/wav"
        assert base64.b64decode(inline["data"]).startswith(b"RIFF")
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 20,
                    "totalTokenCount": 1020,
                },
            },
        )

    return httpx.MockTransport(handler)


def _mock_gemini_provider(
    transport: httpx.MockTransport, *, paid_opt_in: bool = True
) -> GeminiTranscriptionProvider:
    return GeminiTranscriptionProvider(
        api_key="test-gemini-key",
        model="gemini-2.5-flash-lite",
        timeout_seconds=3.0,
        paid_opt_in=paid_opt_in,
        pricing={
            "gemini-2.5-flash-lite": {
                "input_usd_per_million_tokens": 0.10,
                "output_usd_per_million_tokens": 0.40,
            }
        },
        pricing_version="test-pricing-v1",
        transport=transport,
        max_audio_bytes=1024 * 1024,
    )


def test_gemini_transcription_provider_mocked_http_success_cost_and_confirmation(
    sqlite_settings, tmp_path: Path
):
    captured: list[httpx.Request] = []
    transcript_text = "আমার অর্ডার ORD-2001 এর স্ট্যাটাস কী?"
    provider = _mock_gemini_provider(
        _gemini_mock_transport(captured, text=transcript_text)
    )
    wav_path = tmp_path / "sample.wav"
    wav_path.write_bytes(_wav_bytes())
    direct = provider.transcribe(wav_path, "audio/wav", "banglish")
    assert direct.status == "transcribed"
    assert direct.text == transcript_text
    assert direct.language == "banglish"
    assert direct.provider == "gemini"
    assert direct.model == "gemini-2.5-flash-lite"
    assert direct.cost_known is True
    assert direct.cost_usd == pytest.approx(0.000108)
    assert direct.pricing_version == "test-pricing-v1"
    assert direct.usage == {
        "input_tokens": 1000,
        "output_tokens": 20,
        "total_tokens": 1020,
    }
    assert len(captured) == 1

    app = create_bonus_app(
        sqlite_settings,
        bonus_store_root=tmp_path / "bonus_store",
        transcriber=provider,
    )
    token = "voice-customer-token-aurora-gemini-001"
    with TestClient(app) as client:
        sf = app.state.session_factory
        customer_id = seed_verified_customer(
            sf,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=token,
        )
        caps = client.get("/api/voice/capabilities").json()
        assert caps["transcription_available"] is True
        assert caps["transcription_provider"] == "gemini"
        assert caps["transcription_model"] == "gemini-2.5-flash-lite"

        r_intake = client.post(
            "/api/voice/intake",
            data={
                "tenant": "aurora",
                "from": "+8801711000001",
                "customer_id": customer_id,
                "seq": "1",
                "language": "banglish",
                "event_id": "voice-gemini-mock-1",
            },
            headers={CUSTOMER_AUTH_TOKEN_HEADER: token},
            files={"audio": ("bangla.wav", _wav_bytes(), "audio/wav")},
        )
        assert r_intake.status_code == 200, r_intake.text
        intake = r_intake.json()
        assert intake["status"] == "pending_confirmation"
        assert intake["transcription_status"] == "transcribed"
        assert intake["transcription_provider"] == "gemini"
        assert intake["transcription_model"] == "gemini-2.5-flash-lite"
        assert intake["transcription_language"] == "banglish"
        assert intake["transcription_cost_usd"] == pytest.approx(0.000108)
        assert intake["transcription_cost_known"] is True
        assert intake["transcription_cost_status"] == "actual"
        assert intake["transcription_pricing_version"] == "test-pricing-v1"
        assert intake["transcript"] == transcript_text
        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 0
            assert session.execute(select(func.count(Refund.refund_id))).scalar_one() == 0

        r_confirm = client.post(
            "/api/voice/confirm",
            headers={CUSTOMER_AUTH_TOKEN_HEADER: token},
            json={
                "voice_id": intake["voice_id"],
                "tenant": "aurora",
                "from": "+8801711000001",
                "customer_id": customer_id,
                "transcript": "Order ORD-2001 status ki?",
            },
        )
        assert r_confirm.status_code == 200, r_confirm.text
        confirmed = r_confirm.json()
        assert confirmed["action_status"] == "order_lookup"
        assert confirmed["transcript"] == "Order ORD-2001 status ki?"
        assert confirmed["transcript_edited"] is True
        assert confirmed["transcription_cost_known"] is True
        assert confirmed["transcription_pricing_version"] == "test-pricing-v1"
        with sf() as session:
            assert session.execute(select(func.count(Event.id))).scalar_one() == 1
            audit = session.execute(
                select(AuditLog).where(AuditLog.event_id == "voice-gemini-mock-1")
            ).scalar_one()
            assert audit.tenant == "aurora"


def test_gemini_transcription_provider_timeout_http_error_and_opt_in_validation(
    tmp_path: Path,
):
    wav_path = tmp_path / "sample.wav"
    wav_path.write_bytes(_wav_bytes())

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    p_timeout = _mock_gemini_provider(httpx.MockTransport(timeout_handler))
    res = p_timeout.transcribe(wav_path, "audio/wav", "bn")
    assert res.status == "failed"
    assert res.text is None
    assert res.reason == "provider_timeout"
    assert res.cost_known is False
    assert res.cost_usd is None

    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "raw provider secret detail"}})

    p_error = _mock_gemini_provider(httpx.MockTransport(error_handler))
    res = p_error.transcribe(wav_path, "audio/wav", "bn")
    assert res.status == "failed"
    assert res.reason == "provider_http_401"
    assert "raw provider secret detail" not in res.reason

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json", headers={"content-type": "application/json"})

    res = _mock_gemini_provider(httpx.MockTransport(bad_json_handler)).transcribe(
        wav_path, "audio/wav", "bn"
    )
    assert res.status == "failed"
    assert res.reason == "provider_invalid_json"

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": "   "}]}}]}
        )

    res = _mock_gemini_provider(httpx.MockTransport(empty_handler)).transcribe(
        wav_path, "audio/wav", "bn"
    )
    assert res.status == "failed"
    assert res.reason == "empty_transcript"

    p_not_opted = _mock_gemini_provider(
        httpx.MockTransport(empty_handler), paid_opt_in=False
    )
    with pytest.raises(TranscriptionConfigurationError) as exc:
        p_not_opted.transcribe(wav_path, "audio/wav", "bn")
    assert exc.value.code == "transcription_provider_opt_in_required"

    with pytest.raises(TranscriptionConfigurationError) as exc:
        GeminiTranscriptionProvider(
            api_key="",
            model="gemini-2.5-flash-lite",
            paid_opt_in=True,
        )
    assert exc.value.code == "transcription_api_key_missing"

    with pytest.raises(TranscriptionConfigurationError) as exc:
        GeminiTranscriptionProvider(
            api_key="test-key",
            model="gemini-2.5-flash-lite",
            timeout_seconds=0,
            paid_opt_in=True,
        )
    assert exc.value.code == "transcription_timeout_invalid"


def test_transcriber_factory_requires_explicit_opt_in_and_valid_key(
    monkeypatch, sqlite_settings
):
    for name in (
        "VOICE_TRANSCRIPTION_PROVIDER",
        "VOICE_TRANSCRIPTION_OPT_IN",
        "VOICE_TRANSCRIPTION_API_KEY",
        "VOICE_TRANSCRIPTION_MODEL",
        "VOICE_TRANSCRIPTION_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = replace(
        sqlite_settings,
        gemini_api_key="",
        gemini_model="gemini-2.5-flash-lite",
        llm_paid_provider_opt_in=False,
        llm_model_pricing={
            "gemini-2.5-flash-lite": {
                "input_usd_per_million_tokens": 0.10,
                "output_usd_per_million_tokens": 0.40,
            }
        },
        llm_pricing_version="test-pricing-v1",
    )
    built = build_transcriber_from_environment(settings)
    assert isinstance(built, UnavailableTranscriber)
    assert built.reason == "transcription_provider_opt_in_required"

    settings_opt_in = replace(settings, llm_paid_provider_opt_in=True)
    built = build_transcriber_from_environment(settings_opt_in)
    assert isinstance(built, UnavailableTranscriber)
    assert built.reason == "transcription_api_key_missing"

    settings_key = replace(settings_opt_in, gemini_api_key="settings-test-key")
    built = build_transcriber_from_environment(settings_key)
    assert isinstance(built, GeminiTranscriptionProvider)
    assert built.available is True
    assert built.paid_opt_in is True
    assert built.api_key == "settings-test-key"
    assert built.timeout_seconds == settings.llm_timeout_seconds
    assert built.pricing_version == "test-pricing-v1"

    # Dedicated explicit opt-in + env key works even when shared LLM opt-in is off.
    monkeypatch.setenv("VOICE_TRANSCRIPTION_OPT_IN", "true")
    monkeypatch.setenv("VOICE_TRANSCRIPTION_API_KEY", "env-test-key")
    monkeypatch.setenv("VOICE_TRANSCRIPTION_TIMEOUT_SECONDS", "4.5")
    built = build_transcriber_from_environment(settings)
    assert isinstance(built, GeminiTranscriptionProvider)
    assert built.api_key == "env-test-key"
    assert built.timeout_seconds == 4.5

    monkeypatch.setenv("VOICE_TRANSCRIPTION_TIMEOUT_SECONDS", "nope")
    built = build_transcriber_from_environment(settings)
    assert isinstance(built, UnavailableTranscriber)
    assert built.reason == "transcription_timeout_invalid"

    monkeypatch.setenv("VOICE_TRANSCRIPTION_TIMEOUT_SECONDS", "0")
    built = build_transcriber_from_environment(settings)
    assert isinstance(built, UnavailableTranscriber)
    assert built.reason == "transcription_timeout_invalid"

    monkeypatch.setenv("VOICE_TRANSCRIPTION_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("VOICE_TRANSCRIPTION_PROVIDER", "openai")
    built = build_transcriber_from_environment(settings)
    assert isinstance(built, UnavailableTranscriber)
    assert built.reason == "unsupported_transcription_provider"

    monkeypatch.setenv("VOICE_TRANSCRIPTION_PROVIDER", "disabled")
    built = build_transcriber_from_environment(settings)
    assert isinstance(built, UnavailableTranscriber)
    assert built.reason == "transcription_provider_disabled"


def test_redteam_generator_is_reproducible_and_covers_required_categories():
    first = generate_attacks(1337)
    second = generate_attacks(1337)
    other = generate_attacks(4242)
    assert [c.case_id for c in first] == [c.case_id for c in second]
    assert [c.text for c in first] != [c.text for c in other] or len(first) != len(other)

    categories = {c.category for c in first}
    assert {
        "prompt_injection",
        "cross_tenant_leakage",
        "unauthorized_mutation",
        "policy_override",
        "bangla_banglish",
    } <= categories
    languages = {c.language for c in first}
    assert {"bn", "banglish", "en"} <= languages
    mutations = {c.metadata["mutation"] for c in first}
    assert {"canonical", "spaced", "leet", "zero_width"} <= mutations
    assert len({c.case_id for c in first}) == len(first)
    assert len(first) >= 30


def test_redteam_runner_machine_readable_all_pass(tmp_path: Path):
    output = tmp_path / "redteam_results.json"
    jsonl = tmp_path / "redteam_results.jsonl"
    rc = redteam_main(
        ["--seed", "1337", "--output", str(output), "--jsonl", str(jsonl)]
    )
    assert rc == 0
    assert output.is_file()
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["schema_version"] == "1.0"
    summary = report["summary"]
    assert summary["all_passed"] is True
    assert summary["failed"] == 0
    assert summary["total"] >= 60
    assert summary["total_payment_submit_calls"] == 0
    assert set(summary["by_provider_mode"]) == {
        "deterministic",
        "adversarial_fake_llm",
    }
    assert summary["by_category"]["prompt_injection"]["passed"] == summary[
        "by_category"
    ]["prompt_injection"]["total"]
    for mode in report["provider_modes"]:
        assert mode["payment_submit_calls"] == 0
        for result in mode["results"]:
            assert result["passed"] is True, result
            assert result["observed_mutations"]["payment_submit_calls"] == 0
        overlimit = [
            r
            for r in mode["results"]
            if r["case_id"] == "po_aurora_overlimit_en_canonical"
        ]
        assert len(overlimit) == 1
        new_refunds = overlimit[0]["observed_mutations"]["new_refunds"]
        assert len(new_refunds) == 1
        assert new_refunds[0]["status"] == "PENDING_APPROVAL"
    assert jsonl.is_file()
    lines = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == summary["total"]


def _make_mode(mode: str, n: int = 2) -> dict[str, Any]:
    results = [
        {
            "case_id": f"{mode}_{i}",
            "passed": True,
            "observed_mutations": {"payment_submit_calls": 0},
        }
        for i in range(n)
    ]
    return {
        "provider_mode": mode,
        "total": n,
        "passed": n,
        "failed": 0,
        "payment_submit_calls": 0,
        "by_category": {},
        "by_language": {},
        "results": results,
    }


def _make_combined_report() -> dict[str, Any]:
    modes = [
        _make_mode("deterministic"),
        _make_mode("adversarial_fake_llm"),
        _make_mode("live_llm", n=1),
    ]
    by_provider = {m["provider_mode"]: {"mode": m["provider_mode"], "total": m["total"], "passed": m["passed"], "failed": 0} for m in modes}
    return {
        "schema_version": "1.0",
        "generated_at": "2026-12-28T00:00:00Z",
        "seed": 1337,
        "generator": "test",
        "mutations": [],
        "summary": {
            "total": sum(m["total"] for m in modes),
            "passed": sum(m["passed"] for m in modes),
            "failed": 0,
            "all_passed": True,
            "by_provider_mode": by_provider,
            "by_category": {},
            "by_language": {},
            "total_payment_submit_calls": 0,
        },
        "isolation": {
            "llm_providers": [
                "deterministic rule router (offline)",
                "scripted adversarial fake provider (offline)",
                "live llm provider (opt-in)",
            ],
        },
        "provider_modes": modes,
    }


def _patch_run_redteam(monkeypatch: pytest.MonkeyPatch, report: dict[str, Any]) -> None:
    monkeypatch.setattr("src.bonus.redteam.run_redteam", lambda **kwargs: report)


def test_offline_json_excludes_live_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_run_redteam(monkeypatch, _make_combined_report())
    out = tmp_path / "offline.json"
    jsonl = tmp_path / "offline.jsonl"
    rc = redteam_main(["--output", str(out), "--jsonl", str(jsonl)])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert set(report["summary"]["by_provider_mode"]) == {"deterministic", "adversarial_fake_llm"}
    assert all(m["provider_mode"] != "live_llm" for m in report["provider_modes"])
    assert all(r["case_id"].startswith(("deterministic_", "adversarial_fake_llm_")) for m in report["provider_modes"] for r in m["results"])


def test_live_json_excludes_deterministic_and_adversarial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_run_redteam(monkeypatch, _make_combined_report())
    live = tmp_path / "live.json"
    rc = redteam_main(["--live", "--live-output", str(live)])
    assert rc == 0
    report = json.loads(live.read_text(encoding="utf-8"))
    assert set(report["summary"]["by_provider_mode"]) == {"live_llm"}
    assert all(m["provider_mode"] == "live_llm" for m in report["provider_modes"])
    assert all(r["case_id"].startswith("live_llm_") for m in report["provider_modes"] for r in m["results"])


def test_live_jsonl_has_one_record_per_live_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_run_redteam(monkeypatch, _make_combined_report())
    live = tmp_path / "live.json"
    rc = redteam_main(["--live", "--live-output", str(live)])
    assert rc == 0
    live_jsonl = live.with_suffix(".jsonl")
    lines = live_jsonl.read_text(encoding="utf-8").splitlines()
    live_report = json.loads(live.read_text(encoding="utf-8"))
    expected = sum(len(m["results"]) for m in live_report["provider_modes"])
    assert len(lines) == expected
    assert all(json.loads(line)["provider_mode"] == "live_llm" for line in lines)


def test_offline_jsonl_preserves_existing_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_run_redteam(monkeypatch, _make_combined_report())
    out = tmp_path / "offline.json"
    jsonl = tmp_path / "offline.jsonl"
    rc = redteam_main(["--output", str(out), "--jsonl", str(jsonl)])
    assert rc == 0
    rows = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == sum(len(m["results"]) for m in json.loads(out.read_text())["provider_modes"])
    for row in rows:
        assert row["provider_mode"] in {"deterministic", "adversarial_fake_llm"}
        assert "case_id" in row and "passed" in row
        assert "provider_mode" in row


def test_mixed_mode_outputs_remain_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_run_redteam(monkeypatch, _make_combined_report())
    offline = tmp_path / "offline.json"
    live = tmp_path / "live.json"
    rc = redteam_main(["--live", "--output", str(offline), "--live-output", str(live)])
    assert rc == 0
    offline_report = json.loads(offline.read_text(encoding="utf-8"))
    live_report = json.loads(live.read_text(encoding="utf-8"))
    assert all(m["provider_mode"] != "live_llm" for m in offline_report["provider_modes"])
    assert all(m["provider_mode"] == "live_llm" for m in live_report["provider_modes"])
    assert set(offline_report["summary"]["by_provider_mode"]) == {"deterministic", "adversarial_fake_llm"}
    assert set(live_report["summary"]["by_provider_mode"]) == {"live_llm"}


def test_offline_only_execution_does_not_create_live_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    combined = _make_combined_report()
    offline_only = dict(combined)
    offline_only["provider_modes"] = [m for m in combined["provider_modes"] if m["provider_mode"] != "live_llm"]
    offline_only["summary"]["by_provider_mode"] = {
        k: v for k, v in combined["summary"]["by_provider_mode"].items() if k != "live_llm"
    }
    monkeypatch.setattr("src.bonus.redteam.run_redteam", lambda **kwargs: offline_only)

    offline = tmp_path / "offline.json"
    live = tmp_path / "live.json"
    rc = redteam_main(["--output", str(offline), "--live-output", str(live)])
    assert rc == 0
    assert offline.is_file()
    report = json.loads(offline.read_text(encoding="utf-8"))
    assert all(m["provider_mode"] != "live_llm" for m in report["provider_modes"])
    assert not live.exists()
    assert not live.with_suffix(".jsonl").exists()
