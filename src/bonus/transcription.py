"""Pluggable speech-to-text boundary with honest unavailable fallback."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class TranscriptionResult:
    status: str  # "transcribed" | "unavailable" | "failed"
    text: str | None
    language: str | None
    provider: str
    model: str | None = None
    confidence: float | None = None
    reason: str = ""


class Transcriber(Protocol):
    name: str
    model: str | None

    def transcribe(
        self,
        audio_path: Path,
        content_type: str,
        language_hint: str,
    ) -> TranscriptionResult: ...


class UnavailableTranscriber:
    """Default transcriber: refuses to invent a transcript."""

    name = "unavailable"
    model = None

    def transcribe(
        self,
        audio_path: Path,
        content_type: str,
        language_hint: str,
    ) -> TranscriptionResult:
        _ = (audio_path, content_type, language_hint)
        return TranscriptionResult(
            status="unavailable",
            text=None,
            language=None,
            provider=self.name,
            model=self.model,
            confidence=None,
            reason="transcription_provider_not_configured",
        )
