"""FastAPI application with auth, rate limiting, and resumable SSE streaming."""

from __future__ import annotations

import asyncio
import hmac
import re
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from sse_starlette.sse import EventSourceResponse

from core import schemas as sc
from core.config import Settings, load_settings
from core.pipeline import run_pipeline

PipelineRunner = Callable[..., sc.DiscoveryBrief]
Clock = Callable[[], float]
_TRACE_FILE_RE = re.compile(r'File\s+["\'][^"\']+["\'](?:,\s*line\s+\d+)?', re.IGNORECASE)
_TRACEBACK_RE = re.compile(r"traceback(?:\s*\(most recent call last\):?)?", re.IGNORECASE)


def _sanitize_error(exc: Exception, settings: Settings) -> str:
    """Scrub configured secrets and traceback internals from client-facing errors."""
    msg = str(exc) or "Pipeline run failed"
    for sec in (settings.gemini_api_key, settings.tavily_api_key, settings.discovery_api_key):
        val = sec.get_secret_value()
        if val:
            msg = msg.replace(val, "[REDACTED]")
    msg = _TRACE_FILE_RE.sub("[internal]", _TRACEBACK_RE.sub("Internal error:", msg))
    return msg[:450].strip() or "Pipeline run failed"


class _PerIpRateLimiter:
    """In-memory per-IP token bucket rate limiter."""

    def __init__(self, rate_per_min: int, clock: Clock) -> None:
        self._cap = float(rate_per_min)
        self._rate = float(rate_per_min) / 60.0
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, client_ip: str) -> bool:
        now = self._clock()
        tokens, last = self._buckets.get(client_ip, (self._cap, now))
        tokens = min(self._cap, tokens + max(0.0, now - last) * self._rate)
        if tokens < 1.0:
            self._buckets[client_ip] = (tokens, now)
            return False
        self._buckets[client_ip] = (tokens - 1.0, now)
        if len(self._buckets) > 1024:
            self._buckets = {
                ip: p for ip, p in self._buckets.items() if p[0] < self._cap or (now - p[1]) <= 120
            }
        return True


@dataclass
class _RunRecord:
    run_id: str
    preset: sc.PresetId
    context: str
    created_at: float
    events: deque[tuple[int, sc.PipelineEvent]]
    status: sc.RunStatus = "queued"
    finished_at: float | None = None
    next_event_id: int = 1
    done: bool = False
    waiters: set[asyncio.Event] = field(default_factory=set)

    def to_response(self) -> sc.DiscoverResponse:
        return sc.DiscoverResponse(run_id=self.run_id, preset=self.preset, status=self.status)


class _RunStore:
    """Bounded in-memory store for SSE event replay, idempotency, and TTL eviction."""

    def __init__(self, ttl_seconds: float, max_events: int, clock: Clock) -> None:
        self._ttl, self._max_events, self._clock = ttl_seconds, max_events, clock
        self.runs: dict[str, _RunRecord] = {}
        self._idem: dict[str, tuple[str, sc.PresetId, str, float]] = {}

    def evict_expired(self) -> None:
        now = self._clock()
        self.runs = {
            rid: r for rid, r in self.runs.items()
            if (now - (r.finished_at if r.finished_at is not None else r.created_at)) < self._ttl
        }
        self._idem = {
            k: v for k, v in self._idem.items() if v[0] in self.runs and (now - v[3]) < self._ttl
        }

    def get_idempotent(self, key: str, req: sc.DiscoverRequest) -> _RunRecord | None:
        if (entry := self._idem.get(key)) is None:
            return None
        if entry[1] != req.preset or entry[2] != req.context:
            raise HTTPException(status.HTTP_409_CONFLICT, "Idempotency-Key payload mismatch")
        return self.runs.get(entry[0])

    def create_run(self, req: sc.DiscoverRequest, idem_key: str | None) -> _RunRecord:
        now, rid = self._clock(), uuid.uuid4().hex
        rec = _RunRecord(rid, req.preset, req.context, now, deque(maxlen=self._max_events))
        self.runs[rid] = rec
        if idem_key:
            self._idem[idem_key] = (rid, req.preset, req.context, now)
        return rec

    def append_event(self, record: _RunRecord, event: sc.PipelineEvent) -> None:
        ev_id = record.next_event_id
        record.next_event_id += 1
        record.events.append((ev_id, event))
        if event.event in ("result", "error"):
            record.done, record.finished_at = True, self._clock()
            record.status = "completed" if event.event == "result" else "failed"
        for waiter in list(record.waiters):
            waiter.set()


def _parse_last_event_id(raw: str | None) -> int:
    val = (raw or "").strip()
    if not val:
        return 0
    if val.isascii() and val.isdigit():
        return int(val)
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Last-Event-ID")


async def _execute_run(
    record: _RunRecord, store: _RunStore, runner: PipelineRunner,
    cfg: Settings, loop: asyncio.AbstractEventLoop,
) -> None:
    """Run the synchronous pipeline off the event loop and publish sanitized outcomes."""
    record.status = "running"
    try:
        brief = await asyncio.to_thread(
            runner,
            run_id=record.run_id, preset_id=record.preset, settings=cfg, context=record.context,
            on_event=lambda ev: loop.call_soon_threadsafe(store.append_event, record, ev),
        )
        if not record.done:
            ev = sc.PipelineEvent(event="result", run_id=record.run_id, stage=3, brief=brief)
            store.append_event(record, ev)
    except Exception as exc:
        if not record.done:
            msg = _sanitize_error(exc, cfg)
            ev = sc.PipelineEvent(event="error", run_id=record.run_id, stage=1, message=msg)
            store.append_event(record, ev)


async def _stream_events(
    record: _RunRecord, cursor: int, ping_interval_seconds: float
) -> AsyncIterator[dict[str, str]]:
    """Yield buffered and live SSE events with Last-Event-ID replay and heartbeats."""
    wake = asyncio.Event()
    record.waiters.add(wake)
    try:
        while True:
            wake.clear()
            for ev_id, ev in [item for item in record.events if item[0] > cursor]:
                cursor = ev_id
                yield {"id": str(ev_id), "event": ev.event, "data": ev.model_dump_json()}
            if record.done:
                break
            try:
                await asyncio.wait_for(wake.wait(), timeout=ping_interval_seconds)
            except TimeoutError:
                ping = sc.PipelineEvent(event="ping", run_id=record.run_id)
                yield {"event": "ping", "data": ping.model_dump_json()}
    finally:
        record.waiters.discard(wake)


def create_app(
    settings: Settings | None = None, *, pipeline_runner: PipelineRunner | None = None,
    run_ttl_seconds: float = 300.0, ping_interval_seconds: float = 15.0,
    max_events_per_run: int = 256, rate_limit_per_min: int = 5, clock: Clock | None = None,
) -> FastAPI:
    """Create a configured FastAPI DiscoveryLens app with isolated per-app state."""
    cfg = settings or load_settings()
    runner, clk = pipeline_runner or run_pipeline, clock or time.monotonic
    store = _RunStore(ttl_seconds=run_ttl_seconds, max_events=max_events_per_run, clock=clk)
    limiter = _PerIpRateLimiter(rate_per_min=rate_limit_per_min, clock=clk)
    tasks: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async def _cleanup() -> None:
            while True:
                await asyncio.sleep(max(0.5, min(run_ttl_seconds, 30.0)))
                store.evict_expired()

        cleaner = asyncio.create_task(_cleanup())
        try:
            yield
        finally:
            cleaner.cancel()
            for task in list(tasks):
                task.cancel()

    app = FastAPI(title="DiscoveryLens Core", version="0.1.0", lifespan=_lifespan)

    def _require_key(x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None) -> None:
        expected = cfg.discovery_api_key.get_secret_value()
        if x_api_key is None or not hmac.compare_digest(x_api_key, expected):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")

    @app.get("/health", response_model=sc.HealthResponse)
    async def health() -> sc.HealthResponse:
        return sc.HealthResponse()

    @app.post("/discover", response_model=sc.DiscoverResponse, status_code=202,
              dependencies=[Depends(_require_key)])
    async def discover(
        payload: sc.DiscoverRequest, request: Request,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> sc.DiscoverResponse:
        store.evict_expired()
        idem_key = idempotency_key.strip() if idempotency_key else None
        if idem_key and (existing := store.get_idempotent(idem_key, payload)) is not None:
            return existing.to_response()
        if not limiter.allow(request.client.host if request.client else "unknown"):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Rate limit exceeded")
        record = store.create_run(payload, idem_key)
        task = asyncio.create_task(
            _execute_run(record, store, runner, cfg, asyncio.get_running_loop())
        )
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return record.to_response()

    @app.get("/stream/{run_id}", dependencies=[Depends(_require_key)])
    async def stream(
        run_id: str, last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    ) -> EventSourceResponse:
        store.evict_expired()
        if (record := store.runs.get(run_id)) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
        cursor = _parse_last_event_id(last_event_id)
        return EventSourceResponse(_stream_events(record, cursor, ping_interval_seconds), ping=3600)

    return app
