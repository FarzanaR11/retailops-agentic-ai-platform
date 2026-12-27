"""Focused tests for Railway deployment prep, process supervision, prod config, and routing fixes."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.config import REPO_ROOT, Settings
from src.llm.providers import DeterministicRuleRouter, detect_language
from tests.conftest import free_port


def _dummy_http_script(port: int, path: str = "/refunds") -> list[str]:
    code = (
        "import http.server, socketserver, signal, sys\n"
        f"class H(http.server.BaseHTTPRequestHandler):\n"
        "  def log_message(self, *a): pass\n"
        "  def do_GET(self):\n"
        f"    if self.path == {path!r}:\n"
        "      self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
        "    else:\n"
        "      self.send_response(404); self.end_headers()\n"
        f"s = socketserver.TCPServer(('127.0.0.1', {port}), H)\n"
        "s.allow_reuse_address = True\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "s.serve_forever()\n"
    )
    return [sys.executable, "-c", code]


def test_requirements_prod_excludes_dev_and_pgserver():
    txt = (REPO_ROOT / "requirements-prod.txt").read_text(encoding="utf-8").lower()
    for banned in ("pgserver", "pytest"):
        assert banned not in txt
    for required in ("fastapi", "uvicorn", "httpx", "pydantic", "sqlalchemy", "psycopg", "alembic", "python-multipart"):
        assert required in txt


def test_dockerfile_and_railway_toml_contract():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements-prod.txt" in dockerfile
    assert "scripts/supervise.py" in dockerfile
    assert "/app/bonus_data" in dockerfile
    assert "EXPOSE 9000" not in dockerfile

    rtoml = (REPO_ROOT / "railway.toml").read_text(encoding="utf-8")
    assert 'dockerfilePath = "Dockerfile"' in rtoml
    assert 'healthcheckPath = "/health"' in rtoml
    assert 'restartPolicyType = "ON_FAILURE"' in rtoml
    assert "scripts/supervise.py" in rtoml


def test_supervisor_terminates_sibling_when_app_or_payments_exits():
    from scripts.supervise import run_supervisor

    # Case 1: app exits with non-zero -> payment simulator stopped, returns non-zero
    p_port = free_port()
    code = run_supervisor(
        payments_cmd=_dummy_http_script(p_port),
        payments_env=dict(os.environ),
        payments_ready_url=f"http://127.0.0.1:{p_port}/refunds",
        app_cmd=[sys.executable, "-c", "import time, sys; time.sleep(0.4); sys.exit(7)"],
        app_env=dict(os.environ),
        ready_timeout_seconds=5.0,
        grace_seconds=2.0,
        poll_interval_seconds=0.1,
    )
    assert code == 7

    # Case 2: payment simulator exits cleanly (code 0) unexpectedly -> app stopped, returns 1
    p_port2 = free_port()
    pay_code = (
        "import http.server, socketserver, threading, time\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "  def log_message(self, *a): pass\n"
        "  def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
        f"s = socketserver.TCPServer(('127.0.0.1', {p_port2}), H)\n"
        "threading.Thread(target=s.serve_forever, daemon=True).start()\n"
        "time.sleep(0.8)\n"
    )
    code2 = run_supervisor(
        payments_cmd=[sys.executable, "-c", pay_code],
        payments_env=dict(os.environ),
        payments_ready_url=f"http://127.0.0.1:{p_port2}/refunds",
        app_cmd=[sys.executable, "-c", "import time; time.sleep(10)"],
        app_env=dict(os.environ),
        ready_timeout_seconds=5.0,
        grace_seconds=2.0,
        poll_interval_seconds=0.1,
    )
    assert code2 == 1


def test_supervisor_fails_fast_if_payment_simulator_never_ready():
    from scripts.supervise import run_supervisor

    dead_port = free_port()
    code = run_supervisor(
        payments_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"],
        payments_env=dict(os.environ),
        payments_ready_url=f"http://127.0.0.1:{dead_port}/refunds",
        app_cmd=[sys.executable, "-c", "import time; time.sleep(10)"],
        app_env=dict(os.environ),
        ready_timeout_seconds=2.0,
        grace_seconds=1.0,
        poll_interval_seconds=0.1,
    )
    assert code == 3


def test_supervisor_sigterm_graceful_shutdown():
    p_port = free_port()
    a_port = free_port()
    env = dict(os.environ)
    env.update({
        "PORT": str(a_port),
        "PAYMENTS_INTERNAL_PORT": str(p_port),
        "SUPERVISE_PAYMENTS_READY_URL": f"http://127.0.0.1:{p_port}/refunds",
        "SUPERVISE_PAYMENTS_CMD": shlex.join(_dummy_http_script(p_port)),
        "SUPERVISE_APP_CMD": shlex.join([sys.executable, "-c", "import time; time.sleep(30)"]),
    })
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "scripts" / "supervise.py")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(0.8)
        proc.send_signal(signal.SIGTERM)
        exit_code = proc.wait(timeout=5)
        assert exit_code == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)


def test_production_settings_validation_rejects_defaults_and_accepts_strong_secrets():
    # Default/dev tokens must fail closed in production
    with pytest.raises(ValueError):
        Settings(environment="production").validate_security()

    strong_cfg = Settings(
        environment="production",
        database_url="postgresql+psycopg://u:p@host/neondb?sslmode=require",
        payments_base_url="http://127.0.0.1:9000",
        approver_tokens={
            "Appr0ver!StrongToken_2026_Alpha99": {
                "approver_id": "prod-ops-lead-1",
                "role": "approver",
                "tenants": ["*"],
            }
        },
        webhook_tenant_secrets={
            "aurora:webhook": "AuR0ra!WebhookSecret_2026_Strong_Key11",
            "bytekart:webhook": "ByT3k@rt!WebhookSecret_2026_Strong_Key22",
            "greenleaf:webhook": "Gr33nL3af!WebhookSecret_2026_Strong_Key33",
        },
        require_verified_identity_for_mutations=True,
        require_verified_identity_for_auto_refunds=True,
        recovery_interval_seconds=2.0,
        llm_mode="deterministic",
        llm_paid_provider_opt_in=False,
    )
    strong_cfg.validate_security()
    assert strong_cfg.recovery_interval_seconds == 2.0


def test_english_banglish_detection_and_wrong_item_routing():
    assert detect_language("Where is my order ORD-2001?") == "en"
    assert detect_language("My order ORD-1027 arrived damaged. I want a refund.") == "en"
    assert detect_language("I received the wrong item in order ORD-2003.") == "en"
    assert detect_language("Amar saree ta te ekta chhera ache, taka ferot chai. ORD-2001") == "banglish"
    assert detect_language("kurti ta return korbo, koto din er moddhe korte hobe?") == "banglish"
    assert detect_language("আমার মধুর অর্ডারটা কবে আসবে?") == "bn"

    router = DeterministicRuleRouter()
    d_en = router.classify("I received the wrong item in order ORD-2003.", "greenleaf", ["ORD-2003"])
    assert d_en.intent == "handover"
    assert d_en.language == "en"
    assert d_en.raw_metadata.get("reason") == "wrong_item_report"

    d_bn = router.classify("আমি ভুল পণ্য পেয়েছি ORD-2003", "greenleaf", ["ORD-2003"])
    assert d_bn.intent == "handover"
    assert d_bn.language == "bn"

    d_bl = router.classify("amar vul item esheche ORD-2003", "greenleaf", ["ORD-2003"])
    assert d_bl.intent == "handover"
    assert d_bl.language == "banglish"
