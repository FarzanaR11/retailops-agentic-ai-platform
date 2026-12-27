#!/usr/bin/env python3
"""Explicit Phase 1 database migration CLI (dry-run by default; --apply required).

Examples:
    python scripts/migrate_db.py --dry-run
    python scripts/migrate_db.py --apply --database-url sqlite:////tmp/copy.db
    python scripts/migrate_db.py --verify --database-url sqlite:////tmp/copy.db
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.db.migration import migrate_database, verify_migration
from src.db.session import build_engine


def main() -> int:
    parser = argparse.ArgumentParser(description="Dry-run, apply, or verify Phase 1 schema migration.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect and print planned changes without writing")
    mode.add_argument("--apply", action="store_true", help="Explicitly apply migration/backfill")
    mode.add_argument("--verify", action="store_true", help="Verify migrated schema and backfilled data")
    parser.add_argument("--database-url", default=None, help="Target database URL (defaults to DATABASE_URL/Settings)")
    args = parser.parse_args()

    database_url = args.database_url or get_settings().database_url
    # Dry-run (the default) and verify use a query-only SQLite connection so
    # inspection cannot alter journal_mode, create sidecars, or write rows.
    engine = build_engine(database_url, read_only=not args.apply)
    try:
        if args.verify:
            report = verify_migration(engine)
            exit_code = 0 if report["ok"] else 1
        else:
            # Default is always a non-mutating dry run unless --apply is explicit.
            report = migrate_database(engine, dry_run=not args.apply)
            exit_code = 0
            if report.get("verification") and not report["verification"]["ok"]:
                exit_code = 1
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
        return exit_code
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
