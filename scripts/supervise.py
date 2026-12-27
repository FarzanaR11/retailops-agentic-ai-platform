"""Minimal stdlib-only process supervisor for FastAPI + unmodified mock_payments.py.

Runs two child processes in a single container without modifying mock_payments.py:
  1. Payment simulator: ``python "FDE data pack/fde-data-pack/mock_payments.py"``
     with ``PORT`` overridden to ``PAYMENTS_INTERNAL_PORT`` (default ``9000``).
  2. FastAPI app: ``uvicorn src.bonus.app:app --host 0.0.0.0 --port ${PORT:-8000}``
     (only started after ``GET http://127.0.0.1:${PAYMENTS_INTERNAL_PORT}/refunds``
     returns HTTP 200).

Failure contract:
  - Forwards SIGTERM / SIGINT to both child processes.
  - If EITHER child exits unexpectedly (even with code 0), terminates the sibling
    process and exits non-zero so Railway/Docker restarts the container cleanly.
  - Prints zero environment variables or secrets.
"""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MOCK_PAYMENTS = REPO_ROOT / "FDE data pack" / "fde-data-pack" / "mock_payments.py"


def _parse_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _parse_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def wait_for_http_ready(url: str, timeout_seconds: float, proc: subprocess.Popen[bytes] | None = None) -> bool:
    """Poll ``url`` until HTTP 200 or timeout/early child exit."""
    deadline = time.monotonic() + max(timeout_seconds, 0.1)
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:  # noqa: S310
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(0.15)
    return False


def _stop_process(proc: subprocess.Popen[bytes] | None, name: str, grace_seconds: float) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    deadline = time.monotonic() + max(grace_seconds, 0.1)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        proc.kill()
        proc.wait(timeout=2.0)
    except OSError:
        pass
    print(f"[supervise] forced SIGKILL on {name}", flush=True)


def run_supervisor(
    *,
    payments_cmd: Sequence[str],
    payments_env: dict[str, str],
    payments_ready_url: str,
    app_cmd: Sequence[str],
    app_env: dict[str, str],
    ready_timeout_seconds: float = 10.0,
    grace_seconds: float = 5.0,
    poll_interval_seconds: float = 0.25,
) -> int:
    """Start payment simulator and app, supervise both, and fail non-zero on either exit."""
    shutting_down = False
    received_signal: int | None = None
    pay_proc: subprocess.Popen[bytes] | None = None
    app_proc: subprocess.Popen[bytes] | None = None

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal shutting_down, received_signal
        shutting_down = True
        received_signal = signum

    prev_term = signal.signal(signal.SIGTERM, _handle_signal)
    prev_int = signal.signal(signal.SIGINT, _handle_signal)
    try:
        print("[supervise] starting payment simulator", flush=True)
        pay_proc = subprocess.Popen(list(payments_cmd), env=payments_env)

        if not wait_for_http_ready(payments_ready_url, ready_timeout_seconds, proc=pay_proc):
            code = pay_proc.poll()
            print(
                f"[supervise] payment simulator failed readiness check (exit={code})",
                flush=True,
            )
            _stop_process(pay_proc, "mock_payments", grace_seconds)
            return code if (code and code != 0) else 1

        if shutting_down:
            _stop_process(pay_proc, "mock_payments", grace_seconds)
            return 0

        print("[supervise] payment simulator ready; starting FastAPI app", flush=True)
        app_proc = subprocess.Popen(list(app_cmd), env=app_env)

        while not shutting_down:
            pay_code = pay_proc.poll()
            app_code = app_proc.poll()
            if pay_code is not None:
                print(
                    f"[supervise] payment simulator exited unexpectedly (code={pay_code}); stopping app",
                    flush=True,
                )
                _stop_process(app_proc, "app", grace_seconds)
                return pay_code if pay_code != 0 else 1
            if app_code is not None:
                print(
                    f"[supervise] app exited unexpectedly (code={app_code}); stopping payment simulator",
                    flush=True,
                )
                _stop_process(pay_proc, "mock_payments", grace_seconds)
                return app_code if app_code != 0 else 1
            time.sleep(max(poll_interval_seconds, 0.05))

        print(f"[supervise] received signal {received_signal}; shutting down both processes", flush=True)
        _stop_process(app_proc, "app", grace_seconds)
        _stop_process(pay_proc, "mock_payments", grace_seconds)
        return 0
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


def main() -> int:
    app_port = _parse_int("PORT", 8000)
    pay_port = _parse_int("PAYMENTS_INTERNAL_PORT", 9000)
    if app_port == pay_port:
        print(
            f"[supervise] PORT ({app_port}) must not equal PAYMENTS_INTERNAL_PORT ({pay_port})",
            flush=True,
        )
        return 2

    mock_path = Path(os.environ.get("MOCK_PAYMENTS_PATH", str(DEFAULT_MOCK_PAYMENTS)))
    if not mock_path.is_file():
        print(f"[supervise] mock_payments.py not found at {mock_path}", flush=True)
        return 2

    payments_cmd_raw = os.environ.get("SUPERVISE_PAYMENTS_CMD", "").strip()
    payments_cmd = (
        shlex.split(payments_cmd_raw)
        if payments_cmd_raw
        else [sys.executable, str(mock_path)]
    )
    app_cmd_raw = os.environ.get("SUPERVISE_APP_CMD", "").strip()
    app_cmd = (
        shlex.split(app_cmd_raw)
        if app_cmd_raw
        else [
            sys.executable,
            "-m",
            "uvicorn",
            "src.bonus.app:app",
            "--host",
            "0.0.0.0",
            "--port",
            str(app_port),
        ]
    )

    pay_env = dict(os.environ)
    pay_env["PORT"] = str(pay_port)

    app_env = dict(os.environ)
    app_env.setdefault("PAYMENTS_BASE_URL", f"http://127.0.0.1:{pay_port}")
    app_env.setdefault("BONUS_STORAGE_ROOT", "/app/bonus_data")

    ready_url = os.environ.get(
        "SUPERVISE_PAYMENTS_READY_URL", f"http://127.0.0.1:{pay_port}/refunds"
    )
    return run_supervisor(
        payments_cmd=payments_cmd,
        payments_env=pay_env,
        payments_ready_url=ready_url,
        app_cmd=app_cmd,
        app_env=app_env,
        ready_timeout_seconds=_parse_float("SUPERVISE_READY_TIMEOUT_SECONDS", 10.0),
        grace_seconds=_parse_float("SUPERVISE_GRACE_SECONDS", 5.0),
    )


if __name__ == "__main__":
    raise SystemExit(main())
