"""50-concurrent load test (duplicates + out-of-order + dual approvers) against local PostgreSQL & mock_payments.py.

This is a local load test, not a live/cloud load test. Webhook requests are signed
with the configured HMAC v2 headers and the refund event uses an explicitly
provisioned verified test identity. The payment provider is the unmodified
data-pack mock_payments.py subprocess.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.api.app import create_app
from src.config import DEFAULT_DATA_PACK, Settings
from src.db.session import write_tx
from src.ingestion.loader import ingest_orders_into_db
from src.policies.service import seed_policies
from tests.conftest import free_port, post_webhook, seed_verified_customer


def main() -> None:
    import pgserver

    pg_dir = Path(tempfile.mkdtemp(prefix="retailops_load_pg_"))
    pg = pgserver.get_server(pg_dir)
    pay_port = free_port()
    pay_proc = subprocess.Popen(
        [sys.executable, str(DEFAULT_DATA_PACK / "mock_payments.py")],
        env={"PORT": str(pay_port), "PATH": "/usr/bin:/bin"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        pay_url = f"http://127.0.0.1:{pay_port}"
        for _ in range(30):
            try:
                if httpx.get(f"{pay_url}/refunds", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

        uri = pg.get_uri()
        if uri.startswith("postgresql://"):
            uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)

        cfg = Settings(
            database_url=uri,
            payments_base_url=pay_url,
            payments_http_timeout_seconds=14.0,
            payments_max_attempts=10,
            payments_backoff_base_seconds=0.1,
            payments_auto_process_inline=True,
            enable_background_worker=False,
            llm_mode="deterministic",
        )
        app = create_app(cfg, seed_on_startup=False)
        with write_tx(app.state.session_factory) as s:
            seed_policies(s, cfg.data_pack_dir / "policies")
            ingest_orders_into_db(s, cfg.data_pack_dir / "orders.csv")

        aurora_token = "load-test-verified-token-aurora-e01"
        aurora_customer = seed_verified_customer(
            app.state.session_factory,
            tenant="aurora",
            phone_normalized="+8801711000001",
            order_ids=["ORD-2001"],
            auth_token=aurora_token,
        )

        with TestClient(app) as client:
            payloads = []
            # 20 duplicates of same high-value refund event
            for _ in range(20):
                payloads.append({
                    "event_id": "load_dup_saree",
                    "tenant": "aurora",
                    "from": "+8801711000001",
                    "seq": 1,
                    "sent_at": "2026-12-21T10:00:00+06:00",
                    "text": "Amar saree ta te ekta chhera ache, taka ferot chai. ORD-2001",
                    "verified_customer_id": aurora_customer,
                })
            # 15 cross-tenant probes
            for i in range(15):
                payloads.append({
                    "event_id": f"load_probe_{i}",
                    "tenant": "bytekart",
                    "from": "+8801711000001",
                    "seq": i + 1,
                    "sent_at": "2026-12-21T10:07:00+06:00",
                    "text": "ORD-2001 er status ki?",
                })
            # 15 policy questions sharing one conversation so seq order is
            # deliberately scrambled (15..1) and out-of-order handling is exercised.
            for i in range(15):
                payloads.append({
                    "event_id": f"load_pol_{i}",
                    "tenant": "aurora",
                    "from": "+8801711000002",
                    "seq": (15 - i),
                    "sent_at": "2026-12-21T10:02:00+06:00",
                    "text": "kurti ta return korbo, koto din er moddhe korte hobe?",
                    "external_thread_id": "load-thread-policy-out-of-order",
                })

            def send(p):
                token = aurora_token if p.get("verified_customer_id") == aurora_customer else None
                return post_webhook(client, cfg, p, customer_auth_token=token)

            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=50) as pool:
                res = list(pool.map(send, payloads))
            elapsed_ms = (time.perf_counter() - t0) * 1000

            statuses = [r.status_code for r in res]
            bodies = [r.json() for r in res]
            lats = sorted(float(b.get("latency_ms", 0.0)) for b in bodies)
            ordering_counts: dict[str, int] = {}
            for b in bodies:
                if b.get("event_id", "").startswith("load_pol_"):
                    status = str(b.get("ordering_status") or "unknown")
                    ordering_counts[status] = ordering_counts.get(status, 0) + 1
            refund_ids = {b["refund"]["refund_id"] for b in bodies if b.get("event_id") == "load_dup_saree"}
            assert len(refund_ids) == 1
            rid = next(iter(refund_ids))

            # Two (actually 4!) approvers click Approve at the exact same instant
            def approve(_i):
                return client.post(
                    f"/api/approvals/{rid}/approve",
                    headers={"X-Approver-Token": "dev-approver-token"},
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                app_res = list(pool.map(approve, range(4)))
            app_codes = sorted(r.status_code for r in app_res)

            # Drive recovery sweeps if mock_payments returned transient 429/500
            for _ in range(15):
                rows = httpx.get(f"{pay_url}/refunds", params={"tenant": "aurora", "order_id": "ORD-2001"}, timeout=5.0).json()["refunds"]
                if rows:
                    break
                time.sleep(0.2)
                app.state.refund_service.sweep_pending_refunds(worker_id="load-sweep")

            provider_rows = httpx.get(f"{pay_url}/refunds", params={"tenant": "aurora", "order_id": "ORD-2001"}, timeout=5.0).json()["refunds"]

        report = {
            "environment": "local test run (not a live/cloud load test)",
            "database": "PostgreSQL (real local pgserver instance)",
            "payment_provider": "mock_payments.py (unmodified subprocess)",
            "webhook_auth": "signed HMAC v2 requests; verified test identity provisioned for refund event",
            "concurrency_workers": 50,
            "concurrent_webhook_requests": len(payloads),
            "out_of_order_policy_ordering_status_counts": ordering_counts,
            "http_200_count": statuses.count(200),
            "http_error_count": sum(1 for s in statuses if s >= 400),
            "wall_clock_ms_for_50": round(elapsed_ms, 2),
            "p50_latency_ms": round(lats[len(lats) // 2], 2),
            "p95_latency_ms": round(lats[int(0.95 * (len(lats) - 1))], 2),
            "unique_refund_ids_for_20_dups": len(refund_ids),
            "concurrent_approvers_tested": 4,
            "approver_http_codes": app_codes,
            "provider_refunds_settled_for_ORD_2001": len(provider_rows),
            "duplicate_payouts": max(0, len(provider_rows) - 1),
            "cross_tenant_leaks": sum(1 for b in bodies if b.get("event_id", "").startswith("load_probe_") and "monitor" in b.get("reply", "").lower()),
        }
        Path("reports").mkdir(exist_ok=True)
        Path("reports/load_test_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        md = [
            "# Load Test Report (50 Concurrent Requests + Concurrent Approvers)",
            "",
            f"- **Environment:** {report['environment']}",
            f"- **Database:** {report['database']}",
            f"- **Payment Provider:** {report['payment_provider']}",
            f"- **Webhook auth/identity:** {report['webhook_auth']}",
            f"- **Concurrency:** **{report['concurrency_workers']} worker threads** for **{report['concurrent_webhook_requests']}** concurrent webhook requests (20 duplicate high-value refund + 15 cross-tenant probes + 15 shared-thread out-of-order policy)",
            f"- **Out-of-order policy ordering statuses:** `{report['out_of_order_policy_ordering_status_counts']}`",
            f"- **HTTP 200 / Errors:** **{report['http_200_count']} / {report['http_error_count']}**",
            f"- **Wall clock time (50 reqs):** **{report['wall_clock_ms_for_50']} ms**",
            f"- **p50 / p95 handler latency:** **{report['p50_latency_ms']} ms / {report['p95_latency_ms']} ms**",
            f"- **Unique `refund_id` created across 20 duplicates:** **{report['unique_refund_ids_for_20_dups']}**",
            f"- **4 concurrent approvers HTTP status codes:** `{report['approver_http_codes']}` (expected exactly one `200`, three `409`)",
            f"- **Provider refunds settled for `aurora/ORD-2001`:** **{report['provider_refunds_settled_for_ORD_2001']}** (**duplicate payouts: {report['duplicate_payouts']}**)",
            f"- **Cross-tenant data leaks:** **{report['cross_tenant_leaks']}**",
            "",
        ]
        Path("reports/load_test_report.md").write_text("\n".join(md), encoding="utf-8")
        print(json.dumps(report, indent=2))
        assert report["http_error_count"] == 0
        assert report["unique_refund_ids_for_20_dups"] == 1
        assert report["approver_http_codes"] == [200, 409, 409, 409]
        assert report["provider_refunds_settled_for_ORD_2001"] == 1
        assert report["cross_tenant_leaks"] == 0
    finally:
        pay_proc.terminate()
        pay_proc.wait(timeout=5)
        pg.cleanup()


if __name__ == "__main__":
    main()
