"""SQLAlchemy 2.0 schema compatible with both SQLite WAL and PostgreSQL."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str = "") -> str:
    val = uuid.uuid4().hex
    return f"{prefix}_{val}" if prefix else val


ACTIVE_REFUND_STATUSES = (
    "DRAFT",
    "PENDING_APPROVAL",
    "APPROVED",
    "SENDING",
    "RETRY_SCHEDULED",
    "AMBIGUOUS_RECONCILING",
    "NEEDS_MANUAL_REVIEW",
)

TERMINAL_REFUND_STATUSES = ("SUCCEEDED", "REJECTED", "FAILED_TERMINAL")


class Base(DeclarativeBase):
    pass


# --- Ingestion & forensics -------------------------------------------------

class IngestionBatch(Base):
    __tablename__ = "ingestion_batches"

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ing"))
    source_path: Mapped[str] = mapped_column(String(512), nullable=False)
    physical_line_count: Mapped[int] = mapped_column(Integer, nullable=False)
    csv_data_row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class RawOrderImport(Base):
    __tablename__ = "raw_order_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("ingestion_batches.batch_id"), nullable=False, index=True)
    physical_line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    csv_data_row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    classification: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    issues_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)


class OrderConflict(Base):
    __tablename__ = "order_conflicts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("ingestion_batches.batch_id"), nullable=False, index=True)
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    conflict_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    physical_lines_json: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    csv_data_rows_json: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    records_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    resolution_status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# --- Customer identity (explicit, NO silent merge by phone) ----------------

class Customer(Base):
    __tablename__ = "customers"

    customer_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("cus"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    identity_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class CustomerContactAttribute(Base):
    __tablename__ = "customer_contact_attributes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.customer_id"), nullable=False, index=True)
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    attr_type: Mapped[str] = mapped_column(String(32), nullable=False, default="phone")
    raw_value: Mapped[str] = mapped_column(String(128), nullable=False)
    normalized_value: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verification_method: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="orders_csv")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index("ix_contact_tenant_norm", "tenant", "attr_type", "normalized_value"),
    )


class CustomerCredential(Base):
    """Per-customer authentication credential (hash only; never stores raw token)."""

    __tablename__ = "customer_credentials"

    credential_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("cred"))
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.customer_id"), nullable=False, index=True)
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# --- Orders ----------------------------------------------------------------

class Order(Base):
    __tablename__ = "orders"

    tenant: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(64), primary_key=True)

    # Nullable: an order imported with a phone number is NOT auto-bound to an authenticated customer
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.customer_id"), nullable=True, index=True)
    phone_raw: Mapped[str] = mapped_column(String(64), nullable=False)
    phone_normalized: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)

    item: Mapped[str] = mapped_column(String(256), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    total_bdt: Mapped[int] = mapped_column(Integer, nullable=False)
    refunded_bdt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    order_date_raw: Mapped[str] = mapped_column(String(64), nullable=False)
    order_date: Mapped[str | None] = mapped_column(String(10), nullable=True)  # ISO YYYY-MM-DD
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payment_method: Mapped[str] = mapped_column(String(32), nullable=False)
    shipping_address: Mapped[str | None] = mapped_column(Text, nullable=True)

    data_quality_status: Mapped[str] = mapped_column(String(32), nullable=False, default="clean")
    data_quality_notes_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    source_lines_json: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("refunded_bdt >= 0", name="ck_orders_refunded_nonneg"),
        Index("ix_orders_tenant_phone", "tenant", "phone_normalized"),
    )


# --- Policies (effective-dated, no redeploy) -------------------------------

class PolicyVersion(Base):
    __tablename__ = "policy_versions"

    policy_version_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("pol"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    effective_from: Mapped[str] = mapped_column(String(32), nullable=False)  # ISO date or datetime
    content_md: Mapped[str] = mapped_column(Text, nullable=False)
    rules_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    supersedes_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system_seed")
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("tenant", "version", name="uq_policy_tenant_version"),
        Index("ix_policy_tenant_effective", "tenant", "effective_from"),
    )


# --- Conversations & Events (durable identity, dedup, ordering) ------------

class Conversation(Base):
    __tablename__ = "conversations"

    conversation_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("conv"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    external_channel: Mapped[str] = mapped_column(String(32), nullable=False, default="webhook")
    # Channel-supplied external thread/conversation id. NULL when the channel did
    # not supply one; historical thread IDs are never invented from phone numbers.
    external_thread_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # Internal uniqueness key: thread:<external_thread_id> when supplied, or an
    # event-scoped key when absent so conversations never merge solely by phone.
    conversation_key: Mapped[str] = mapped_column(String(160), nullable=False)
    # Lookup key only — NOT an authenticated customer identity!
    lookup_phone_raw: Mapped[str] = mapped_column(String(64), nullable=False)
    lookup_phone_normalized: Mapped[str] = mapped_column(String(32), nullable=False)
    authenticated_customer_id: Mapped[str | None] = mapped_column(
        ForeignKey("customers.customer_id"), nullable=True
    )
    auth_level: Mapped[str] = mapped_column(String(40), nullable=False, default="unverified_channel_phone")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    last_contiguous_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_seen_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_actionable_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint(
            "tenant",
            "external_channel",
            "conversation_key",
            name="uq_conv_tenant_channel_key",
        ),
    )


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    sent_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    ordering_status: Mapped[str] = mapped_column(String(40), nullable=False, default="in_order")
    processing_status: Mapped[str] = mapped_column(String(40), nullable=False, default="received")
    auth_level: Mapped[str] = mapped_column(String(40), nullable=False, default="unverified_channel_phone")
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant", "event_id", name="uq_events_tenant_event_id"),
        UniqueConstraint("conversation_id", "seq", name="uq_events_conv_seq"),
    )


# --- Actions & Handovers ---------------------------------------------------

class ActionRecord(Base):
    __tablename__ = "actions"

    action_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("act"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    policy_version_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Handover(Base):
    __tablename__ = "handovers"

    handover_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("hnd"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# --- Refunds (full history, partial refunds, crash-safe lifecycle) ---------

class Refund(Base):
    __tablename__ = "refunds"

    refund_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ref"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=True)
    trigger_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    refund_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="full")  # full | partial
    amount_bdt: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    approval_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    ever_ambiguous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    provider_refund_id: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    policy_version_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    evidence_status: Mapped[str | None] = mapped_column(String(64), nullable=True)  # e.g., photo_required

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant", "order_id"],
            ["orders.tenant", "orders.order_id"],
            name="fk_refunds_order",
        ),
        CheckConstraint("amount_bdt > 0", name="ck_refunds_amount_pos"),
        Index("ix_refunds_tenant_order", "tenant", "order_id"),
        # Partial unique index: at most ONE active/in-flight refund per (tenant, order_id),
        # while preserving unlimited historical terminal rows and allowing subsequent partial refunds!
        Index(
            "uq_refund_active_per_order",
            "tenant",
            "order_id",
            unique=True,
            sqlite_where=text(
                "status IN ('DRAFT','PENDING_APPROVAL','APPROVED','SENDING',"
                "'RETRY_SCHEDULED','AMBIGUOUS_RECONCILING','NEEDS_MANUAL_REVIEW')"
            ),
            postgresql_where=text(
                "status IN ('DRAFT','PENDING_APPROVAL','APPROVED','SENDING',"
                "'RETRY_SCHEDULED','AMBIGUOUS_RECONCILING','NEEDS_MANUAL_REVIEW')"
            ),
        ),
    )


class RefundEvent(Base):
    __tablename__ = "refund_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    refund_id: Mapped[str] = mapped_column(ForeignKey("refunds.refund_id"), nullable=False, index=True)
    tenant: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_refund_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# --- Audit Log (append-only) -----------------------------------------------

class AuditLog(Base):
    __tablename__ = "audit_log"

    audit_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("aud"))
    tenant: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)  # agent | rule_router | human | worker | system
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    policy_version_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auth_level: Mapped[str | None] = mapped_column(String(40), nullable=True)
    llm_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Nullable so missing provider usage/pricing is stored as unknown, not invented as 0.
    # Legacy/non-LLM audit writers that omit the field keep the existing 0.0 default.
    llm_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    inputs_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    decision_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# --- Webhook replay protection ---------------------------------------------

class WebhookNonce(Base):
    __tablename__ = "webhook_nonces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("tenant", "channel", "nonce", name="uq_webhook_nonce_tenant_channel_nonce"),
        Index("ix_webhook_nonce_seen_at", "seen_at"),
    )
