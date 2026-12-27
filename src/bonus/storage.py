"""File-backed storage for bonus evidence, voice intake, and audit entries.

Stored outside the shared SQL database so this module never mutates the shared
schema. All paths are generated from validated identifiers; client filenames are
never used for filesystem paths.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


_TENANT_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_ID_RE = re.compile(r"^(?:evd|voice)_[A-Za-z0-9_-]{1,96}$")
_EXT_RE = re.compile(r"^[a-z0-9]{1,8}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


class BonusStore:
    """Small, thread-safe, tenant-partitioned JSON/file store."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    @staticmethod
    def _tenant(tenant: str) -> str:
        normalized = str(tenant or "").strip().lower()
        if not _TENANT_RE.fullmatch(normalized):
            raise ValueError("invalid tenant identifier")
        return normalized

    @staticmethod
    def _identifier(identifier: str) -> str:
        value = str(identifier or "").strip()
        if not _ID_RE.fullmatch(value):
            raise ValueError("invalid bonus record identifier")
        return value

    @staticmethod
    def _extension(extension: str) -> str:
        value = str(extension or "").strip().lower().lstrip(".")
        if not _EXT_RE.fullmatch(value):
            raise ValueError("invalid media extension")
        return value

    def _tenant_root(self, kind: str, tenant: str) -> Path:
        return self.root / kind / self._tenant(tenant)

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def create_evidence(
        self,
        *,
        tenant: str,
        order_id: str,
        image_bytes: bytes,
        extension: str,
        content_type: str,
        original_filename: str | None,
        uploader_type: str,
        uploader_id: str,
        customer_id: str | None = None,
        refund_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        tenant_n = self._tenant(tenant)
        extension_n = self._extension(extension)
        evidence_id = _new_id("evd")
        directory = self._tenant_root("evidence", tenant_n) / evidence_id
        stored_filename = f"image.{extension_n}"
        image_path = directory / stored_filename
        with self._lock:
            directory.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(image_bytes)
            record: dict[str, Any] = {
                "evidence_id": evidence_id,
                "tenant": tenant_n,
                "order_id": str(order_id).strip(),
                "refund_id": str(refund_id).strip() if refund_id else None,
                "event_id": str(event_id).strip() if event_id else None,
                "customer_id": str(customer_id).strip() if customer_id else None,
                "original_filename": (original_filename or "")[:240],
                "stored_filename": stored_filename,
                "content_type": content_type,
                "size_bytes": len(image_bytes),
                "sha256": hashlib.sha256(image_bytes).hexdigest(),
                "uploader_type": uploader_type,
                "uploader_id": uploader_id,
                "uploaded_at": _now_iso(),
                "verification_status": "pending_vision",
                "vision_provider": None,
                "vision_model": None,
                "confidence": None,
                "vision_reason": None,
                "manual_review_required": True,
                "review_status": "pending",
                "reviewed_by": None,
                "reviewed_at": None,
                "review_reason": None,
            }
            self._write_json(directory / "metadata.json", record)
            return record

    def evidence_file_path(self, tenant: str, record: dict[str, Any]) -> Path:
        tenant_n = self._tenant(tenant)
        evidence_id = self._identifier(str(record.get("evidence_id", "")))
        stored = str(record.get("stored_filename", ""))
        if "/" in stored or "\\" in stored or stored in {"", ".", ".."}:
            raise ValueError("invalid stored filename")
        return self._tenant_root("evidence", tenant_n) / evidence_id / stored

    def update_evidence(self, tenant: str, record: dict[str, Any]) -> dict[str, Any]:
        tenant_n = self._tenant(tenant)
        evidence_id = self._identifier(str(record.get("evidence_id", "")))
        if str(record.get("tenant")) != tenant_n:
            raise ValueError("evidence tenant mismatch")
        path = self._tenant_root("evidence", tenant_n) / evidence_id / "metadata.json"
        with self._lock:
            self._write_json(path, record)
        return record

    def _tenant_dirs(self, kind: str) -> list[str]:
        base = self.root / kind
        if not base.is_dir():
            return []
        return sorted(p.name for p in base.iterdir() if p.is_dir() and _TENANT_RE.fullmatch(p.name))

    def _candidate_tenants(self, allowed_tenants: Iterable[str] | None, kind: str) -> list[str]:
        if allowed_tenants is None:
            return self._tenant_dirs(kind)
        allowed_set = {str(t).strip().lower() for t in allowed_tenants if str(t).strip()}
        if "*" in allowed_set:
            return self._tenant_dirs(kind)
        return [t for t in sorted(allowed_set) if _TENANT_RE.fullmatch(t)]

    def get_evidence(self, evidence_id: str, *, allowed_tenants: Iterable[str] | None) -> dict[str, Any] | None:
        evidence_id_n = self._identifier(evidence_id)
        for tenant in self._candidate_tenants(allowed_tenants, "evidence"):
            path = self._tenant_root("evidence", tenant) / evidence_id_n / "metadata.json"
            record = self._read_json(path)
            if record is not None:
                return record
        return None

    def list_evidence(
        self,
        allowed_tenants: Iterable[str] | None,
        *,
        tenant: str | None = None,
        order_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if tenant is not None:
            tenant_n = self._tenant(tenant)
            allowed = self._candidate_tenants(allowed_tenants, "evidence")
            if tenant_n not in allowed:
                return []
            tenants = [tenant_n]
        else:
            tenants = self._candidate_tenants(allowed_tenants, "evidence")
        records: list[dict[str, Any]] = []
        for t in tenants:
            base = self._tenant_root("evidence", t)
            if not base.is_dir():
                continue
            for child in base.iterdir():
                if not child.is_dir() or not _ID_RE.fullmatch(child.name):
                    continue
                record = self._read_json(child / "metadata.json")
                if record is None:
                    continue
                if order_id and str(record.get("order_id")) != str(order_id):
                    continue
                records.append(record)
        records.sort(key=lambda r: str(r.get("uploaded_at", "")), reverse=True)
        return records

    def pending_evidence_counts(self, allowed_tenants: Iterable[str] | None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self.list_evidence(allowed_tenants):
            if record.get("manual_review_required") and record.get("review_status") == "pending":
                tenant = str(record.get("tenant", ""))
                counts[tenant] = counts.get(tenant, 0) + 1
        return counts

    def create_voice(
        self,
        *,
        tenant: str,
        audio_bytes: bytes,
        extension: str,
        content_type: str,
        original_filename: str | None,
        uploader_id: str,
        customer_id: str,
        language_hint: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_n = self._tenant(tenant)
        extension_n = self._extension(extension)
        voice_id = _new_id("voice")
        directory = self._tenant_root("voice", tenant_n) / voice_id
        stored_filename = f"audio.{extension_n}"
        audio_path = directory / stored_filename
        with self._lock:
            directory.mkdir(parents=True, exist_ok=True)
            audio_path.write_bytes(audio_bytes)
            record: dict[str, Any] = {
                "voice_id": voice_id,
                "tenant": tenant_n,
                "customer_id": str(customer_id).strip(),
                "uploader_id": uploader_id,
                "original_filename": (original_filename or "")[:240],
                "stored_filename": stored_filename,
                "content_type": content_type,
                "size_bytes": len(audio_bytes),
                "sha256": hashlib.sha256(audio_bytes).hexdigest(),
                "language_hint": language_hint,
                "received_at": _now_iso(),
                **metadata,
            }
            self._write_json(directory / "metadata.json", record)
            return record

    def get_voice(self, tenant: str, voice_id: str) -> dict[str, Any] | None:
        tenant_n = self._tenant(tenant)
        voice_id_n = self._identifier(voice_id)
        path = self._tenant_root("voice", tenant_n) / voice_id_n / "metadata.json"
        with self._lock:
            return self._read_json(path)

    def update_voice(self, tenant: str, record: dict[str, Any]) -> dict[str, Any]:
        tenant_n = self._tenant(tenant)
        voice_id = self._identifier(str(record.get("voice_id", "")))
        if str(record.get("tenant")) != tenant_n:
            raise ValueError("voice tenant mismatch")
        path = self._tenant_root("voice", tenant_n) / voice_id / "metadata.json"
        with self._lock:
            self._write_json(path, record)
        return record

    def claim_voice_confirmation(
        self,
        tenant: str,
        voice_id: str,
        *,
        transcript: str,
        customer_id: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically claim a pending voice intake for one-shot confirmation.

        Returns ``(record, state)`` where state is ``claimed``, ``not_found``,
        ``conflict``, or ``already_processed``. Existing processed confirmations
        are returned unchanged so retries are idempotent.
        """
        tenant_n = self._tenant(tenant)
        voice_id_n = self._identifier(voice_id)
        path = self._tenant_root("voice", tenant_n) / voice_id_n / "metadata.json"
        with self._lock:
            record = self._read_json(path)
            if record is None or str(record.get("customer_id", "")) != str(customer_id):
                return None, "not_found"
            status = str(record.get("status") or "")
            if status in {"processed", "rejected"} and isinstance(
                record.get("confirmation_response"), dict
            ):
                return record, "already_processed"
            if status not in {"pending_confirmation", "manual_text_required"}:
                return record, "conflict"
            record["confirmation_previous_status"] = status
            record["status"] = "processing"
            record["confirmation_status"] = "processing"
            record["confirmed_transcript"] = transcript
            record["confirmation_started_at"] = _now_iso()
            self._write_json(path, record)
            return record, "claimed"

    def voice_file_path(self, tenant: str, record: dict[str, Any]) -> Path:
        tenant_n = self._tenant(tenant)
        voice_id = self._identifier(str(record.get("voice_id", "")))
        stored = str(record.get("stored_filename", ""))
        if "/" in stored or "\\" in stored or stored in {"", ".", ".."}:
            raise ValueError("invalid stored filename")
        return self._tenant_root("voice", tenant_n) / voice_id / stored

    def voice_manual_fallback_counts(self, allowed_tenants: Iterable[str] | None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for tenant in self._candidate_tenants(allowed_tenants, "voice"):
            base = self._tenant_root("voice", tenant)
            if not base.is_dir():
                continue
            for child in base.iterdir():
                if not child.is_dir():
                    continue
                record = self._read_json(child / "metadata.json")
                if record and record.get("status") == "manual_text_required":
                    counts[tenant] = counts.get(tenant, 0) + 1
        return counts

    def append_audit(self, event: dict[str, Any]) -> None:
        entry = {"timestamp": _now_iso(), **event}
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with (self.root / "bonus_audit.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
