"""Durable conversation management, event deduplication, sequence-gap tracking, and stale-action checks."""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.agent.auth import (
    AUTH_UNVERIFIED_PHONE,
    AUTH_VERIFIED_CUSTOMER,
    hash_customer_auth_token,
)
from src.db.models import (
    Conversation,
    Customer,
    CustomerContactAttribute,
    CustomerCredential,
    Event,
    WebhookNonce,
    new_id,
    utcnow,
)
from src.db.session import lock_conversation, write_tx
from src.ingestion.loader import normalize_bd_phone

_MIN_CUSTOMER_AUTH_TOKEN_LENGTH = 16


class EventConflictError(Exception):
    """Raised when the same (tenant, event_id) arrives with a different payload."""


class IdentityVerificationError(Exception):
    """Raised when an explicit verified-customer claim is invalid for the tenant."""


def consume_webhook_nonce(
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


def _resolve_event_identity(
    session: Session,
    *,
    tenant: str,
    payload: dict[str, Any],
    event_phone_normalized: str | None,
    customer_auth_token: str | None,
) -> tuple[str, str | None]:
    raw_customer_id = payload.get("verified_customer_id")
    token = (customer_auth_token or "").strip()
    if raw_customer_id is None:
        if token:
            raise IdentityVerificationError(
                "customer_auth_token supplied without a verified_customer_id claim"
            )
        return AUTH_UNVERIFIED_PHONE, None
    customer_id = str(raw_customer_id).strip()
    if not customer_id:
        raise IdentityVerificationError("verified_customer_id cannot be empty")

    # Channel HMAC authenticates the transport, NOT the end customer. A verified
    # customer claim additionally requires a per-customer credential.
    if len(token) < _MIN_CUSTOMER_AUTH_TOKEN_LENGTH:
        raise IdentityVerificationError(
            "Verified customer claims require a valid per-customer authentication token"
        )
    customer = session.get(Customer, customer_id)
    if customer is None or customer.tenant != tenant or customer.identity_status != "verified":
        raise IdentityVerificationError(
            "Verified customer claim is missing, unverified, or does not belong to this tenant"
        )
    token_hash = hash_customer_auth_token(token)
    credentials = session.execute(
        select(CustomerCredential).where(
            CustomerCredential.customer_id == customer_id,
            CustomerCredential.tenant == tenant,
            CustomerCredential.is_active.is_(True),
        )
    ).scalars().all()
    if not any(hmac.compare_digest(cred.token_hash, token_hash) for cred in credentials):
        raise IdentityVerificationError("Customer authentication token is not valid for this customer")

    # The sender phone must also match a verified contact attribute for the
    # claimed customer. This is a binding check, not a substitute for the token.
    if not event_phone_normalized:
        raise IdentityVerificationError("Verified customer event must include a normalized phone")
    contact = session.execute(
        select(CustomerContactAttribute).where(
            CustomerContactAttribute.tenant == tenant,
            CustomerContactAttribute.customer_id == customer_id,
            CustomerContactAttribute.attr_type == "phone",
            CustomerContactAttribute.is_verified.is_(True),
            CustomerContactAttribute.normalized_value == event_phone_normalized,
        )
    ).scalar_one_or_none()
    if contact is None:
        raise IdentityVerificationError(
            "Event sender phone does not match a verified contact for this customer"
        )
    return AUTH_VERIFIED_CUSTOMER, customer_id


def compute_payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _recompute_contiguous_seq(session: Session, conversation_id: str) -> tuple[int, int]:
    seqs = sorted(
        session.execute(select(Event.seq).where(Event.conversation_id == conversation_id)).scalars().all()
    )
    if not seqs:
        return 0, 0
    max_seen = seqs[-1]
    contiguous = 0
    for s in seqs:
        if s == contiguous + 1:
            contiguous = s
        elif s > contiguous + 1:
            break
    return contiguous, max_seen


def _missing_seqs(session: Session, conversation_id: str, up_to: int) -> list[int]:
    if up_to <= 0:
        return []
    present = set(
        session.execute(select(Event.seq).where(Event.conversation_id == conversation_id)).scalars().all()
    )
    return [i for i in range(1, up_to + 1) if i not in present]


@dataclass
class AdmittedEvent:
    event_row: Event
    conversation: Conversation
    is_duplicate: bool
    is_stale: bool
    missing_seqs: list[int]
    ordering_status: str
    auth_level: str
    authenticated_customer_id: str | None


def admit_event(
    session: Session,
    *,
    payload: dict[str, Any],
    external_channel: str = "webhook",
    customer_auth_token: str | None = None,
) -> AdmittedEvent:
    """Persist and classify an inbound event safely under concurrency.

    Caller must run inside `write_tx(...)` so SQLite BEGIN IMMEDIATE or PostgreSQL
    row-level locking protects sequence watermarks and duplicate detection.
    """
    tenant = str(payload.get("tenant", "")).strip().lower()
    event_id = str(payload.get("event_id", "")).strip()
    phone_raw = str(payload.get("from", "")).strip()
    seq = int(payload.get("seq", 1))
    sent_at = payload.get("sent_at")
    payload_hash = compute_payload_hash(payload)

    if not tenant or not event_id:
        raise ValueError("tenant and event_id are required")

    norm_phone, _, phone_err = normalize_bd_phone(phone_raw)
    lookup_phone = norm_phone if (not phone_err and norm_phone) else phone_raw

    event_auth_level, authenticated_customer_id = _resolve_event_identity(
        session,
        tenant=tenant,
        payload=payload,
        event_phone_normalized=norm_phone if (not phone_err and norm_phone) else None,
        customer_auth_token=customer_auth_token,
    )

    raw_thread_id = payload.get("external_thread_id")
    external_thread_id = str(raw_thread_id).strip() if raw_thread_id is not None else None
    if external_thread_id == "":
        external_thread_id = None
    # Never merge conversations solely by phone. When the channel supplies an
    # external thread ID we key on it; when absent we use an event-scoped internal
    # key while leaving external_thread_id NULL (never inventing historical IDs).
    conversation_key = (
        f"thread:{external_thread_id}" if external_thread_id is not None else f"event:{event_id}"
    )

    # Check duplicate (tenant, event_id) FIRST
    existing = session.execute(
        select(Event).where(Event.tenant == tenant, Event.event_id == event_id)
    ).scalar_one_or_none()
    if existing is not None:
        if existing.payload_hash != payload_hash:
            raise EventConflictError(
                f"Event {tenant}/{event_id} replayed with different payload hash"
            )
        conv = lock_conversation(session, existing.conversation_id)
        assert conv is not None
        return AdmittedEvent(
            event_row=existing,
            conversation=conv,
            is_duplicate=True,
            is_stale=existing.ordering_status == "stale_superseded",
            missing_seqs=_missing_seqs(session, conv.conversation_id, conv.max_seen_seq),
            ordering_status=existing.ordering_status,
            auth_level=event_auth_level,
            authenticated_customer_id=authenticated_customer_id,
        )

    # Locate or create durable conversation scoped to (tenant, channel, thread key).
    # Using dialect-native ON CONFLICT DO NOTHING so concurrent PostgreSQL READ COMMITTED
    # requests never fail with UniqueViolation!
    # Note: phone is strictly a routing lookup key, NOT an authenticated customer identity.
    conv_values = {
        "conversation_id": new_id("conv"),
        "tenant": tenant,
        "external_channel": external_channel,
        "external_thread_id": external_thread_id,
        "conversation_key": conversation_key,
        "lookup_phone_raw": phone_raw,
        "lookup_phone_normalized": lookup_phone,
        "authenticated_customer_id": None,
        "auth_level": AUTH_UNVERIFIED_PHONE,
        "status": "open",
        "last_contiguous_seq": 0,
        "max_seen_seq": 0,
        "max_actionable_seq": 0,
        "version": 1,
    }
    dialect = session.bind.dialect.name
    if dialect == "postgresql":
        stmt = pg_insert(Conversation).values(**conv_values).on_conflict_do_nothing(
            index_elements=["tenant", "external_channel", "conversation_key"]
        )
        session.execute(stmt)
    else:
        stmt = sqlite_insert(Conversation).values(**conv_values).on_conflict_do_nothing(
            index_elements=["tenant", "external_channel", "conversation_key"]
        )
        session.execute(stmt)

    conv = session.execute(
        select(Conversation).where(
            Conversation.tenant == tenant,
            Conversation.external_channel == external_channel,
            Conversation.conversation_key == conversation_key,
        )
    ).scalar_one()
    conv = lock_conversation(session, conv.conversation_id)
    assert conv is not None

    # Re-check duplicate (tenant, event_id) AFTER locking the conversation row so two
    # concurrent PostgreSQL requests for the same duplicate event serialize cleanly!
    existing = session.execute(
        select(Event).where(Event.tenant == tenant, Event.event_id == event_id)
    ).scalar_one_or_none()
    if existing is not None:
        if existing.payload_hash != payload_hash:
            raise EventConflictError(
                f"Event {tenant}/{event_id} replayed with different payload hash"
            )
        return AdmittedEvent(
            event_row=existing,
            conversation=conv,
            is_duplicate=True,
            is_stale=existing.ordering_status == "stale_superseded",
            missing_seqs=_missing_seqs(session, conv.conversation_id, conv.max_seen_seq),
            ordering_status=existing.ordering_status,
            auth_level=event_auth_level,
            authenticated_customer_id=authenticated_customer_id,
        )

    # Determine ordering status before inserting this event
    is_stale = seq < conv.max_actionable_seq
    prev_max = conv.max_seen_seq
    if is_stale:
        ordering_status = "stale_superseded"
    elif seq > conv.last_contiguous_seq + 1:
        ordering_status = "out_of_order_gap"
    elif seq < prev_max:
        ordering_status = "late_gap_fill"
    else:
        ordering_status = "in_order"

    # Guard against colliding seq numbers in the same conversation (different event_id, same seq)
    seq_owner = session.execute(
        select(Event).where(Event.conversation_id == conv.conversation_id, Event.seq == seq)
    ).scalar_one_or_none()
    if seq_owner is not None:
        # Allocate a non-colliding negative/high synthetic slot? No — reject explicitly or allow multi-msg per seq.
        # In events.jsonl, note e07 and e09 both have tenant=greenleaf, from=+8801711000001, seq=1!
        # That is real messy client data: two distinct event_ids reusing seq=1!
        # Handle gracefully without dropping valid customer messages: store original seq in raw_payload_json
        # and assign next safe monotonic seq for the DB uniqueness slot while flagging ordering_status.
        max_existing = session.execute(
            select(Event.seq).where(Event.conversation_id == conv.conversation_id)
        ).scalars().all()
        effective_seq = (max(max_existing) + 1) if max_existing else 1
        ordering_status = "duplicate_seq_remapped"
        is_stale = False
    else:
        effective_seq = seq

    ev = Event(
        tenant=tenant,
        event_id=event_id,
        conversation_id=conv.conversation_id,
        seq=effective_seq,
        payload_hash=payload_hash,
        raw_payload_json=dict(payload),
        sent_at=str(sent_at) if sent_at else None,
        ordering_status=ordering_status,
        processing_status="received",
        auth_level=event_auth_level,
    )
    session.add(ev)
    session.flush()

    contiguous, max_seen = _recompute_contiguous_seq(session, conv.conversation_id)
    conv.last_contiguous_seq = contiguous
    conv.max_seen_seq = max_seen
    conv.version += 1
    conv.updated_at = utcnow()
    session.flush()

    gaps = _missing_seqs(session, conv.conversation_id, conv.max_seen_seq)
    return AdmittedEvent(
        event_row=ev,
        conversation=conv,
        is_duplicate=False,
        is_stale=is_stale,
        missing_seqs=gaps,
        ordering_status=ordering_status,
        auth_level=event_auth_level,
        authenticated_customer_id=authenticated_customer_id,
    )
