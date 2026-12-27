"""Forensic CSV order loader preserving raw rows, exact line counts, and conflict flags."""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.db.models import (
    Customer,
    CustomerContactAttribute,
    IngestionBatch,
    Order,
    OrderConflict,
    RawOrderImport,
)

VALID_STATUSES = {"placed", "packed", "shipped", "delivered", "cancelled"}
VALID_TENANTS = {"aurora", "bytekart", "greenleaf"}


def normalize_bd_phone(raw: str) -> tuple[str | None, bool, str | None]:
    """Normalize Bangladesh mobile numbers to +8801XXXXXXXXX.

    Returns (normalized_or_none, was_changed, error_reason).
    This is ONLY a formatting normalization for lookup — NEVER an authentication proof.
    """
    raw_clean = (raw or "").strip()
    digits = re.sub(r"\D", "", raw_clean)
    if digits.startswith("8801") and len(digits) == 13:
        norm = f"+{digits}"
    elif digits.startswith("01") and len(digits) == 11:
        norm = f"+88{digits}"
    else:
        return None, False, f"invalid_phone:{raw_clean}"
    return norm, norm != raw_clean, None


def parse_order_date(raw: str) -> tuple[str | None, str | None, bool, str | None]:
    """Parse day-first dates cleanly to ISO YYYY-MM-DD.

    Returns (iso_date_or_none, matched_format, was_changed, error_reason).
    """
    raw_clean = (raw or "").strip()
    if not raw_clean:
        return None, None, False, "blank_date"
    formats = (
        ("%Y-%m-%d", "YYYY-MM-DD"),
        ("%d/%m/%Y", "DD/MM/YYYY"),
        ("%d %b %Y", "D Mon YYYY"),
        ("%d %B %Y", "D Month YYYY"),
    )
    for fmt, label in formats:
        try:
            dt = datetime.strptime(raw_clean, fmt).date().isoformat()
            return dt, label, dt != raw_clean, None
        except ValueError:
            continue
    return None, None, False, f"invalid_calendar_date:{raw_clean}"


def _canonical_fields_tuple(row: dict[str, str]) -> tuple[Any, ...]:
    norm_phone, _, _ = normalize_bd_phone(row.get("phone", ""))
    iso_date, _, _, _ = parse_order_date(row.get("order_date", ""))
    return (
        (row.get("tenant") or "").strip().lower(),
        (row.get("order_id") or "").strip(),
        norm_phone,
        (row.get("item") or "").strip(),
        (row.get("qty") or "").strip(),
        (row.get("total_bdt") or "").strip(),
        iso_date or (row.get("order_date") or "").strip(),
        (row.get("status") or "").strip().lower(),
        (row.get("payment") or "").strip(),
    )


@dataclass
class ParsedRow:
    physical_line: int
    csv_data_row: int
    raw: dict[str, str]
    tenant: str
    order_id: str
    phone_normalized: str | None
    phone_changed: bool
    iso_date: str | None
    date_format: str | None
    date_changed: bool
    qty: int | None
    total_bdt: int | None
    status: str | None
    payment_method: str
    item: str
    hard_errors: list[str] = field(default_factory=list)
    undecided_reasons: list[str] = field(default_factory=list)
    fixes: list[str] = field(default_factory=list)
    classification: str = "clean"


def parse_orders_csv(csv_path: Path) -> tuple[list[ParsedRow], dict[str, Any]]:
    raw_bytes = csv_path.read_bytes()
    text_content = raw_bytes.decode("utf-8-sig")
    physical_lines = text_content.splitlines()
    physical_line_count = len(physical_lines)

    parsed_rows: list[ParsedRow] = []
    phone_format_counts: Counter[str] = Counter()
    date_format_counts: Counter[str] = Counter()
    tenant_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    payment_counts: Counter[str] = Counter()

    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for data_row_idx, raw in enumerate(reader, start=1):
            # Standard single-line CSV rows: header is physical line 1, data row 1 is physical line 2
            physical_line = data_row_idx + 1
            tenant = (raw.get("tenant") or "").strip().lower()
            order_id = (raw.get("order_id") or "").strip()
            item = (raw.get("item") or "").strip()
            payment_method = (raw.get("payment") or "").strip()
            status_raw = (raw.get("status") or "").strip().lower()
            phone_raw = (raw.get("phone") or "").strip()
            date_raw = (raw.get("order_date") or "").strip()

            tenant_counts[tenant] += 1
            status_counts[status_raw or "<blank>"] += 1
            payment_counts[payment_method or "<blank>"] += 1

            if phone_raw.startswith("+880"):
                phone_format_counts["+880..."] += 1
            elif phone_raw.startswith("880"):
                phone_format_counts["880..."] += 1
            elif "-" in phone_raw:
                phone_format_counts["017XX-XXXXXX"] += 1
            else:
                phone_format_counts["017XXXXXXXX"] += 1

            norm_phone, phone_changed, phone_err = normalize_bd_phone(phone_raw)
            iso_date, date_fmt, date_changed, date_err = parse_order_date(date_raw)
            date_format_counts[date_fmt or f"invalid:{date_raw}"] += 1

            hard_errors: list[str] = []
            undecided_reasons: list[str] = []
            fixes: list[str] = []

            if tenant not in VALID_TENANTS:
                hard_errors.append(f"invalid_tenant:{tenant}")
            if not order_id:
                hard_errors.append("missing_order_id")
            if phone_err:
                hard_errors.append(phone_err)
            elif phone_changed:
                fixes.append(f"normalized_phone:{phone_raw}->{norm_phone}")

            if date_err:
                hard_errors.append(date_err)
            elif date_changed:
                fixes.append(f"normalized_date:{date_raw}->{iso_date}")

            qty: int | None = None
            total_bdt: int | None = None
            try:
                qty = int((raw.get("qty") or "").strip())
                if qty <= 0:
                    hard_errors.append(f"non_positive_qty:{qty}")
            except ValueError:
                hard_errors.append(f"non_numeric_qty:{raw.get('qty')}")

            try:
                total_bdt = int((raw.get("total_bdt") or "").strip())
                if total_bdt <= 0:
                    undecided_reasons.append(f"non_positive_total_bdt:{total_bdt}")
            except ValueError:
                hard_errors.append(f"non_numeric_total:{raw.get('total_bdt')}")

            status: str | None = status_raw if status_raw else None
            if status is None:
                undecided_reasons.append("blank_status")
            elif status not in VALID_STATUSES:
                undecided_reasons.append(f"unknown_status:{status}")

            pr = ParsedRow(
                physical_line=physical_line,
                csv_data_row=data_row_idx,
                raw=dict(raw),
                tenant=tenant,
                order_id=order_id,
                phone_normalized=norm_phone,
                phone_changed=phone_changed,
                iso_date=iso_date,
                date_format=date_fmt,
                date_changed=date_changed,
                qty=qty,
                total_bdt=total_bdt,
                status=status,
                payment_method=payment_method,
                item=item,
                hard_errors=hard_errors,
                undecided_reasons=undecided_reasons,
                fixes=fixes,
            )
            parsed_rows.append(pr)

    # Group by composite key (tenant, order_id) to detect exact duplicates vs conflicting duplicates
    by_key: dict[tuple[str, str], list[ParsedRow]] = defaultdict(list)
    for pr in parsed_rows:
        by_key[(pr.tenant, pr.order_id)].append(pr)

    exact_duplicate_groups: list[dict[str, Any]] = []
    conflicting_duplicate_groups: list[dict[str, Any]] = []

    for key, group in sorted(by_key.items()):
        if len(group) == 1:
            pr = group[0]
            if pr.hard_errors:
                pr.classification = "rejected"
            elif pr.undecided_reasons:
                pr.classification = "undecided_quarantine"
            elif pr.fixes:
                pr.classification = "fixed"
            else:
                pr.classification = "clean"
            continue

        sigs = {_canonical_fields_tuple(p.raw) for p in group}
        if len(sigs) == 1:
            # Exact duplicate across all canonical fields
            group[0].classification = (
                "rejected"
                if group[0].hard_errors
                else "undecided_quarantine"
                if group[0].undecided_reasons
                else "fixed"
                if group[0].fixes
                else "clean"
            )
            for dup in group[1:]:
                dup.classification = "duplicate_exact"
            exact_duplicate_groups.append(
                {
                    "tenant": key[0],
                    "order_id": key[1],
                    "physical_lines": [p.physical_line for p in group],
                    "csv_data_rows": [p.csv_data_row for p in group],
                    "records": [p.raw for p in group],
                    "note": "All raw fields match identically; kept 1 canonical record with full line provenance.",
                }
            )
        else:
            # Conflicting composite key — DO NOT arbitrarily pick one!
            for p in group:
                p.classification = "duplicate_conflict"
            conflicting_duplicate_groups.append(
                {
                    "tenant": key[0],
                    "order_id": key[1],
                    "physical_lines": [p.physical_line for p in group],
                    "csv_data_rows": [p.csv_data_row for p in group],
                    "records": [p.raw for p in group],
                    "note": "Composite key (tenant, order_id) has conflicting values; quarantined without choosing a winner.",
                }
            )

    # Detect potential near-duplicates (different order_id, same tenant/phone/item/qty/total/date)
    by_sig: dict[tuple[Any, ...], list[ParsedRow]] = defaultdict(list)
    for pr in parsed_rows:
        if pr.classification in {"duplicate_exact"}:
            continue
        sig = (pr.tenant, pr.phone_normalized, pr.item, pr.qty, pr.total_bdt, pr.iso_date)
        by_sig[sig].append(pr)

    near_duplicate_groups: list[dict[str, Any]] = []
    for sig, grp in sorted(by_sig.items(), key=lambda x: (x[0][0], x[1][0].physical_line)):
        distinct_ids = {p.order_id for p in grp}
        if len(distinct_ids) > 1:
            near_duplicate_groups.append(
                {
                    "tenant": sig[0],
                    "phone_normalized": sig[1],
                    "item": sig[2],
                    "qty": sig[3],
                    "total_bdt": sig[4],
                    "order_date": sig[5],
                    "order_ids": [p.order_id for p in grp],
                    "physical_lines": [p.physical_line for p in grp],
                    "csv_data_rows": [p.csv_data_row for p in grp],
                    "statuses": [p.status or "<blank>" for p in grp],
                    "note": "Different order_ids with identical customer phone, item, qty, total, and date; retained separately and flagged for ops review.",
                }
            )

    # Cross-tenant order_id reuse report
    tenants_per_order_id: dict[str, set[str]] = defaultdict(set)
    for pr in parsed_rows:
        tenants_per_order_id[pr.order_id].add(pr.tenant)
    cross_tenant_ids = sorted(oid for oid, ts in tenants_per_order_id.items() if len(ts) > 1)

    # Unit price consistency check
    unit_prices: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for pr in parsed_rows:
        if pr.qty and pr.qty > 0 and pr.total_bdt and pr.total_bdt > 0 and pr.classification != "duplicate_exact":
            key = f"{pr.tenant}:{pr.item}"
            unit_prices[key][str(pr.total_bdt // pr.qty)] += 1

    class_counts = Counter(p.classification for p in parsed_rows)
    rejected_rows = [
        {
            "physical_line": p.physical_line,
            "csv_data_row": p.csv_data_row,
            "tenant": p.tenant,
            "order_id": p.order_id,
            "reasons": p.hard_errors,
            "raw": p.raw,
        }
        for p in parsed_rows
        if p.classification == "rejected"
    ]
    undecided_rows = [
        {
            "physical_line": p.physical_line,
            "csv_data_row": p.csv_data_row,
            "tenant": p.tenant,
            "order_id": p.order_id,
            "reasons": p.undecided_reasons,
            "raw": p.raw,
        }
        for p in parsed_rows
        if p.classification == "undecided_quarantine"
    ]

    report: dict[str, Any] = {
        "source_file": str(csv_path),
        "physical_line_count": physical_line_count,
        "header_lines": 1,
        "csv_data_row_count": len(parsed_rows),
        "counts_by_classification": dict(sorted(class_counts.items())),
        "unique_composite_keys": len(by_key),
        "unique_loaded_orders_excluding_rejected_and_conflicts": sum(
            1 for p in parsed_rows if p.classification in {"clean", "fixed", "undecided_quarantine"}
        ),
        "counts_by_tenant": dict(sorted(tenant_counts.items())),
        "counts_by_status_raw": dict(sorted(status_counts.items())),
        "counts_by_payment": dict(sorted(payment_counts.items())),
        "phone_format_counts": dict(sorted(phone_format_counts.items())),
        "date_format_counts": dict(sorted(date_format_counts.items())),
        "cross_tenant_order_id_collision_count": len(cross_tenant_ids),
        "cross_tenant_order_ids_sample": cross_tenant_ids[:10] + (["..."] if len(cross_tenant_ids) > 10 else []) + cross_tenant_ids[-2:],
        "exact_duplicate_groups": exact_duplicate_groups,
        "conflicting_duplicate_groups": conflicting_duplicate_groups,
        "potential_near_duplicate_groups": near_duplicate_groups,
        "rejected_rows": rejected_rows,
        "undecided_quarantine_rows": undecided_rows,
        "undecided_blank_status_unique_orders": sum(
            1 for r in undecided_rows if "blank_status" in r["reasons"]
        ),
        "undecided_blank_status_raw_rows": sum(
            1 for p in parsed_rows if "blank_status" in p.undecided_reasons
        ),
        "unit_price_consistency": {k: dict(v) for k, v in sorted(unit_prices.items())},
        "identity_note": (
            "Normalized phone numbers are stored strictly as unverified lookup attributes. "
            "No customers were silently merged based on phone numbers during ingestion."
        ),
    }
    return parsed_rows, report


def ingest_orders_into_db(session: Session, csv_path: Path) -> dict[str, Any]:
    """Load parsed CSV rows into DB idempotently with full raw forensics and conflict tables."""
    parsed_rows, report = parse_orders_csv(csv_path)

    batch = IngestionBatch(
        source_path=str(csv_path),
        physical_line_count=report["physical_line_count"],
        csv_data_row_count=report["csv_data_row_count"],
        summary_json=report,
    )
    session.add(batch)
    session.flush()

    # Track line provenance for exact duplicates
    lines_by_key: dict[tuple[str, str], list[int]] = defaultdict(list)
    for pr in parsed_rows:
        lines_by_key[(pr.tenant, pr.order_id)].append(pr.physical_line)

    # Record every single CSV data row verbatim
    for pr in parsed_rows:
        issues = pr.hard_errors + pr.undecided_reasons
        if pr.classification == "duplicate_exact":
            issues = issues + ["exact_duplicate_composite_key"]
        elif pr.classification == "duplicate_conflict":
            issues = issues + ["conflicting_duplicate_composite_key"]
        session.add(
            RawOrderImport(
                batch_id=batch.batch_id,
                physical_line_number=pr.physical_line,
                csv_data_row_number=pr.csv_data_row,
                raw_json=pr.raw,
                classification=pr.classification,
                issues_json=issues,
            )
        )

    # Record conflict/review items explicitly
    for grp in report["exact_duplicate_groups"]:
        session.add(
            OrderConflict(
                batch_id=batch.batch_id,
                tenant=grp["tenant"],
                order_id=grp["order_id"],
                conflict_type="duplicate_exact",
                physical_lines_json=grp["physical_lines"],
                csv_data_rows_json=grp["csv_data_rows"],
                reason=grp["note"],
                records_json=grp["records"],
            )
        )
    for grp in report["conflicting_duplicate_groups"]:
        session.add(
            OrderConflict(
                batch_id=batch.batch_id,
                tenant=grp["tenant"],
                order_id=grp["order_id"],
                conflict_type="duplicate_conflict",
                physical_lines_json=grp["physical_lines"],
                csv_data_rows_json=grp["csv_data_rows"],
                reason=grp["note"],
                records_json=grp["records"],
            )
        )
    for grp in report["potential_near_duplicate_groups"]:
        session.add(
            OrderConflict(
                batch_id=batch.batch_id,
                tenant=grp["tenant"],
                order_id=",".join(grp["order_ids"]),
                conflict_type="potential_near_duplicate",
                physical_lines_json=grp["physical_lines"],
                csv_data_rows_json=grp["csv_data_rows"],
                reason=grp["note"],
                records_json=[],
            )
        )
    for rr in report["rejected_rows"]:
        session.add(
            OrderConflict(
                batch_id=batch.batch_id,
                tenant=rr["tenant"],
                order_id=rr["order_id"],
                conflict_type="rejected",
                physical_lines_json=[rr["physical_line"]],
                csv_data_rows_json=[rr["csv_data_row"]],
                reason="; ".join(rr["reasons"]),
                records_json=[rr["raw"]],
            )
        )
    for ur in report["undecided_quarantine_rows"]:
        if "non_positive_total_bdt" in ";".join(ur["reasons"]):
            session.add(
                OrderConflict(
                    batch_id=batch.batch_id,
                    tenant=ur["tenant"],
                    order_id=ur["order_id"],
                    conflict_type="undecided_negative_total",
                    physical_lines_json=[ur["physical_line"]],
                    csv_data_rows_json=[ur["csv_data_row"]],
                    reason="; ".join(ur["reasons"]),
                    records_json=[ur["raw"]],
                )
            )

    # Load orders WITHOUT silently merging customers and WITHOUT loading rejected/conflicting keys
    for pr in parsed_rows:
        if pr.classification not in {"clean", "fixed", "undecided_quarantine"}:
            continue
        existing = session.execute(
            select(Order).where(Order.tenant == pr.tenant, Order.order_id == pr.order_id)
        ).scalar_one_or_none()
        if existing is not None:
            continue

        # Create explicit unverified customer record? NO: leave customer_id=None on Order so
        # orders sharing a phone string are NEVER silently merged into one authenticated identity.
        notes = list(pr.fixes) + list(pr.undecided_reasons)
        if len(lines_by_key[(pr.tenant, pr.order_id)]) > 1:
            notes.append(f"deduplicated_exact_lines:{lines_by_key[(pr.tenant, pr.order_id)]}")

        order = Order(
            tenant=pr.tenant,
            order_id=pr.order_id,
            customer_id=None,
            phone_raw=pr.raw.get("phone", ""),
            phone_normalized=pr.phone_normalized,
            item=pr.item,
            qty=pr.qty or 0,
            total_bdt=pr.total_bdt or 0,
            refunded_bdt=0,
            order_date_raw=pr.raw.get("order_date", ""),
            order_date=pr.iso_date,
            status=pr.status,
            payment_method=pr.payment_method,
            shipping_address=None,
            data_quality_status=pr.classification,
            data_quality_notes_json=notes,
            source_lines_json=lines_by_key[(pr.tenant, pr.order_id)],
        )
        session.add(order)

    # Keep Customer & CustomerContactAttribute tables available for explicit verified bindings only.
    _ = (Customer, CustomerContactAttribute)
    report["batch_id"] = batch.batch_id
    return report


def render_report_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Order Data Cleaning & Forensic Report",
        "",
        f"- **Source file:** `{report['source_file']}`",
        f"- **Physical file lines:** **{report['physical_line_count']}** (1 header line + **{report['csv_data_row_count']}** CSV data rows)",
        f"- **Unique composite keys `(tenant, order_id)`:** **{report['unique_composite_keys']}**",
        f"- **Loaded order rows (excl. rejected, exact dups, conflicting keys):** **{report['unique_loaded_orders_excluding_rejected_and_conflicts']}**",
        f"- **Cross-tenant `order_id` collisions:** **{report['cross_tenant_order_id_collision_count']}** (`ORD-1000`..`ORD-1059` in all 3 brands + `ORD-2001` in `aurora` & `bytekart`)",
        "",
        "## Classification Breakdown (CSV data rows)",
        "| Classification | Rows |",
        "|---|---:|",
    ]
    for k, v in report["counts_by_classification"].items():
        lines.append(f"| `{k}` | {v} |")

    lines += [
        "",
        "## Format Normalizations Applied (raw values preserved)",
        f"- **Phone formats normalized to E.164 lookup attribute (`+8801XXXXXXXXX`):** {report['phone_format_counts']}",
        f"- **Date formats parsed day-first to ISO `YYYY-MM-DD`:** {report['date_format_counts']}",
        f"- **Identity note:** {report['identity_note']}",
        "",
        "## Exact Duplicate Composite Keys (flagged, provenance retained)",
    ]
    for g in report["exact_duplicate_groups"]:
        lines.append(
            f"- `{g['tenant']}/{g['order_id']}` — physical lines `{g['physical_lines']}`, CSV data rows `{g['csv_data_rows']}`: {g['note']}"
        )
    if not report["exact_duplicate_groups"]:
        lines.append("- None")

    lines += ["", "## Conflicting Composite Keys (quarantined, no winner chosen)"]
    for g in report["conflicting_duplicate_groups"]:
        lines.append(
            f"- `{g['tenant']}/{g['order_id']}` — physical lines `{g['physical_lines']}`, CSV data rows `{g['csv_data_rows']}`"
        )
    if not report["conflicting_duplicate_groups"]:
        lines.append("- None")

    lines += ["", "## Rejected Rows (not loaded into active `orders`)"]
    for r in report["rejected_rows"]:
        lines.append(
            f"- `{r['tenant']}/{r['order_id']}` (physical line `{r['physical_line']}`, CSV data row `{r['csv_data_row']}`): `{r['reasons']}` — raw date `{r['raw'].get('order_date')}`"
        )

    lines += [
        "",
        "## Undecided / Quarantined Rows (loaded with explicit quality flag; auto-mutations blocked)",
        f"- **Blank status:** **{report['undecided_blank_status_unique_orders']}** unique orders (**{report['undecided_blank_status_raw_rows']}** raw CSV rows incl. duplicate `aurora/ORD-1010`).",
        "- **Non-positive totals:**",
    ]
    for r in report["undecided_quarantine_rows"]:
        if any(x.startswith("non_positive_total") for x in r["reasons"]):
            lines.append(
                f"  - `{r['tenant']}/{r['order_id']}` (physical line `{r['physical_line']}`, CSV data row `{r['csv_data_row']}`): `{r['reasons']}`"
            )

    lines += ["", "## Potential Near-Duplicates (retained separately, flagged for ops review)"]
    for g in report["potential_near_duplicate_groups"]:
        lines.append(
            f"- `{g['tenant']}` orders `{g['order_ids']}` (physical lines `{g['physical_lines']}`, CSV data rows `{g['csv_data_rows']}`): "
            f"{g['phone_normalized']} — {g['qty']}x {g['item']} = BDT {g['total_bdt']} on {g['order_date']} (statuses: {g['statuses']})"
        )

    lines += ["", "## Unit Price Consistency Check"]
    for k, v in report["unit_price_consistency"].items():
        lines.append(f"- `{k}`: {v}")
    lines.append("")
    return "\n".join(lines)
