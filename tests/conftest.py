"""Shared pytest fixtures: SQLite WAL, real PostgreSQL (pgserver), and controllable payment simulator."""
from __future__ import annotations

import json
import secrets
import socket
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from src.agent.auth import (
    CUSTOMER_AUTH_TOKEN_HEADER,
    WEBHOOK_CHANNEL_HEADER,
    WEBHOOK_NONCE_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_TENANT_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    compute_webhook_signature,
    hash_customer_auth_token,
)
from src.config import Settings
from src.db.models import (
    Customer,
    CustomerContactAttribute,
    CustomerCredential,
    Order,
    new_id,
)
from src.db.session import build_engine, init_db, make_session_factory, write_tx
from src.ingestion.loader import ingest_orders_into_db
from src.policies.service import seed_policies


def webhook_headers(
    settings: Settings,
    *,
    tenant: str,
    raw_body: bytes,
    channel: str = "webhook",
    secret_override: str | None = None,
    timestamp: str | int | None = None,
    nonce: str | None = None,
    customer_auth_token: str | None = None,
) -> dict[str, str]:
    secret = secret_override or settings.webhook_secret_for(tenant, channel)
    assert secret, f"No webhook secret configured for {tenant}:{channel}"
    ts = str(int(time.time()) if timestamp is None else timestamp)
    nonce_value = nonce or secrets.token_urlsafe(24)
    headers = {
        "Content-Type": "application/json",
        WEBHOOK_TENANT_HEADER: tenant,
        WEBHOOK_CHANNEL_HEADER: channel,
        WEBHOOK_TIMESTAMP_HEADER: ts,
        WEBHOOK_NONCE_HEADER: nonce_value,
        WEBHOOK_SIGNATURE_HEADER: compute_webhook_signature(
            secret,
            raw_body,
            tenant=tenant,
            channel=channel,
            timestamp=ts,
            nonce=nonce_value,
            customer_auth_token=customer_auth_token or "",
        ),
    }
    if customer_auth_token:
        headers[CUSTOMER_AUTH_TOKEN_HEADER] = customer_auth_token
    return headers


def post_webhook(
    client,
    settings: Settings,
    payload: dict[str, Any],
    *,
    channel: str = "webhook",
    secret_override: str | None = None,
    extra_headers: dict[str, str] | None = None,
    customer_auth_token: str | None = None,
    timestamp: str | int | None = None,
    nonce: str | None = None,
):
    raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = webhook_headers(
        settings,
        tenant=str(payload["tenant"]),
        raw_body=raw_body,
        channel=channel,
        secret_override=secret_override,
        customer_auth_token=customer_auth_token,
        timestamp=timestamp,
        nonce=nonce,
    )
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/webhook", content=raw_body, headers=headers)


def seed_verified_customer(
    session_factory,
    *,
    tenant: str,
    phone_normalized: str,
    order_ids: list[str] | None = None,
    auth_token: str | None = None,
) -> str:
    """Explicitly create a verified customer + credential + phone binding for tests.

    Returns the customer_id. The caller must supply/know the matching auth_token
    to use verified_customer_id on signed webhook events.
    """
    customer_id = new_id("cus")
    token = auth_token or secrets.token_urlsafe(24)
    with write_tx(session_factory) as session:
        session.add(
            Customer(customer_id=customer_id, tenant=tenant, identity_status="verified")
        )
        session.add(
            CustomerContactAttribute(
                customer_id=customer_id,
                tenant=tenant,
                attr_type="phone",
                raw_value=phone_normalized,
                normalized_value=phone_normalized,
                is_verified=True,
                verification_method="explicit_test_principal",
                source="test_fixture",
            )
        )
        session.add(
            CustomerCredential(
                customer_id=customer_id,
                tenant=tenant,
                token_hash=hash_customer_auth_token(token),
                is_active=True,
            )
        )
        stmt = select(Order).where(
            Order.tenant == tenant,
            Order.phone_normalized == phone_normalized,
        )
        if order_ids is not None:
            stmt = stmt.where(Order.order_id.in_(order_ids))
        for order in session.execute(stmt).scalars().all():
            order.customer_id = customer_id
    return customer_id


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ControllablePaymentServer:
    """Deterministic test simulator mirroring exact mock_payments.py execution order.

    Also allows scripting 429/500/commit-then-sleep responses and simulating RAM wipes.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.done: list[dict[str, Any]] = []
        self.keys: dict[str, dict[str, Any]] = {}
        self.script: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: int = 0
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def send_json(self, code: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self) -> None:
                u = urlparse(self.path)
                if u.path != "/refunds":
                    return self.send_json(404, {"error": "not found"})
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                with parent.lock:
                    parent.get_calls += 1
                    rows = [r for r in parent.done if all(r.get(k) == v for k, v in q.items())]
                self.send_json(200, {"refunds": rows})

            def do_POST(self) -> None:
                if self.path != "/refund":
                    return self.send_json(404, {"error": "not found"})
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    b = json.loads(self.rfile.read(length))
                    rec = {
                        "tenant": str(b["tenant"]),
                        "order_id": str(b["order_id"]),
                        "amount_bdt": int(b["amount_bdt"]),
                    }
                except (ValueError, KeyError, TypeError):
                    return self.send_json(400, {"error": "bad request"})

                key = self.headers.get("Idempotency-Key")
                with parent.lock:
                    parent.post_calls.append({"body": dict(rec), "key": key})
                    action = parent.script.pop(0) if parent.script else {"mode": "ok"}

                mode = action.get("mode", "ok")
                # Matches mock_payments.py: 429 & 500 fire BEFORE KEYS check and commit!
                if mode == "429":
                    return self.send_json(429, {"error": "slow down"})
                if mode == "500":
                    return self.send_json(500, {"error": "failed, nothing refunded"})

                with parent.lock:
                    if key and key in parent.keys:
                        old = parent.keys[key]
                        if any(old[k] != rec[k] for k in rec):
                            return self.send_json(409, {"error": "key reused with different body"})
                        return self.send_json(200, old)
                    rec["refund_id"] = uuid.uuid4().hex
                    parent.done.append(rec)
                    if key:
                        parent.keys[key] = rec

                # Post-commit sleep (money already moved in parent.done!)
                delay = float(action.get("delay", 0.0))
                if delay > 0:
                    time.sleep(delay)
                self.send_json(200, rec)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> ControllablePaymentServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def restart_wipe_memory(self) -> None:
        """Simulate an in-memory provider restart erasing DONE and KEYS."""
        with self.lock:
            self.done.clear()
            self.keys.clear()


@pytest.fixture
def payment_sim():
    sim = ControllablePaymentServer().start()
    try:
        yield sim
    finally:
        sim.stop()


@pytest.fixture
def sqlite_settings(tmp_path: Path, payment_sim: ControllablePaymentServer) -> Settings:
    db_file = tmp_path / "test_retailops.db"
    return Settings(
        database_url=f"sqlite:///{db_file}",
        payments_base_url=payment_sim.base_url,
        payments_http_timeout_seconds=1.5,
        payments_max_attempts=4,
        payments_backoff_base_seconds=0.05,
        payments_auto_process_inline=True,
        enable_background_worker=False,
        llm_mode="deterministic",
    )


@pytest.fixture
def seeded_sqlite_env(sqlite_settings: Settings):
    engine = build_engine(sqlite_settings.database_url)
    init_db(engine)
    sf = make_session_factory(engine)
    with write_tx(sf) as session:
        seed_policies(session, sqlite_settings.data_pack_dir / "policies")
        ingest_orders_into_db(session, sqlite_settings.data_pack_dir / "orders.csv")
    try:
        yield sqlite_settings, engine, sf
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def postgres_url():
    """Use POSTGRES_URL in CI when provided; otherwise start a local pgserver instance."""
    import os

    external = os.environ.get("POSTGRES_URL", "").strip()
    if external:
        if external.startswith("postgresql://"):
            external = external.replace("postgresql://", "postgresql+psycopg://", 1)
        yield external
        return

    import pgserver

    tmp_dir = Path(tempfile.mkdtemp(prefix="retailops_pg_"))
    server = pgserver.get_server(tmp_dir)
    try:
        uri = server.get_uri()
        if uri.startswith("postgresql://"):
            uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)
        yield uri
    finally:
        server.cleanup()
