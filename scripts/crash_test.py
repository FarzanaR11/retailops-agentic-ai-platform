"""Real SIGKILL crash-recovery test (app restart vs payment-provider restart).

1. Starts a real uvicorn app subprocess + controllable commit-then-sleep payment simulator
   that mirrors mock_payments.py execution order (commit, then delayed response).
2. Seeds the temporary database with policies/orders and an explicitly verified test customer.
3. Sends a signed HMAC v2 webhook that triggers an auto-approved refund (BDT 1,450 <= 2,000)
   whose POST commits in the simulator then sleeps 4s.
4. Sends SIGKILL (kill -9) to the app process MID-REFUND while status='SENDING'.
5. Restarts the app process against the SAME persistent DB and SAME payment provider.
6. Verifies the startup recovery sweep reconciles via GET /refunds to SUCCEEDED with EXACTLY 1 payout.
7. Separately simulates a payment-provider RAM wipe (restart) and confirms divergence detection.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import Settings
from src.db.session import build_engine, init_db, make_session_factory, write_tx
from src.ingestion.loader import ingest_orders_into_db
from src.policies.service import seed_policies
from tests.conftest import ControllablePaymentServer, free_port, seed_verified_customer, webhook_headers


def _prepare_db(db_path: Path, pay_url: str, auth_token: str) -> None:
    """Create the temporary DB, seed orders/policies, and bind a verified test customer."""
    cfg = Settings(
        database_url=f"sqlite:///{db_path}",
        payments_base_url=pay_url,
        payments_auto_process_inline=True,
        enable_background_worker=False,
        llm_mode="deterministic",
    )
    engine = build_engine(cfg.database_url)
    init_db(engine)
    sf = make_session_factory(engine)
    try:
        with write_tx(sf) as session:
            seed_policies(session, cfg.data_pack_dir / "policies")
            ingest_orders_into_db(session, cfg.data_pack_dir / "orders.csv")
        seed_verified_customer(
            sf,
            tenant="aurora",
            phone_normalized="+8801711000002",
            order_ids=["ORD-2002"],
            auth_token=auth_token,
        )
    finally:
        engine.dispose()


def _wait_health(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(f"{url}/health", timeout=1.0).status_code == 200:
                return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError(f"Service did not become healthy at {url}")


def _spawn_app(port: int, db_path: Path, pay_url: str, lease_seconds: int = 2) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({
        "DATABASE_URL": f"sqlite:///{db_path}",
        "PAYMENTS_BASE_URL": pay_url,
        "PAYMENTS_HTTP_TIMEOUT_SECONDS": "10.0",
        "REFUND_LEASE_SECONDS": str(lease_seconds),
        "RECOVERY_INTERVAL_SECONDS": "0.5",
        "ENABLE_BACKGROUND_WORKER": "true",
        "LLM_MODE": "deterministic",
    })
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api.app:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> None:
    sim = ControllablePaymentServer().start()
    # Commit refund in memory, then sleep 4 seconds before HTTP 200
    sim.script = [{"mode": "ok", "delay": 4.0}]
    tmp_dir = Path(tempfile.mkdtemp(prefix="retailops_crash_"))
    db_path = tmp_dir / "crash.db"
    auth_token = "crash-test-verified-token-aurora-2002"
    _prepare_db(db_path, sim.base_url, auth_token)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = _spawn_app(port, db_path, sim.base_url, lease_seconds=2)

    try:
        _wait_health(base)

        # Fire refund request in background thread (app will hang 4s waiting on payment response)
        import threading
        holder = {}

        def send_refund():
            try:
                sign_cfg = Settings(
                    database_url=f"sqlite:///{db_path}",
                    payments_base_url=sim.base_url,
                    llm_mode="deterministic",
                )
                payload = {
                    "event_id": "crash_e1",
                    "tenant": "aurora",
                    "from": "+8801711000002",
                    "seq": 1,
                    "sent_at": "2026-12-21T10:00:00+06:00",
                    "text": "My kurti ORD-2002 is damaged, full refund please",
                    "verified_customer_id": "seed-helper-ignored-placeholder",
                }
                # Use the actual verified customer id from the temporary DB.
                engine = build_engine(sign_cfg.database_url)
                sf = make_session_factory(engine)
                try:
                    from sqlalchemy import select
                    from src.db.models import Customer
                    with sf() as session:
                        customer_id = session.execute(
                            select(Customer.customer_id).where(
                                Customer.tenant == "aurora",
                                Customer.identity_status == "verified",
                            )
                        ).scalar_one()
                finally:
                    engine.dispose()
                payload["verified_customer_id"] = customer_id
                raw = __import__("json").dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                headers = webhook_headers(
                    sign_cfg,
                    tenant="aurora",
                    raw_body=raw,
                    customer_auth_token=auth_token,
                )
                httpx.post(f"{base}/webhook", content=raw, headers=headers, timeout=10.0)
            except Exception as exc:
                holder["err"] = str(exc)

        t = threading.Thread(target=send_refund)
        t.start()

        # Wait until payment simulator actually COMMITTED the refund (app is still asleep waiting for 200!)
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if len(sim.done) == 1:
                break
            time.sleep(0.05)
        assert len(sim.done) == 1, "Simulator never received/committed refund before kill"

        # SEND REAL SIGKILL (kill -9) MID-REFUND!
        killed_pid = proc.pid
        os.kill(killed_pid, signal.SIGKILL)
        proc.wait(timeout=5)
        t.join(timeout=2)

        # Wait for the 2s lease to expire, then restart app against the SAME DB and SAME simulator
        time.sleep(2.2)
        proc = _spawn_app(port, db_path, sim.base_url, lease_seconds=2)
        _wait_health(base)

        # Wait for background recovery worker to reconcile SENDING -> AMBIGUOUS_RECONCILING -> SUCCEEDED
        headers = {"X-Approver-Token": "dev-admin-token"}
        settled_item = None
        deadline = time.time() + 10.0
        while time.time() < deadline:
            items = httpx.get(f"{base}/api/approvals", headers=headers, timeout=5.0).json()["items"]
            if items and items[0]["status"] == "SUCCEEDED":
                settled_item = items[0]
                break
            time.sleep(0.3)

        assert settled_item is not None, "Restarted app failed to reconcile pending refund!"
        assert len(sim.done) == 1, f"DOUBLE REFUND OCCURRED: {sim.done}"
        assert len(sim.post_calls) == 1, f"Unexpected retry POST instead of GET reconcile: {len(sim.post_calls)}"
        provider_refunds_total_before_wipe = len(sim.done)
        post_calls_total_before_wipe = len(sim.post_calls)

        history = httpx.get(
            f"{base}/admin/refunds/{settled_item['refund_id']}/history",
            headers=headers,
            timeout=5.0,
        ).json()

        # Now separately test PAYMENT PROVIDER RESTART (in-memory RAM wiped!)
        sim.restart_wipe_memory()
        consistency = httpx.get(
            f"{base}/admin/provider-consistency",
            params={"tenant": "aurora", "order_id": "ORD-2002"},
            headers=headers,
            timeout=5.0,
        ).json()
        assert consistency["status"] == "divergence_detected"

        report = {
            "environment": "local test run (temporary SQLite DB; not live/cloud)",
            "payment_provider": "ControllablePaymentServer (commit-then-delayed-response simulator mirroring mock_payments.py order)",
            "webhook_auth": "signed HMAC v2 request with explicitly verified test identity",
            "app_crash_test": {
                "signal": "SIGKILL (kill -9) while app blocked mid-POST after provider commit",
                "killed_pid": killed_pid,
                "post_calls_sent_total": post_calls_total_before_wipe,
                "provider_refunds_total": provider_refunds_total_before_wipe,
                "reconciled_status_after_restart": settled_item["status"],
                "provider_refund_id": settled_item["provider_refund_id"],
                "ever_ambiguous": settled_item["ever_ambiguous"],
                "duplicate_payout": provider_refunds_total_before_wipe > 1,
                "lifecycle_transitions": [f"{e['from_status']}->{e['to_status']}" for e in history["events"]],
            },
            "provider_restart_limitation_test": {
                "description": "In-memory simulator restarted, erasing DONE and KEYS",
                "consistency_check": consistency,
                "note": (
                    "Durable reconciliation across a payment-provider restart requires a persistent provider ledger. "
                    "Our service detects missing previously settled refund IDs and refuses to blindly retry."
                ),
            },
        }
        Path("reports").mkdir(exist_ok=True)
        Path("reports/crash_test_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        md = [
            "# Crash Recovery Test Report",
            "",
            f"- **Environment:** {report['environment']}",
            f"- **Payment provider:** {report['payment_provider']}",
            f"- **Webhook auth/identity:** {report['webhook_auth']}",
            "",
            "## 1. Application SIGKILL mid-refund (provider stays up)",
            f"- **Killed PID:** `{killed_pid}` via `SIGKILL` **after** provider commit and **before** HTTP 200 reached the app.",
            f"- **POST `/refund` calls sent total:** **{post_calls_total_before_wipe}** (zero blind retries!)",
            f"- **Provider refunds committed total:** **{provider_refunds_total_before_wipe}** (duplicate payout: **False**)",
            f"- **Status after restart & recovery sweep:** **`{settled_item['status']}`** (`ever_ambiguous={settled_item['ever_ambiguous']}`)",
            f"- **Provider refund ID reconciled:** `{settled_item['provider_refund_id']}`",
            f"- **Recorded transitions:** `{' -> '.join(e['to_status'] for e in history['events'])}`",
            "",
            "## 2. Payment-provider restart (in-memory simulator limitation)",
            f"- **Result:** `{consistency['status']}`",
            f"- **Local settled count:** {consistency['local_succeeded_count']} | **Provider count after wipe:** {consistency['provider_count']}",
            f"- **Missing IDs detected:** `{consistency['missing_from_provider']}`",
            "- **Takeaway:** `mock_payments.py` stores state in RAM (`DONE`, `KEYS`). If the simulator restarts, its ledger is erased; production requires a persistent payment-provider ledger for durable reconciliation across provider restarts.",
            "",
        ]
        Path("reports/crash_test_report.md").write_text("\n".join(md), encoding="utf-8")
        print(json.dumps(report, indent=2))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
        sim.stop()


if __name__ == "__main__":
    main()
