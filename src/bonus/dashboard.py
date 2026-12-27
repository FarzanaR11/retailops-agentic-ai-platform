"""Per-brand operations dashboard aggregation (read-only over existing tables)."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import and_, func, or_, select

from src.config import Settings
from src.db.models import AuditLog, Handover, Order, PolicyVersion, Refund
from src.bonus.storage import BonusStore


_FAILURE_STATUSES = {"failed", "error", "timeout", "unavailable", "provider_error", "escalated_data_quality"}
_FAILURE_PREFIXES = ("failed", "error", "timeout", "unavailable")


def _failure_status(decision_json: Any) -> str:
    if not isinstance(decision_json, dict):
        return ""
    return str(decision_json.get("action_status") or decision_json.get("status") or "").strip().lower()


def _is_failure(status: str) -> bool:
    return status in _FAILURE_STATUSES or any(status.startswith(p) for p in _FAILURE_PREFIXES)


def _effective_cost(llm_cost_usd: Any, decision_json: Any) -> float | None:
    """Resolve per-message LLM cost, honoring decision_json.incurred_cost_usd.

    If a paid attempt incurred cost before fallback and llm_cost_usd is NULL or
    a legacy 0.0 placeholder, prefer incurred_cost_usd without double-counting.
    Unverifiable paid attempts (incurred_cost_known=False) stay unknown (None).
    """
    d = decision_json if isinstance(decision_json, dict) else {}
    incurred = d.get("incurred_cost_usd")
    incurred_known = d.get("incurred_cost_known")
    incurred_provider = d.get("incurred_provider")

    if isinstance(incurred, (int, float)) and not isinstance(incurred, bool):
        incurred_val = float(incurred)
        if llm_cost_usd is None or float(llm_cost_usd) == 0.0:
            return incurred_val
    elif incurred_provider and incurred_known is False:
        if llm_cost_usd is None or float(llm_cost_usd) == 0.0:
            return None

    return None if llm_cost_usd is None else float(llm_cost_usd)


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def _known_tenant_names(settings: Settings) -> set[str]:
    names: set[str] = set()
    for key in (settings.webhook_tenant_secrets or {}):
        raw = str(key).strip().lower()
        if not raw or raw == "*":
            continue
        names.add(raw.split(":", 1)[0])
    return names


def build_dashboard(
    session_factory,
    *,
    settings: Settings,
    store: BonusStore,
    principal_tenants: Iterable[str],
    requested_tenant: str | None = None,
) -> dict[str, Any]:
    """Build dashboard data for only the tenants the caller may access."""
    principal_set = {str(t).strip().lower() for t in principal_tenants if str(t).strip()}
    wildcard = "*" in principal_set

    if requested_tenant is not None:
        requested = str(requested_tenant).strip().lower()
        if not requested:
            raise ValueError("tenant cannot be empty")
        if not wildcard and requested not in principal_set:
            raise PermissionError("tenant_forbidden")
        selected: set[str] = {requested}
        filter_tenants: tuple[str, ...] | None = (requested,)
    elif wildcard:
        selected = set()
        filter_tenants = None
    else:
        selected = set(principal_set)
        filter_tenants = tuple(sorted(principal_set))

    with session_factory() as session:
        # Only agent/message-processing audit rows count toward message volume,
        # LLM cost, latency, and failures. Payment/approval audit rows share the
        # tenant but have no LLM attribution and must not appear as zero-cost
        # or zero-latency customer messages.
        # Exclude non-LLM system rows such as stale_superseded (llm_provider="none").
        audit_stmt = select(
            AuditLog.tenant,
            AuditLog.actor_type,
            AuditLog.actor_id,
            AuditLog.llm_provider,
            AuditLog.llm_model,
            AuditLog.llm_cost_usd,
            AuditLog.latency_ms,
            AuditLog.decision_json,
            AuditLog.created_at,
        ).where(
            or_(
                AuditLog.actor_type.in_(("agent", "fallback_router", "rule_router")),
                and_(AuditLog.llm_provider.is_not(None), AuditLog.llm_provider != "none"),
                and_(AuditLog.llm_model.is_not(None), AuditLog.llm_model != "none"),
            )
        )
        if filter_tenants is not None:
            audit_stmt = audit_stmt.where(AuditLog.tenant.in_(filter_tenants))
        audit_rows = session.execute(audit_stmt).all()

        refund_stmt = select(Refund.tenant, Refund.status, func.count(Refund.refund_id)).where(
            Refund.status.in_(("PENDING_APPROVAL", "NEEDS_MANUAL_REVIEW", "FAILED_TERMINAL"))
        )
        if filter_tenants is not None:
            refund_stmt = refund_stmt.where(Refund.tenant.in_(filter_tenants))
        refund_rows = session.execute(refund_stmt.group_by(Refund.tenant, Refund.status)).all()

        handover_stmt = select(Handover.tenant, func.count(Handover.handover_id)).where(
            Handover.status == "open"
        )
        if filter_tenants is not None:
            handover_stmt = handover_stmt.where(Handover.tenant.in_(filter_tenants))
        handover_rows = session.execute(handover_stmt.group_by(Handover.tenant)).all()

        order_stmt = select(Order.tenant).distinct()
        policy_stmt = select(PolicyVersion.tenant).distinct()
        if filter_tenants is not None:
            order_stmt = order_stmt.where(Order.tenant.in_(filter_tenants))
            policy_stmt = policy_stmt.where(PolicyVersion.tenant.in_(filter_tenants))
        discovered = {
            *(r[0] for r in session.execute(order_stmt).all()),
            *(r[0] for r in session.execute(policy_stmt).all()),
            *(r[0] for r in session.execute(
                select(AuditLog.tenant).distinct().where(AuditLog.tenant.in_(filter_tenants))
                if filter_tenants is not None else select(AuditLog.tenant).distinct()
            ).all()),
        }

    discovered.discard(None)
    discovered = {str(t).strip().lower() for t in discovered if str(t).strip()}
    if filter_tenants is None:
        selected |= discovered | _known_tenant_names(settings)
    else:
        selected |= discovered & set(filter_tenants)

    pending_by_tenant: dict[str, int] = {}
    manual_by_tenant: dict[str, int] = {}
    failed_refunds_by_tenant: dict[str, int] = {}
    for tenant, status, count in refund_rows:
        tenant_n = str(tenant)
        if status == "PENDING_APPROVAL":
            pending_by_tenant[tenant_n] = int(count)
        elif status == "NEEDS_MANUAL_REVIEW":
            manual_by_tenant[tenant_n] = int(count)
        elif status == "FAILED_TERMINAL":
            failed_refunds_by_tenant[tenant_n] = int(count)
    handovers_by_tenant = {str(t): int(c) for t, c in handover_rows}

    evidence_scope = None if wildcard else tuple(sorted(principal_set))
    evidence_pending = store.pending_evidence_counts(evidence_scope)
    voice_fallbacks = store.voice_manual_fallback_counts(evidence_scope)

    if filter_tenants is not None:
        selected_set = set(filter_tenants)
        evidence_pending = {t: c for t, c in evidence_pending.items() if t in selected_set}
        voice_fallbacks = {t: c for t, c in voice_fallbacks.items() if t in selected_set}
    elif requested_tenant is not None:
        evidence_pending = {t: c for t, c in evidence_pending.items() if t == requested_tenant}
        voice_fallbacks = {t: c for t, c in voice_fallbacks.items() if t == requested_tenant}

    rows_by_tenant: dict[str, list[Any]] = {}
    for row in audit_rows:
        rows_by_tenant.setdefault(str(row.tenant), []).append(row)

    brands: dict[str, dict[str, Any]] = {}
    flat_alerts: list[dict[str, Any]] = []

    for tenant in sorted(selected):
        rows = rows_by_tenant.get(tenant, [])
        volume = len(rows)
        costs: list[float | None] = []
        latencies: list[float] = []
        message_failures = 0
        degraded = 0
        for row in rows:
            provider_norm = str(row.llm_provider or "").strip().lower()
            costs.append(_effective_cost(row.llm_cost_usd, row.decision_json))
            if provider_norm != "none":
                latencies.append(float(row.latency_ms or 0.0))
            status = _failure_status(row.decision_json)
            is_degraded = (
                str(row.actor_type or "") == "fallback_router"
                or str(row.actor_id or "").startswith("deterministic_fallback")
                or provider_norm == "deterministic_fallback"
            )
            if is_degraded:
                degraded += 1
            if is_degraded or _is_failure(status):
                message_failures += 1

        unknown_count = sum(1 for c in costs if c is None)
        known_values = [c for c in costs if c is not None]
        known_total = float(sum(known_values))
        known_zero = sum(1 for c in known_values if c == 0.0)
        known_nonzero = len(known_values) - known_zero
        if unknown_count == 0:
            cost_status = "zero" if known_total == 0.0 else "known"
        elif known_total == 0.0 and known_zero == 0:
            cost_status = "unknown"
        else:
            cost_status = "partial"

        pending_approvals = pending_by_tenant.get(tenant, 0)
        manual_reviews = manual_by_tenant.get(tenant, 0)
        failed_refunds = failed_refunds_by_tenant.get(tenant, 0)
        failures = message_failures + failed_refunds
        open_handovers = handovers_by_tenant.get(tenant, 0)
        pending_evidence = evidence_pending.get(tenant, 0)
        voice_fallback_count = voice_fallbacks.get(tenant, 0)

        brand_alerts: list[dict[str, Any]] = []
        if pending_approvals:
            brand_alerts.append(
                {
                    "severity": "warning",
                    "code": "pending_approvals",
                    "count": pending_approvals,
                    "message": f"{pending_approvals} refund approval(s) waiting",
                }
            )
        if manual_reviews:
            brand_alerts.append(
                {
                    "severity": "critical",
                    "code": "manual_refund_reviews",
                    "count": manual_reviews,
                    "message": f"{manual_reviews} refund(s) need manual review",
                }
            )
        if failed_refunds:
            brand_alerts.append(
                {
                    "severity": "critical",
                    "code": "failed_terminal_refunds",
                    "count": failed_refunds,
                    "message": f"{failed_refunds} refund(s) failed terminally",
                }
            )
        if message_failures:
            severity = "critical" if volume and message_failures / max(1, volume) >= 0.25 and message_failures >= 3 else "warning"
            brand_alerts.append(
                {
                    "severity": severity,
                    "code": "failures",
                    "count": message_failures,
                    "message": f"{message_failures} failed/degraded message(s)",
                }
            )
        if degraded:
            brand_alerts.append(
                {
                    "severity": "warning",
                    "code": "degraded",
                    "count": degraded,
                    "message": f"{degraded} deterministic fallback/degraded message(s)",
                }
            )
        if open_handovers:
            brand_alerts.append(
                {
                    "severity": "warning",
                    "code": "open_handovers",
                    "count": open_handovers,
                    "message": f"{open_handovers} open human handover(s)",
                }
            )
        if pending_evidence:
            brand_alerts.append(
                {
                    "severity": "warning",
                    "code": "pending_evidence_reviews",
                    "count": pending_evidence,
                    "message": f"{pending_evidence} evidence item(s) awaiting manual review",
                }
            )
        if voice_fallback_count:
            brand_alerts.append(
                {
                    "severity": "warning",
                    "code": "voice_manual_text_fallbacks",
                    "count": voice_fallback_count,
                    "message": f"{voice_fallback_count} voice intake(s) awaiting manual text",
                }
            )
        if unknown_count:
            brand_alerts.append(
                {
                    "severity": "info",
                    "code": "cost_unknown",
                    "count": unknown_count,
                    "message": f"{unknown_count} message(s) have unknown LLM cost (not zero)",
                }
            )

        for alert in brand_alerts:
            flat_alerts.append({"tenant": tenant, **alert})

        brands[tenant] = {
            "volume": volume,
            "cost": {
                "status": cost_status,
                "total_usd": None if unknown_count else round(known_total, 6),
                "known_total_usd": round(known_total, 6),
                "unknown_messages": unknown_count,
                "known_zero_messages": known_zero,
                "known_nonzero_messages": known_nonzero,
            },
            "latency": {
                "avg_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
                "p95_ms": round(_p95(latencies), 2) if latencies else None,
                "max_ms": round(max(latencies), 2) if latencies else None,
                "samples": len(latencies),
            },
            "failures": failures,
            "message_failures": message_failures,
            "failed_refunds": failed_refunds,
            "failure_rate": round(message_failures / volume, 4) if volume else 0.0,
            "degraded": degraded,
            "pending_approvals": pending_approvals,
            "manual_refund_reviews": manual_reviews,
            "open_handovers": open_handovers,
            "pending_evidence_reviews": pending_evidence,
            "voice_manual_text_fallbacks": voice_fallback_count,
            "alerts": brand_alerts,
            "status": "alert" if brand_alerts else "ok",
        }

    severity_order = {"critical": 0, "warning": 1, "info": 2}
    flat_alerts.sort(key=lambda a: (severity_order.get(a["severity"], 9), a["tenant"], a["code"]))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cost_basis": (
            "Per-message agent audit llm_cost_usd (falling back to decision_json.incurred_cost_usd "
            "when llm_cost_usd is NULL or 0.0, without double-counting); NULL/unverifiable paid "
            "attempts remain unknown (never coerced to zero). Known zero means an explicit zero cost."
        ),
        "failure_definition": (
            "Message rows with actor_type=fallback_router or action_status in "
            "failed/error/timeout/unavailable/provider_error/escalated_data_quality, "
            "plus FAILED_TERMINAL refunds (failure_rate is message_failures / volume)."
        ),
        "brands": brands,
        "alerts": flat_alerts,
    }
