"""Forensic tests for messy orders.csv ingestion, conflicts, line counts, and non-merging identity."""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import select

from src.config import DEFAULT_DATA_PACK
from src.db.models import Customer, Order, OrderConflict, RawOrderImport
from src.db.session import build_engine, init_db, make_session_factory, write_tx
from src.ingestion.loader import ingest_orders_into_db, parse_orders_csv


def test_exact_counts_physical_lines_vs_data_rows():
    parsed_rows, report = parse_orders_csv(DEFAULT_DATA_PACK / "orders.csv")
    assert report["physical_line_count"] == 186
    assert report["header_lines"] == 1
    assert report["csv_data_row_count"] == 185
    assert len(parsed_rows) == 185
    assert sum(report["counts_by_classification"].values()) == 185
    assert report["counts_by_classification"] == {
        "clean": 20,
        "duplicate_exact": 1,
        "fixed": 136,
        "rejected": 1,
        "undecided_quarantine": 27,
    }
    assert report["unique_loaded_orders_excluding_rejected_and_conflicts"] == 183


def test_specific_data_anomalies_and_no_silent_customer_merge(seeded_sqlite_env):
    _cfg, _engine, sf = seeded_sqlite_env
    with sf() as session:
        # Exact raw import provenance retained for every CSV data row
        raw_count = len(session.execute(select(RawOrderImport)).scalars().all())
        assert raw_count == 185

        # NO silent customer merging from normalized phone numbers
        customers = session.execute(select(Customer)).scalars().all()
        assert customers == []
        orders = session.execute(select(Order)).scalars().all()
        assert len(orders) == 183
        assert all(o.customer_id is None for o in orders)

        # Cross-tenant ORD-2001 stored cleanly as two distinct rows
        aurora_2001 = session.get(Order, ("aurora", "ORD-2001"))
        bytekart_2001 = session.get(Order, ("bytekart", "ORD-2001"))
        assert aurora_2001 is not None and aurora_2001.item == "Jamdani saree"
        assert bytekart_2001 is not None and bytekart_2001.item == "27-inch monitor"

        # Exact duplicate aurora/ORD-1010 keeps provenance [12, 182]
        a1010 = session.get(Order, ("aurora", "ORD-1010"))
        assert a1010 is not None
        assert a1010.source_lines_json == [12, 182]
        assert a1010.data_quality_status == "undecided_quarantine"

        # Invalid calendar date bytekart/ORD-1010 (31/11/2026, physical line 72) rejected
        assert session.get(Order, ("bytekart", "ORD-1010")) is None

        # Negative total aurora/ORD-1005 quarantined
        a1005 = session.get(Order, ("aurora", "ORD-1005"))
        assert a1005 is not None
        assert a1005.total_bdt == -13600
        assert a1005.data_quality_status == "undecided_quarantine"

        # Conflict table captures exact dup, rejected, negative total, and 2 near-duplicate pairs
        conflicts = session.execute(select(OrderConflict)).scalars().all()
        types = {c.conflict_type for c in conflicts}
        assert {"duplicate_exact", "rejected", "undecided_negative_total", "potential_near_duplicate"} <= types
        near_dups = [c for c in conflicts if c.conflict_type == "potential_near_duplicate"]
        assert len(near_dups) == 2


def test_conflicting_composite_key_is_quarantined_without_winner(tmp_path: Path):
    csv_file = tmp_path / "conflict.csv"
    csv_file.write_text(
        "order_id,tenant,phone,item,qty,total_bdt,order_date,status,payment\n"
        "ORD-9001,aurora,01711000099,Cotton kurti,1,1450,2026-12-10,placed,card\n"
        "ORD-9001,aurora,01711000099,Cotton kurti,2,2900,2026-12-10,shipped,card\n",
        encoding="utf-8",
    )
    engine = build_engine(f"sqlite:///{tmp_path / 'conflict.db'}")
    init_db(engine)
    sf = make_session_factory(engine)
    with write_tx(sf) as session:
        report = ingest_orders_into_db(session, csv_file)

    assert report["physical_line_count"] == 3
    assert report["csv_data_row_count"] == 2
    assert len(report["conflicting_duplicate_groups"]) == 1
    assert report["counts_by_classification"]["duplicate_conflict"] == 2

    with sf() as session:
        # Must NOT arbitrarily pick either row into active orders!
        assert session.get(Order, ("aurora", "ORD-9001")) is None
        conflicts = session.execute(select(OrderConflict)).scalars().all()
        assert len(conflicts) == 1
        assert conflicts[0].conflict_type == "duplicate_conflict"
        assert conflicts[0].physical_lines_json == [2, 3]
    engine.dispose()
