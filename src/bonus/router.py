"""Bonus API and operator UI routes.

This module is additive and is mounted through ``src.bonus.app``. It does not
modify the shared application routes, auth primitives, service, or database
schema. External vision/transcription providers are optional injected
interfaces; the default implementations explicitly report unavailability.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.agent.auth import (
    CUSTOMER_AUTH_TOKEN_HEADER,
    ActorPrincipal,
    VerifiedCustomerActor,
    authorize_webhook_ingress,
    build_approver_dependency,
    compute_webhook_signature,
    verify_approver_token,
    verify_verified_customer_actor,
)
from src.config import Settings
from src.db.models import CustomerContactAttribute, Order, Refund
from src.ingestion.loader import normalize_bd_phone
from src.bonus.dashboard import build_dashboard
from src.bonus.media import (
    MediaTooLargeError,
    MediaValidationError,
    validate_audio_upload,
    validate_image_upload,
)
from src.bonus.storage import BonusStore
from src.bonus.transcription import Transcriber, TranscriptionResult, UnavailableTranscriber
from src.bonus.vision import UnavailableVisionProvider, VisionProvider, VisionResult


TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_ALLOWED_LANGUAGES = {"bn", "banglish", "en"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _msg(lang: str, en: str, bn: str, banglish: str) -> str:
    if lang == "bn":
        return bn
    if lang == "banglish":
        return banglish
    return en


def _safe_reason(exc: Exception) -> str:
    return f"provider_error:{type(exc).__name__}"


def _run_vision(provider: VisionProvider, image_path: Path, content_type: str) -> VisionResult:
    try:
        result = provider.analyze(image_path, content_type)
    except Exception as exc:  # provider failure must become manual review, never approval
        return VisionResult(
            status="error",
            confidence=None,
            provider=str(getattr(provider, "name", "unknown")),
            model=getattr(provider, "model", None),
            reason=_safe_reason(exc),
        )
    if not isinstance(result, VisionResult):
        return VisionResult(
            status="error",
            confidence=None,
            provider=str(getattr(provider, "name", "unknown")),
            model=getattr(provider, "model", None),
            reason="invalid_provider_result",
        )
    return result


class EvidenceReviewRequest(BaseModel):
    decision: Literal["accepted", "rejected"]
    reason: str = Field(min_length=1, max_length=500)


def create_bonus_router(
    *,
    settings: Settings,
    session_factory,
    agent_svc,
    store: BonusStore,
    vision_provider: VisionProvider | None = None,
    transcriber: Transcriber | None = None,
    vision_threshold: float = 0.8,
    max_image_bytes: int = 5 * 1024 * 1024,
    max_audio_bytes: int = 10 * 1024 * 1024,
) -> APIRouter:
    router = APIRouter()
    approver_dep = build_approver_dependency(lambda: settings)
    vision = vision_provider or UnavailableVisionProvider()
    stt = transcriber or UnavailableTranscriber()
    if not 0.0 <= float(vision_threshold) <= 1.0:
        raise ValueError("vision_threshold must be between 0 and 1")

    def _require_operator_tenant(principal: ActorPrincipal, tenant: str) -> str:
        normalized = str(tenant or "").strip().lower()
        if not normalized:
            raise HTTPException(status_code=400, detail="tenant is required")
        if not principal.can_access_tenant(normalized):
            raise HTTPException(status_code=403, detail="Forbidden for tenant")
        return normalized

    def _scope_tenants(principal: ActorPrincipal) -> tuple[str, ...] | None:
        return None if "*" in principal.tenants else tuple(principal.tenants)

    def _verify_customer_or_operator(
        *,
        tenant: str,
        order_id: str,
        customer_id: str | None,
        x_approver_token: str | None,
        authorization: str | None,
        x_customer_auth_token: str | None,
    ) -> tuple[str, str, str | None, ActorPrincipal | None]:
        tenant_n = str(tenant or "").strip().lower()
        if not tenant_n:
            raise HTTPException(status_code=400, detail="tenant is required")
        if x_approver_token or authorization:
            principal = verify_approver_token(
                settings, authorization=authorization, x_approver_token=x_approver_token
            )
            if not principal.can_access_tenant(tenant_n):
                raise HTTPException(status_code=403, detail="Forbidden for tenant")
            with session_factory() as session:
                if session.get(Order, (tenant_n, order_id)) is None:
                    raise HTTPException(status_code=404, detail="Order not found")
            return "operator", principal.approver_id, None, principal

        token = str(x_customer_auth_token or "").strip()
        if not token:
            raise HTTPException(status_code=401, detail="Missing approver or customer credentials")
        customer = str(customer_id or "").strip()
        if not customer:
            raise HTTPException(status_code=403, detail="verified_customer_id is required")
        with session_factory() as session:
            actor = VerifiedCustomerActor(tenant=tenant_n, customer_id=customer, auth_token=token)
            ok, _reason = verify_verified_customer_actor(session, actor)
            if not ok:
                raise HTTPException(status_code=403, detail="Invalid verified customer credentials")
            order = session.get(Order, (tenant_n, order_id))
            if order is None or order.customer_id != customer:
                raise HTTPException(status_code=404, detail="Order not found for customer")
        return "customer", customer, customer, None

    def _verify_customer_for_voice(
        *,
        tenant: str,
        customer_id: str,
        token: str,
        sender_phone: str,
    ) -> tuple[str, str]:
        tenant_n = str(tenant or "").strip().lower()
        customer = str(customer_id or "").strip()
        raw_token = str(token or "").strip()
        if not raw_token:
            raise HTTPException(status_code=401, detail="Missing customer authentication token")
        if not tenant_n or not customer:
            raise HTTPException(status_code=403, detail="tenant and customer_id are required")
        with session_factory() as session:
            actor = VerifiedCustomerActor(tenant=tenant_n, customer_id=customer, auth_token=raw_token)
            ok, _reason = verify_verified_customer_actor(session, actor)
            if not ok:
                raise HTTPException(status_code=403, detail="Invalid verified customer credentials")
            normalized, _, phone_err = normalize_bd_phone(sender_phone)
            if phone_err or not normalized:
                raise HTTPException(status_code=400, detail="invalid sender phone")
            contact = session.execute(
                select(CustomerContactAttribute).where(
                    CustomerContactAttribute.tenant == tenant_n,
                    CustomerContactAttribute.customer_id == customer,
                    CustomerContactAttribute.attr_type == "phone",
                    CustomerContactAttribute.is_verified.is_(True),
                    CustomerContactAttribute.normalized_value == normalized,
                )
            ).scalar_one_or_none()
            if contact is None:
                raise HTTPException(status_code=403, detail="Verified phone does not match customer")
        return tenant_n, customer

    def _mint_authorization(payload: dict[str, Any], tenant: str, customer_token: str):
        raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        channel = "webhook"
        secret = settings.webhook_secret_for(tenant, channel)
        if not secret:
            raise HTTPException(status_code=503, detail="Webhook signing secret not configured")
        timestamp = str(int(time.time()))
        nonce = secrets.token_urlsafe(18)
        signature = compute_webhook_signature(
            secret,
            raw_body,
            tenant=tenant,
            channel=channel,
            timestamp=timestamp,
            nonce=nonce,
            customer_auth_token=customer_token,
        )
        ok, reason, authorization = authorize_webhook_ingress(
            settings,
            tenant=tenant,
            channel=channel,
            timestamp=timestamp,
            nonce=nonce,
            raw_body=raw_body,
            signature=signature,
            customer_auth_token=customer_token,
        )
        if not ok or authorization is None:
            raise HTTPException(status_code=403, detail=f"Unable to mint event authorization: {reason}")
        return authorization

    # --- Operator dashboard API and UI -----------------------------------

    @router.get("/api/ops/dashboard")
    def ops_dashboard(
        tenant: str | None = Query(default=None),
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        try:
            return build_dashboard(
                session_factory,
                settings=settings,
                store=store,
                principal_tenants=principal.tenants,
                requested_tenant=tenant,
            )
        except PermissionError:
            raise HTTPException(status_code=403, detail="Forbidden for tenant")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/ops/dashboard", response_class=HTMLResponse)
    def ops_dashboard_page() -> HTMLResponse:
        return HTMLResponse((TEMPLATES_DIR / "ops_dashboard.html").read_text(encoding="utf-8"))

    # --- Evidence upload, vision, and manual review ----------------------

    @router.post("/api/evidence", status_code=201)
    async def upload_evidence(
        image: UploadFile = File(...),
        tenant: str = Form(...),
        order_id: str = Form(...),
        refund_id: str | None = Form(default=None),
        event_id: str | None = Form(default=None),
        customer_id: str | None = Form(default=None),
        x_approver_token: str | None = Header(default=None, alias="X-Approver-Token"),
        authorization: str | None = Header(default=None),
        x_customer_auth_token: str | None = Header(default=None, alias=CUSTOMER_AUTH_TOKEN_HEADER),
    ) -> dict[str, Any]:
        tenant_n = str(tenant or "").strip().lower()
        order_id_n = str(order_id or "").strip()
        if not order_id_n:
            raise HTTPException(status_code=400, detail="order_id is required")
        uploader_type, uploader_id, linked_customer_id, _principal = _verify_customer_or_operator(
            tenant=tenant_n,
            order_id=order_id_n,
            customer_id=customer_id,
            x_approver_token=x_approver_token,
            authorization=authorization,
            x_customer_auth_token=x_customer_auth_token,
        )
        refund_id_n = str(refund_id or "").strip() or None
        if refund_id_n is not None:
            with session_factory() as session:
                refund_row = session.get(Refund, refund_id_n)
            if (
                refund_row is None
                or refund_row.tenant != tenant_n
                or refund_row.order_id != order_id_n
            ):
                raise HTTPException(status_code=400, detail="refund_id does not match tenant/order")
        try:
            data = await image.read(max_image_bytes + 1)
        except OSError:
            raise HTTPException(status_code=400, detail="Unable to read uploaded image")
        try:
            media = validate_image_upload(
                data,
                declared_content_type=image.content_type,
                max_bytes=max_image_bytes,
            )
        except MediaTooLargeError:
            raise HTTPException(status_code=413, detail="Image exceeds maximum size")
        except MediaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        record = store.create_evidence(
            tenant=tenant_n,
            order_id=order_id_n,
            image_bytes=data,
            extension=media.extension,
            content_type=media.content_type,
            original_filename=image.filename,
            uploader_type=uploader_type,
            uploader_id=uploader_id,
            customer_id=linked_customer_id,
            refund_id=refund_id_n,
            event_id=event_id,
        )
        image_path = store.evidence_file_path(tenant_n, record)
        result = _run_vision(vision, image_path, media.content_type)
        confidence = result.confidence
        if confidence is not None:
            try:
                confidence = max(0.0, min(1.0, float(confidence)))
            except (TypeError, ValueError):
                confidence = None

        confident_damage = (
            result.status == "damaged"
            and confidence is not None
            and confidence >= float(vision_threshold)
        )
        record.update(
            {
                "vision_status": result.status,
                "vision_provider": result.provider,
                "vision_model": result.model,
                "confidence": confidence,
                "vision_reason": result.reason,
            }
        )
        if confident_damage:
            record.update(
                {
                    "verification_status": "vision_confirmed_damaged",
                    "manual_review_required": False,
                    "review_status": "not_required",
                }
            )
        else:
            record.update(
                {
                    "verification_status": "manual_review_required",
                    "manual_review_required": True,
                    "review_status": "pending",
                }
            )
        store.update_evidence(tenant_n, record)
        store.append_audit(
            {
                "action": "evidence_uploaded",
                "tenant": tenant_n,
                "evidence_id": record["evidence_id"],
                "order_id": order_id_n,
                "uploader_type": uploader_type,
                "uploader_id": uploader_id,
                "vision_status": result.status,
                "verification_status": record["verification_status"],
                "confidence": confidence,
            }
        )
        return record

    @router.get("/api/evidence")
    def list_evidence(
        tenant: str | None = Query(default=None),
        order_id: str | None = Query(default=None),
        pending_only: bool = Query(default=False),
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        allowed = _scope_tenants(principal)
        if tenant is not None:
            tenant_n = _require_operator_tenant(principal, tenant)
            items = store.list_evidence(allowed, tenant=tenant_n, order_id=order_id)
        else:
            items = store.list_evidence(allowed, order_id=order_id)
        if pending_only:
            items = [
                r for r in items
                if r.get("manual_review_required") and r.get("review_status") == "pending"
            ]
        return {"items": items, "count": len(items)}

    @router.get("/api/evidence/{evidence_id}")
    def get_evidence(
        evidence_id: str,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        try:
            record = store.get_evidence(evidence_id, allowed_tenants=_scope_tenants(principal))
        except ValueError:
            raise HTTPException(status_code=404, detail="Evidence not found")
        if record is None:
            raise HTTPException(status_code=404, detail="Evidence not found")
        return record

    @router.get("/api/evidence/{evidence_id}/image")
    def get_evidence_image(
        evidence_id: str,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> FileResponse:
        try:
            record = store.get_evidence(evidence_id, allowed_tenants=_scope_tenants(principal))
        except ValueError:
            raise HTTPException(status_code=404, detail="Evidence not found")
        if record is None:
            raise HTTPException(status_code=404, detail="Evidence not found")
        if not principal.can_access_tenant(str(record.get("tenant", ""))):
            raise HTTPException(status_code=403, detail="Forbidden for tenant")
        try:
            path = store.evidence_file_path(str(record["tenant"]), record)
        except ValueError:
            raise HTTPException(status_code=404, detail="Evidence file not found")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Evidence file not found")
        return FileResponse(
            path,
            media_type=str(record.get("content_type") or "application/octet-stream"),
            filename=f"{record['evidence_id']}.{path.suffix.lstrip('.')}",
        )

    @router.post("/api/evidence/{evidence_id}/review")
    def review_evidence(
        evidence_id: str,
        body: EvidenceReviewRequest,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        try:
            record = store.get_evidence(evidence_id, allowed_tenants=_scope_tenants(principal))
        except ValueError:
            raise HTTPException(status_code=404, detail="Evidence not found")
        if record is None:
            raise HTTPException(status_code=404, detail="Evidence not found")
        if not principal.can_access_tenant(str(record.get("tenant", ""))):
            raise HTTPException(status_code=403, detail="Forbidden for tenant")
        if record.get("review_status") in {"accepted", "rejected"}:
            raise HTTPException(status_code=409, detail="Evidence has already been reviewed")
        record.update(
            {
                "review_status": body.decision,
                "verification_status": (
                    "manual_review_accepted" if body.decision == "accepted" else "manual_review_rejected"
                ),
                "manual_review_required": False,
                "reviewed_by": principal.approver_id,
                "reviewed_at": _now_iso(),
                "review_reason": body.reason.strip(),
            }
        )
        store.update_evidence(str(record["tenant"]), record)
        store.append_audit(
            {
                "action": "evidence_reviewed",
                "tenant": record["tenant"],
                "evidence_id": record["evidence_id"],
                "order_id": record.get("order_id"),
                "decision": body.decision,
                "reason": body.reason.strip(),
                "reviewer": principal.approver_id,
            }
        )
        return record

    @router.get("/ops/evidence", response_class=HTMLResponse)
    def ops_evidence_page() -> HTMLResponse:
        return HTMLResponse((TEMPLATES_DIR / "ops_evidence.html").read_text(encoding="utf-8"))

    @router.get("/ops/voice", response_class=HTMLResponse)
    def ops_voice_page() -> HTMLResponse:
        return HTMLResponse((TEMPLATES_DIR / "voice_intake.html").read_text(encoding="utf-8"))

    # --- Bangla voice intake with transcription-unavailable fallback -----

    @router.post("/api/voice/intake")
    async def voice_intake(
        audio: UploadFile = File(...),
        tenant: str = Form(...),
        from_phone: str = Form(..., alias="from"),
        customer_id: str = Form(...),
        seq: int = Form(default=1),
        event_id: str | None = Form(default=None),
        sent_at: str | None = Form(default=None),
        external_thread_id: str | None = Form(default=None),
        language: str = Form(default="bn"),
        manual_text: str | None = Form(default=None),
        x_customer_auth_token: str | None = Header(default=None, alias=CUSTOMER_AUTH_TOKEN_HEADER),
    ) -> Any:
        lang = str(language or "bn").strip().lower()
        if lang not in _ALLOWED_LANGUAGES:
            raise HTTPException(status_code=400, detail="language must be bn, banglish, or en")
        if int(seq) < 1:
            raise HTTPException(status_code=400, detail="seq must be >= 1")
        tenant_n, customer_n = _verify_customer_for_voice(
            tenant=tenant,
            customer_id=customer_id,
            token=str(x_customer_auth_token or ""),
            sender_phone=from_phone,
        )
        try:
            audio_bytes = await audio.read(max_audio_bytes + 1)
        except OSError:
            raise HTTPException(status_code=400, detail="Unable to read uploaded audio")
        try:
            media = validate_audio_upload(
                audio_bytes,
                declared_content_type=audio.content_type,
                max_bytes=max_audio_bytes,
            )
        except MediaTooLargeError:
            raise HTTPException(status_code=413, detail="Audio exceeds maximum size")
        except MediaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        event_id_n = str(event_id or "").strip() or f"voice_{secrets.token_hex(12)}"
        manual = str(manual_text or "").strip()
        record = store.create_voice(
            tenant=tenant_n,
            audio_bytes=audio_bytes,
            extension=media.extension,
            content_type=media.content_type,
            original_filename=audio.filename,
            uploader_id=customer_n,
            customer_id=customer_n,
            language_hint=lang,
            metadata={
                "status": "received",
                "event_id": event_id_n,
                "seq": int(seq),
                "transcription_status": "pending",
                "transcription_provider": None,
                "transcription_model": None,
                "transcription_language": None,
                "transcription_confidence": None,
                "transcription_reason": None,
                "transcript_sha256": None,
                "transcript_length": None,
                "manual_text_supplied": bool(manual),
                "agent_status_code": None,
                "agent_action_status": None,
            },
        )
        audio_path = store.voice_file_path(tenant_n, record)

        transcript_text: str | None = None
        transcription_status: str
        transcription_provider: str | None
        transcription_model: str | None
        transcription_language: str | None
        transcription_confidence: float | None
        transcription_reason: str | None

        if manual:
            transcript_text = manual[:4000]
            transcription_status = "manual_text_fallback"
            transcription_provider = "manual_text"
            transcription_model = None
            transcription_language = lang
            transcription_confidence = None
            transcription_reason = "provider_not_called_manual_text_supplied"
        else:
            try:
                result = stt.transcribe(audio_path, media.content_type, lang)
            except Exception as exc:
                result = TranscriptionResult(
                    status="failed",
                    text=None,
                    language=None,
                    provider=str(getattr(stt, "name", "unknown")),
                    model=getattr(stt, "model", None),
                    confidence=None,
                    reason=_safe_reason(exc),
                )
            if not isinstance(result, TranscriptionResult):
                result = TranscriptionResult(
                    status="failed",
                    text=None,
                    language=None,
                    provider=str(getattr(stt, "name", "unknown")),
                    model=getattr(stt, "model", None),
                    confidence=None,
                    reason="invalid_provider_result",
                )
            transcription_status = result.status
            transcription_provider = result.provider
            transcription_model = result.model
            transcription_language = result.language if result.language in _ALLOWED_LANGUAGES else lang
            transcription_confidence = result.confidence
            transcription_reason = result.reason
            if result.status == "transcribed" and isinstance(result.text, str) and result.text.strip():
                transcript_text = result.text.strip()[:4000]
            else:
                if result.status == "transcribed":
                    transcription_status = "failed"
                    transcription_reason = "empty_transcript"
                transcript_text = None

        record.update(
            {
                "transcription_status": transcription_status,
                "transcription_provider": transcription_provider,
                "transcription_model": transcription_model,
                "transcription_language": transcription_language,
                "transcription_confidence": transcription_confidence,
                "transcription_reason": transcription_reason,
            }
        )

        if transcript_text is None:
            record.update({"status": "manual_text_required"})
            store.update_voice(tenant_n, record)
            store.append_audit(
                {
                    "action": "voice_manual_text_required",
                    "tenant": tenant_n,
                    "voice_id": record["voice_id"],
                    "customer_id": customer_n,
                    "transcription_status": transcription_status,
                    "transcription_provider": transcription_provider,
                    "reason": transcription_reason,
                }
            )
            reply = _msg(
                lang,
                (
                    "Your voice message could not be transcribed right now. No automatic action was taken. "
                    "Please resend the same request as text."
                    if transcription_status == "unavailable"
                    else "Your voice message could not be transcribed. No automatic action was taken. "
                    "Please resend the same request as text."
                ),
                (
                    "আপনার ভয়েস মেসেজটি স্বয়ংক্রিয়ভাবে ট্রান্সক্রাইব করা যায়নি, তাই কোনো পদক্ষেপ নেওয়া হয়নি। "
                    "অনুগ্রহ করে একই অনুরোধটি লেখা হিসেবে পাঠান।"
                ),
                (
                    "Apnar voice message auto transcribe kora jayni, tai kono action neya hoyni. "
                    "Doya kore same request ta text hisebe pathan."
                ),
            )
            return {
                "voice_id": record["voice_id"],
                "status": "manual_text_required",
                "transcription_status": transcription_status,
                "transcription_provider": transcription_provider,
                "transcription_model": transcription_model,
                "transcription_language": transcription_language,
                "transcription_confidence": transcription_confidence,
                "transcription_reason": transcription_reason,
                "transcript": None,
                "manual_text_required": True,
                "language": lang,
                "reply": reply,
                "audio_ref": {
                    "content_type": record["content_type"],
                    "size_bytes": record["size_bytes"],
                    "sha256": record["sha256"],
                },
            }

        payload: dict[str, Any] = {
            "event_id": event_id_n,
            "tenant": tenant_n,
            "from": from_phone,
            "seq": int(seq),
            "sent_at": str(sent_at or _now_iso()),
            "text": transcript_text,
            "verified_customer_id": customer_n,
        }
        if external_thread_id:
            payload["external_thread_id"] = str(external_thread_id)
        customer_token = str(x_customer_auth_token or "")
        authorization = _mint_authorization(payload, tenant_n, customer_token)
        code, body = agent_svc.handle_webhook(
            payload,
            external_channel="webhook",
            customer_auth_token=customer_token,
            authorization=authorization,
        )
        record.update(
            {
                "status": "processed" if code == 200 else "rejected",
                "agent_status_code": int(code),
                "agent_action_status": body.get("action_status") if isinstance(body, dict) else None,
                "transcript_sha256": hashlib.sha256(transcript_text.encode("utf-8")).hexdigest(),
                "transcript_length": len(transcript_text),
            }
        )
        store.update_voice(tenant_n, record)
        store.append_audit(
            {
                "action": "voice_processed",
                "tenant": tenant_n,
                "voice_id": record["voice_id"],
                "customer_id": customer_n,
                "event_id": event_id_n,
                "transcription_status": transcription_status,
                "transcription_provider": transcription_provider,
                "agent_status_code": code,
                "agent_action_status": record["agent_action_status"],
            }
        )
        response_body = dict(body) if isinstance(body, dict) else {"reply": str(body)}
        response_body.update(
            {
                "voice_id": record["voice_id"],
                "transcription_status": transcription_status,
                "transcription_provider": transcription_provider,
                "transcription_model": transcription_model,
                "transcription_language": transcription_language,
                "transcription_confidence": transcription_confidence,
                "transcript": transcript_text,
                "audio_ref": {
                    "content_type": record["content_type"],
                    "size_bytes": record["size_bytes"],
                    "sha256": record["sha256"],
                },
            }
        )
        return JSONResponse(status_code=code, content=response_body)

    return router
