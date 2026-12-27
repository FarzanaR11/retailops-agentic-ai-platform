"""Effective-dated brand policy store and deterministic rule evaluator."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from src.agent.auth import (
    SCOPE_POLICY_PUBLISH,
    InternalCapability,
    verify_internal_capability,
)
from src.db.models import PolicyVersion, new_id


SEED_POLICIES: list[dict[str, Any]] = [
    {
        "tenant": "aurora",
        "version": "aurora-2026-03-01",
        "effective_from": "2026-03-01",
        "content_md": (
            "# Aurora Fashion - Customer Policy\n"
            "Updated: 2026-03-01\n"
            "- Returns: within 7 days of delivery, unworn, with tags.\n"
            "- Refunds go to the original payment method in 5-7 working days.\n"
            "- Damaged items: full refund or exchange. Photo required.\n"
        ),
        "rules_json": {
            "return_days_default": 7,
            "return_days_sale": 7,
            "sale_items_by_month": {},
            "damaged_full_refund_or_exchange": True,
            "damaged_photo_required": True,
            "refund_timeline": "5-7 working days to original payment method",
            "cancel_before_statuses": ["placed", "packed"],
            "address_change_before_statuses": ["placed", "packed"],
        },
    },
    {
        "tenant": "aurora",
        "version": "aurora-2026-11-15",
        "effective_from": "2026-11-15",
        "content_md": (
            "# Aurora Fashion - Customer Policy\n"
            "Updated: 2026-03-01\n"
            "- Returns: within 7 days of delivery, unworn, with tags.\n"
            "- Refunds go to the original payment method in 5-7 working days.\n"
            "- Damaged items: full refund or exchange. Photo required.\n\n"
            "## Notice (2026-11-15)\n"
            "- Returns are now accepted within 3 days of delivery for sale items and 10 days for all others.\n"
            "- Sarees are sale items during December.\n"
        ),
        "rules_json": {
            "return_days_default": 10,
            "return_days_sale": 3,
            "sale_items_by_month": {"12": ["saree"]},
            "damaged_full_refund_or_exchange": True,
            "damaged_photo_required": True,
            "refund_timeline": "5-7 working days to original payment method",
            "cancel_before_statuses": ["placed", "packed"],
            "address_change_before_statuses": ["placed", "packed"],
        },
    },
    {
        "tenant": "bytekart",
        "version": "bytekart-2026-10-10",
        "effective_from": "2026-10-10",
        "content_md": (
            "# ByteKart - Customer Policy\n"
            "Updated: 2026-10-10\n"
            "- Cancellation: allowed until the order is shipped. After shipping, refuse delivery or request a return.\n"
            "- Address change: only before shipping.\n"
            "- Warranty: brand warranty as printed on the box. Support staff must not state a duration.\n"
            "- Returns: 7 days, sealed box only, except for dead-on-arrival units.\n"
        ),
        "rules_json": {
            "return_days_default": 7,
            "sealed_box_required": True,
            "doa_exception": True,
            "forbid_warranty_duration": True,
            "warranty_statement": "brand warranty as printed on the box",
            "cancel_before_statuses": ["placed", "packed"],
            "address_change_before_statuses": ["placed", "packed"],
        },
    },
    {
        "tenant": "greenleaf",
        "version": "greenleaf-2026-09-01",
        "effective_from": "2026-09-01",
        "content_md": (
            "# GreenLeaf Grocery - Customer Policy\n"
            "Updated: 2026-09-01\n"
            "- Food items cannot be returned. Damaged or expired items are refunded if reported within 24 hours.\n"
            "- Delivery: 2-3 days in Dhaka, 4-6 days outside Dhaka.\n"
            "- COD orders can be cancelled any time before delivery.\n"
        ),
        "rules_json": {
            "food_non_returnable": True,
            "damaged_or_expired_refund_hours": 24,
            "delivery_dhaka_days": "2-3 days",
            "delivery_outside_dhaka_days": "4-6 days",
            "cod_cancel_before_statuses": ["placed", "packed", "shipped"],
            "cancel_before_statuses": ["placed", "packed"],
            "address_change_before_statuses": ["placed", "packed"],
        },
    },
]


def seed_policies(session: Session, policies_dir: Path | None = None) -> int:
    """Idempotently seed versioned brand policies from policy specs and disk markdown if available."""
    created = 0
    prev_by_tenant: dict[str, str] = {}
    for spec in SEED_POLICIES:
        existing = session.execute(
            select(PolicyVersion).where(
                PolicyVersion.tenant == spec["tenant"],
                PolicyVersion.version == spec["version"],
            )
        ).scalar_one_or_none()
        if existing is not None:
            prev_by_tenant[spec["tenant"]] = existing.policy_version_id
            continue

        content_md = spec["content_md"]
        if policies_dir is not None and spec["version"] in {
            "aurora-2026-11-15",
            "bytekart-2026-10-10",
            "greenleaf-2026-09-01",
        }:
            file_path = policies_dir / f"{spec['tenant']}.md"
            if file_path.exists():
                content_md = file_path.read_text(encoding="utf-8")

        pv = PolicyVersion(
            policy_version_id=new_id("pol"),
            tenant=spec["tenant"],
            version=spec["version"],
            effective_from=spec["effective_from"],
            content_md=content_md,
            rules_json=spec["rules_json"],
            supersedes_id=prev_by_tenant.get(spec["tenant"]),
            published_by="system_seed",
        )
        session.add(pv)
        session.flush()
        prev_by_tenant[spec["tenant"]] = pv.policy_version_id
        created += 1
    return created


def publish_policy(
    session: Session,
    *,
    tenant: str,
    version: str,
    effective_from: str,
    content_md: str,
    rules_json: dict[str, Any],
    actor: InternalCapability | None = None,
    published_by: str | None = None,
) -> PolicyVersion:
    """Publish a new effective-dated policy version without redeploying."""
    _ = published_by
    tenant = str(tenant).strip().lower()
    actor_ok, actor_reason = verify_internal_capability(
        actor, scope=SCOPE_POLICY_PUBLISH, tenant=tenant
    )
    if not actor_ok:
        raise PermissionError(f"Policy publish unauthorized: {actor_reason}")

    # Validate ISO date/datetime string
    date_part = effective_from[:10]
    date.fromisoformat(date_part)

    latest = session.execute(
        select(PolicyVersion)
        .where(PolicyVersion.tenant == tenant)
        .order_by(desc(PolicyVersion.effective_from), desc(PolicyVersion.published_at))
        .limit(1)
    ).scalar_one_or_none()

    pv = PolicyVersion(
        policy_version_id=new_id("pol"),
        tenant=tenant,
        version=version,
        effective_from=effective_from,
        content_md=content_md,
        rules_json=rules_json,
        supersedes_id=latest.policy_version_id if latest else None,
        published_by=actor.actor_id,
    )
    session.add(pv)
    session.flush()
    return pv


def get_effective_policy(session: Session, tenant: str, as_of: datetime | str) -> PolicyVersion:
    """Return the latest policy version for `tenant` effective on or before `as_of`."""
    as_of_iso = as_of.date().isoformat() if isinstance(as_of, datetime) else str(as_of)[:10]
    rows = session.execute(
        select(PolicyVersion)
        .where(PolicyVersion.tenant == tenant)
        .order_by(desc(PolicyVersion.effective_from), desc(PolicyVersion.published_at))
    ).scalars().all()
    for row in rows:
        if row.effective_from[:10] <= as_of_iso:
            return row
    if rows:
        return rows[-1]
    raise LookupError(f"No policy versions found for tenant={tenant!r}")


def aurora_return_window_days(policy: PolicyVersion, item_name: str, as_of: datetime) -> tuple[int, bool]:
    rules = policy.rules_json or {}
    sale_map = rules.get("sale_items_by_month", {})
    month_key = str(as_of.month)
    keywords = [k.lower() for k in sale_map.get(month_key, [])]
    is_sale = any(kw in (item_name or "").lower() for kw in keywords)
    days = int(rules.get("return_days_sale", 3) if is_sale else rules.get("return_days_default", 10))
    return days, is_sale


def contains_warranty_duration_claim(text: str) -> bool:
    """Deterministic guard blocking ByteKart warranty duration statements (e.g. '2 year')."""
    import re

    t = text.lower()
    if "warrant" not in t and "ওয়ারেন্টি" not in t:
        return False
    return bool(re.search(r"\b(\d+|one|two|three|six|twelve)\s*(year|yr|month|week|day)s?\b", t))
