"""Loopback FastAPI server. Public Pages never requires this process."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .chaos.metrics import BenchConfig
from .config import Settings
from .kernel.journal import QUIESCENT, Doc, encode
from .kernel.store import EventStore, MissingRun
from .models import Contract, FaultRates, ForkRequest, Policy, RunSpec
from .supervisor import Conflict, Supervisor
from .telemetry import chrome_trace, derive_spans
from .workflows import SCENARIOS, scenario

LOOPBACK = r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?"


class Launch(Contract):
    scenario: str = "gateway"
    seed: int = Field(default=42, ge=0, le=2147483647)
    policy: Policy = "importance"
    budget: int = Field(default=256, ge=32, le=32768)
    inject_demo: bool = True
    rates: FaultRates = FaultRates()


class BenchLaunch(Contract):
    tasks: int = Field(default=100, ge=1, le=200)
    concurrency: int = Field(default=24, ge=1, le=128)
    seed: int = Field(default=20261228, ge=0, le=2147480000)
    rates: FaultRates = BenchConfig().rates


def bundle(store: EventStore, run_id: str) -> Doc:
    run = store.get(run_id)
    events = store.events(run_id, limit=-1)
    return {**run, "events": events, "spans": derive_spans(run, events)}


async def stream_events(
    request: Request, store: EventStore, run_id: str, after: int
) -> AsyncIterator[str]:
    """Reconnect from the last acknowledged global sequence number."""
    heartbeat = time.monotonic()
    while not await request.is_disconnected():
        batch = store.events(run_id, after=after, limit=128)
        for event in batch:
            after = event["seq_id"]
            yield f"id: {after}\ndata: {encode(event)}\n\n"
        if len(batch) == 128:
            continue
        run = store.get(run_id)
        if run["status"] in QUIESCENT and run["head_seq"] <= after:
            yield f"event: end\ndata: {encode({'status': run['status']})}\n\n"
            return
        if time.monotonic() - heartbeat > 10:
            yield ": keepalive\n\n"
            heartbeat = time.monotonic()
        await asyncio.sleep(0.08)


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        cfg = settings or Settings.load()
        with EventStore(cfg.db, full_sync=cfg.full_sync) as store:
            supervisor = Supervisor(cfg.build_runtime(store))
            application.state.supervisor = supervisor
            for rid in store.pending():
                supervisor.start(rid)
            try:
                yield
            finally:
                await supervisor.shutdown()

    api = FastAPI(title="AgentKernel-OS", version="1.0", lifespan=lifespan)
    api.add_middleware(
        CORSMiddleware,
        allow_origin_regex=LOOPBACK,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Last-Event-ID"],
    )
    api.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver", "[::1]"]
    )

    @api.middleware("http")
    async def local_writes(request: Request, call_next):
        origin = request.headers.get("origin")
        if request.method == "POST" and origin and not re.fullmatch(LOOPBACK, origin):
            return JSONResponse({"detail": "only loopback clients may start work"}, 403)
        return await call_next(request)

    @api.exception_handler(MissingRun)
    async def missing(request: Request, error: MissingRun):
        return JSONResponse({"detail": "unknown run"}, 404)

    @api.exception_handler(Conflict)
    async def conflict(request: Request, error: Conflict):
        return JSONResponse({"detail": str(error)}, 409)

    def manager() -> Supervisor:
        return api.state.supervisor

    @api.get("/api/health")
    async def health():
        return {"service": "AgentKernel-OS", "status": "ok", "version": api.version}

    @api.get("/api/runtime")
    async def runtime():
        service = manager()
        return {
            **service.runtime.snapshot(),
            "scenarios": SCENARIOS,
            "sample": service.fleet.sample(service.runtime),
            "log": list(service.fleet.log),
        }

    @api.get("/api/runs")
    async def runs(limit: Annotated[int, Query(ge=1, le=200)] = 50):
        return manager().store.recent(limit)

    @api.post("/api/runs", status_code=202)
    async def launch(options: Launch | RunSpec):
        if isinstance(options, Launch):
            if options.scenario not in SCENARIOS:
                raise HTTPException(422, "unknown scenario")
            spec = scenario(
                **{"name": options.scenario, **options.model_dump(exclude={"scenario", "rates"})}
            )
            spec = spec.model_copy(update={"rates": options.rates})
        else:
            spec = options
        if spec.side_effects:
            raise HTTPException(422, "write-capable tools require a trusted programmatic adapter")
        service = manager()
        return service.start(service.store.create(spec))

    @api.get("/api/runs/{run_id}")
    async def inspect_run(run_id: str):
        return bundle(manager().store, run_id)

    @api.get("/api/runs/{run_id}/verify")
    async def verify(run_id: str):
        store = manager().store
        state = store.replay(run_id)
        return {"verified": True, "state": state, "head_hash": store.get(run_id)["head_hash"]}

    @api.get("/api/runs/{run_id}/trace.json")
    async def trace(run_id: str):
        store = manager().store
        return chrome_trace(store.get(run_id), store.events(run_id, limit=-1))

    @api.get("/api/runs/{run_id}/events")
    async def events(
        request: Request,
        run_id: str,
        after: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
        last_event_id: Annotated[int | None, Header(ge=0, le=2**63 - 1)] = None,
    ):
        store = manager().store
        store.get(run_id)
        return StreamingResponse(
            stream_events(request, store, run_id, max(after, last_event_id or 0)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @api.post("/api/runs/{run_id}/fork", status_code=202)
    async def fork(run_id: str, changes: ForkRequest):
        service = manager()
        try:
            branch = service.store.fork(run_id, changes)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return service.start(branch)

    @api.post("/api/runs/{run_id}/cancel")
    async def cancel(run_id: str):
        return await manager().cancel(run_id)

    @api.post("/api/benchmarks", status_code=202)
    async def start_benchmark(request: BenchLaunch):
        return manager().benchmark(BenchConfig.model_validate(request.model_dump()))

    @api.get("/api/benchmarks/{benchmark_id}")
    async def benchmark_status(benchmark_id: str):
        if benchmark_id not in manager().benchmarks:
            raise HTTPException(404, "unknown benchmark")
        return manager().benchmarks[benchmark_id]

    return api


app = create_app()
