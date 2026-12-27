"""Crash-safe refund lifecycle service with partial refunds, atomic approvals, and reconciliation."""
from __future__ import annotations

import hashlib
import random
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.agent.auth import (
    AUTH_VERIFIED_CUSTOMER,
    SCOPE_REFUND_APPROVE,
    SCOPE_REFUND_AUTO_APPROVE,
    SCOPE_REFUND_CREATE,
    SCOPE_REFUND_PROCESS,
    SCOPE_REFUND_REJECT,
    SCOPE_REFUND_SWEEP,
    ActorPrincipal,
    InternalCapability,
    VerifiedCustomerActor,
    _issue_background_worker_capability,
    _issue_internal_capability,
    verify_authenticated_principal,
    verify_internal_capability,
    verify_verified_customer_actor,
)
from src.config import Settings
from src.db.models import (
    ACTIVE_REFUND_STATUSES,
    AuditLog,
    Order,
    Refund,
    RefundEvent,
    new_id,
    utcnow,
)
from src.db.session import lock_order, lock_refund, write_tx
from src.payments.client import PaymentGatewayClient


def make_idempotency_key(tenant: str, order_id: str, logical_op_key: str) -> str:
    digest = hashlib.sha256(f"{tenant}:{order_id}:{logical_op_key}".encode("utf-8")).hexdigest()[:24]
    return f"ref:{tenant}:{order_id}:{digest}"


def _record_refund_event(
    session: Session,
    refund: Refund,
    *,
    from_status: str | None,
    to_status: str,
    actor_type: str,
    actor_id: str,
    reason: str,
    attempt_no: int | None = None,
    http_status: int | None = None,
    provider_refund_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        RefundEvent(
            refund_id=refund.refund_id,
            tenant=refund.tenant,
            order_id=refund.order_id,
            from_status=from_status,
            to_status=to_status,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
            attempt_no=attempt_no,
            http_status=http_status,
            provider_refund_id=provider_refund_id,
            details_json=details or {},
        )
    )


@dataclass
class RefundCreationResult:
    outcome: str  # "created_pending_approval" | "created_approved" | "already_active" | "already_refunded" | "rejected_invalid"
    refund: Refund | None
    message: str


def _as_aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class RefundService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        payment_client: PaymentGatewayClient | None = None,
    ) -> None:
        self.sf = session_factory
        self.settings = settings
        self.client = payment_client or PaymentGatewayClient(
            settings.payments_base_url,
            timeout_seconds=settings.payments_http_timeout_seconds,
        )
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

    # --- Creation (supports partial & subsequent refunds) ------------------

    def create_refund_request(
        self,
        *,
        tenant: str,
        order_id: str,
        amount_bdt: int,
        refund_kind: str,  # "full" | "partial"
        logical_op_key: str,
        reason: str,
        conversation_id: str | None,
        trigger_event_id: str | None,
        policy_version_id: str | None,
        evidence_status: str | None = None,
        actor: VerifiedCustomerActor | InternalCapability | None = None,
        # Deprecated/untrusted caller assertions. Accepted only so legacy direct
        # callers fail closed with an authorization error rather than crashing;
        # they are NEVER used as proof of identity or approval authority.
        auth_level: str | None = None,
        force_approval: bool | None = None,
        actor_type: str | None = None,
        actor_id: str | None = None,
    ) -> RefundCreationResult:
        _ = (auth_level, force_approval, actor_type, actor_id)
        tenant = str(tenant).strip().lower()
        order_id = str(order_id).strip()

        # Authorization is enforced here, inside the service boundary, using a
        # re-verified customer credential or a signed internal capability. Caller
        # supplied identity labels / approval flags are never accepted as proof.
        auto_approve_allowed = False
        audit_actor_type = "system"
        audit_actor_id = "unknown"
        audit_auth_level = "unauthorized"
        actor_customer_id: str | None = None
        if isinstance(actor, VerifiedCustomerActor):
            if str(actor.tenant).strip().lower() != tenant:
                return RefundCreationResult(
                    "unauthorized", None, "Verified customer actor tenant does not match request."
                )
            with self.sf() as verify_session:
                actor_ok, actor_reason = verify_verified_customer_actor(
                    verify_session,
                    VerifiedCustomerActor(
                        tenant=tenant,
                        customer_id=str(actor.customer_id).strip(),
                        auth_token=actor.auth_token,
                    ),
                )
            if not actor_ok:
                return RefundCreationResult("unauthorized", None, f"Refund creation unauthorized: {actor_reason}")
            audit_actor_type = "verified_customer"
            audit_actor_id = str(actor.customer_id).strip()
            audit_auth_level = AUTH_VERIFIED_CUSTOMER
            actor_customer_id = audit_actor_id
            auto_approve_allowed = True
        elif isinstance(actor, InternalCapability):
            actor_ok, actor_reason = verify_internal_capability(
                actor, scope=SCOPE_REFUND_CREATE, tenant=tenant
            )
            if not actor_ok:
                return RefundCreationResult("unauthorized", None, f"Refund creation unauthorized: {actor_reason}")
            auto_ok, _ = verify_internal_capability(actor, scope=SCOPE_REFUND_AUTO_APPROVE, tenant=tenant)
            audit_actor_type = "internal_operator"
            audit_actor_id = actor.actor_id
            audit_auth_level = "internal_capability"
            auto_approve_allowed = auto_ok
        else:
            return RefundCreationResult(
                "unauthorized", None, "Refund creation requires a verified customer actor or internal capability."
            )

        if amount_bdt <= 0:
            return RefundCreationResult("rejected_invalid", None, "Refund amount must be positive integer BDT.")

        idem_key = make_idempotency_key(tenant, order_id, logical_op_key)

        with write_tx(self.sf) as session:
            # 1. Exact logical-operation idempotency check
            by_key = session.execute(
                select(Refund).where(Refund.idempotency_key == idem_key)
            ).scalar_one_or_none()
            if by_key is not None:
                return RefundCreationResult("already_active", by_key, f"Existing refund {by_key.refund_id} ({by_key.status}).")

            # 2. Serialize per (tenant, order_id) using order row lock (FOR UPDATE on PG, BEGIN IMMEDIATE on SQLite)
            order = lock_order(session, tenant, order_id)
            if order is None:
                return RefundCreationResult("rejected_invalid", None, "Order not found.")

            if order.total_bdt <= 0:
                return RefundCreationResult(
                    "rejected_invalid",
                    None,
                    "Order total is non-positive/quarantined and cannot be refunded automatically.",
                )

            if actor_customer_id is not None and order.customer_id != actor_customer_id:
                return RefundCreationResult(
                    "unauthorized", None, "Verified customer is not bound to this order."
                )

            # 3. Check if an active/in-flight/manual-review refund already exists on this order
            active = session.execute(
                select(Refund).where(
                    Refund.tenant == tenant,
                    Refund.order_id == order_id,
                    Refund.status.in_(ACTIVE_REFUND_STATUSES),
                )
            ).scalar_one_or_none()
            if active is not None:
                return RefundCreationResult(
                    "already_active",
                    active,
                    f"An active refund ({active.refund_id}, BDT {active.amount_bdt}, status={active.status}) already exists for this order.",
                )

            # 4. Compute remaining refundable balance from SUCCEEDED history (supports partial + subsequent refunds!)
            succeeded_rows = session.execute(
                select(Refund).where(
                    Refund.tenant == tenant,
                    Refund.order_id == order_id,
                    Refund.status == "SUCCEEDED",
                )
            ).scalars().all()
            already_refunded = sum(r.amount_bdt for r in succeeded_rows)
            remaining = order.total_bdt - already_refunded
            if remaining <= 0:
                latest_done = succeeded_rows[-1] if succeeded_rows else None
                return RefundCreationResult(
                    "already_refunded",
                    latest_done,
                    f"Order {order_id} has already been fully refunded (BDT {already_refunded}).",
                )
            if amount_bdt > remaining:
                return RefundCreationResult(
                    "rejected_invalid",
                    None,
                    f"Requested BDT {amount_bdt} exceeds remaining refundable balance BDT {remaining}.",
                )

            approval_required = (not auto_approve_allowed) or (
                amount_bdt > self.settings.auto_refund_limit_bdt
            )
            initial_status = "PENDING_APPROVAL" if approval_required else "APPROVED"

            refund = Refund(
                refund_id=new_id("ref"),
                tenant=tenant,
                order_id=order_id,
                conversation_id=conversation_id,
                trigger_event_id=trigger_event_id,
                refund_kind=refund_kind,
                amount_bdt=int(amount_bdt),
                idempotency_key=idem_key,
                reason=reason,
                status=initial_status,
                approval_required=approval_required,
                ever_ambiguous=False,
                attempt_count=0,
                policy_version_id=policy_version_id,
                evidence_status=evidence_status,
            )
            session.add(refund)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                # Concurrent winner created an active refund for this (tenant, order_id)
                with self.sf() as check_s:
                    winner = check_s.execute(
                        select(Refund).where(
                            Refund.tenant == tenant,
                            Refund.order_id == order_id,
                            Refund.status.in_(ACTIVE_REFUND_STATUSES),
                        )
                    ).scalar_one_or_none()
                return RefundCreationResult(
                    "already_active",
                    winner,
                    "Concurrent refund request already active for this order.",
                )

            _record_refund_event(
                session,
                refund,
                from_status=None,
                to_status="DRAFT",
                actor_type=audit_actor_type,
                actor_id=audit_actor_id,
                reason=f"Refund requested ({refund_kind}, BDT {amount_bdt}): {reason}",
                details={"evidence_status": evidence_status, "remaining_before": remaining},
            )
            _record_refund_event(
                session,
                refund,
                from_status="DRAFT",
                to_status=initial_status,
                actor_type="policy_gate",
                actor_id="auto_limit_gate",
                reason=(
                    f"Approval required: amount BDT {amount_bdt} > auto limit BDT {self.settings.auto_refund_limit_bdt} or auto-approval capability not present"
                    if approval_required
                    else f"Amount BDT {amount_bdt} <= auto limit BDT {self.settings.auto_refund_limit_bdt}; auto-approved"
                ),
            )
            session.add(
                AuditLog(
                    tenant=tenant,
                    actor_type=audit_actor_type,
                    actor_id=audit_actor_id,
                    event_id=trigger_event_id,
                    conversation_id=conversation_id,
                    order_id=order_id,
                    policy_version_id=policy_version_id,
                    auth_level=audit_auth_level,
                    inputs_json={
                        "refund_kind": refund_kind,
                        "amount_bdt": amount_bdt,
                        "remaining_before": remaining,
                        "evidence_status": evidence_status,
                    },
                    decision_json={
                        "refund_id": refund.refund_id,
                        "status": initial_status,
                        "approval_required": approval_required,
                    },
                )
            )

        return RefundCreationResult(
            "created_pending_approval" if approval_required else "created_approved",
            refund,
            (
                f"Refund request {refund.refund_id} for BDT {amount_bdt} queued for human approval."
                if approval_required
                else f"Refund {refund.refund_id} for BDT {amount_bdt} approved for payout."
            ),
        )

    # --- Atomic human approval / rejection ---------------------------------

    def _authorize_refund_actor(
        self,
        actor: ActorPrincipal | InternalCapability | None,
        *,
        scope: str,
        tenant: str,
    ) -> tuple[bool, str, str]:
        """Verify an authenticated operator principal or signed internal capability."""
        if isinstance(actor, ActorPrincipal):
            ok, reason = verify_authenticated_principal(
                self.settings,
                actor,
                required_roles=("approver", "admin"),
                tenant=tenant,
            )
            if not ok:
                return False, reason, ""
            return True, "authorized", actor.approver_id
        if isinstance(actor, InternalCapability):
            ok, reason = verify_internal_capability(actor, scope=scope, tenant=tenant)
            if not ok:
                return False, reason, ""
            return True, "authorized", actor.actor_id
        return False, "missing_authenticated_actor", ""

    def approve_refund(
        self,
        *,
        refund_id: str,
        actor: ActorPrincipal | InternalCapability | None = None,
        approver_id: str | None = None,
        allowed_tenants: tuple[str, ...] | None = None,
    ) -> tuple[str, Refund | None, str]:
        _ = (approver_id, allowed_tenants)
        with write_tx(self.sf) as session:
            refund = lock_refund(session, refund_id)
            if refund is None:
                return "not_found", None, "Refund not found"
            actor_ok, actor_reason, actor_id = self._authorize_refund_actor(
                actor, scope=SCOPE_REFUND_APPROVE, tenant=refund.tenant
            )
            if not actor_ok:
                return "forbidden", None, f"Refund approval unauthorized: {actor_reason}"
            if refund.status != "PENDING_APPROVAL":
                return "conflict", refund, f"Refund already decided (status={refund.status})"

            refund.status = "APPROVED"
            refund.approved_by = actor_id
            refund.approved_at = utcnow()
            refund.updated_at = utcnow()
            _record_refund_event(
                session,
                refund,
                from_status="PENDING_APPROVAL",
                to_status="APPROVED",
                actor_type="human",
                actor_id=actor_id,
                reason="Human approver approved refund",
            )
            session.add(
                AuditLog(
                    tenant=refund.tenant,
                    actor_type="human",
                    actor_id=actor_id,
                    event_id=refund.trigger_event_id,
                    conversation_id=refund.conversation_id,
                    order_id=refund.order_id,
                    policy_version_id=refund.policy_version_id,
                    inputs_json={"refund_id": refund.refund_id, "amount_bdt": refund.amount_bdt},
                    decision_json={"action": "approve_refund", "new_status": "APPROVED"},
                )
            )
            return "approved", refund, "Approved"

    def reject_refund(
        self,
        *,
        refund_id: str,
        reason: str,
        actor: ActorPrincipal | InternalCapability | None = None,
        approver_id: str | None = None,
        allowed_tenants: tuple[str, ...] | None = None,
    ) -> tuple[str, Refund | None, str]:
        _ = (approver_id, allowed_tenants)
        with write_tx(self.sf) as session:
            refund = lock_refund(session, refund_id)
            if refund is None:
                return "not_found", None, "Refund not found"
            actor_ok, actor_reason, actor_id = self._authorize_refund_actor(
                actor, scope=SCOPE_REFUND_REJECT, tenant=refund.tenant
            )
            if not actor_ok:
                return "forbidden", None, f"Refund rejection unauthorized: {actor_reason}"
            if refund.status != "PENDING_APPROVAL":
                return "conflict", refund, f"Refund already decided (status={refund.status})"

            refund.status = "REJECTED"
            refund.rejected_by = actor_id
            refund.rejected_at = utcnow()
            refund.rejection_reason = reason or "Rejected by approver"
            refund.updated_at = utcnow()
            _record_refund_event(
                session,
                refund,
                from_status="PENDING_APPROVAL",
                to_status="REJECTED",
                actor_type="human",
                actor_id=actor_id,
                reason=refund.rejection_reason,
            )
            session.add(
                AuditLog(
                    tenant=refund.tenant,
                    actor_type="human",
                    actor_id=actor_id,
                    event_id=refund.trigger_event_id,
                    conversation_id=refund.conversation_id,
                    order_id=refund.order_id,
                    policy_version_id=refund.policy_version_id,
                    inputs_json={"refund_id": refund.refund_id, "reason": refund.rejection_reason},
                    decision_json={"action": "reject_refund", "new_status": "REJECTED"},
                )
            )
            return "rejected", refund, "Rejected"

    # --- Lease-based execution & crash-safe reconciliation -----------------

    def _claim_refund_for_worker(self, refund_id: str, worker_id: str) -> Refund | None:
        now = utcnow()
        lease_until = now + timedelta(seconds=self.settings.refund_lease_seconds)
        with write_tx(self.sf) as session:
            refund = lock_refund(session, refund_id)
            if refund is None:
                return None

            expired = refund.lease_expires_at is None or _as_aware(refund.lease_expires_at) <= now
            if refund.status == "SENDING" and expired:
                # Previous worker crashed or lost lease mid-flight — NEVER assume failure!
                prev_status = refund.status
                refund.status = "AMBIGUOUS_RECONCILING"
                refund.ever_ambiguous = True
                refund.lease_owner = worker_id
                refund.lease_expires_at = lease_until
                refund.updated_at = now
                _record_refund_event(
                    session,
                    refund,
                    from_status=prev_status,
                    to_status="AMBIGUOUS_RECONCILING",
                    actor_type="worker",
                    actor_id=worker_id,
                    reason="Lease expired while SENDING; escalating to reconcile before any retry",
                )
                return refund

            if refund.status == "RETRY_SCHEDULED":
                due = refund.next_retry_at is None or _as_aware(refund.next_retry_at) <= now
                if not due:
                    return None
                if not expired:
                    return None
                refund.lease_owner = worker_id
                refund.lease_expires_at = lease_until
                refund.updated_at = now
                return refund

            if refund.status in ("APPROVED", "AMBIGUOUS_RECONCILING"):
                if not expired:
                    return None
                refund.lease_owner = worker_id
                refund.lease_expires_at = lease_until
                refund.updated_at = now
                return refund

            return None

    def _mark_succeeded(
        self,
        session: Session,
        refund: Refund,
        *,
        provider_refund_id: str,
        worker_id: str,
        http_status: int | None,
        reason: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        prev = refund.status
        refund.status = "SUCCEEDED"
        refund.provider_refund_id = provider_refund_id
        refund.last_http_status = http_status
        refund.last_error = None
        refund.lease_owner = None
        refund.lease_expires_at = None
        refund.next_retry_at = None
        refund.updated_at = utcnow()

        order = lock_order(session, refund.tenant, refund.order_id)
        if order is not None:
            # Recompute aggregate strictly from all SUCCEEDED refund rows to avoid drift
            done_rows = session.execute(
                select(Refund.amount_bdt).where(
                    Refund.tenant == refund.tenant,
                    Refund.order_id == refund.order_id,
                    Refund.status == "SUCCEEDED",
                )
            ).scalars().all()
            order.refunded_bdt = sum(done_rows)
            order.version += 1
            order.updated_at = utcnow()

        _record_refund_event(
            session,
            refund,
            from_status=prev,
            to_status="SUCCEEDED",
            actor_type="worker",
            actor_id=worker_id,
            reason=reason,
            attempt_no=refund.attempt_count,
            http_status=http_status,
            provider_refund_id=provider_refund_id,
            details=details,
        )
        session.add(
            AuditLog(
                tenant=refund.tenant,
                actor_type="worker",
                actor_id=worker_id,
                event_id=refund.trigger_event_id,
                conversation_id=refund.conversation_id,
                order_id=refund.order_id,
                policy_version_id=refund.policy_version_id,
                inputs_json={
                    "refund_id": refund.refund_id,
                    "idempotency_key": refund.idempotency_key,
                    "amount_bdt": refund.amount_bdt,
                },
                decision_json={
                    "status": "SUCCEEDED",
                    "provider_refund_id": provider_refund_id,
                    "reason": reason,
                },
            )
        )

    def _reconcile_with_provider(self, refund_id: str, worker_id: str) -> tuple[str, Refund | None]:
        """Reconcile an ambiguous refund against GET /refunds before ever retrying POST.

        Handles partial refunds by excluding provider_refund_ids already claimed by other
        refund rows on the same (tenant, order_id).
        """
        with self.sf() as session:
            refund = session.get(Refund, refund_id)
            if refund is None:
                return "missing", None
            tenant, order_id, amount_bdt = refund.tenant, refund.order_id, refund.amount_bdt
            claimed_ids = set(
                session.execute(
                    select(Refund.provider_refund_id).where(
                        Refund.tenant == tenant,
                        Refund.order_id == order_id,
                        Refund.provider_refund_id.is_not(None),
                        Refund.refund_id != refund_id,
                    )
                ).scalars().all()
            )
            # Also check if any PREVIOUSLY SUCCEEDED refund on this order disappeared from provider ->
            # strong indicator of an in-memory simulator restart that erased provider state!
            expected_existing_ids = set(claimed_ids)

        ok, rows, err = self.client.list_refunds(tenant=tenant, order_id=order_id)
        if not ok:
            with write_tx(self.sf) as session:
                r = lock_refund(session, refund_id)
                if r:
                    r.last_error = f"reconcile_error:{err}"
                    r.lease_owner = None
                    r.lease_expires_at = None
                    r.next_retry_at = utcnow() + timedelta(seconds=self.settings.payments_backoff_base_seconds)
                    r.updated_at = utcnow()
                    _record_refund_event(
                        session, r,
                        from_status=r.status,
                        to_status=r.status,
                        actor_type="worker",
                        actor_id=worker_id,
                        reason=f"GET /refunds failed during reconciliation: {err}",
                    )
            return "reconcile_unavailable", None

        returned_ids = {str(x.get("refund_id")) for x in rows if x.get("refund_id")}
        missing_prior = expected_existing_ids - returned_ids
        if missing_prior:
            # Provider ledger shrank — NEVER blindly retry POST (risk of double refund after simulator restart)!
            with write_tx(self.sf) as session:
                r = lock_refund(session, refund_id)
                if r:
                    prev = r.status
                    r.status = "NEEDS_MANUAL_REVIEW"
                    r.last_error = f"provider_ledger_divergence_missing_ids:{sorted(missing_prior)}"
                    r.lease_owner = None
                    r.lease_expires_at = None
                    r.updated_at = utcnow()
                    _record_refund_event(
                        session, r,
                        from_status=prev,
                        to_status="NEEDS_MANUAL_REVIEW",
                        actor_type="worker",
                        actor_id=worker_id,
                        reason=(
                            "Previously settled provider refund IDs vanished from GET /refunds "
                            "(possible in-memory simulator restart). Halted automatic retry."
                        ),
                        details={"missing_provider_refund_ids": sorted(missing_prior)},
                    )
                return "manual_review", r

        unclaimed_matches = [
            x for x in rows
            if str(x.get("refund_id", "")) not in claimed_ids
            and int(x.get("amount_bdt", -1)) == amount_bdt
        ]

        if len(unclaimed_matches) == 1:
            pid = str(unclaimed_matches[0]["refund_id"])
            with write_tx(self.sf) as session:
                r = lock_refund(session, refund_id)
                if r and r.status != "SUCCEEDED":
                    self._mark_succeeded(
                        session, r,
                        provider_refund_id=pid,
                        worker_id=worker_id,
                        http_status=None,
                        reason="Reconciled exact unclaimed match via GET /refunds after ambiguous outcome",
                        details={"matched_row": unclaimed_matches[0]},
                    )
                return "succeeded", r

        if len(unclaimed_matches) > 1:
            with write_tx(self.sf) as session:
                r = lock_refund(session, refund_id)
                if r:
                    prev = r.status
                    r.status = "NEEDS_MANUAL_REVIEW"
                    r.last_error = f"multiple_unclaimed_provider_matches:{len(unclaimed_matches)}"
                    r.lease_owner = None
                    r.lease_expires_at = None
                    r.updated_at = utcnow()
                    _record_refund_event(
                        session, r,
                        from_status=prev,
                        to_status="NEEDS_MANUAL_REVIEW",
                        actor_type="worker",
                        actor_id=worker_id,
                        reason="Multiple unclaimed matching provider refunds found; halted automatic retry",
                        details={"matches": unclaimed_matches},
                    )
                return "manual_review", r

        # Zero unclaimed matches found — safe to retry with the EXACT SAME Idempotency-Key
        # ONLY if provider instance has not lost state (documented simulator limitation).
        return "not_found_safe_to_retry", None

    def process_refund(
        self,
        refund_id: str,
        worker_id: str = "worker-inline",
        max_inline_loops: int = 1,
        actor: InternalCapability | None = None,
    ) -> Refund | None:
        """Advance a refund through state machine with durable checkpoints before every network call."""
        _ = worker_id
        if not isinstance(actor, InternalCapability):
            return None
        scope_ok, _ = verify_internal_capability(actor, scope=SCOPE_REFUND_PROCESS)
        if not scope_ok:
            return None
        with self.sf() as auth_session:
            target = auth_session.get(Refund, refund_id)
            if target is None:
                return None
            target_tenant = target.tenant
        tenant_ok, _ = verify_internal_capability(
            actor, scope=SCOPE_REFUND_PROCESS, tenant=target_tenant
        )
        if not tenant_ok:
            return None
        worker_id = actor.actor_id

        last_refund: Refund | None = None
        for _ in range(max_inline_loops):
            claimed = self._claim_refund_for_worker(refund_id, worker_id)
            if claimed is None:
                with self.sf() as session:
                    return session.get(Refund, refund_id)
            last_refund = claimed

            # Always reconcile first if status is AMBIGUOUS_RECONCILING or ever_ambiguous=True
            if claimed.status == "AMBIGUOUS_RECONCILING" or claimed.ever_ambiguous:
                rec_status, rec_refund = self._reconcile_with_provider(refund_id, worker_id)
                if rec_status in ("succeeded", "manual_review", "reconcile_unavailable"):
                    return rec_refund
                # Check retry budget before re-sending POST with the SAME idempotency key
                if claimed.attempt_count >= self.settings.payments_max_attempts:
                    with write_tx(self.sf) as session:
                        r = lock_refund(session, refund_id)
                        if r:
                            prev = r.status
                            r.status = "NEEDS_MANUAL_REVIEW"
                            r.last_error = "max_attempts_exhausted_after_reconcile"
                            r.lease_owner = None
                            r.lease_expires_at = None
                            r.updated_at = utcnow()
                            _record_refund_event(
                                session, r,
                                from_status=prev,
                                to_status="NEEDS_MANUAL_REVIEW",
                                actor_type="worker",
                                actor_id=worker_id,
                                reason="Max attempts reached after reconciling empty result",
                            )
                        return r

            # Persist SENDING checkpoint + incremented attempt_count BEFORE issuing POST /refund
            with write_tx(self.sf) as session:
                r = lock_refund(session, refund_id)
                if r is None or r.status in ("SUCCEEDED", "REJECTED", "FAILED_TERMINAL", "NEEDS_MANUAL_REVIEW"):
                    return r
                prev = r.status
                r.status = "SENDING"
                r.attempt_count += 1
                r.lease_owner = worker_id
                r.lease_expires_at = utcnow() + timedelta(seconds=self.settings.refund_lease_seconds)
                r.updated_at = utcnow()
                attempt_no = r.attempt_count
                tenant, order_id, amount_bdt, idem_key = r.tenant, r.order_id, r.amount_bdt, r.idempotency_key
                _record_refund_event(
                    session, r,
                    from_status=prev,
                    to_status="SENDING",
                    actor_type="worker",
                    actor_id=worker_id,
                    reason="Persisted SENDING checkpoint with deterministic Idempotency-Key before HTTP POST",
                    attempt_no=attempt_no,
                )

            # Network call happens OUTSIDE DB transaction so locks are never held during 12s sleeps!
            res = self.client.submit_refund(
                tenant=tenant,
                order_id=order_id,
                amount_bdt=amount_bdt,
                idempotency_key=idem_key,
            )

            with write_tx(self.sf) as session:
                r = lock_refund(session, refund_id)
                if r is None:
                    return None
                if r.status == "SUCCEEDED":
                    return r
                last_refund = r

                if res.outcome == "succeeded" and res.provider_refund_id:
                    self._mark_succeeded(
                        session, r,
                        provider_refund_id=res.provider_refund_id,
                        worker_id=worker_id,
                        http_status=res.http_status,
                        reason="Payment gateway returned HTTP 200 with verified refund record",
                        details=res.response_body,
                    )
                    return r

                if res.outcome == "ambiguous":
                    r.ever_ambiguous = True
                    r.status = "AMBIGUOUS_RECONCILING"
                    r.last_http_status = res.http_status
                    r.last_error = res.error
                    r.lease_owner = None
                    r.lease_expires_at = None
                    r.updated_at = utcnow()
                    _record_refund_event(
                        session, r,
                        from_status="SENDING",
                        to_status="AMBIGUOUS_RECONCILING",
                        actor_type="worker",
                        actor_id=worker_id,
                        reason=f"Ambiguous payment outcome (never inferred as failure): {res.error}",
                        attempt_no=attempt_no,
                        http_status=res.http_status,
                    )
                    continue

                if res.outcome == "retryable_pre_commit":
                    r.last_http_status = res.http_status
                    r.last_error = res.error
                    r.lease_owner = None
                    r.lease_expires_at = None
                    if r.attempt_count >= self.settings.payments_max_attempts:
                        r.status = "NEEDS_MANUAL_REVIEW"
                        to_status = "NEEDS_MANUAL_REVIEW"
                        msg = f"Max attempts reached after retryable error: {res.error}"
                    elif r.ever_ambiguous:
                        r.status = "AMBIGUOUS_RECONCILING"
                        to_status = "AMBIGUOUS_RECONCILING"
                        msg = f"Received {res.http_status} after prior ambiguous outcome; will reconcile first"
                    else:
                        delay = self.settings.payments_backoff_base_seconds * (2 ** max(0, attempt_no - 1))
                        delay += random.uniform(0, 0.1)
                        r.status = "RETRY_SCHEDULED"
                        r.next_retry_at = utcnow() + timedelta(seconds=delay)
                        to_status = "RETRY_SCHEDULED"
                        msg = f"Pre-commit retryable error ({res.error}); scheduled retry with same key"
                    r.updated_at = utcnow()
                    _record_refund_event(
                        session, r,
                        from_status="SENDING",
                        to_status=to_status,
                        actor_type="worker",
                        actor_id=worker_id,
                        reason=msg,
                        attempt_no=attempt_no,
                        http_status=res.http_status,
                    )
                    if to_status == "NEEDS_MANUAL_REVIEW":
                        return r
                    continue

                if res.outcome == "conflict_409":
                    r.status = "NEEDS_MANUAL_REVIEW"
                    r.last_http_status = 409
                    r.last_error = res.error
                    r.lease_owner = None
                    r.lease_expires_at = None
                    r.updated_at = utcnow()
                    _record_refund_event(
                        session, r,
                        from_status="SENDING",
                        to_status="NEEDS_MANUAL_REVIEW",
                        actor_type="worker",
                        actor_id=worker_id,
                        reason=f"Idempotency-Key body conflict (409); manual intervention required: {res.error}",
                        attempt_no=attempt_no,
                        http_status=409,
                    )
                    return r

                # bad_request_400
                r.status = "FAILED_TERMINAL"
                r.last_http_status = res.http_status
                r.last_error = res.error
                r.lease_owner = None
                r.lease_expires_at = None
                r.updated_at = utcnow()
                _record_refund_event(
                    session, r,
                    from_status="SENDING",
                    to_status="FAILED_TERMINAL",
                    actor_type="worker",
                    actor_id=worker_id,
                    reason=f"Non-retryable gateway validation error: {res.error}",
                    attempt_no=attempt_no,
                    http_status=res.http_status,
                )
                return r

        return last_refund

    def sweep_pending_refunds(
        self,
        worker_id: str = "recovery-worker",
        limit: int = 20,
        actor: InternalCapability | None = None,
    ) -> list[str]:
        """Find APPROVED, due RETRY_SCHEDULED, AMBIGUOUS_RECONCILING, and expired SENDING jobs."""
        _ = worker_id
        if not isinstance(actor, InternalCapability):
            return []
        sweep_ok, _ = verify_internal_capability(actor, scope=SCOPE_REFUND_SWEEP)
        if not sweep_ok or "*" not in actor.tenants:
            return []
        worker_id = actor.actor_id
        # A sweep capability entitles its holder to process the refunds it selects.
        process_actor = _issue_internal_capability(
            actor_id=actor.actor_id,
            scopes={SCOPE_REFUND_PROCESS},
            tenants=actor.tenants,
        )
        now = utcnow()
        with self.sf() as session:
            stmt = (
                select(Refund.refund_id)
                .where(
                    or_(
                        and_(
                            Refund.status == "APPROVED",
                            or_(Refund.lease_expires_at.is_(None), Refund.lease_expires_at <= now),
                        ),
                        and_(
                            Refund.status == "AMBIGUOUS_RECONCILING",
                            or_(Refund.lease_expires_at.is_(None), Refund.lease_expires_at <= now),
                            or_(Refund.next_retry_at.is_(None), Refund.next_retry_at <= now),
                        ),
                        and_(
                            Refund.status == "RETRY_SCHEDULED",
                            or_(Refund.next_retry_at.is_(None), Refund.next_retry_at <= now),
                            or_(Refund.lease_expires_at.is_(None), Refund.lease_expires_at <= now),
                        ),
                        and_(
                            Refund.status == "SENDING",
                            Refund.lease_expires_at.is_not(None),
                            Refund.lease_expires_at <= now,
                        ),
                    )
                )
                .order_by(Refund.created_at.asc())
                .limit(limit)
            )
            ids = list(session.execute(stmt).scalars().all())

        processed: list[str] = []
        for rid in ids:
            self.process_refund(rid, max_inline_loops=2, actor=process_actor)
            processed.append(rid)
        return processed

    def check_provider_ledger_consistency(self, *, tenant: str, order_id: str) -> dict[str, Any]:
        """Detect divergence caused by an in-memory simulator restart wiping prior refunds."""
        with self.sf() as session:
            settled = session.execute(
                select(Refund).where(
                    Refund.tenant == tenant,
                    Refund.order_id == order_id,
                    Refund.status == "SUCCEEDED",
                )
            ).scalars().all()
        ok, rows, err = self.client.list_refunds(tenant=tenant, order_id=order_id)
        if not ok:
            return {"status": "provider_unreachable", "error": err}
        provider_ids = {str(x.get("refund_id")) for x in rows if x.get("refund_id")}
        local_ids = {r.provider_refund_id for r in settled if r.provider_refund_id}
        missing = sorted(local_ids - provider_ids)
        extra = sorted(provider_ids - local_ids)
        return {
            "status": "divergence_detected" if (missing or extra) else "consistent",
            "local_succeeded_count": len(settled),
            "provider_count": len(rows),
            "missing_from_provider": missing,
            "extra_in_provider": extra,
        }

    def start_background_worker(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            worker_actor = _issue_background_worker_capability("bg-recovery-worker")
            while not self._stop_event.is_set():
                try:
                    self.sweep_pending_refunds(actor=worker_actor)
                except Exception:
                    pass
                self._stop_event.wait(self.settings.recovery_interval_seconds)

        self._worker_thread = threading.Thread(target=_loop, daemon=True, name="refund-recovery-worker")
        self._worker_thread.start()

    def stop_background_worker(self) -> None:
        self._stop_event.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=3.0)
