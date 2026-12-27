"""Explicit, idempotent migration/backfill for the Phase 1 conversation schema.

This module is intentionally NOT invoked automatically by ``init_db`` or by
application import. Operators must run it explicitly after reviewing the
dry-run plan, e.g.::

    python scripts/migrate_db.py --dry-run
    python scripts/migrate_db.py --apply
    python scripts/migrate_db.py --verify

Legacy conversations keep their historical rows and ``external_thread_id``
stays NULL (no thread IDs are invented from phone numbers). A unique internal
key ``legacy:<conversation_id>`` is backfilled for each legacy row, the old
phone-based unique constraint is removed, and the new conversation-key unique
constraint plus missing security tables/indexes are created safely.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import Engine, MetaData, inspect, text
from sqlalchemy.schema import CreateTable

from src.db.models import Base, Conversation, Customer

OLD_CONV_UNIQUE = "uq_conv_tenant_channel_lookup"
NEW_CONV_UNIQUE = "uq_conv_tenant_channel_key"
OLD_CONV_UNIQUE_COLUMNS = ("tenant", "external_channel", "lookup_phone_normalized")
NEW_CONV_UNIQUE_COLUMNS = ("tenant", "external_channel", "conversation_key")
NEW_CONV_COLUMNS = ("external_thread_id", "conversation_key")
EXPECTED_CONV_COLUMNS = tuple(str(col.name) for col in Conversation.__table__.columns)
CONVERSATION_INDEXES = (
    ("ix_conversations_tenant", ("tenant",)),
    ("ix_conversations_external_thread_id", ("external_thread_id",)),
)
SECURITY_TABLES = ("customer_credentials", "webhook_nonces")
TEMP_TABLE = "conversations__b4_new"
AUDIT_LOG_TABLE = "audit_log"
AUDIT_LOG_COST_COLUMN = "llm_cost_usd"
TEMP_AUDIT_TABLE = "audit_log__llm_cost_nullable_new"
AUDIT_LOG_INDEXES = (
    ("ix_audit_log_tenant", ("tenant",)),
    ("ix_audit_log_event_id", ("event_id",)),
    ("ix_audit_log_conversation_id", ("conversation_id",)),
    ("ix_audit_log_order_id", ("order_id",)),
)


def _as_column_tuple(value: Any) -> tuple[str, ...]:
    return tuple(str(c) for c in (value or ()))


def inspect_migration_state(engine: Engine) -> dict[str, Any]:
    """Read-only inspection of the schema state used for dry-run planning."""
    with engine.connect() as conn:
        inspector = inspect(conn)
        tables = set(inspector.get_table_names())
        conversations_exists = "conversations" in tables
        conversation_columns: list[str] = []
        unique_constraints: list[dict[str, Any]] = []
        indexes: list[dict[str, Any]] = []
        if conversations_exists:
            conversation_columns = [str(c["name"]) for c in inspector.get_columns("conversations")]
            unique_constraints = list(inspector.get_unique_constraints("conversations"))
            indexes = list(inspector.get_indexes("conversations"))

        old_constraint_names: list[str] = []
        new_constraint_present = False
        for uc in unique_constraints:
            name = str(uc.get("name") or "")
            cols = _as_column_tuple(uc.get("column_names"))
            if name == OLD_CONV_UNIQUE or cols == OLD_CONV_UNIQUE_COLUMNS:
                if name:
                    old_constraint_names.append(name)
            if name == NEW_CONV_UNIQUE or cols == NEW_CONV_UNIQUE_COLUMNS:
                new_constraint_present = True
        for ix in indexes:
            name = str(ix.get("name") or "")
            cols = _as_column_tuple(ix.get("column_names"))
            if ix.get("unique") and (name == NEW_CONV_UNIQUE or cols == NEW_CONV_UNIQUE_COLUMNS):
                new_constraint_present = True
            if name == OLD_CONV_UNIQUE or (ix.get("unique") and cols == OLD_CONV_UNIQUE_COLUMNS):
                old_constraint_names.append(name)

        index_names = {str(ix.get("name") or "") for ix in indexes}
        missing_indexes = [
            name
            for name, cols in CONVERSATION_INDEXES
            if name not in index_names
            or not all(col in conversation_columns for col in cols)
        ]
        missing_conversation_columns = [
            col for col in NEW_CONV_COLUMNS if col not in conversation_columns
        ]
        missing_expected_conversation_columns = [
            col for col in EXPECTED_CONV_COLUMNS if col not in conversation_columns
        ]
        missing_security_tables = [name for name in SECURITY_TABLES if name not in tables]
        missing_base_tables = sorted(set(Base.metadata.tables) - tables)

        audit_log_exists = AUDIT_LOG_TABLE in tables
        audit_log_columns: list[str] = []
        audit_log_llm_cost_usd_present = False
        audit_log_llm_cost_usd_nullable: bool | None = None
        audit_log_index_names: list[str] = []
        audit_log_row_count: int | None = None
        audit_log_null_cost_rows: int | None = None
        if audit_log_exists:
            audit_columns_meta = list(inspector.get_columns(AUDIT_LOG_TABLE))
            audit_log_columns = [str(c["name"]) for c in audit_columns_meta]
            for col in audit_columns_meta:
                if str(col["name"]) == AUDIT_LOG_COST_COLUMN:
                    audit_log_llm_cost_usd_present = True
                    audit_log_llm_cost_usd_nullable = bool(col.get("nullable"))
                    break
            audit_log_index_names = sorted(
                str(ix.get("name"))
                for ix in inspector.get_indexes(AUDIT_LOG_TABLE)
                if ix.get("name")
            )
            audit_log_row_count = int(
                conn.execute(text(f"SELECT COUNT(*) FROM {AUDIT_LOG_TABLE}")).scalar_one()
            )
            if audit_log_llm_cost_usd_present:
                audit_log_null_cost_rows = int(
                    conn.execute(
                        text(
                            f"SELECT COUNT(*) FROM {AUDIT_LOG_TABLE} "
                            f"WHERE {AUDIT_LOG_COST_COLUMN} IS NULL"
                        )
                    ).scalar_one()
                )
        missing_audit_log_indexes = (
            [
                name
                for name, cols in AUDIT_LOG_INDEXES
                if name not in audit_log_index_names
                or not all(col in audit_log_columns for col in cols)
            ]
            if audit_log_exists
            else []
        )

        legacy_row_count: int | None = None
        duplicate_key_groups: int | None = None
        null_key_rows: int | None = None
        if conversations_exists:
            legacy_row_count = int(
                conn.execute(text("SELECT COUNT(*) FROM conversations")).scalar_one()
            )
            if "conversation_key" in conversation_columns:
                null_key_rows = int(
                    conn.execute(
                        text(
                            "SELECT COUNT(*) FROM conversations "
                            "WHERE conversation_key IS NULL OR conversation_key = ''"
                        )
                    ).scalar_one()
                )
                duplicate_key_groups = int(
                    conn.execute(
                        text(
                            "SELECT COUNT(*) FROM ("
                            "SELECT tenant, external_channel, conversation_key "
                            "FROM conversations GROUP BY tenant, external_channel, conversation_key "
                            "HAVING COUNT(*) > 1)"
                        )
                    ).scalar_one()
                )

    needs_conversation_rebuild = bool(
        conversations_exists
        and (
            missing_conversation_columns
            or old_constraint_names
            or not new_constraint_present
            or missing_indexes
            or (duplicate_key_groups or 0) > 0
        )
    )
    needs_audit_log_cost_migration = bool(
        audit_log_exists
        and (
            not audit_log_llm_cost_usd_present
            or audit_log_llm_cost_usd_nullable is not True
        )
    )
    needs_audit_log_index_migration = bool(audit_log_exists and missing_audit_log_indexes)
    needs_audit_log_migration = bool(
        needs_audit_log_cost_migration or needs_audit_log_index_migration
    )
    return {
        "dialect": engine.dialect.name,
        "tables": sorted(tables),
        "conversations_exists": conversations_exists,
        "conversation_columns": conversation_columns,
        "missing_conversation_columns": missing_conversation_columns,
        "missing_expected_conversation_columns": missing_expected_conversation_columns,
        "old_conversation_constraints": sorted(set(old_constraint_names)),
        "new_conversation_constraint_present": new_constraint_present,
        "missing_conversation_indexes": missing_indexes,
        "audit_log_exists": audit_log_exists,
        "audit_log_columns": audit_log_columns,
        "audit_log_llm_cost_usd_present": audit_log_llm_cost_usd_present,
        "audit_log_llm_cost_usd_nullable": audit_log_llm_cost_usd_nullable,
        "audit_log_indexes": audit_log_index_names,
        "missing_audit_log_indexes": missing_audit_log_indexes,
        "audit_log_rows": audit_log_row_count,
        "audit_log_null_cost_rows": audit_log_null_cost_rows,
        "needs_audit_log_cost_migration": needs_audit_log_cost_migration,
        "needs_audit_log_index_migration": needs_audit_log_index_migration,
        "needs_audit_log_migration": needs_audit_log_migration,
        "missing_security_tables": missing_security_tables,
        "missing_base_tables": missing_base_tables,
        "legacy_conversation_rows": legacy_row_count,
        "null_conversation_key_rows": null_key_rows,
        "duplicate_conversation_key_groups": duplicate_key_groups,
        "needs_conversation_rebuild": needs_conversation_rebuild,
        "needs_migration": bool(
            needs_conversation_rebuild
            or needs_audit_log_migration
            or missing_security_tables
            or missing_base_tables
        ),
    }


def _planned_actions(state: dict[str, Any]) -> list[str]:
    actions: list[str] = []
    if state["missing_base_tables"] or state["missing_security_tables"]:
        actions.append("create_missing_tables_and_indexes")
    if state["conversations_exists"] and state["needs_conversation_rebuild"]:
        actions.extend(
            [
                "preserve_all_historical_conversations",
                "add_external_thread_id_column_without_inventing_values",
                "backfill_unique_conversation_key_legacy_<conversation_id>",
                f"remove_old_phone_unique_constraint({OLD_CONV_UNIQUE})",
                f"add_new_conversation_key_unique_constraint({NEW_CONV_UNIQUE})",
                "recreate_conversation_indexes",
            ]
        )
    if state.get("audit_log_exists") and state.get("needs_audit_log_cost_migration"):
        actions.extend(
            [
                "preserve_all_historical_audit_rows_and_columns",
                "allow_null_audit_log_llm_cost_usd",
                "preserve_audit_log_primary_key_and_indexes",
            ]
        )
    if state.get("audit_log_exists") and state.get("needs_audit_log_index_migration"):
        actions.append("create_missing_audit_log_indexes")
    return actions


def _new_conversation_table_ddl(conn) -> tuple[str, list[str]]:
    metadata = MetaData()
    Customer.__table__.to_metadata(metadata, name="customers")
    temp_table = Conversation.__table__.to_metadata(metadata, name=TEMP_TABLE)
    ddl = str(CreateTable(temp_table).compile(dialect=conn.dialect))
    columns = [str(col.name) for col in Conversation.__table__.columns]
    return ddl, columns


def _apply_sqlite_conversation_rebuild(engine: Engine, state: dict[str, Any]) -> int:
    old_columns = list(state["conversation_columns"])
    with engine.connect() as raw_conn:
        conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
        # SQLite requires PRAGMA foreign_keys to be toggled outside a transaction.
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                conn.exec_driver_sql(f"DROP TABLE IF EXISTS {TEMP_TABLE}")
                ddl, all_columns = _new_conversation_table_ddl(conn)
                conn.exec_driver_sql(ddl)

                select_exprs: list[str] = []
                for column in all_columns:
                    if column == "external_thread_id":
                        if column in old_columns:
                            select_exprs.append('"external_thread_id"')
                        else:
                            select_exprs.append("NULL")
                    elif column == "conversation_key":
                        if column in old_columns:
                            select_exprs.append(
                                "COALESCE(NULLIF(conversation_key, ''), 'legacy:' || conversation_id)"
                            )
                        else:
                            select_exprs.append("'legacy:' || conversation_id")
                    else:
                        select_exprs.append(f'"{column}"')
                insert_columns = ", ".join(f'"{c}"' for c in all_columns)
                conn.exec_driver_sql(
                    f"INSERT INTO {TEMP_TABLE} ({insert_columns}) "
                    f"SELECT {', '.join(select_exprs)} FROM conversations"
                )
                copied = int(
                    conn.exec_driver_sql(f"SELECT COUNT(*) FROM {TEMP_TABLE}").scalar_one()
                )
                expected = int(state.get("legacy_conversation_rows") or 0)
                if copied != expected:
                    raise RuntimeError(
                        f"Conversation row count mismatch during migration: copied={copied}, expected={expected}"
                    )
                # Reject duplicate keys before swapping tables rather than silently losing uniqueness.
                dupes = int(
                    conn.exec_driver_sql(
                        f"SELECT COUNT(*) FROM (SELECT tenant, external_channel, conversation_key "
                        f"FROM {TEMP_TABLE} GROUP BY tenant, external_channel, conversation_key "
                        f"HAVING COUNT(*) > 1)"
                    ).scalar_one()
                )
                if dupes:
                    raise RuntimeError(
                        f"Duplicate conversation keys detected during migration ({dupes} groups)"
                    )
                conn.exec_driver_sql("DROP TABLE conversations")
                conn.exec_driver_sql(f"ALTER TABLE {TEMP_TABLE} RENAME TO conversations")
                conn.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_conversations_tenant ON conversations (tenant)"
                )
                conn.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_conversations_external_thread_id "
                    "ON conversations (external_thread_id)"
                )
                fk_errors = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if fk_errors:
                    raise RuntimeError(f"Foreign key violations detected after migration: {fk_errors}")
                conn.exec_driver_sql("COMMIT")
                return copied
            except Exception:
                conn.exec_driver_sql("ROLLBACK")
                raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _apply_postgres_conversation_migration(conn, state: dict[str, Any]) -> int:
    old_columns = set(state["conversation_columns"])
    if "external_thread_id" not in old_columns:
        conn.execute(text("ALTER TABLE conversations ADD COLUMN external_thread_id VARCHAR(128)"))
    if "conversation_key" not in old_columns:
        conn.execute(text("ALTER TABLE conversations ADD COLUMN conversation_key VARCHAR(160)"))
    conn.execute(
        text(
            "UPDATE conversations "
            "SET conversation_key = 'legacy:' || conversation_id "
            "WHERE conversation_key IS NULL OR conversation_key = ''"
        )
    )
    conn.execute(text("ALTER TABLE conversations ALTER COLUMN conversation_key SET NOT NULL"))

    current = inspect(conn)
    for uc in current.get_unique_constraints("conversations"):
        name = uc.get("name")
        cols = _as_column_tuple(uc.get("column_names"))
        if name and (name == OLD_CONV_UNIQUE or cols == OLD_CONV_UNIQUE_COLUMNS):
            quoted = conn.dialect.identifier_preparer.quote(name)
            conn.execute(text(f"ALTER TABLE conversations DROP CONSTRAINT IF EXISTS {quoted}"))
    for ix in current.get_indexes("conversations"):
        name = ix.get("name")
        cols = _as_column_tuple(ix.get("column_names"))
        if name and ix.get("unique") and cols == OLD_CONV_UNIQUE_COLUMNS:
            quoted = conn.dialect.identifier_preparer.quote(name)
            conn.execute(text(f"DROP INDEX IF EXISTS {quoted}"))

    current = inspect(conn)
    new_present = any(
        str(uc.get("name") or "") == NEW_CONV_UNIQUE
        or _as_column_tuple(uc.get("column_names")) == NEW_CONV_UNIQUE_COLUMNS
        for uc in current.get_unique_constraints("conversations")
    ) or any(
        ix.get("unique") and _as_column_tuple(ix.get("column_names")) == NEW_CONV_UNIQUE_COLUMNS
        for ix in current.get_indexes("conversations")
    )
    if not new_present:
        conn.execute(
            text(
                f"ALTER TABLE conversations ADD CONSTRAINT {NEW_CONV_UNIQUE} "
                "UNIQUE (tenant, external_channel, conversation_key)"
            )
        )
    conn.execute(
        text("CREATE INDEX IF NOT EXISTS ix_conversations_tenant ON conversations (tenant)")
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_conversations_external_thread_id "
            "ON conversations (external_thread_id)"
        )
    )
    return int(conn.execute(text("SELECT COUNT(*) FROM conversations")).scalar_one())


def _quote_sqlite_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _sqlite_audit_log_table_ddl(column_rows: list[Any]) -> str:
    """Build a replacement audit_log table preserving every old column/PK.

    Only ``llm_cost_usd`` has its NOT NULL flag removed; types, defaults, other
    nullability flags, column order, and primary-key columns are preserved.
    """
    column_defs: list[str] = []
    pk_columns: list[tuple[int, str]] = []
    for _cid, name, col_type, notnull, default_value, pk in column_rows:
        col_name = str(name)
        parts = [_quote_sqlite_identifier(col_name)]
        if col_type:
            parts.append(str(col_type))
        if int(notnull) and col_name != AUDIT_LOG_COST_COLUMN:
            parts.append("NOT NULL")
        if default_value is not None:
            parts.append(f"DEFAULT {default_value}")
        if int(pk):
            pk_columns.append((int(pk), col_name))
        column_defs.append(" ".join(parts))
    if pk_columns:
        ordered_pk = ", ".join(
            _quote_sqlite_identifier(name) for _order, name in sorted(pk_columns)
        )
        column_defs.append(f"PRIMARY KEY ({ordered_pk})")
    return f"CREATE TABLE {TEMP_AUDIT_TABLE} ({', '.join(column_defs)})"


def _ensure_sqlite_audit_log_indexes(conn) -> None:
    for index_name, columns in AUDIT_LOG_INDEXES:
        cols_sql = ", ".join(_quote_sqlite_identifier(col) for col in columns)
        conn.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS {_quote_sqlite_identifier(index_name)} "
            f"ON {AUDIT_LOG_TABLE} ({cols_sql})"
        )


def _apply_sqlite_audit_log_migration(engine: Engine, state: dict[str, Any]) -> int:
    """Make audit_log.llm_cost_usd nullable on SQLite without losing data.

    SQLite cannot DROP NOT NULL directly, so a NOT NULL legacy table is rebuilt
    transactionally: all columns/rows/PK are copied and every explicitly created
    index captured from ``sqlite_master`` (non-null SQL) is recreated. Triggers,
    table-level CHECK/UNIQUE constraints, foreign keys, and implicit autoindexes
    are not reconstructed by this rebuild. Historical 0.0 values are copied
    unchanged (never converted to NULL).
    """
    needs_rebuild = bool(
        state.get("audit_log_llm_cost_usd_present")
        and state.get("audit_log_llm_cost_usd_nullable") is False
    )
    if not needs_rebuild:
        with engine.begin() as conn:
            if not state.get("audit_log_llm_cost_usd_present"):
                conn.exec_driver_sql(
                    f"ALTER TABLE {AUDIT_LOG_TABLE} ADD COLUMN {AUDIT_LOG_COST_COLUMN} FLOAT"
                )
            _ensure_sqlite_audit_log_indexes(conn)
        with engine.connect() as conn:
            return int(
                conn.execute(text(f"SELECT COUNT(*) FROM {AUDIT_LOG_TABLE}")).scalar_one()
            )

    with engine.connect() as raw_conn:
        conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                column_rows = conn.exec_driver_sql(
                    f"PRAGMA table_info({AUDIT_LOG_TABLE})"
                ).fetchall()
                if not column_rows:
                    raise RuntimeError("audit_log table disappeared before migration")
                index_rows = conn.exec_driver_sql(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                    (AUDIT_LOG_TABLE,),
                ).fetchall()
                expected_rows = int(
                    conn.exec_driver_sql(
                        f"SELECT COUNT(*) FROM {AUDIT_LOG_TABLE}"
                    ).scalar_one()
                )
                conn.exec_driver_sql(f"DROP TABLE IF EXISTS {TEMP_AUDIT_TABLE}")
                conn.exec_driver_sql(_sqlite_audit_log_table_ddl(column_rows))
                all_columns = [str(row[1]) for row in column_rows]
                insert_columns = ", ".join(
                    _quote_sqlite_identifier(col) for col in all_columns
                )
                select_columns = ", ".join(
                    _quote_sqlite_identifier(col) for col in all_columns
                )
                conn.exec_driver_sql(
                    f"INSERT INTO {TEMP_AUDIT_TABLE} ({insert_columns}) "
                    f"SELECT {select_columns} FROM {AUDIT_LOG_TABLE}"
                )
                copied = int(
                    conn.exec_driver_sql(
                        f"SELECT COUNT(*) FROM {TEMP_AUDIT_TABLE}"
                    ).scalar_one()
                )
                if copied != expected_rows:
                    raise RuntimeError(
                        "audit_log row count mismatch during migration: "
                        f"copied={copied}, expected={expected_rows}"
                    )
                conn.exec_driver_sql(f"DROP TABLE {AUDIT_LOG_TABLE}")
                conn.exec_driver_sql(
                    f"ALTER TABLE {TEMP_AUDIT_TABLE} RENAME TO {AUDIT_LOG_TABLE}"
                )
                for _index_name, index_sql in index_rows:
                    if index_sql:
                        conn.exec_driver_sql(str(index_sql))
                _ensure_sqlite_audit_log_indexes(conn)
                fk_errors = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if fk_errors:
                    raise RuntimeError(
                        f"Foreign key violations detected after audit_log migration: {fk_errors}"
                    )
                conn.exec_driver_sql("COMMIT")
                return copied
            except Exception:
                conn.exec_driver_sql("ROLLBACK")
                raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _apply_postgres_audit_log_migration(conn, state: dict[str, Any]) -> int:
    if not state.get("audit_log_llm_cost_usd_present"):
        conn.execute(
            text(
                f"ALTER TABLE {AUDIT_LOG_TABLE} "
                f"ADD COLUMN {AUDIT_LOG_COST_COLUMN} DOUBLE PRECISION"
            )
        )
    elif state.get("audit_log_llm_cost_usd_nullable") is False:
        conn.execute(
            text(
                f"ALTER TABLE {AUDIT_LOG_TABLE} "
                f"ALTER COLUMN {AUDIT_LOG_COST_COLUMN} DROP NOT NULL"
            )
        )
    for index_name, columns in AUDIT_LOG_INDEXES:
        cols_sql = ", ".join(columns)
        conn.execute(
            text(
                f"CREATE INDEX IF NOT EXISTS {index_name} "
                f"ON {AUDIT_LOG_TABLE} ({cols_sql})"
            )
        )
    return int(
        conn.execute(text(f"SELECT COUNT(*) FROM {AUDIT_LOG_TABLE}")).scalar_one()
    )


def migrate_database(engine: Engine, *, dry_run: bool = True) -> dict[str, Any]:
    """Inspect/plan or explicitly apply the Phase 1 schema migration.

    ``dry_run=True`` is strictly read-only. Callers must opt in with
    ``dry_run=False`` to modify the target database.
    """
    before = inspect_migration_state(engine)
    actions = _planned_actions(before)
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "dialect": before["dialect"],
        "before": before,
        "planned_actions": actions,
        "applied": False,
        "backfilled_legacy_keys": 0,
        "audit_log_migrated_rows": 0,
        "tables_created": [],
    }
    if dry_run or not actions:
        report["after"] = before
        report["verification"] = verify_migration(engine) if not actions else None
        return report

    # Step 1: safely create missing tables/indexes (including security tables).
    missing_before = set(before["missing_base_tables"]) | set(before["missing_security_tables"])
    Base.metadata.create_all(engine)
    report["tables_created"] = sorted(name for name in missing_before if name in Base.metadata.tables)

    # Step 2: migrate/backfill the existing conversations table if needed.
    backfilled = 0
    if before["conversations_exists"] and before["needs_conversation_rebuild"]:
        if engine.dialect.name == "sqlite":
            backfilled = _apply_sqlite_conversation_rebuild(engine, before)
        elif engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                backfilled = _apply_postgres_conversation_migration(conn, before)
        else:
            raise RuntimeError(f"Unsupported migration dialect: {engine.dialect.name}")

    # Step 3: make audit_log.llm_cost_usd nullable while preserving rows/indexes.
    audit_rows = 0
    if before["audit_log_exists"] and before["needs_audit_log_migration"]:
        if engine.dialect.name == "sqlite":
            audit_rows = _apply_sqlite_audit_log_migration(engine, before)
        elif engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                audit_rows = _apply_postgres_audit_log_migration(conn, before)
        else:
            raise RuntimeError(f"Unsupported migration dialect: {engine.dialect.name}")

    after = inspect_migration_state(engine)
    verification = verify_migration(engine)
    report.update(
        {
            "applied": True,
            "backfilled_legacy_keys": backfilled,
            "audit_log_migrated_rows": audit_rows,
            "after": after,
            "verification": verification,
        }
    )
    if after["needs_migration"] or not verification["ok"]:
        raise RuntimeError(
            f"Migration did not reach the expected schema state: after={after}, verification={verification}"
        )
    return report


def _postgres_foreign_key_errors(conn) -> list[tuple[str, str, str]]:
    """Check every discovered PostgreSQL foreign key for orphaned child rows.

    PostgreSQL has no ``PRAGMA foreign_key_check`` equivalent, so this queries
    each foreign key reported by SQLAlchemy's inspector. Any query failure is
    reported as an error so verification fails closed rather than claiming FKs
    are valid.
    """
    inspector = inspect(conn)
    preparer = conn.dialect.identifier_preparer
    errors: list[tuple[str, str, str]] = []
    for table_name in inspector.get_table_names():
        try:
            foreign_keys = inspector.get_foreign_keys(table_name)
        except Exception as exc:  # pragma: no cover - dialect/driver failure path
            errors.append((table_name, "<inspect>", type(exc).__name__))
            continue
        for fk in foreign_keys:
            constrained = [str(c) for c in (fk.get("constrained_columns") or [])]
            referred_table = fk.get("referred_table")
            referred = [str(c) for c in (fk.get("referred_columns") or [])]
            constraint_name = str(fk.get("name") or f"{table_name}_fk")
            if (
                not constrained
                or not referred_table
                or len(constrained) != len(referred)
            ):
                errors.append(
                    (table_name, constraint_name, "unsupported_foreign_key_definition")
                )
                continue
            child_alias = "child"
            parent_alias = "parent"
            join_condition = " AND ".join(
                f"{child_alias}.{preparer.quote(c)} = {parent_alias}.{preparer.quote(r)}"
                for c, r in zip(constrained, referred)
            )
            non_null_condition = " AND ".join(
                f"{child_alias}.{preparer.quote(c)} IS NOT NULL" for c in constrained
            )
            sql = (
                f"SELECT 1 FROM {preparer.quote(table_name)} AS {child_alias} "
                f"LEFT JOIN {preparer.quote(str(referred_table))} AS {parent_alias} "
                f"ON {join_condition} "
                f"WHERE {non_null_condition} "
                f"AND {parent_alias}.{preparer.quote(referred[0])} IS NULL LIMIT 1"
            )
            try:
                if conn.execute(text(sql)).first() is not None:
                    errors.append((table_name, constraint_name, "orphaned_reference"))
            except Exception as exc:  # pragma: no cover - SQL/driver failure path
                errors.append((table_name, constraint_name, type(exc).__name__))
    return errors


def verify_migration(engine: Engine) -> dict[str, Any]:
    """Read-only verification of migrated schema and backfilled data."""
    state = inspect_migration_state(engine)
    checks: dict[str, bool] = {
        "all_base_tables_present": not state["missing_base_tables"],
        "conversations_table_exists": bool(state["conversations_exists"]),
        "conversation_columns_present": all(
            col in state["conversation_columns"] for col in EXPECTED_CONV_COLUMNS
        ),
        "old_phone_unique_constraint_removed": not state["old_conversation_constraints"],
        "new_conversation_key_unique_constraint_present": bool(
            state["new_conversation_constraint_present"]
        ),
        "security_tables_present": not state["missing_security_tables"],
        "conversation_indexes_present": not state["missing_conversation_indexes"],
        "audit_log_table_exists": bool(state.get("audit_log_exists")),
        "audit_log_llm_cost_usd_nullable": bool(
            state.get("audit_log_llm_cost_usd_present")
            and state.get("audit_log_llm_cost_usd_nullable") is True
        ),
        "audit_log_indexes_present": bool(
            state.get("audit_log_exists")
            and not state.get("missing_audit_log_indexes")
        ),
    }
    details: dict[str, Any] = {
        "legacy_conversation_rows": state["legacy_conversation_rows"],
        "missing_base_tables": state["missing_base_tables"],
        "missing_expected_conversation_columns": state["missing_expected_conversation_columns"],
        "external_thread_id_nulls": None,
        "conversation_key_nulls": state["null_conversation_key_rows"],
        "duplicate_conversation_key_groups": state["duplicate_conversation_key_groups"],
        "audit_log_rows": state.get("audit_log_rows"),
        "audit_log_null_cost_rows": state.get("audit_log_null_cost_rows"),
        "foreign_key_check_method": "not_run",
        "foreign_key_errors": [],
    }
    if state["conversations_exists"] and checks["conversation_columns_present"]:
        with engine.connect() as conn:
            details["external_thread_id_nulls"] = int(
                conn.execute(
                    text("SELECT COUNT(*) FROM conversations WHERE external_thread_id IS NULL")
                ).scalar_one()
            )
            details["conversation_key_nulls"] = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM conversations "
                        "WHERE conversation_key IS NULL OR conversation_key = ''"
                    )
                ).scalar_one()
            )
            details["duplicate_conversation_key_groups"] = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM ("
                        "SELECT tenant, external_channel, conversation_key "
                        "FROM conversations GROUP BY tenant, external_channel, conversation_key "
                        "HAVING COUNT(*) > 1)"
                    )
                ).scalar_one()
            )
    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            details["foreign_key_check_method"] = "sqlite_pragma"
            details["foreign_key_errors"] = [
                tuple(row)
                for row in conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            ]
    elif engine.dialect.name == "postgresql" and not state["missing_base_tables"]:
        with engine.connect() as conn:
            details["foreign_key_check_method"] = "postgresql_query"
            details["foreign_key_errors"] = _postgres_foreign_key_errors(conn)
    checks["conversation_keys_backfilled_unique"] = (
        details["conversation_key_nulls"] == 0
        and details["duplicate_conversation_key_groups"] == 0
    )
    checks["foreign_keys_valid"] = (
        details["foreign_key_check_method"] != "not_run"
        and not details["foreign_key_errors"]
    )
    return {"ok": all(checks.values()), "checks": checks, "details": details, "state": state}

