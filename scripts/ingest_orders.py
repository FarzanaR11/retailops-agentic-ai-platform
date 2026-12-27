"""Run forensic ingestion of orders.csv and emit JSON + Markdown reports."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.db.session import build_engine, init_db, make_session_factory, write_tx
from src.ingestion.loader import ingest_orders_into_db, render_report_markdown


def main() -> None:
    settings = get_settings()
    csv_path = settings.data_pack_dir / "orders.csv"
    engine = build_engine(settings.database_url)
    init_db(engine)
    sf = make_session_factory(engine)
    with write_tx(sf) as session:
        report = ingest_orders_into_db(session, csv_path)

    reports_dir = Path("reports")
    reports_dir.mkdir(exist_ok=True)
    (reports_dir / "data_cleaning_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    (reports_dir / "data_cleaning_report.md").write_text(
        render_report_markdown(report), encoding="utf-8"
    )
    print(json.dumps({
        "physical_line_count": report["physical_line_count"],
        "csv_data_row_count": report["csv_data_row_count"],
        "counts_by_classification": report["counts_by_classification"],
        "unique_loaded": report["unique_loaded_orders_excluding_rejected_and_conflicts"],
        "exact_dups": len(report["exact_duplicate_groups"]),
        "conflicts": len(report["conflicting_duplicate_groups"]),
        "near_dups": len(report["potential_near_duplicate_groups"]),
        "rejected": len(report["rejected_rows"]),
    }, indent=2))


if __name__ == "__main__":
    main()
