"""Pluggable vision analysis boundary with honest manual-review fallback."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class VisionResult:
    status: str  # "damaged" | "not_damaged" | "inconclusive" | "unavailable" | "error"
    confidence: float | None
    provider: str
    model: str | None = None
    reason: str = ""


class VisionProvider(Protocol):
    name: str
    model: str | None

    def analyze(self, image_path: Path, content_type: str) -> VisionResult: ...


class UnavailableVisionProvider:
    """Default provider: never fabricates a damage assessment."""

    name = "unavailable"
    model = None

    def analyze(self, image_path: Path, content_type: str) -> VisionResult:
        _ = (image_path, content_type)
        return VisionResult(
            status="unavailable",
            confidence=None,
            provider=self.name,
            model=self.model,
            reason="vision_provider_not_configured",
        )
