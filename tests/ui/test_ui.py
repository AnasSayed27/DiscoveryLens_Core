"""Smoke tests for the same-origin static UI wrapper."""

from __future__ import annotations

import asyncio

import httpx

from core.config import Settings, load_settings
from ui.app import create_ui_app


def _test_settings() -> Settings:
    return load_settings(
        env={
            "GEMINI_API_KEY": "gem-test", "TAVILY_API_KEY": "tav-test",
            "DISCOVERY_API_KEY": "disc-test", "AI_MODEL": "gemini-2.5-flash",
            "Backup_MODEL": "gemini-2.5-flash-lite",
        },
        dotenv_path=None,
    )


def test_ui_serves_html_and_preserves_api_routes() -> None:
    """GET / serves the static viewer with security headers while API routes stay intact."""
    app = create_ui_app(settings=_test_settings())

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            root = await client.get("/")
            assert root.status_code == 200 and "text/html" in root.headers["content-type"]
            assert root.headers["x-content-type-options"] == "nosniff"
            assert root.headers["x-frame-options"] == "DENY"
            markers = ("Resume Stream", "Copy JSON", "Download JSON", "Last-Event-ID")
            for marker in (*markers, "dislocated_quality"):
                assert marker in root.text
            assert (await client.get("/health")).json() == {"status": "ok"}
            unauth = await client.post("/discover", json={"preset": "supply_chain"})
            assert unauth.status_code == 401

    asyncio.run(_run())
