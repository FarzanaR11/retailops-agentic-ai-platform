"""Database engine, dialect-aware locking, and session helpers."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import quote

from sqlalchemy import Engine, create_engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from src.db.models import Base, Conversation, Order, Refund


def normalize_db_url(url: str) -> str:
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://") and "+psycopg" not in url:
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def is_sqlite_url(url: str) -> bool:
    return url.startswith("sqlite")


def _sqlite_read_only_url(url: str) -> str:
    """Open an existing SQLite file with ``mode=ro`` (never create or write it)."""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return url
    path = url[len(prefix) :]
    if not path or path.startswith(":memory:") or path.startswith("file:"):
        return url
    if "?" in path:
        path = path.split("?", 1)[0]
    encoded = quote(path, safe="/:@")
    return f"sqlite:///file:{encoded}?mode=ro&uri=true"


def build_engine(database_url: str, *, read_only: bool = False) -> Engine:
    url = normalize_db_url(database_url)
    if is_sqlite_url(url):
        engine_url = _sqlite_read_only_url(url) if read_only else url
        engine = create_engine(
            engine_url,
            connect_args={"check_same_thread": False, "timeout": 30},
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _conn_record):
            cursor = dbapi_conn.cursor()
            if read_only:
                # Inspection/dry-run/verify connections must never persist a
                # journal_mode change or write to the database file.
                cursor.execute("PRAGMA query_only=ON;")
            else:
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=15000;")
            cursor.close()

        return engine

    return create_engine(
        url,
        pool_size=20,
        max_overflow=30,
        pool_pre_ping=True,
        future=True,
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db(engine: Engine) -> None:
    # WAL is an application/database initialization setting, not a side effect
    # of merely constructing an engine or inspecting an existing database.
    if engine.dialect.name == "sqlite":
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL;")
    Base.metadata.create_all(engine)


@contextmanager
def write_tx(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Run a serialized write transaction on both SQLite (BEGIN IMMEDIATE) and PostgreSQL."""
    session = session_factory()
    is_sqlite = session.bind.dialect.name == "sqlite"
    try:
        if is_sqlite:
            session.execute(text("BEGIN IMMEDIATE"))
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def lock_order(session: Session, tenant: str, order_id: str) -> Order | None:
    stmt = select(Order).where(Order.tenant == tenant, Order.order_id == order_id)
    if session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return session.execute(stmt).scalar_one_or_none()


def lock_conversation(session: Session, conversation_id: str) -> Conversation | None:
    stmt = select(Conversation).where(Conversation.conversation_id == conversation_id)
    if session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return session.execute(stmt).scalar_one_or_none()


def lock_refund(session: Session, refund_id: str) -> Refund | None:
    stmt = select(Refund).where(Refund.refund_id == refund_id)
    if session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return session.execute(stmt).scalar_one_or_none()
