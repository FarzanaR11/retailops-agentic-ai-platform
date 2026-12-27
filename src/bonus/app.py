"""Additive application entrypoint for the four FDE bonus features.

Run with ``uvicorn src.bonus.app:app``. The existing app factory is reused
without editing ``src/api/app.py``; bonus routes are added after creation.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from src.api.app import create_app
from src.bonus.router import create_bonus_router
from src.bonus.storage import BonusStore
from src.bonus.transcription import Transcriber
from src.bonus.vision import VisionProvider
from src.config import Settings


def create_bonus_app(
    settings: Settings | None = None,
    *,
    seed_on_startup: bool = True,
    payment_client: Any = None,
    llm_router: Any = None,
    bonus_store_root: str | Path | None = None,
    vision_provider: VisionProvider | None = None,
    transcriber: Transcriber | None = None,
    vision_threshold: float = 0.8,
    max_image_bytes: int = 5 * 1024 * 1024,
    max_audio_bytes: int = 10 * 1024 * 1024,
) -> FastAPI:
    app = create_app(
        settings,
        seed_on_startup=seed_on_startup,
        payment_client=payment_client,
        llm_router=llm_router,
    )
    root = Path(
        bonus_store_root
        or os.environ.get("BONUS_STORAGE_ROOT")
        or (Path.cwd() / "bonus_data")
    )
    store = BonusStore(root)
    router = create_bonus_router(
        settings=app.state.settings,
        session_factory=app.state.session_factory,
        agent_svc=app.state.agent_service,
        store=store,
        vision_provider=vision_provider,
        transcriber=transcriber,
        vision_threshold=vision_threshold,
        max_image_bytes=max_image_bytes,
        max_audio_bytes=max_audio_bytes,
    )
    app.include_router(router)
    app.state.bonus_store = store
    return app


def __getattr__(name: str) -> Any:
    # Lazy default app avoids filesystem/DB side effects merely from importing
    # ``create_bonus_app`` in tests or scripts, while ``uvicorn ...:app`` works.
    if name == "app":
        return create_bonus_app()
    raise AttributeError(name)


if __name__ == "__main__":  # pragma: no cover - development entrypoint
    import uvicorn

    uvicorn.run("src.bonus.app:app", host="127.0.0.1", port=8000)
