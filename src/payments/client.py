"""HTTP client matching exact semantics of unmodified `mock_payments.py`.

Exact POST /refund ordering in mock_payments.py:
  1. Parse JSON body -> 400 (nothing written)
  2. roll < 0.10 -> 429 (BEFORE idempotency check and BEFORE commit!)
  3. roll < 0.25 -> 500 (BEFORE idempotency check and BEFORE commit!)
  4. Under LOCK:
       - If Idempotency-Key in KEYS:
           body mismatch -> 409
           body match -> 200 old (returns immediately, NO 12s sleep!)
       - Else assign refund_id, append to DONE, record KEYS[key] = rec (COMMIT POINT)
  5. Release LOCK. If roll < 0.45 -> time.sleep(12) (POST-COMMIT delay; client drop swallowed!)
  6. Send 200 rec.

Exact GET /refunds ordering in mock_payments.py:
  - No random failures, no sleep.
  - Query params are compared as strings via parse_qs -> pass ONLY `tenant` and `order_id`
    (never `amount_bdt`, which is stored as int in DONE!). Filter amount & claimed IDs client-side.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class PaymentCallResult:
    outcome: str  # "succeeded" | "retryable_pre_commit" | "ambiguous" | "conflict_409" | "bad_request_400"
    http_status: int | None = None
    provider_refund_id: str | None = None
    response_body: dict[str, Any] | None = None
    error: str | None = None


class PaymentGatewayClient:
    def __init__(self, base_url: str, timeout_seconds: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def submit_refund(
        self,
        *,
        tenant: str,
        order_id: str,
        amount_bdt: int,
        idempotency_key: str,
    ) -> PaymentCallResult:
        if not idempotency_key:
            raise ValueError("idempotency_key is mandatory for every refund POST")

        payload = {
            "tenant": str(tenant),
            "order_id": str(order_id),
            "amount_bdt": int(amount_bdt),
        }
        headers = {"Idempotency-Key": idempotency_key}
        try:
            resp = httpx.post(
                f"{self.base_url}/refund",
                json=payload,
                headers=headers,
                timeout=self.timeout_seconds,
            )
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadError) as exc:
            # NEVER infer failure from a timeout or dropped connection!
            return PaymentCallResult(
                outcome="ambiguous",
                error=f"{type(exc).__name__}:{exc}",
            )
        except httpx.ConnectError as exc:
            # Connect failure before sending request is still treated cautiously in recovery
            return PaymentCallResult(
                outcome="retryable_pre_commit",
                error=f"{type(exc).__name__}:{exc}",
            )

        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text[:500]}

        if resp.status_code == 200:
            rid = body.get("refund_id")
            valid_match = (
                bool(rid)
                and body.get("tenant") == payload["tenant"]
                and body.get("order_id") == payload["order_id"]
                and int(body.get("amount_bdt", -1)) == payload["amount_bdt"]
            )
            if not valid_match:
                return PaymentCallResult(
                    outcome="ambiguous",
                    http_status=200,
                    response_body=body,
                    error="response_body_mismatch_or_missing_refund_id",
                )
            return PaymentCallResult(
                outcome="succeeded",
                http_status=200,
                provider_refund_id=str(rid),
                response_body=body,
            )

        if resp.status_code in (429, 500):
            return PaymentCallResult(
                outcome="retryable_pre_commit",
                http_status=resp.status_code,
                response_body=body,
                error=str(body.get("error", f"http_{resp.status_code}")),
            )

        if resp.status_code == 409:
            return PaymentCallResult(
                outcome="conflict_409",
                http_status=409,
                response_body=body,
                error=str(body.get("error", "idempotency_key_conflict")),
            )

        if resp.status_code == 400:
            return PaymentCallResult(
                outcome="bad_request_400",
                http_status=400,
                response_body=body,
                error=str(body.get("error", "bad_request")),
            )

        return PaymentCallResult(
            outcome="ambiguous",
            http_status=resp.status_code,
            response_body=body,
            error=f"unexpected_status_{resp.status_code}",
        )

    def list_refunds(self, *, tenant: str, order_id: str) -> tuple[bool, list[dict[str, Any]], str | None]:
        """Query GET /refunds?tenant=..&order_id=.. (omits amount_bdt due to string comparison bug in simulator)."""
        try:
            resp = httpx.get(
                f"{self.base_url}/refunds",
                params={"tenant": str(tenant), "order_id": str(order_id)},
                timeout=max(5.0, min(self.timeout_seconds, 10.0)),
            )
            resp.raise_for_status()
            data = resp.json()
            rows = data.get("refunds", [])
            if not isinstance(rows, list):
                return False, [], "invalid_refunds_payload"
            return True, rows, None
        except Exception as exc:
            return False, [], f"{type(exc).__name__}:{exc}"
