"""Slice 5 tests: FastAPI, resumable SSE, auth, rate limits, and TTL cleanup."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from core.app import create_app
from pydantic import HttpUrl, ValidationError

from core.config import Settings, load_settings
from core.schemas import (
    BriefCandidate,
    DiscoverRequest,
    DiscoverResponse,
    DiscoveryBrief,
    HealthResponse,
    LedgerRow,
    PipelineEvent,
    PresetId,
    RiskVerdict,
)


def _test_settings() -> Settings:
    return load_settings(
        env={
            "GEMINI_API_KEY": "gem-secret-alpha-999",
            "TAVILY_API_KEY": "tav-secret-beta-888",
            "DISCOVERY_API_KEY": "disc-secret-gamma-777",
            "AI_MODEL": "gemini-2.5-flash",
            "Backup_MODEL": "gemini-2.5-flash-lite",
        },
        dotenv_path=None,
    )


def _auth_headers(settings: Settings, **extra: str) -> dict[str, str]:
    return {"X-API-Key": settings.discovery_api_key.get_secret_value(), **extra}


def _make_brief(run_id: str, preset: PresetId = "dislocated_quality") -> DiscoveryBrief:
    stamp = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    base_row = LedgerRow(
        ticker="INFY.NS",
        currency="INR",
        mcap_cr=Decimal("650000"),
        trailing_pe=Decimal("24.5"),
        roic_pct=Decimal("28.0"),
        cfo_to_pat=Decimal("1.05"),
        debt_to_equity=Decimal("0.08"),
        adtv_20d_cr=Decimal("850"),
        drawdown_52w_pct=Decimal("22.0"),
        ebit_ev_yield_pct=Decimal("5.4"),
        as_of=stamp,
    )
    sealed_row = base_row.model_copy(update={"sha256": base_row.compute_digest()})
    verdict = RiskVerdict(
        ticker="INFY.NS",
        status="VERIFIED",
        allow_buy=True,
        rationale="Balance sheet net-cash with durable FCF conversion.",
    )
    candidate = BriefCandidate(
        ticker="INFY.NS",
        action="BUY",
        ledger=sealed_row,
        verdict=verdict,
        thesis="Strong ROIC at 22% 52-week drawdown.",
        citations=[HttpUrl("https://example.com/infy-q2")],
    )
    return DiscoveryBrief(
        run_id=run_id,
        preset=preset,
        candidates=[candidate],
        generated_at=stamp,
    )


def _parse_sse(raw_text: str) -> list[dict[str, str]]:
    """Parse SSE frames into dicts with id, event, and data keys."""
    frames: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in raw_text.splitlines():
        if not line.strip():
            if current:
                frames.append(current)
                current = {}
            continue
        if line.startswith(":"):
            continue
        key, _, val = line.partition(":")
        current[key.strip()] = val.lstrip(" ")
    if current:
        frames.append(current)
    return frames


def test_smoke_discover_schemas_and_health() -> None:
    """Fast Gear: strict Slice 5 schemas and unauthenticated GET /health."""
    req = DiscoverRequest(preset="dislocated_quality", context="  focus on industrials  ")
    assert req.context == "focus on industrials"

    with pytest.raises(ValidationError):
        DiscoverRequest.model_validate({"preset": "unknown_preset"})
    with pytest.raises(ValidationError):
        DiscoverRequest.model_validate({"preset": "supply_chain", "extra_field": 1})
    with pytest.raises(ValidationError):
        DiscoverRequest(preset="supply_chain", context="x" * 1001)

    resp_model = DiscoverResponse(run_id="run-1", preset="supply_chain", status="queued")
    assert resp_model.status == "queued"
    assert HealthResponse().status == "ok"

    app = create_app(settings=_test_settings())

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            res = await client.get("/health")
            assert res.status_code == 200
            assert HealthResponse.model_validate(res.json()).status == "ok"

    asyncio.run(_run())


def test_smoke_auth_rejects_missing_or_wrong_key_and_queues_run() -> None:
    """Fast Gear: constant-time X-API-Key guard returns 401; valid key queues run."""
    settings = _test_settings()

    def _runner(**kwargs: Any) -> DiscoveryBrief:
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        brief = _make_brief(run_id, preset_id)
        if on_event is not None:
            on_event(PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief))
        return brief

    app = create_app(settings=settings, pipeline_runner=_runner)

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            no_key = await client.post("/discover", json={"preset": "dislocated_quality"})
            assert no_key.status_code == 401

            bad_key = await client.post(
                "/discover",
                headers={"X-API-Key": "wrong-key"},
                json={"preset": "dislocated_quality"},
            )
            assert bad_key.status_code == 401

            bad_stream = await client.get("/stream/run-missing", headers={"X-API-Key": "wrong"})
            assert bad_stream.status_code == 401

            ok_resp = await client.post(
                "/discover",
                headers=_auth_headers(settings),
                json={"preset": "dislocated_quality", "context": "midcap tech"},
            )
            assert ok_resp.status_code == 202
            parsed = DiscoverResponse.model_validate(ok_resp.json())
            assert parsed.preset == "dislocated_quality"
            assert parsed.status in ("queued", "running", "completed")

            missing_stream = await client.get(
                "/stream/non-existent-run-id", headers=_auth_headers(settings)
            )
            assert missing_stream.status_code == 404

    asyncio.run(_run())


def test_sse_stream_emits_ordered_events_and_replays_last_event_id() -> None:
    """Standard Gear: SSE emits stage/ticker/result and replays missed events on reconnect."""
    settings = _test_settings()

    def _runner(**kwargs: Any) -> DiscoveryBrief:
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        brief = _make_brief(run_id, preset_id)
        events = [
            PipelineEvent(event="stage", run_id=run_id, stage=1, message="Stage 1: Gather"),
            PipelineEvent(event="ticker", run_id=run_id, stage=1, ticker="INFY.NS"),
            PipelineEvent(event="stage", run_id=run_id, stage=2, message="Stage 2: Skeptic"),
            PipelineEvent(event="stage", run_id=run_id, stage=3, message="Stage 3: Synthesize"),
            PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief),
        ]
        if on_event is not None:
            for ev in events:
                on_event(ev)
        return brief

    app = create_app(settings=settings, pipeline_runner=_runner)

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            created = await client.post(
                "/discover",
                headers=_auth_headers(settings),
                json={"preset": "dislocated_quality"},
            )
            run_id = DiscoverResponse.model_validate(created.json()).run_id

            full = await client.get(f"/stream/{run_id}", headers=_auth_headers(settings))
            assert full.status_code == 200
            assert full.headers["content-type"].startswith("text/event-stream")

            frames = _parse_sse(full.text)
            assert [f["event"] for f in frames] == ["stage", "ticker", "stage", "stage", "result"]
            assert [f["id"] for f in frames] == ["1", "2", "3", "4", "5"]
            parsed_events = [PipelineEvent.model_validate_json(f["data"]) for f in frames]
            assert parsed_events[-1].brief is not None
            assert parsed_events[-1].brief.candidates[0].ticker == "INFY.NS"

            replay = await client.get(
                f"/stream/{run_id}",
                headers=_auth_headers(settings, **{"Last-Event-ID": "2"}),
            )
            assert replay.status_code == 200
            replayed = _parse_sse(replay.text)
            assert [f["id"] for f in replayed] == ["3", "4", "5"]
            assert [f["event"] for f in replayed] == ["stage", "stage", "result"]

            caught_up = await client.get(
                f"/stream/{run_id}",
                headers=_auth_headers(settings, **{"Last-Event-ID": "5"}),
            )
            assert caught_up.status_code == 200
            assert _parse_sse(caught_up.text) == []

            bad_id = await client.get(
                f"/stream/{run_id}",
                headers=_auth_headers(settings, **{"Last-Event-ID": "not-an-int"}),
            )
            assert bad_id.status_code == 400

    asyncio.run(_run())


def test_sse_emits_ping_heartbeat_when_stream_idles() -> None:
    """Standard Gear: idle SSE stream emits typed ping event before result arrives."""
    settings = _test_settings()
    release = threading.Event()

    def _slow_runner(**kwargs: Any) -> DiscoveryBrief:
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        if on_event is not None:
            on_event(PipelineEvent(event="stage", run_id=run_id, stage=1, message="Stage 1"))
        release.wait(timeout=3.0)
        brief = _make_brief(run_id, preset_id)
        if on_event is not None:
            on_event(PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief))
        return brief

    app = create_app(
        settings=settings,
        pipeline_runner=_slow_runner,
        ping_interval_seconds=0.05,
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            created = await client.post(
                "/discover",
                headers=_auth_headers(settings),
                json={"preset": "supply_chain"},
            )
            run_id = DiscoverResponse.model_validate(created.json()).run_id

            async def _release_soon() -> None:
                await asyncio.sleep(0.18)
                release.set()

            releaser = asyncio.create_task(_release_soon())
            stream_res = await client.get(f"/stream/{run_id}", headers=_auth_headers(settings))
            await releaser

            frames = _parse_sse(stream_res.text)
            event_names = [f["event"] for f in frames]
            assert "ping" in event_names
            assert event_names[-1] == "result"
            ping_frame = next(f for f in frames if f["event"] == "ping")
            ping_ev = PipelineEvent.model_validate_json(ping_frame["data"])
            assert ping_ev.event == "ping"
            assert ping_ev.run_id == run_id

    asyncio.run(_run())


def test_idempotency_key_deduplicates_and_rejects_payload_mismatch() -> None:
    """Standard Gear: Idempotency-Key returns same run_id once and rejects mismatch with 409."""
    settings = _test_settings()
    calls = 0

    def _runner(**kwargs: Any) -> DiscoveryBrief:
        nonlocal calls
        calls += 1
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        brief = _make_brief(run_id, preset_id)
        if on_event is not None:
            on_event(PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief))
        return brief

    app = create_app(settings=settings, pipeline_runner=_runner)

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            headers = _auth_headers(settings, **{"Idempotency-Key": "idem-abc-1"})
            first = await client.post(
                "/discover",
                headers=headers,
                json={"preset": "dislocated_quality", "context": "auto"},
            )
            second = await client.post(
                "/discover",
                headers=headers,
                json={"preset": "dislocated_quality", "context": "auto"},
            )
            assert first.status_code == 202
            assert second.status_code == 202
            r1 = DiscoverResponse.model_validate(first.json())
            r2 = DiscoverResponse.model_validate(second.json())
            assert r1.run_id == r2.run_id

            conflict = await client.post(
                "/discover",
                headers=headers,
                json={"preset": "supply_chain", "context": "auto"},
            )
            assert conflict.status_code == 409

            await asyncio.sleep(0.05)
            assert calls == 1

    asyncio.run(_run())


def test_per_ip_rate_limit_enforces_5_per_min_and_refills() -> None:
    """Standard Gear: token bucket enforces 5 runs/min per IP and refills with time."""
    settings = _test_settings()
    now = [1000.0]

    def _runner(**kwargs: Any) -> DiscoveryBrief:
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        brief = _make_brief(run_id, preset_id)
        if on_event is not None:
            on_event(PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief))
        return brief

    app = create_app(
        settings=settings,
        pipeline_runner=_runner,
        rate_limit_per_min=5,
        clock=lambda: now[0],
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            for _ in range(5):
                res = await client.post(
                    "/discover",
                    headers=_auth_headers(settings),
                    json={"preset": "dislocated_quality"},
                )
                assert res.status_code == 202

            blocked = await client.post(
                "/discover",
                headers=_auth_headers(settings),
                json={"preset": "dislocated_quality"},
            )
            assert blocked.status_code == 429

            # 5 tokens / 60s = 1 token every 12s
            now[0] += 12.1
            refilled = await client.post(
                "/discover",
                headers=_auth_headers(settings),
                json={"preset": "dislocated_quality"},
            )
            assert refilled.status_code == 202

    asyncio.run(_run())


def test_vault_ttl_eviction_and_bounded_event_buffer() -> None:
    """Vault Gear: bounded event buffer caps RAM and TTL eviction drops expired runs."""
    settings = _test_settings()
    now = [500.0]

    def _runner(**kwargs: Any) -> DiscoveryBrief:
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        brief = _make_brief(run_id, preset_id)
        events = [
            PipelineEvent(event="stage", run_id=run_id, stage=1, message="S1"),
            PipelineEvent(event="ticker", run_id=run_id, stage=1, ticker="TCS.NS"),
            PipelineEvent(event="ticker", run_id=run_id, stage=1, ticker="INFY.NS"),
            PipelineEvent(event="stage", run_id=run_id, stage=3, message="S3"),
            PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief),
        ]
        if on_event is not None:
            for ev in events:
                on_event(ev)
        return brief

    app = create_app(
        settings=settings,
        pipeline_runner=_runner,
        run_ttl_seconds=30.0,
        max_events_per_run=3,
        clock=lambda: now[0],
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            headers = _auth_headers(settings, **{"Idempotency-Key": "ttl-key-1"})
            created = await client.post(
                "/discover",
                headers=headers,
                json={"preset": "dislocated_quality"},
            )
            run_id = DiscoverResponse.model_validate(created.json()).run_id

            stream = await client.get(f"/stream/{run_id}", headers=_auth_headers(settings))
            assert stream.status_code == 200
            frames = _parse_sse(stream.text)
            assert len(frames) <= 3
            assert [f["id"] for f in frames] == ["3", "4", "5"]
            assert frames[-1]["event"] == "result"

            # Advance past TTL -> run and idempotency record must be evicted
            now[0] += 31.0
            expired_stream = await client.get(f"/stream/{run_id}", headers=_auth_headers(settings))
            assert expired_stream.status_code == 404

            fresh_run = await client.post(
                "/discover",
                headers=headers,
                json={"preset": "dislocated_quality"},
            )
            assert fresh_run.status_code == 202
            assert DiscoverResponse.model_validate(fresh_run.json()).run_id != run_id

    asyncio.run(_run())


def test_vault_concurrent_burst_enforces_rate_limit_atomically() -> None:
    """Vault Gear: concurrent burst of 8 requests from one IP allows at most 5."""
    settings = _test_settings()

    def _runner(**kwargs: Any) -> DiscoveryBrief:
        run_id: str = kwargs["run_id"]
        preset_id: PresetId = kwargs["preset_id"]
        on_event: Callable[[PipelineEvent], None] | None = kwargs.get("on_event")
        brief = _make_brief(run_id, preset_id)
        if on_event is not None:
            on_event(PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief))
        return brief

    app = create_app(
        settings=settings,
        pipeline_runner=_runner,
        rate_limit_per_min=5,
        clock=lambda: 2000.0,
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            responses = await asyncio.gather(
                *[
                    client.post(
                        "/discover",
                        headers=_auth_headers(settings),
                        json={"preset": "policy_import_substitution"},
                    )
                    for _ in range(8)
                ]
            )
            codes = [r.status_code for r in responses]
            assert codes.count(202) == 5
            assert codes.count(429) == 3

    asyncio.run(_run())


def test_vault_error_sanitization_redacts_secrets_and_hides_tracebacks() -> None:
    """Vault Gear: runner crashes never leak API keys or raw tracebacks over SSE."""
    settings = _test_settings()
    gem = settings.gemini_api_key.get_secret_value()
    tav = settings.tavily_api_key.get_secret_value()
    disc = settings.discovery_api_key.get_secret_value()

    def _crashing_runner(**_kwargs: Any) -> DiscoveryBrief:
        raise RuntimeError(
            f"Traceback (most recent call last): File '/app/secret.py' "
            f"gem={gem} tav={tav} disc={disc}"
        )

    app = create_app(settings=settings, pipeline_runner=_crashing_runner)

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            created = await client.post(
                "/discover",
                headers=_auth_headers(settings),
                json={"preset": "dislocated_quality"},
            )
            assert created.status_code == 202
            run_id = DiscoverResponse.model_validate(created.json()).run_id

            stream = await client.get(f"/stream/{run_id}", headers=_auth_headers(settings))
            assert stream.status_code == 200
            frames = _parse_sse(stream.text)
            assert len(frames) == 1
            assert frames[0]["event"] == "error"
            ev = PipelineEvent.model_validate_json(frames[0]["data"])
            assert ev.message is not None
            assert gem not in ev.message
            assert tav not in ev.message
            assert disc not in ev.message
            assert "Traceback" not in ev.message
            assert "[REDACTED]" in ev.message

    asyncio.run(_run())
