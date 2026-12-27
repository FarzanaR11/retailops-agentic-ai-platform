"""Offline tests for Gemini primary + OpenRouter fallback routing, safety, budgets, and telemetry."""
from __future__ import annotations

import json

import httpx
import pytest

from src.config import Settings
from src.llm.providers import (
    GeminiProvider,
    LLMConfigurationError,
    OpenRouterProvider,
    ResilientLLMRouter,
)

PRICING = {
    "gemini-2.5-flash-lite": {
        "input_usd_per_million_tokens": 0.10,
        "output_usd_per_million_tokens": 0.40,
    },
    "openrouter/free": {
        "input_usd_per_million_tokens": 0.10,
        "output_usd_per_million_tokens": 0.40,
    },
}


def _cfg(**overrides) -> Settings:
    values = {
        "database_url": "sqlite:///./unused-openrouter-test.db",
        "llm_mode": "auto",
        "llm_provider": "gemini",
        "llm_paid_provider_opt_in": True,
        "llm_max_cost_per_request_usd": 0.01,
        "gemini_api_key": "test-gemini-key",
        "gemini_model": "gemini-2.5-flash-lite",
        "openrouter_api_key": "test-openrouter-key",
        "openrouter_model": "openrouter/free",
        "openrouter_fallback_enabled": True,
        "llm_failover_on_ambiguous": False,
        "llm_timeout_seconds": 1.0,
        "llm_max_retries": 0,
        "llm_retry_backoff_seconds": 0.0,
        "llm_pricing_version": "test-pricing-v1",
        "llm_model_pricing": PRICING,
        "llm_circuit_failure_threshold": 3,
        "llm_circuit_cooldown_seconds": 60.0,
    }
    values.update(overrides)
    return Settings(**values)


def _valid_payload(**overrides):
    data = {
        "intent": "lookup",
        "language": "en",
        "order_id": "ORD-2001",
        "is_damaged_claim": False,
        "new_address": None,
        "asks_warranty_duration": False,
        "asks_delivery_time": False,
        "asks_return_window": False,
        "requested_amount_bdt": None,
        "is_partial_refund": False,
        "confidence": 0.94,
    }
    data.update(overrides)
    return data


def _or_resp(payload=None, *, status=200, model="meta-llama/llama-3.3-70b-instruct:free", usage=None):
    if status >= 400:
        return httpx.Response(status, json={"error": {"message": "openrouter error"}})
    body = {
        "model": model,
        "choices": [{"message": {"content": json.dumps(payload or _valid_payload())}}],
        "usage": usage if usage is not None else {"prompt_tokens": 500, "completion_tokens": 60, "total_tokens": 560, "cost": 0.0},
    }
    return httpx.Response(status, json=body)


def _gem_resp(*, status=503):
    if status >= 400:
        return httpx.Response(status, json={"error": {"message": "gemini error"}})
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(_valid_payload())}]}}],
            "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 50, "totalTokenCount": 450},
        },
    )


def _pair_router(cfg: Settings, gem_handler, or_handler):
    g_reqs: list[httpx.Request] = []
    o_reqs: list[httpx.Request] = []

    def g_wrap(req):
        g_reqs.append(req)
        return gem_handler(len(g_reqs), req)

    def o_wrap(req):
        o_reqs.append(req)
        return or_handler(len(o_reqs), req)

    gem = GeminiProvider(
        cfg.gemini_api_key,
        cfg.gemini_model,
        timeout_seconds=cfg.llm_timeout_seconds,
        pricing=cfg.llm_model_pricing,
        pricing_version=cfg.llm_pricing_version,
        paid_opt_in=cfg.llm_paid_provider_opt_in,
        max_cost_per_request_usd=cfg.llm_max_cost_per_request_usd,
        transport=httpx.MockTransport(g_wrap),
    )
    orr = OpenRouterProvider(
        cfg.openrouter_api_key,
        cfg.openrouter_model,
        timeout_seconds=cfg.llm_timeout_seconds,
        base_url=cfg.openrouter_base_url,
        pricing=cfg.llm_model_pricing,
        pricing_version=cfg.llm_pricing_version,
        paid_opt_in=cfg.llm_paid_provider_opt_in,
        max_cost_per_request_usd=cfg.llm_max_cost_per_request_usd,
        transport=httpx.MockTransport(o_wrap),
    )
    return ResilientLLMRouter(cfg, providers=[gem, orr]), g_reqs, o_reqs


def test_router_orders_gemini_primary_then_openrouter_fallback():
    router = ResilientLLMRouter(_cfg())
    assert [p.name for p in router.providers] == ["gemini", "openrouter"]
    assert router.providers[0].model == "gemini-2.5-flash-lite"
    assert router.providers[1].model == "openrouter/free"


def test_gemini_503_and_429_fail_over_to_openrouter_with_separate_telemetry():
    for status in (503, 429):
        cfg = _cfg()
        router, g_reqs, o_reqs = _pair_router(
            cfg,
            lambda _n, _r, s=status: _gem_resp(status=s),
            lambda _n, _r: _or_resp(),
        )
        decision = router.classify("Where is my order ORD-2001?", "aurora", ["ORD-2001"])
        assert len(g_reqs) == 1
        assert len(o_reqs) == 1
        # Key sent only in Authorization header, never in URL or prompt
        req = o_reqs[0]
        assert req.headers["Authorization"] == "Bearer test-openrouter-key"
        assert "test-openrouter-key" not in str(req.url)
        assert "test-openrouter-key" not in req.content.decode("utf-8")

        assert decision.provider == "openrouter"
        assert decision.model == "openrouter/free"
        assert decision.raw_metadata["selected_model"] == "meta-llama/llama-3.3-70b-instruct:free"
        assert decision.degraded is True
        assert decision.cost_usd == 0.0
        assert decision.cost_known is True
        assert decision.raw_metadata["cost_status"] == "provider_reported"
        attempts = decision.raw_metadata["provider_attempts"]
        assert [a["provider"] for a in attempts] == ["gemini", "openrouter"]
        assert attempts[0]["status"] == "failed"
        assert attempts[1]["status"] == "succeeded"


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_permanent_auth_and_client_errors_never_fail_over_to_openrouter(status):
    router, g_reqs, o_reqs = _pair_router(
        _cfg(),
        lambda _n, _r: _gem_resp(status=status),
        lambda _n, _r: _or_resp(),
    )
    decision = router.classify("kurti ta return korbo, koto din?", "aurora", [])
    assert len(g_reqs) == 1
    assert len(o_reqs) == 0
    assert decision.provider == "deterministic_fallback"
    assert decision.degraded is True


def test_timeout_behavior_respects_strict_billing_flag():
    # Default strict billing safety: timeout does NOT retry Gemini or fail over
    strict_router, g1, o1 = _pair_router(
        _cfg(llm_failover_on_ambiguous=False),
        lambda _n, req: (_ for _ in ()).throw(httpx.ReadTimeout("timeout", request=req)),
        lambda _n, _r: _or_resp(),
    )
    d1 = strict_router.classify("Where is my order ORD-2001?", "aurora", [])
    assert len(g1) == 1
    assert len(o1) == 0
    assert d1.provider == "deterministic_fallback"

    # Explicit availability opt-in: still NO Gemini retry, single failover to OpenRouter
    avail_router, g2, o2 = _pair_router(
        _cfg(llm_failover_on_ambiguous=True),
        lambda _n, req: (_ for _ in ()).throw(httpx.ReadTimeout("timeout", request=req)),
        lambda _n, _r: _or_resp(),
    )
    d2 = avail_router.classify("Where is my order ORD-2001?", "aurora", [])
    assert len(g2) == 1
    assert len(o2) == 1
    assert d2.provider == "openrouter"
    assert d2.raw_metadata["fallback_from"] == ["gemini:timeout"]


def test_openrouter_malformed_output_falls_back_to_deterministic():
    router, _g, o_reqs = _pair_router(
        _cfg(),
        lambda _n, _r: _gem_resp(status=503),
        lambda _n, _r: _or_resp(payload=_valid_payload(intent="drop_table")),
    )
    decision = router.classify("kurti ta return korbo, koto din?", "aurora", [])
    assert len(o_reqs) == 1
    assert decision.provider == "deterministic_fallback"
    assert decision.intent == "policy_question"
    assert "openrouter:invalid_response" in decision.raw_metadata["fallback_from"]


def test_shared_budget_reservation_blocks_combined_overspend():
    # Budget allows one provider attempt but not both reserved together
    tiny_budget = 0.00025
    router, g_reqs, o_reqs = _pair_router(
        _cfg(llm_max_cost_per_request_usd=tiny_budget),
        lambda _n, _r: _gem_resp(status=200),
        lambda _n, _r: _or_resp(),
    )
    decision = router.classify("Where is my order ORD-2001?", "aurora", [])
    assert len(g_reqs) == 0
    assert len(o_reqs) == 0
    assert decision.provider == "deterministic_fallback"
    assert "gemini:budget_exceeded" in decision.raw_metadata["fallback_from"]


def test_openrouter_direct_requires_opt_in_and_pricing():
    p = OpenRouterProvider("test-key", "openrouter/free", pricing={}, paid_opt_in=True, max_cost_per_request_usd=0.01)
    with pytest.raises(LLMConfigurationError) as exc:
        p.classify("status ORD-2001", "aurora", [])
    assert exc.value.code == "pricing_unknown"
