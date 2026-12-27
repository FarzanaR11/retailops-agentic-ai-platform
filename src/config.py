"""Application configuration loaded from environment variables."""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_PACK = REPO_ROOT / "FDE data pack" / "fde-data-pack"

DEFAULT_APPROVER_TOKENS: dict[str, dict[str, Any]] = {
    "dev-approver-token": {
        "approver_id": "ops-lead-1",
        "role": "approver",
        "tenants": ["*"],
    },
    "dev-admin-token": {
        "approver_id": "platform-admin-1",
        "role": "admin",
        "tenants": ["*"],
    },
}

# Local-development webhook authentication only. Production deployments MUST
# replace these via WEBHOOK_TENANT_SECRETS_JSON with real per-tenant/channel secrets.
DEFAULT_WEBHOOK_TENANT_SECRETS: dict[str, str] = {
    "aurora:webhook": "dev-aurora-webhook-secret",
    "bytekart:webhook": "dev-bytekart-webhook-secret",
    "greenleaf:webhook": "dev-greenleaf-webhook-secret",
}

PRODUCTION_WEBHOOK_SECRET_KEY_RE = re.compile(r"^[a-z0-9_-]+:[a-z0-9_-]+$")
PRODUCTION_WEBHOOK_SECRET_MIN_LENGTH = 32

# Versioned LLM pricing configuration (USD per 1M tokens). These defaults are
# configuration values, not a live-verified quote or a claim of free access.
# Operators must verify provider rates and override via LLM_PRICING_JSON before
# enabling paid calls. Missing pricing/usage is recorded as unknown cost.
DEFAULT_LLM_PRICING_VERSION = "retailops-llm-pricing-v1"
SUPPORTED_LLM_MODES = frozenset({"auto", "deterministic"})
SUPPORTED_LLM_PROVIDERS = frozenset({"gemini"})
SUPPORTED_GEMINI_MODELS = frozenset({"gemini-2.5-flash-lite", "gemini-3.5-flash-lite"})
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "openrouter/free"
DEFAULT_LLM_PRICING: dict[str, dict[str, float]] = {
    "gemini-2.5-flash-lite": {
        "input_usd_per_million_tokens": 0.10,
        "output_usd_per_million_tokens": 0.40,
    },
    "gemini-3.5-flash-lite": {
        "input_usd_per_million_tokens": 0.10,
        "output_usd_per_million_tokens": 0.40,
    },
    "openrouter/free": {
        "input_usd_per_million_tokens": 0.10,
        "output_usd_per_million_tokens": 0.40,
    },
}


def _is_strong_production_secret(secret: str) -> bool:
    if len(secret) < PRODUCTION_WEBHOOK_SECRET_MIN_LENGTH:
        return False
    classes = (
        any(ch.islower() for ch in secret),
        any(ch.isupper() for ch in secret),
        any(ch.isdigit() for ch in secret),
        any(not ch.isalnum() for ch in secret),
    )
    return sum(classes) >= 3 and len(set(secret)) >= 10


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    environment: str = field(
        default_factory=lambda: os.environ.get("APP_ENV", "development").strip().lower()
    )
    database_url: str = field(
        default_factory=lambda: os.environ.get("DATABASE_URL", "sqlite:///./retailops.db")
    )
    data_pack_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("DATA_PACK_DIR", str(DEFAULT_DATA_PACK)))
    )

    # Payment gateway settings
    payments_base_url: str = field(
        default_factory=lambda: os.environ.get("PAYMENTS_BASE_URL", "http://127.0.0.1:9000").rstrip("/")
    )
    payments_http_timeout_seconds: float = field(
        default_factory=lambda: float(os.environ.get("PAYMENTS_HTTP_TIMEOUT_SECONDS", "15.0"))
    )
    payments_max_attempts: int = field(
        default_factory=lambda: int(os.environ.get("PAYMENTS_MAX_ATTEMPTS", "4"))
    )
    payments_backoff_base_seconds: float = field(
        default_factory=lambda: float(os.environ.get("PAYMENTS_BACKOFF_BASE_SECONDS", "0.25"))
    )
    payments_auto_process_inline: bool = field(
        default_factory=lambda: _env_bool("PAYMENTS_AUTO_PROCESS_INLINE", True)
    )

    # Authorization & policy settings
    auto_refund_limit_bdt: int = field(
        default_factory=lambda: int(os.environ.get("AUTO_REFUND_LIMIT_BDT", "2000"))
    )
    require_verified_identity_for_mutations: bool = field(
        default_factory=lambda: _env_bool("REQUIRE_VERIFIED_IDENTITY_FOR_MUTATIONS", True)
    )
    require_verified_identity_for_auto_refunds: bool = field(
        default_factory=lambda: _env_bool("REQUIRE_VERIFIED_IDENTITY_FOR_AUTO_REFUNDS", True)
    )
    approver_tokens: dict[str, dict[str, Any]] = field(
        default_factory=lambda: json.loads(
            os.environ.get("APPROVER_TOKENS_JSON", json.dumps(DEFAULT_APPROVER_TOKENS))
        )
    )
    webhook_tenant_secrets: dict[str, str] = field(
        default_factory=lambda: json.loads(
            os.environ.get("WEBHOOK_TENANT_SECRETS_JSON", json.dumps(DEFAULT_WEBHOOK_TENANT_SECRETS))
        )
    )
    webhook_max_age_seconds: int = field(
        default_factory=lambda: int(os.environ.get("WEBHOOK_MAX_AGE_SECONDS", "300"))
    )

    # LLM provider settings (all optional; deterministic router runs with zero keys)
    # Gemini 2.5 Flash-Lite is the only supported external provider/model and is
    # disabled unless explicitly opted in with a key and positive per-request budget.
    llm_mode: str = field(default_factory=lambda: os.environ.get("LLM_MODE", "auto").lower())
    llm_provider: str = field(
        default_factory=lambda: os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    )
    llm_paid_provider_opt_in: bool = field(
        default_factory=lambda: _env_bool("LLM_PAID_PROVIDER_OPT_IN", False)
    )
    llm_max_cost_per_request_usd: float = field(
        default_factory=lambda: float(os.environ.get("LLM_MAX_COST_PER_REQUEST_USD", "0.0"))
    )
    gemini_api_key: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY", ""))
    gemini_model: str = field(default_factory=lambda: os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite"))
    # OpenRouter fallback provider (secondary only; Gemini remains the default primary).
    # Activated only on eligible failures when OPENROUTER_API_KEY, opt-in, budget, and
    # valid pricing/usage accounting are satisfied. Never replaces deterministic fallback.
    openrouter_api_key: str = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY", ""))
    openrouter_model: str = field(
        default_factory=lambda: os.environ.get("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL)
    )
    openrouter_base_url: str = field(
        default_factory=lambda: os.environ.get("OPENROUTER_BASE_URL", DEFAULT_OPENROUTER_BASE_URL).rstrip("/")
    )
    openrouter_fallback_enabled: bool = field(
        default_factory=lambda: _env_bool("OPENROUTER_FALLBACK_ENABLED", True)
    )
    # Failover on ambiguous timeout/connection failures is off by default to prevent
    # duplicate external billing; enable explicitly if availability is preferred over strict billing.
    llm_failover_on_ambiguous: bool = field(
        default_factory=lambda: _env_bool("LLM_FAILOVER_ON_AMBIGUOUS", False)
    )
    llm_timeout_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LLM_TIMEOUT_SECONDS", "6.0"))
    )
    llm_max_retries: int = field(
        default_factory=lambda: int(os.environ.get("LLM_MAX_RETRIES", "1"))
    )
    llm_retry_backoff_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LLM_RETRY_BACKOFF_SECONDS", "0.2"))
    )
    llm_max_retry_after_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LLM_MAX_RETRY_AFTER_SECONDS", "2.0"))
    )
    llm_max_input_chars: int = field(
        default_factory=lambda: int(os.environ.get("LLM_MAX_INPUT_CHARS", "4000"))
    )
    llm_max_output_tokens: int = field(
        default_factory=lambda: int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "200"))
    )
    llm_min_confidence: float = field(
        default_factory=lambda: float(os.environ.get("LLM_MIN_CONFIDENCE", "0.5"))
    )
    llm_pricing_version: str = field(
        default_factory=lambda: os.environ.get("LLM_PRICING_VERSION", DEFAULT_LLM_PRICING_VERSION)
    )
    llm_model_pricing: dict[str, dict[str, float]] = field(
        default_factory=lambda: json.loads(
            os.environ.get("LLM_PRICING_JSON", json.dumps(DEFAULT_LLM_PRICING))
        )
    )
    llm_circuit_failure_threshold: int = field(
        default_factory=lambda: int(os.environ.get("LLM_CIRCUIT_FAILURE_THRESHOLD", "3"))
    )
    llm_circuit_cooldown_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LLM_CIRCUIT_COOLDOWN_SECONDS", "30.0"))
    )

    # Worker / lease / recovery settings
    refund_lease_seconds: int = field(
        default_factory=lambda: int(os.environ.get("REFUND_LEASE_SECONDS", "30"))
    )
    recovery_interval_seconds: float = field(
        default_factory=lambda: float(os.environ.get("RECOVERY_INTERVAL_SECONDS", "2.0"))
    )
    enable_background_worker: bool = field(
        default_factory=lambda: _env_bool("ENABLE_BACKGROUND_WORKER", True)
    )
    reference_now_iso: str = field(
        default_factory=lambda: os.environ.get("REFERENCE_NOW_ISO", "2026-12-21T10:30:00+06:00")
    )

    def webhook_secret_for(self, tenant: str, channel: str = "webhook") -> str | None:
        tenant_key = tenant.strip().lower()
        channel_key = (channel or "webhook").strip().lower()
        env = (self.environment or "").strip().lower()
        if env == "production":
            # Production credentials must be explicit tenant:channel secrets only.
            value = self.webhook_tenant_secrets.get(f"{tenant_key}:{channel_key}")
            return str(value) if value else None
        for key in (f"{tenant_key}:{channel_key}", tenant_key, f"{tenant_key}:*", "*"):
            value = self.webhook_tenant_secrets.get(key)
            if value:
                return str(value)
        return None

    def validate_security(self) -> None:
        """Fail closed on unsafe production configuration."""
        env = (self.environment or "").strip().lower()
        if env not in {"development", "test", "production"}:
            raise ValueError(f"Unsupported APP_ENV={self.environment!r}; use development, test, or production")
        if self.webhook_max_age_seconds <= 0:
            raise ValueError("WEBHOOK_MAX_AGE_SECONDS must be a positive integer")
        llm_mode = (self.llm_mode or "").strip().lower()
        if llm_mode not in SUPPORTED_LLM_MODES:
            raise ValueError(
                f"Unsupported LLM_MODE={self.llm_mode!r}; use auto or deterministic"
            )
        llm_provider = (self.llm_provider or "").strip().lower()
        if llm_provider not in SUPPORTED_LLM_PROVIDERS:
            raise ValueError(
                f"Unsupported LLM_PROVIDER={self.llm_provider!r}; only gemini is supported"
            )
        gemini_model = (self.gemini_model or "").strip()
        if gemini_model not in SUPPORTED_GEMINI_MODELS:
            raise ValueError(
                f"Unsupported GEMINI_MODEL={self.gemini_model!r}; only "
                "gemini-2.5-flash-lite is supported"
            )
        if not (self.openrouter_model or "").strip():
            raise ValueError("OPENROUTER_MODEL must be non-empty")
        openrouter_url = (self.openrouter_base_url or "").strip()
        if not openrouter_url.startswith(("https://", "http://")):
            raise ValueError("OPENROUTER_BASE_URL must start with https:// or http://")
        if (
            not math.isfinite(float(self.llm_timeout_seconds))
            or self.llm_timeout_seconds <= 0
        ):
            raise ValueError("LLM_TIMEOUT_SECONDS must be finite and positive")
        if self.llm_max_retries < 0:
            raise ValueError("LLM_MAX_RETRIES must be non-negative")
        if (
            not math.isfinite(float(self.llm_retry_backoff_seconds))
            or not math.isfinite(float(self.llm_max_retry_after_seconds))
            or self.llm_retry_backoff_seconds < 0
            or self.llm_max_retry_after_seconds < 0
        ):
            raise ValueError("LLM retry delays must be finite and non-negative")
        if self.llm_max_input_chars <= 0 or self.llm_max_output_tokens <= 0:
            raise ValueError("LLM input/output token limits must be positive")
        if (
            not math.isfinite(float(self.llm_min_confidence))
            or not (0.0 <= self.llm_min_confidence <= 1.0)
        ):
            raise ValueError("LLM_MIN_CONFIDENCE must be finite and between 0 and 1")
        if (
            not math.isfinite(float(self.llm_max_cost_per_request_usd))
            or self.llm_max_cost_per_request_usd < 0
        ):
            raise ValueError("LLM_MAX_COST_PER_REQUEST_USD must be finite and non-negative")
        if not isinstance(self.llm_model_pricing, dict):
            raise ValueError("LLM_PRICING_JSON must be a JSON object keyed by model")
        for model_name, entry in self.llm_model_pricing.items():
            if not isinstance(model_name, str) or not model_name.strip() or not isinstance(entry, dict):
                raise ValueError("LLM_PRICING_JSON entries must map model names to rate objects")
            for rate_key in ("input_usd_per_million_tokens", "output_usd_per_million_tokens"):
                rate = entry.get(rate_key)
                if (
                    isinstance(rate, bool)
                    or not isinstance(rate, (int, float))
                    or not math.isfinite(float(rate))
                    or float(rate) <= 0
                ):
                    raise ValueError(
                        "LLM_PRICING_JSON rates must be finite positive numbers "
                        f"({model_name}.{rate_key})"
                    )
        if env != "production":
            return

        if not self.require_verified_identity_for_mutations or not self.require_verified_identity_for_auto_refunds:
            raise ValueError("Production requires verified identity for mutations and auto-refunds")

        if not self.approver_tokens:
            raise ValueError("Production requires explicit APPROVER_TOKENS_JSON credentials")
        default_token_keys = set(DEFAULT_APPROVER_TOKENS)
        default_token_values = {
            (str(v.get("approver_id")), str(v.get("role")), tuple(v.get("tenants", [])))
            for v in DEFAULT_APPROVER_TOKENS.values()
        }
        for token, info in self.approver_tokens.items():
            value_sig = (
                str(info.get("approver_id")),
                str(info.get("role", "approver")),
                tuple(info.get("tenants", [])),
            )
            if token in default_token_keys or value_sig in default_token_values:
                raise ValueError("Default development approver credentials are forbidden in production")

        if not self.webhook_tenant_secrets:
            raise ValueError("Production requires explicit WEBHOOK_TENANT_SECRETS_JSON secrets")
        default_secret_values = set(DEFAULT_WEBHOOK_TENANT_SECRETS.values())
        normalized_keys: set[str] = set()
        for raw_key, raw_secret in self.webhook_tenant_secrets.items():
            key = str(raw_key).strip().lower()
            if str(raw_key) != key or "*" in key or not PRODUCTION_WEBHOOK_SECRET_KEY_RE.fullmatch(key):
                raise ValueError(
                    "Production webhook secrets must use explicit lowercase non-wildcard tenant:channel keys"
                )
            if key in normalized_keys:
                raise ValueError("Production webhook secrets contain duplicate normalized tenant:channel keys")
            normalized_keys.add(key)
            secret = str(raw_secret) if raw_secret is not None else ""
            if not secret:
                raise ValueError(f"Production webhook secrets must not be empty ({key})")
            if secret in default_secret_values or secret.startswith("dev-"):
                raise ValueError("Default development webhook secrets are forbidden in production")
            if not _is_strong_production_secret(secret):
                raise ValueError(
                    "Production webhook secrets must be strong (>=32 chars, >=3 character classes, non-repetitive)"
                )

    def reference_now(self) -> datetime:
        if self.reference_now_iso:
            return datetime.fromisoformat(self.reference_now_iso)
        return datetime.now(timezone.utc)


def get_settings() -> Settings:
    return Settings()
