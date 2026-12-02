"""Thin same-origin UI wrapper serving the static HTML viewer over core.app."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from core.app import PipelineRunner, create_app
from core.config import Settings

_INDEX = Path(__file__).with_name("index.html")


def create_ui_app(
    settings: Settings | None = None, *, pipeline_runner: PipelineRunner | None = None
) -> FastAPI:
    """Create the FastAPI app with GET / serving the static DiscoveryLens UI."""
    app = create_app(settings=settings, pipeline_runner=pipeline_runner)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        headers = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
        return FileResponse(_INDEX, headers=headers)

    return app
