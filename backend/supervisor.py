"""Own asyncio tasks for the lifetime of the local server."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from uuid import uuid4

from .chaos.experiment import run_experiment, without_trials
from .chaos.metrics import BenchConfig
from .fleet import Fleet
from .kernel.durable import Runtime
from .kernel.intent_log import StaleFence
from .kernel.journal import FINAL, QUIESCENT, Doc
from .kernel.outbox import terminate
from .kernel.store import EventStore

logger = logging.getLogger(__name__)


class Conflict(RuntimeError):
    pass


class Supervisor:
    """One dispatcher owns the WAL. Shutdown differs from an explicit user cancel."""

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.store: EventStore = runtime.store
        self.fleet = Fleet()
        self.tasks: dict[str, asyncio.Task] = {}
        self.benchmarks: dict[str, Doc] = {}
        self._bench_task: asyncio.Task | None = None

    def start(self, run_id: str) -> Doc:
        if run_id in self.tasks:
            raise Conflict("run already active")
        task = asyncio.create_task(self._execute(run_id), name=f"run:{run_id}")
        self.tasks[run_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(run_id, None))
        return {"run_id": run_id, "status": self.store.get(run_id)["status"]}

    async def _execute(self, run_id: str) -> None:
        try:
            await self.runtime.execute(run_id)
        except StaleFence:
            # A newer dispatcher owns the run, including all terminal transitions.
            return
        except Exception as error:
            # Do not place provider error bodies or environment values in events.
            logger.error("Run %s stopped (%s)", run_id, type(error).__name__)
            run = self.store.get(run_id)
            # A fenced runtime finalizes only while holding the originating lease.
            if not run["state"].get("side_effects") and run["status"] not in QUIESCENT:
                with self.store.edit(run_id) as tx:
                    if tx.state["status"] not in QUIESCENT:
                        terminate(tx, "run.failed", reason="internal_error")

    async def cancel(self, run_id: str) -> Doc:
        task = self.tasks.get(run_id)
        # For a marked run, persist the stop and revoke outstanding senders
        # before any await. A process exit during child drain cannot undo it.
        marked = bool(self.store.get(run_id)["state"].get("side_effects"))
        if marked:
            # A separate supervisor may cancel without ever dispatching a tool.
            # Its own connection must sync this revocation as strictly as an intent.
            self.store.require_durable_writes()
            with self.store.edit(run_id) as tx:
                if tx.state["status"] not in FINAL:
                    terminate(tx, "run.cancelled", reason="user")
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if not marked:
            with self.store.edit(run_id) as tx:
                if tx.state["status"] not in QUIESCENT:
                    terminate(tx, "run.cancelled", reason="user")
        return {"run_id": run_id, "status": self.store.get(run_id)["status"]}

    async def shutdown(self) -> None:
        pending = list(self.tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if self._bench_task is not None:
            await self._bench_task
        await self.runtime.provider.aclose()

    def benchmark(self, config: BenchConfig) -> Doc:
        if self._bench_task is not None and not self._bench_task.done():
            raise Conflict("a benchmark is already running")
        if len(self.benchmarks) >= 16:
            self.benchmarks.pop(next(iter(self.benchmarks)))
        bid = uuid4().hex
        state: Doc = {
            "benchmark_id": bid,
            "status": "running",
            "phase": "naive",
            "done": 0,
            "total": config.tasks,
        }
        self.benchmarks[bid] = state
        self._bench_task = asyncio.create_task(self._benchmark(config, state))
        return dict(state)

    @staticmethod
    async def _benchmark(config: BenchConfig, state: Doc) -> None:
        # The stress engine gets its own event loop, SQLite file and simulator.
        loop = asyncio.get_running_loop()

        def progress(phase: str, done: int, total: int) -> None:
            loop.call_soon_threadsafe(state.update, {"phase": phase, "done": done, "total": total})

        def worker() -> Doc:
            return asyncio.run(run_experiment(config, progress=progress))

        try:
            result = await asyncio.to_thread(worker)
        except Exception as error:
            logger.error("Benchmark failed (%s)", type(error).__name__)
            state.update(status="failed", reason="benchmark_failed")
        else:
            state.update(status="completed", result=without_trials(result))
