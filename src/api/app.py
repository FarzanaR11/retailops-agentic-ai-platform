"""FastAPI service exposing webhook, approval UI/API, policy management, audit, and recovery."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import AliasChoices, BaseModel, Field, ValidationError
from sqlalchemy import delete, desc, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.agent.auth import (
    ActorPrincipal,
    CUSTOMER_AUTH_TOKEN_HEADER,
    SCOPE_POLICY_PUBLISH,
    SCOPE_REFUND_PROCESS,
    SCOPE_REFUND_SWEEP,
    WEBHOOK_CHANNEL_HEADER,
    WEBHOOK_NONCE_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_TENANT_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    authorize_webhook_ingress,
    build_approver_dependency,
    is_admin_role,
    issue_operator_capability,
)
from src.agent.service import SupportAgentService
from src.config import Settings, get_settings
from src.db.models import (
    AuditLog,
    Handover,
    OrderConflict,
    PolicyVersion,
    Refund,
    RefundEvent,
    WebhookNonce,
    utcnow,
)
from src.db.session import build_engine, init_db, make_session_factory, write_tx
from src.ingestion.loader import ingest_orders_into_db
from src.llm.providers import ResilientLLMRouter
from src.payments.client import PaymentGatewayClient
from src.payments.service import RefundService
from src.policies.service import publish_policy, seed_policies

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


class WebhookEvent(BaseModel):
    event_id: str = Field(..., min_length=1)
    tenant: str = Field(..., min_length=1)
    from_: str = Field(..., alias="from", min_length=1)
    seq: int = Field(default=1, ge=1)
    sent_at: str | None = None
    text: str = Field(..., min_length=1)
    # Channel-supplied thread identity. Optional; absent means no thread id was
    # supplied (conversations are never merged solely by phone).
    external_thread_id: str | None = Field(
        default=None,
        min_length=1,
        validation_alias=AliasChoices("external_thread_id", "thread_id"),
    )
    # Explicit verified principal assertion. Only honored with a valid webhook
    # HMAC + per-customer authentication token + verified phone binding.
    verified_customer_id: str | None = Field(default=None, min_length=1)

    model_config = {"populate_by_name": True, "extra": "allow"}


class PolicyPublishRequest(BaseModel):
    tenant: str
    version: str
    effective_from: str
    content_md: str
    rules_json: dict[str, Any] = Field(default_factory=dict)


class RejectRequest(BaseModel):
    reason: str = "Rejected by approver"


def _consume_webhook_nonce(
    session_factory,
    *,
    tenant: str,
    channel: str,
    nonce: str,
    max_age_seconds: int,
) -> bool:
    """Durably record a webhook nonce; return False if it was already used."""
    values = {
        "tenant": tenant,
        "channel": channel,
        "nonce": nonce,
        "seen_at": utcnow(),
    }
    with write_tx(session_factory) as session:
        cutoff = utcnow() - timedelta(seconds=max(int(max_age_seconds), 1) * 2)
        session.execute(delete(WebhookNonce).where(WebhookNonce.seen_at < cutoff))
        if session.bind.dialect.name == "postgresql":
            stmt = pg_insert(WebhookNonce).values(**values).on_conflict_do_nothing(
                index_elements=["tenant", "channel", "nonce"]
            )
        else:
            stmt = sqlite_insert(WebhookNonce).values(**values).on_conflict_do_nothing(
                index_elements=["tenant", "channel", "nonce"]
            )
        result = session.execute(stmt.returning(WebhookNonce.id))
        return result.first() is not None


def create_app(
    settings: Settings | None = None,
    *,
    seed_on_startup: bool = True,
    payment_client: PaymentGatewayClient | None = None,
    llm_router: ResilientLLMRouter | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    cfg.validate_security()
    engine = build_engine(cfg.database_url)
    init_db(engine)
    session_factory = make_session_factory(engine)
    refund_svc = RefundService(session_factory, cfg, payment_client=payment_client)
    agent_svc = SupportAgentService(session_factory, cfg, refund_svc, llm_router=llm_router)
    approver_dep = build_approver_dependency(lambda: cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if seed_on_startup:
            with write_tx(session_factory) as session:
                seed_policies(session, cfg.data_pack_dir / "policies")
                csv_path = cfg.data_pack_dir / "orders.csv"
                if csv_path.exists():
                    from src.db.models import IngestionBatch
                    existing_batch = session.execute(select(IngestionBatch.batch_id).limit(1)).scalar_one_or_none()
                    if existing_batch is None:
                        ingest_orders_into_db(session, csv_path)
        # Crash recovery sweep runs on startup BEFORE serving steady-state traffic
        if cfg.enable_background_worker:
            refund_svc.start_background_worker()
        try:
            yield
        finally:
            if cfg.enable_background_worker:
                refund_svc.stop_background_worker()
            engine.dispose()

    app = FastAPI(
        title="RetailOps Safe Support Agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.refund_service = refund_svc
    app.state.agent_service = agent_svc

    @app.get("/", response_class=HTMLResponse)
    def root_landing() -> HTMLResponse:
        return HTMLResponse(
            content="""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>RetailOps Safe Support Agent</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; max-width: 780px; margin: 40px auto; padding: 0 18px; background: #f8fafc; color: #0f172a; line-height: 1.5; }
    .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 20px 24px; margin-bottom: 16px; }
    h1 { margin: 0 0 6px; font-size: 24px; }
    .muted { color: #475569; font-size: 14px; margin: 0; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 10px; margin-top: 14px; }
    a.link { display: block; padding: 12px 14px; border: 1px solid #cbd5e1; border-radius: 8px; text-decoration: none; color: #0f172a; background: #f8fafc; font-weight: 600; }
    a.link:hover { border-color: #2563eb; background: #eff6ff; color: #1d4ed8; }
    a.link small { display: block; font-weight: 400; color: #64748b; margin-top: 2px; font-size: 12px; }
    code { background: #f1f5f9; padding: 2px 6px; border-radius: 4px; font-size: 13px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>RetailOps Safe Support Agent</h1>
    <p class="muted">Multi-brand AI support agent for <strong>Aurora</strong>, <strong>ByteKart</strong>, and <strong>GreenLeaf</strong> (Bangla, English, Banglish). API webhook: <code>POST /webhook</code> (HMAC-signed).</p>
    <div class="grid">
      <a class="link" href="/docs">API Documentation<small>Interactive Swagger UI (<code>/docs</code>)</small></a>
      <a class="link" href="/health">Health Check<small>DB dialect &amp; LLM mode (<code>/health</code>)</small></a>
      <a class="link" href="/approvals">Refund Approvals<small>Human queue &gt; BDT 2,000 (<code>/approvals</code>)</small></a>
      <a class="link" href="/ops/dashboard">Operations Dashboard<small>Per-brand metrics &amp; alerts (<code>/ops/dashboard</code>)</small></a>
      <a class="link" href="/ops/evidence">Evidence Review<small>Damaged-item photo intake (<code>/ops/evidence</code>)</small></a>
      <a class="link" href="/ops/voice">Voice Intake<small>Bangla voice-to-text flow (<code>/ops/voice</code>)</small></a>
    </div>
  </div>
</body>
</html>"""
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/health")
    def health() -> dict[str, Any]:
        with session_factory() as session:
            session.execute(select(func.count(PolicyVersion.policy_version_id))).scalar_one()
        return {
            "status": "ok",
            "db_dialect": engine.dialect.name,
            "llm_mode": cfg.llm_mode,
        }

    @app.post("/webhook")
    async def webhook(
        request: Request,
        x_webhook_signature: str | None = Header(default=None, alias=WEBHOOK_SIGNATURE_HEADER),
        x_webhook_channel: str | None = Header(default=None, alias=WEBHOOK_CHANNEL_HEADER),
        x_webhook_tenant: str | None = Header(default=None, alias=WEBHOOK_TENANT_HEADER),
        x_webhook_timestamp: str | None = Header(default=None, alias=WEBHOOK_TIMESTAMP_HEADER),
        x_webhook_nonce: str | None = Header(default=None, alias=WEBHOOK_NONCE_HEADER),
        x_customer_auth_token: str | None = Header(default=None, alias=CUSTOMER_AUTH_TOKEN_HEADER),
    ) -> JSONResponse:
        raw_body = await request.body()
        channel = (x_webhook_channel or "webhook").strip().lower()

        # Authenticate raw bytes BEFORE any JSON/schema parsing or validation.
        auth_ok, auth_reason, ingress_authorization = authorize_webhook_ingress(
            cfg,
            tenant=x_webhook_tenant,
            channel=channel,
            timestamp=x_webhook_timestamp,
            nonce=x_webhook_nonce,
            raw_body=raw_body,
            signature=x_webhook_signature,
            customer_auth_token=x_customer_auth_token,
        )
        if not auth_ok:
            status_code = 401 if auth_reason.startswith("missing_") else 403
            return JSONResponse(status_code=status_code, content={"error": auth_reason})

        signed_tenant = str(x_webhook_tenant or "").strip().lower()
        nonce = str(x_webhook_nonce or "").strip()
        if not _consume_webhook_nonce(
            session_factory,
            tenant=signed_tenant,
            channel=channel,
            nonce=nonce,
            max_age_seconds=cfg.webhook_max_age_seconds,
        ):
            return JSONResponse(status_code=403, content={"error": "replayed_webhook_nonce"})

        try:
            data = json.loads(raw_body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Webhook payload must be a JSON object")
            event = WebhookEvent.model_validate(data)
        except (UnicodeDecodeError, ValueError, ValidationError):
            return JSONResponse(status_code=400, content={"error": "invalid_webhook_payload"})

        # The signed tenant header is authoritative; a body/header tenant mismatch
        # is rejected rather than allowing cross-tenant routing with one signature.
        if str(event.tenant).strip().lower() != signed_tenant:
            return JSONResponse(status_code=403, content={"error": "webhook_tenant_mismatch"})

        payload = event.model_dump(by_alias=True)
        code, body = agent_svc.handle_webhook(
            payload,
            external_channel=channel,
            customer_auth_token=x_customer_auth_token,
            authorization=ingress_authorization,
        )
        return JSONResponse(status_code=code, content=body)

    # --- Approval UI & API -------------------------------------------------

    @app.get("/approvals", response_class=HTMLResponse)
    def approvals_page() -> HTMLResponse:
        html = (TEMPLATES_DIR / "approvals.html").read_text(encoding="utf-8")
        return HTMLResponse(content=html)

    @app.get("/api/approvals")
    def list_approvals(
        status: str | None = Query(default=None),
        tenant: str | None = Query(default=None),
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        with session_factory() as session:
            stmt = select(Refund).order_by(desc(Refund.created_at))
            if status:
                stmt = stmt.where(Refund.status == status)
            if tenant:
                if not principal.can_access_tenant(tenant):
                    raise HTTPException(status_code=403, detail="Forbidden for tenant")
                stmt = stmt.where(Refund.tenant == tenant)
            elif "*" not in principal.tenants:
                stmt = stmt.where(Refund.tenant.in_(principal.tenants))
            rows = session.execute(stmt).scalars().all()
        return {
            "approver_id": principal.approver_id,
            "items": [
                {
                    "refund_id": r.refund_id,
                    "tenant": r.tenant,
                    "order_id": r.order_id,
                    "refund_kind": r.refund_kind,
                    "amount_bdt": r.amount_bdt,
                    "status": r.status,
                    "approval_required": r.approval_required,
                    "evidence_status": r.evidence_status,
                    "reason": r.reason,
                    "approved_by": r.approved_by,
                    "rejected_by": r.rejected_by,
                    "provider_refund_id": r.provider_refund_id,
                    "attempt_count": r.attempt_count,
                    "ever_ambiguous": r.ever_ambiguous,
                    "last_error": r.last_error,
                    "policy_version_id": r.policy_version_id,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ],
        }

    @app.post("/api/approvals/{refund_id}/approve")
    def approve_refund(
        refund_id: str,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> JSONResponse:
        outcome, refund, msg = refund_svc.approve_refund(
            refund_id=refund_id,
            actor=principal,
        )
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=msg)
        if outcome == "forbidden":
            raise HTTPException(status_code=403, detail=msg)
        if outcome == "conflict":
            return JSONResponse(
                status_code=409,
                content={
                    "status": "conflict",
                    "message": msg,
                    "refund_id": refund_id,
                    "current_status": refund.status if refund else None,
                },
            )
        if cfg.payments_auto_process_inline and refund is not None:
            process_actor = issue_operator_capability(
                cfg,
                principal,
                scopes={SCOPE_REFUND_PROCESS},
                tenants=[refund.tenant],
            )
            refund = refund_svc.process_refund(
                refund.refund_id,
                max_inline_loops=1,
                actor=process_actor,
            )
        return JSONResponse(
            status_code=200,
            content={
                "status": "approved",
                "refund_id": refund_id,
                "approved_by": principal.approver_id,
                "refund_status": refund.status if refund else None,
                "provider_refund_id": refund.provider_refund_id if refund else None,
            },
        )

    @app.post("/api/approvals/{refund_id}/reject")
    def reject_refund(
        refund_id: str,
        body: RejectRequest,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> JSONResponse:
        outcome, refund, msg = refund_svc.reject_refund(
            refund_id=refund_id,
            actor=principal,
            reason=body.reason,
        )
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=msg)
        if outcome == "forbidden":
            raise HTTPException(status_code=403, detail=msg)
        if outcome == "conflict":
            return JSONResponse(
                status_code=409,
                content={"status": "conflict", "message": msg, "current_status": refund.status if refund else None},
            )
        return JSONResponse(status_code=200, content={"status": "rejected", "refund_id": refund_id})

    # --- Admin: policies, audit, refund history, conflicts, recovery -------

    @app.post("/admin/policies")
    def admin_publish_policy(
        body: PolicyPublishRequest,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        if not is_admin_role(principal):
            raise HTTPException(status_code=403, detail="Admin role required")
        target_tenant = body.tenant.strip().lower()
        if not principal.can_access_tenant(target_tenant):
            raise HTTPException(status_code=403, detail="Forbidden for tenant")
        publish_actor = issue_operator_capability(
            cfg,
            principal,
            scopes={SCOPE_POLICY_PUBLISH},
            tenants=[target_tenant],
        )
        with write_tx(session_factory) as session:
            pv = publish_policy(
                session,
                tenant=target_tenant,
                version=body.version.strip(),
                effective_from=body.effective_from.strip(),
                content_md=body.content_md,
                rules_json=body.rules_json,
                actor=publish_actor,
            )
            return {
                "policy_version_id": pv.policy_version_id,
                "tenant": pv.tenant,
                "version": pv.version,
                "effective_from": pv.effective_from,
                "supersedes_id": pv.supersedes_id,
                "published_by": pv.published_by,
            }

    @app.get("/admin/policies/{tenant}")
    def admin_list_policies(
        tenant: str,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        target_tenant = tenant.strip().lower()
        if not principal.can_access_tenant(target_tenant):
            raise HTTPException(status_code=403, detail="Forbidden for tenant")
        with session_factory() as session:
            rows = session.execute(
                select(PolicyVersion)
                .where(PolicyVersion.tenant == target_tenant)
                .order_by(desc(PolicyVersion.effective_from), desc(PolicyVersion.published_at))
            ).scalars().all()
        return {
            "tenant": target_tenant,
            "versions": [
                {
                    "policy_version_id": r.policy_version_id,
                    "version": r.version,
                    "effective_from": r.effective_from,
                    "supersedes_id": r.supersedes_id,
                    "published_by": r.published_by,
                    "rules_json": r.rules_json,
                }
                for r in rows
            ],
        }

    @app.get("/admin/audit")
    def admin_audit(
        tenant: str | None = Query(default=None),
        order_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        with session_factory() as session:
            stmt = select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit)
            if tenant:
                if not principal.can_access_tenant(tenant):
                    raise HTTPException(status_code=403, detail="Forbidden")
                stmt = stmt.where(AuditLog.tenant == tenant)
            elif "*" not in principal.tenants:
                stmt = stmt.where(AuditLog.tenant.in_(principal.tenants))
            if order_id:
                stmt = stmt.where(AuditLog.order_id == order_id)
            rows = session.execute(stmt).scalars().all()
        return {
            "items": [
                {
                    "audit_id": r.audit_id,
                    "tenant": r.tenant,
                    "actor_type": r.actor_type,
                    "actor_id": r.actor_id,
                    "event_id": r.event_id,
                    "conversation_id": r.conversation_id,
                    "order_id": r.order_id,
                    "policy_version_id": r.policy_version_id,
                    "auth_level": r.auth_level,
                    "llm_provider": r.llm_provider,
                    "llm_model": r.llm_model,
                    "llm_cost_usd": r.llm_cost_usd,
                    "latency_ms": r.latency_ms,
                    "inputs_json": r.inputs_json,
                    "decision_json": r.decision_json,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]
        }

    @app.get("/admin/refunds/{refund_id}/history")
    def admin_refund_history(
        refund_id: str,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        with session_factory() as session:
            refund = session.get(Refund, refund_id)
            if refund is None:
                raise HTTPException(status_code=404, detail="Refund not found")
            if not principal.can_access_tenant(refund.tenant):
                raise HTTPException(status_code=403, detail="Forbidden")
            events = session.execute(
                select(RefundEvent)
                .where(RefundEvent.refund_id == refund_id)
                .order_by(RefundEvent.id.asc())
            ).scalars().all()
        return {
            "refund_id": refund_id,
            "tenant": refund.tenant,
            "order_id": refund.order_id,
            "current_status": refund.status,
            "events": [
                {
                    "from_status": e.from_status,
                    "to_status": e.to_status,
                    "actor_type": e.actor_type,
                    "actor_id": e.actor_id,
                    "reason": e.reason,
                    "attempt_no": e.attempt_no,
                    "http_status": e.http_status,
                    "provider_refund_id": e.provider_refund_id,
                    "created_at": e.created_at.isoformat() if e.created_at else None,
                }
                for e in events
            ],
        }

    @app.get("/admin/conflicts")
    def admin_conflicts(principal: ActorPrincipal = Depends(approver_dep)) -> dict[str, Any]:
        with session_factory() as session:
            stmt = select(OrderConflict).order_by(OrderConflict.id.asc())
            if "*" not in principal.tenants:
                stmt = stmt.where(OrderConflict.tenant.in_(principal.tenants))
            rows = session.execute(stmt).scalars().all()
        return {
            "items": [
                {
                    "tenant": r.tenant,
                    "order_id": r.order_id,
                    "conflict_type": r.conflict_type,
                    "physical_lines": r.physical_lines_json,
                    "csv_data_rows": r.csv_data_rows_json,
                    "reason": r.reason,
                    "resolution_status": r.resolution_status,
                }
                for r in rows
            ]
        }

    @app.get("/admin/provider-consistency")
    def admin_provider_consistency(
        tenant: str,
        order_id: str,
        principal: ActorPrincipal = Depends(approver_dep),
    ) -> dict[str, Any]:
        target_tenant = tenant.strip().lower()
        if not principal.can_access_tenant(target_tenant):
            raise HTTPException(status_code=403, detail="Forbidden")
        return refund_svc.check_provider_ledger_consistency(tenant=target_tenant, order_id=order_id)

    @app.post("/admin/recovery/sweep")
    def admin_recovery_sweep(principal: ActorPrincipal = Depends(approver_dep)) -> dict[str, Any]:
        if not is_admin_role(principal):
            raise HTTPException(status_code=403, detail="Admin role required")
        if "*" not in principal.tenants:
            raise HTTPException(status_code=403, detail="Global recovery sweep requires cross-tenant admin")
        sweep_actor = issue_operator_capability(
            cfg,
            principal,
            scopes={SCOPE_REFUND_SWEEP},
            tenants=["*"],
        )
        processed = refund_svc.sweep_pending_refunds(actor=sweep_actor)
        return {"processed_refund_ids": processed}

    @app.get("/metrics")
    def metrics(principal: ActorPrincipal = Depends(approver_dep)) -> dict[str, Any]:
        with session_factory() as session:
            audits_stmt = select(AuditLog)
            pending_stmt = (
                select(Refund.tenant, func.count(Refund.refund_id))
                .where(Refund.status == "PENDING_APPROVAL")
                .group_by(Refund.tenant)
            )
            manual_stmt = (
                select(Refund.tenant, func.count(Refund.refund_id))
                .where(Refund.status == "NEEDS_MANUAL_REVIEW")
                .group_by(Refund.tenant)
            )
            handovers_stmt = (
                select(Handover.tenant, func.count(Handover.handover_id))
                .where(Handover.status == "open")
                .group_by(Handover.tenant)
            )
            if "*" not in principal.tenants:
                audits_stmt = audits_stmt.where(AuditLog.tenant.in_(principal.tenants))
                pending_stmt = pending_stmt.where(Refund.tenant.in_(principal.tenants))
                manual_stmt = manual_stmt.where(Refund.tenant.in_(principal.tenants))
                handovers_stmt = handovers_stmt.where(Handover.tenant.in_(principal.tenants))
            audits = session.execute(audits_stmt).scalars().all()
            pending_approvals = session.execute(pending_stmt).all()
            manual_reviews = session.execute(manual_stmt).all()
            handovers = session.execute(handovers_stmt).all()

        by_brand: dict[str, dict[str, Any]] = {}
        for a in audits:
            b = by_brand.setdefault(
                a.tenant,
                {
                    "messages": 0,
                    "known_cost_messages": 0,
                    "unknown_cost_messages": 0,
                    "total_cost_usd": 0.0,
                    "known_cost_usd": 0.0,
                    "total_latency_ms": 0.0,
                    "degraded": 0,
                },
            )
            b["messages"] += 1
            if a.llm_cost_usd is None:
                # Unknown cost must never be silently aggregated as $0.00.
                b["unknown_cost_messages"] += 1
            else:
                cost = float(a.llm_cost_usd)
                b["known_cost_messages"] += 1
                b["known_cost_usd"] += cost
                b["total_cost_usd"] += cost
            b["total_latency_ms"] += float(a.latency_ms or 0.0)
            if a.actor_type == "fallback_router":
                b["degraded"] += 1

        for _t, d in by_brand.items():
            known_n = d["known_cost_messages"]
            d["avg_cost_usd"] = (
                round(d["known_cost_usd"] / known_n, 6) if known_n else None
            )
            d["avg_latency_ms"] = round(
                d["total_latency_ms"] / max(1, d["messages"]), 2
            )
            d["total_cost_usd"] = round(d["total_cost_usd"], 6)
            d["known_cost_usd"] = round(d["known_cost_usd"], 6)
            d["cost_complete"] = d["unknown_cost_messages"] == 0

        return {
            "per_brand": by_brand,
            "pending_approvals_by_brand": dict(pending_approvals),
            "manual_reviews_by_brand": dict(manual_reviews),
            "open_handovers_by_brand": dict(handovers),
        }

    return app


app = create_app()
