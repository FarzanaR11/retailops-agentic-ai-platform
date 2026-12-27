"""Validated binary intake for bonus evidence images and voice audio.

Validation is intentionally dependency-free: it checks size, declared MIME type,
canonical file signatures, and minimal container markers. It does not decode
pixels or audio, so it must never be treated as content authorization.
"""
from __future__ import annotations

from dataclasses import dataclass


class MediaValidationError(ValueError):
    """The uploaded media is missing, malformed, or of an unsupported type."""


class MediaTooLargeError(MediaValidationError):
    """The uploaded media exceeds the configured size limit."""


@dataclass(frozen=True)
class ValidatedMedia:
    content_type: str
    extension: str
    kind: str  # "image" | "audio"


_IMAGE_ALIASES = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
}

_AUDIO_ALIASES = {
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/ogg": "audio/ogg",
    "application/ogg": "audio/ogg",
    "audio/opus": "audio/ogg",
    "audio/mpeg": "audio/mpeg",
    "audio/mp3": "audio/mpeg",
    "audio/webm": "audio/webm",
    "audio/mp4": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
}

_GENERIC_DECLARED_TYPES = {"", "application/octet-stream"}


def _normalize_declared(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _check_declared(declared: str | None, canonical: str, aliases: dict[str, str]) -> None:
    normalized = _normalize_declared(declared)
    if not normalized or normalized in _GENERIC_DECLARED_TYPES:
        return
    expected = aliases.get(normalized)
    if expected is None or expected != canonical:
        raise MediaValidationError("declared content type does not match file signature")


def _check_size(data: bytes, max_bytes: int) -> None:
    if not data:
        raise MediaValidationError("uploaded file is empty")
    if max_bytes <= 0:
        raise MediaValidationError("invalid upload size limit")
    if len(data) > max_bytes:
        raise MediaTooLargeError("uploaded file exceeds configured size limit")


def _sniff_image(data: bytes) -> tuple[str, str] | None:
    if len(data) >= 33 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return "image/png", "png"
    if len(data) >= 12 and data[:3] == b"\xff\xd8\xff" and data.rfind(b"\xff\xd9", 3) != -1:
        return "image/jpeg", "jpg"
    if len(data) >= 16 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _sniff_audio(data: bytes) -> tuple[str, str] | None:
    if len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav", "wav"
    if len(data) >= 27 and data[:4] == b"OggS":
        return "audio/ogg", "ogg"
    if len(data) >= 10 and data[:3] == b"ID3":
        return "audio/mpeg", "mp3"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return "audio/mpeg", "mp3"
    if len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm", "webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4", "m4a"
    return None


def validate_image_upload(
    data: bytes,
    *,
    declared_content_type: str | None,
    max_bytes: int,
) -> ValidatedMedia:
    _check_size(data, max_bytes)
    sniffed = _sniff_image(data)
    if sniffed is None:
        raise MediaValidationError("unsupported or malformed image file")
    canonical, extension = sniffed
    _check_declared(declared_content_type, canonical, _IMAGE_ALIASES)
    return ValidatedMedia(content_type=canonical, extension=extension, kind="image")


def validate_audio_upload(
    data: bytes,
    *,
    declared_content_type: str | None,
    max_bytes: int,
) -> ValidatedMedia:
    _check_size(data, max_bytes)
    sniffed = _sniff_audio(data)
    if sniffed is None:
        raise MediaValidationError("unsupported or malformed audio file")
    canonical, extension = sniffed
    _check_declared(declared_content_type, canonical, _AUDIO_ALIASES)
    return ValidatedMedia(content_type=canonical, extension=extension, kind="audio")
