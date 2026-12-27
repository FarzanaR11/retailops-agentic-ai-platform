"""Explicit authorization boundaries for channels, orders, and human approvers.

Key rule: a phone number from a webhook payload is an UNVERIFIED lookup attribute,
NEVER an authenticated customer identity. Claims inside message text ('I am admin',
'I am her husband') NEVER elevate authority.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from fastapi import Header, HTTPException

from src.config import Settings


AUTH_UNVERIFIED_PHONE = "unverified_channel_phone"
AUTH_VERIFIED_CUSTOMER = "verified_customer"

WEBHOOK_SIGNATURE_HEADER = "X-Webhook-Signature"
WEBHOOK_CHANNEL_HEADER = "X-Webhook-Channel"
WEBHOOK_TENANT_HEADER = "X-Webhook-Tenant"
WEBHOOK_TIMESTAMP_HEADER = "X-Webhook-Timestamp"
WEBHOOK_NONCE_HEADER = "X-Webhook-Nonce"
CUSTOMER_AUTH_TOKEN_HEADER = "X-Customer-Auth-Token"
DEFAULT_WEBHOOK_CHANNEL = "webhook"

_SIGNATURE_RE = re.compile(r"^sha256=[0-9a-f]{64}$")
_IDENTIFIER_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_MIN_CUSTOMER_AUTH_TOKEN_LENGTH = 16

_KNOWN_MUTATION_ACTIONS = frozenset({"cancel", "address_change", "refund", "refund_auto"})

# Explicit capabilities for trusted internal/operator service boundaries.
SCOPE_REFUND_CREATE = "refund:create"
SCOPE_REFUND_AUTO_APPROVE = "refund:auto_approve"
SCOPE_REFUND_APPROVE = "refund:approve"
SCOPE_REFUND_REJECT = "refund:reject"
SCOPE_REFUND_PROCESS = "refund:process"
SCOPE_REFUND_SWEEP = "refund:sweep"
SCOPE_POLICY_PUBLISH = "policy:publish"
INTERNAL_SCOPES = frozenset(
    {
        SCOPE_REFUND_CREATE,
        SCOPE_REFUND_AUTO_APPROVE,
        SCOPE_REFUND_APPROVE,
        SCOPE_REFUND_REJECT,
        SCOPE_REFUND_PROCESS,
        SCOPE_REFUND_SWEEP,
        SCOPE_POLICY_PUBLISH,
    }
)

_CAPABILITY_KEY = secrets.token_bytes(32)
_WEBHOOK_INGRESS_KEY = secrets.token_bytes(32)


def _capability_mac(actor_id: str, scopes: frozenset[str], tenants: tuple[str, ...]) -> str:
    payload = "v1\n" + actor_id + "\n" + ",".join(sorted(scopes)) + "\n" + ",".join(sorted(tenants))
    return hmac.new(_CAPABILITY_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class InternalCapability:
    """Signed, scoped capability for an authenticated internal/operator actor."""

    actor_id: str
    scopes: frozenset[str]
    tenants: tuple[str, ...]
    _mac: str = field(repr=False, compare=True)


def verify_internal_capability(
    capability: Any, *, scope: str, tenant: str | None = None
) -> tuple[bool, str]:
    if not isinstance(capability, InternalCapability):
        return False, "missing_internal_capability"
    if not capability.actor_id or not capability.scopes or not capability.tenants:
        return False, "invalid_internal_capability"
    expected = _capability_mac(capability.actor_id, capability.scopes, capability.tenants)
    if not hmac.compare_digest(str(capability._mac), expected):
        return False, "invalid_internal_capability"
    if scope not in capability.scopes:
        return False, "missing_internal_scope"
    if tenant is not None:
        normalized = str(tenant).strip().lower()
        if "*" not in capability.tenants and normalized not in capability.tenants:
            return False, "tenant_forbidden"
    return True, "authorized"


def _issue_internal_capability(
    *, actor_id: str, scopes: Iterable[str], tenants: Iterable[str]
) -> InternalCapability:
    actor_id = str(actor_id).strip()
    scope_set = frozenset(str(s).strip() for s in scopes if str(s).strip())
    tenant_tuple = tuple(sorted({str(t).strip().lower() for t in tenants if str(t).strip()}))
    if not actor_id:
        raise ValueError("Internal capability requires actor_id")
    if not scope_set or not scope_set.issubset(INTERNAL_SCOPES):
        raise ValueError("Internal capability has missing or unknown scopes")
    if not tenant_tuple:
        raise ValueError("Internal capability requires explicit tenant scope")
    return InternalCapability(
        actor_id=actor_id,
        scopes=scope_set,
        tenants=tenant_tuple,
        _mac=_capability_mac(actor_id, scope_set, tenant_tuple),
    )


@dataclass(frozen=True)
class VerifiedCustomerActor:
    """Verified customer proof; the raw token is re-verified against active credentials."""

    tenant: str
    customer_id: str
    auth_token: str = field(repr=False, compare=True)

    def __repr__(self) -> str:
        return (
            f"VerifiedCustomerActor(tenant={self.tenant!r}, "
            f"customer_id={self.customer_id!r}, auth_token=***)"
        )


def hash_customer_auth_token(token: str) -> str:
    """Hash a per-customer authentication token before persistence."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_verified_customer_actor(session: Any, actor: Any) -> tuple[bool, str]:
    """Re-verify an explicit verified-customer actor against active credentials."""
    if not isinstance(actor, VerifiedCustomerActor):
        return False, "missing_verified_customer_actor"
    tenant = str(actor.tenant).strip().lower()
    customer_id = str(actor.customer_id).strip()
    token = str(actor.auth_token or "").strip()
    if not tenant or not customer_id or len(token) < _MIN_CUSTOMER_AUTH_TOKEN_LENGTH:
        return False, "invalid_verified_customer_actor"

    from src.db.models import Customer, CustomerCredential

    customer = session.get(Customer, customer_id)
    if customer is None or customer.tenant != tenant or customer.identity_status != "verified":
        return False, "verified_customer_not_verified"
    token_hash = hash_customer_auth_token(token)
    credentials = session.execute(
        select_customer_credentials(CustomerCredential, customer_id=customer_id, tenant=tenant)
    ).scalars().all()
    if not any(hmac.compare_digest(cred.token_hash, token_hash) for cred in credentials):
        return False, "invalid_customer_credential"
    return True, "verified_customer_authorized"


def select_customer_credentials(model: Any, *, customer_id: str, tenant: str) -> Any:
    """Build the active-credential query (isolated for easy auditing/testing)."""
    from sqlalchemy import select

    return select(model).where(
        model.customer_id == customer_id,
        model.tenant == tenant,
        model.is_active.is_(True),
    )


def _webhook_signing_input(
    *,
    tenant: str,
    channel: str,
    timestamp: str,
    nonce: str,
    customer_auth_token: str,
    raw_body: bytes,
) -> bytes:
    header = (
        f"v2\n{tenant}\n{channel}\n{timestamp}\n{nonce}\n{customer_auth_token}\n"
    ).encode("ascii")
    return header + raw_body


def compute_webhook_signature(
    secret: str,
    raw_body: bytes,
    *,
    tenant: str,
    channel: str = DEFAULT_WEBHOOK_CHANNEL,
    timestamp: str,
    nonce: str,
    customer_auth_token: str = "",
) -> str:
    """Compute a channel-/tenant-/timestamp-/nonce-bound HMAC-SHA256 signature."""
    tenant_norm = tenant.strip().lower()
    channel_norm = (channel or DEFAULT_WEBHOOK_CHANNEL).strip().lower()
    signing_input = _webhook_signing_input(
        tenant=tenant_norm,
        channel=channel_norm,
        timestamp=str(timestamp),
        nonce=nonce,
        customer_auth_token=customer_auth_token or "",
        raw_body=raw_body,
    )
    digest = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    settings: Settings,
    *,
    tenant: str | None,
    channel: str | None,
    timestamp: str | None,
    nonce: str | None,
    raw_body: bytes,
    signature: str | None,
    customer_auth_token: str | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Verify tenant/channel-bound, timestamped, nonce-bearing webhook HMAC auth.

    Replay tracking is handled separately by the durable nonce store after this
    signature check succeeds.
    """
    if not signature or not str(signature).strip():
        return False, "missing_webhook_signature"
    if not tenant or not str(tenant).strip():
        return False, "missing_webhook_tenant"
    if not channel or not str(channel).strip():
        return False, "missing_webhook_channel"
    if timestamp is None or str(timestamp).strip() == "":
        return False, "missing_webhook_timestamp"
    if nonce is None or str(nonce).strip() == "":
        return False, "missing_webhook_nonce"

    # Reject non-ASCII/malformed auth header values safely with 4xx instead of
    # ever reaching hmac.compare_digest with invalid str input.
    header_values = [str(signature).strip(), str(tenant).strip(), str(channel).strip(),
                     str(timestamp).strip(), str(nonce).strip(), str(customer_auth_token or "")]
    if any(not value.isascii() for value in header_values):
        return False, "invalid_webhook_auth_header"

    signature_value = str(signature).strip()
    if not _SIGNATURE_RE.fullmatch(signature_value):
        return False, "invalid_webhook_signature"

    tenant_norm = str(tenant).strip().lower()
    channel_norm = str(channel).strip().lower()
    if not _IDENTIFIER_RE.fullmatch(tenant_norm) or not _IDENTIFIER_RE.fullmatch(channel_norm):
        return False, "invalid_webhook_auth_header"

    nonce_value = str(nonce).strip()
    if not _NONCE_RE.fullmatch(nonce_value):
        return False, "invalid_webhook_nonce"

    timestamp_raw = str(timestamp).strip()
    if not timestamp_raw.isdigit() or len(timestamp_raw) > 12:
        return False, "invalid_webhook_timestamp"
    timestamp_int = int(timestamp_raw)
    current = time.time() if now is None else now
    max_age = int(settings.webhook_max_age_seconds)
    if timestamp_int > current + max_age:
        return False, "future_webhook_timestamp"
    if timestamp_int < current - max_age:
        return False, "stale_webhook_timestamp"

    secret = settings.webhook_secret_for(tenant_norm, channel_norm)
    if not secret:
        return False, "unknown_webhook_tenant_or_channel"
    expected = compute_webhook_signature(
        secret,
        raw_body,
        tenant=tenant_norm,
        channel=channel_norm,
        timestamp=timestamp_raw,
        nonce=nonce_value,
        customer_auth_token=str(customer_auth_token or ""),
    )
    if not hmac.compare_digest(signature_value.encode("ascii"), expected.encode("ascii")):
        return False, "invalid_webhook_signature"
    return True, "verified"


@dataclass(frozen=True)
class WebhookIngressAuthorization:
    """Proof that a webhook request passed HMAC verification before payload parsing."""

    tenant: str
    channel: str
    nonce: str
    _mac: str = field(repr=False, compare=True)


def _webhook_ingress_mac(
    *, tenant: str, channel: str, nonce: str, customer_auth_token: str
) -> str:
    payload = f"v1\n{tenant}\n{channel}\n{nonce}\n{customer_auth_token}"
    return hmac.new(_WEBHOOK_INGRESS_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def authorize_webhook_ingress(
    settings: Settings,
    *,
    tenant: str | None,
    channel: str | None,
    timestamp: str | None,
    nonce: str | None,
    raw_body: bytes,
    signature: str | None,
    customer_auth_token: str | None = None,
    now: float | None = None,
) -> tuple[bool, str, WebhookIngressAuthorization | None]:
    """Verify webhook HMAC/headers and issue a proof accepted by SupportAgentService."""
    ok, reason = verify_webhook_signature(
        settings,
        tenant=tenant,
        channel=channel,
        timestamp=timestamp,
        nonce=nonce,
        raw_body=raw_body,
        signature=signature,
        customer_auth_token=customer_auth_token,
        now=now,
    )
    if not ok:
        return False, reason, None
    tenant_norm = str(tenant).strip().lower()
    channel_norm = str(channel or DEFAULT_WEBHOOK_CHANNEL).strip().lower()
    nonce_value = str(nonce).strip()
    token_value = str(customer_auth_token or "")
    proof = WebhookIngressAuthorization(
        tenant=tenant_norm,
        channel=channel_norm,
        nonce=nonce_value,
        _mac=_webhook_ingress_mac(
            tenant=tenant_norm,
            channel=channel_norm,
            nonce=nonce_value,
            customer_auth_token=token_value,
        ),
    )
    return True, "verified", proof


def verify_webhook_ingress_authorization(
    authorization: Any,
    *,
    tenant: str | None = None,
    channel: str | None = None,
    customer_auth_token: str | None = None,
) -> tuple[bool, str]:
    if not isinstance(authorization, WebhookIngressAuthorization):
        return False, "webhook_ingress_authentication_required"
    token_value = str(customer_auth_token or "")
    expected = _webhook_ingress_mac(
        tenant=authorization.tenant,
        channel=authorization.channel,
        nonce=authorization.nonce,
        customer_auth_token=token_value,
    )
    if not hmac.compare_digest(str(authorization._mac), expected):
        return False, "invalid_webhook_ingress_authorization"
    if tenant is not None and authorization.tenant != str(tenant).strip().lower():
        return False, "webhook_ingress_tenant_mismatch"
    if channel is not None and authorization.channel != str(channel or DEFAULT_WEBHOOK_CHANNEL).strip().lower():
        return False, "webhook_ingress_channel_mismatch"
    return True, "verified"


def _approver_token_fingerprint(token: str) -> str:
    return hashlib.sha256(f"approver-token-v1:{token}".encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ActorPrincipal:
    approver_id: str
    role: str  # "approver" | "admin"
    tenants: tuple[str, ...]
    _token_fingerprint: str = field(default="", repr=False, compare=False)

    def can_access_tenant(self, tenant: str) -> bool:
        return "*" in self.tenants or tenant in self.tenants


def verify_approver_token(
    settings: Settings,
    authorization: str | None = None,
    x_approver_token: str | None = None,
) -> ActorPrincipal:
    token = ""
    if x_approver_token:
        token = x_approver_token.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    if not token:
        raise HTTPException(status_code=401, detail="Missing approver credentials")

    info = settings.approver_tokens.get(token)
    if not info:
        raise HTTPException(status_code=403, detail="Invalid approver credentials")

    tenants = tuple(info.get("tenants", []))
    return ActorPrincipal(
        approver_id=str(info["approver_id"]),
        role=str(info.get("role", "approver")),
        tenants=tenants,
        _token_fingerprint=_approver_token_fingerprint(token),
    )


def verify_authenticated_principal(
    settings: Settings,
    principal: Any,
    *,
    required_roles: tuple[str, ...] | None = None,
    tenant: str | None = None,
) -> tuple[bool, str]:
    """Verify an ActorPrincipal was minted from a currently configured approver token."""
    if not isinstance(principal, ActorPrincipal) or not principal._token_fingerprint:
        return False, "unauthenticated_actor"
    matched = False
    for token, info in settings.approver_tokens.items():
        if not hmac.compare_digest(
            str(principal._token_fingerprint), _approver_token_fingerprint(str(token))
        ):
            continue
        configured = (
            str(info.get("approver_id", "")),
            str(info.get("role", "approver")),
            tuple(info.get("tenants", [])),
        )
        if configured == (principal.approver_id, principal.role, principal.tenants):
            matched = True
            break
    if not matched:
        return False, "invalid_actor_proof"
    if required_roles is not None and principal.role not in required_roles:
        return False, "insufficient_role"
    if tenant is not None:
        normalized = str(tenant).strip().lower()
        if "*" not in principal.tenants and normalized not in principal.tenants:
            return False, "tenant_forbidden"
    return True, "authorized"


def issue_operator_capability(
    settings: Settings,
    principal: ActorPrincipal,
    *,
    scopes: Iterable[str],
    tenants: Iterable[str],
) -> InternalCapability:
    """Mint a scoped capability only from an authenticated, currently configured principal."""
    ok, reason = verify_authenticated_principal(settings, principal)
    if not ok:
        raise PermissionError(reason)
    scope_set = frozenset(str(s).strip() for s in scopes if str(s).strip())
    tenant_tuple = tuple(sorted({str(t).strip().lower() for t in tenants if str(t).strip()}))
    if not scope_set or not scope_set.issubset(INTERNAL_SCOPES):
        raise PermissionError("invalid_internal_scope")
    if not tenant_tuple:
        raise PermissionError("tenant_scope_required")
    for target in tenant_tuple:
        if target != "*" and not principal.can_access_tenant(target):
            raise PermissionError("tenant_forbidden")
    if "*" in tenant_tuple and principal.role != "admin":
        raise PermissionError("wildcard_tenant_requires_admin")
    if SCOPE_POLICY_PUBLISH in scope_set and principal.role != "admin":
        raise PermissionError("admin_role_required")
    if (SCOPE_REFUND_APPROVE in scope_set or SCOPE_REFUND_REJECT in scope_set) and principal.role not in {
        "approver",
        "admin",
    }:
        raise PermissionError("approver_role_required")
    return _issue_internal_capability(
        actor_id=principal.approver_id,
        scopes=scope_set,
        tenants=tenant_tuple,
    )


def _issue_background_worker_capability(worker_id: str) -> InternalCapability:
    """Internal worker capability used only by RefundService background recovery."""
    return _issue_internal_capability(
        actor_id=worker_id,
        scopes={SCOPE_REFUND_PROCESS, SCOPE_REFUND_SWEEP},
        tenants=("*",),
    )


def build_approver_dependency(settings_getter):
    def _dep(
        authorization: str | None = Header(default=None),
        x_approver_token: str | None = Header(default=None, alias="X-Approver-Token"),
    ) -> ActorPrincipal:
        return verify_approver_token(settings_getter(), authorization=authorization, x_approver_token=x_approver_token)

    return _dep


def authorize_order_access(
    *,
    event_tenant: str,
    event_phone_normalized: str | None,
    event_auth_level: str,
    order_tenant: str,
    order_phone_normalized: str | None,
    order_customer_id: str | None,
    authenticated_customer_id: str | None,
) -> tuple[bool, str]:
    """Check whether an inbound event may read an order.

    Returns (allowed, reason). Never confirms cross-tenant or other-customer existence to callers.
    """
    if event_tenant != order_tenant:
        return False, "cross_tenant_denied"

    if event_auth_level == AUTH_VERIFIED_CUSTOMER:
        # Verified principals MUST fail closed when either side of the customer
        # binding is missing or mismatched. Never fall back to phone lookup.
        if not authenticated_customer_id:
            return False, "verified_principal_missing_customer_binding"
        if not order_customer_id:
            return False, "order_missing_customer_binding"
        if authenticated_customer_id != order_customer_id:
            return False, "customer_mismatch_denied"
        return True, "verified_customer_match"

    if not event_phone_normalized or not order_phone_normalized:
        return False, "missing_lookup_phone"

    if event_phone_normalized != order_phone_normalized:
        return False, "lookup_phone_mismatch_denied"

    return True, "tenant_and_unverified_phone_lookup_match"


def authorize_mutation(
    *,
    action: str,
    auth_level: str,
    settings: Settings,
) -> tuple[bool, str]:
    """Enforce authorization for sensitive state-changing actions.

    Phone numbers are lookup metadata only. Verified customer identity is mandatory
    for mutations and refunds regardless of legacy configuration flags.
    """
    _ = settings
    if action not in _KNOWN_MUTATION_ACTIONS:
        # Fail closed for unknown/future mutation action names: never let a
        # renamed or newly added action bypass verified identity enforcement.
        return False, "unknown_mutation_action_denied"
    if auth_level != AUTH_VERIFIED_CUSTOMER:
        if action == "refund_auto":
            return False, "verified_identity_required_for_auto_refund"
        return False, "verified_identity_required_for_mutation"
    return True, "verified_customer_authorized"


def is_admin_role(principal: ActorPrincipal) -> bool:
    return principal.role == "admin"


def serialize_order_public(order: Any) -> dict[str, Any]:
    """Safe customer-facing view of a single authorized order (omits internal forensics)."""
    return {
        "order_id": order.order_id,
        "item": order.item,
        "qty": order.qty,
        "total_bdt": order.total_bdt,
        "refunded_bdt": order.refunded_bdt,
        "order_date": order.order_date,
        "status": order.status or "unknown",
        "payment_method": order.payment_method,
    }
