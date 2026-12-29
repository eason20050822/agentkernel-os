"""Cooperative scheduling for concurrent DAGs on one asyncio event loop."""

from __future__ import annotations

import asyncio
import heapq
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextvars import Context, copy_context
from dataclasses import dataclass
from functools import partial
from graphlib import TopologicalSorter
from itertools import count
from typing import Any, TypeVar

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class Node:
    """Higher priorities start first. Equal priorities keep their ready order."""

    key: str
    deps: tuple[str, ...] = ()
    priority: int = 0


Execute = Callable[[Node], Awaitable[Any]]


class TokenBucket:
    """Initially full bucket. Each acquisition consumes one token, in FIFO order."""

    def __init__(self, rate: float = 100, burst: int = 16) -> None:
        if isinstance(rate, bool) or not math.isfinite(rate) or rate <= 0:
            raise ValueError("rate must be positive and finite")
        if type(burst) is not int or burst < 1:
            raise ValueError("burst must be a positive integer")
        self.rate = rate
        self.burst = burst
        self._balance = float(burst)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    def _balance_at(self, now: float) -> float:
        return min(float(self.burst), self._balance + (now - self._updated) * self.rate)

    @property
    def tokens(self) -> float:
        return self._balance_at(time.monotonic())

    def _take_or_delay(self) -> float:
        """Atomically spend one token or return the seconds until it is available."""
        now = time.monotonic()
        balance = self._balance_at(now)
        if balance < 1:
            return (1 - balance) / self.rate
        self._balance = balance - 1
        self._updated = now
        return 0.0

    async def acquire(self) -> None:
        # asyncio.Lock queues waiters fairly. Only the head needs a timer, and
        # cancelling it passes the turn on without spending a future token.
        async with self._lock:
            while True:
                delay = self._take_or_delay()
                if not delay:
                    return
                await asyncio.sleep(delay)


class _Run:
    def __init__(
        self, nodes: list[Node], execute: Execute, completed: dict[str, Any] | None
    ) -> None:
        self.execute = execute
        self.results = dict(completed or {})
        self.nodes: dict[str, Node] = {}
        self.graph: TopologicalSorter[str] = TopologicalSorter()
        for node in nodes:
            if not isinstance(node.key, str) or not node.key:
                raise ValueError("node keys must be non-empty strings")
            if node.key in self.nodes:
                raise ValueError(f"duplicate node: {node.key!r}")
            if not isinstance(node.priority, int):
                raise ValueError(f"invalid priority for {node.key!r}")
            self.nodes[node.key] = node
            if node.key not in self.results:
                # Register all keys in input order before adding forward references.
                self.graph.add(node.key)
        for node in nodes:
            if node.key in self.results:
                continue
            deps = [key for key in node.deps if key not in self.results]
            for key in deps:
                if key not in self.nodes:
                    raise ValueError(f"unknown dependency {key!r} of {node.key!r}")
            self.graph.add(node.key, *deps)
        self.graph.prepare()  # Reject cycles before the first side effect.
        self.done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.running: set[asyncio.Task[Any]] = set()
        self.context = copy_context()

    async def invoke(self, node: Node) -> Any:
        if self.done.done():  # The caller may have cancelled before the first step.
            raise asyncio.CancelledError
        return await self.execute(node)


class Scheduler:
    """Share a concurrency limit, token bucket and ready queue across DAGs.

    Selection occurs when a slot and a token are both available. A new high
    priority node can pass waiting work, while running calls keep their slots.
    """

    def __init__(
        self,
        concurrency: int = 8,
        rate: float = 100,
        burst: int = 16,
        *,
        max_parked: int | None = None,
    ) -> None:
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("concurrency must be a positive integer")
        if max_parked is not None and (type(max_parked) is not int or max_parked < 0):
            raise ValueError("max_parked must be a nonnegative integer")
        self.concurrency = concurrency
        self.max_parked = 4 * concurrency if max_parked is None else max_parked
        self._workers: set[asyncio.Task[Any]] = set()
        self._parked: set[asyncio.Task[Any]] = set()
        self._resuming: OrderedDict[asyncio.Task[Any], asyncio.Future[None]] = OrderedDict()
        self._peak_parked = self._slot_yields = 0
        self._bucket = TokenBucket(rate, burst)
        self._ready: list[tuple[int, int, _Run, Node]] = []
        self._sequence = count()
        self._wake: asyncio.Handle | None = None
        self._runs = self._running = self._peak = 0
        self._started = self._completed = self._failed = self._cancelled = 0

    def snapshot(self) -> dict[str, int | float]:
        """Live gauges and cumulative counts for dispatched nodes, excluding replays."""
        return {
            "concurrency": self.concurrency,
            "rate": self._bucket.rate,
            "burst": self._bucket.burst,
            "tokens": self._bucket.tokens,
            "active_runs": self._runs,
            "ready": len(self._ready),
            "running": self._running,
            "peak_running": self._peak,
            "parked": len(self._parked),
            "max_parked": self.max_parked,
            "peak_parked": self._peak_parked,
            "slot_yields": self._slot_yields,
            "started": self._started,
            "completed": self._completed,
            "failed": self._failed,
            "cancelled": self._cancelled,
        }

    async def wait_shared(self, pending: asyncio.Future[_T]) -> _T:
        """Lend the slot only while another active worker owns this inference.

        A parked node has a live stack but may not touch tools, SQLite or the
        provider. It already paid its admission token. Even a failed producer
        must wake its waiters through the same bounded slot accounting.
        """
        task = asyncio.current_task()
        if (
            pending.done()
            or task is None
            or task not in self._workers
            or len(self._parked) >= self.max_parked
        ):
            return await asyncio.shield(pending)
        self._running -= 1
        self._parked.add(task)
        self._slot_yields += 1
        self._peak_parked = max(self._peak_parked, len(self._parked))
        self._schedule()
        try:
            value = await asyncio.shield(pending)
        except asyncio.CancelledError:
            # A cancelled waiter never runs the continuation. _finish() drains
            # it without releasing the slot a second time.
            raise
        except BaseException:
            await self._resume(task)
            raise
        await self._resume(task)
        return value

    async def _resume(self, task: asyncio.Task[Any]) -> None:
        gate = asyncio.get_running_loop().create_future()
        self._resuming[task] = gate
        self._schedule()
        await gate

    async def run(
        self, nodes: list[Node], execute: Execute, *, completed: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run the remaining graph, preserving a copy of supplied checkpoint values.

        Completed keys satisfy dependencies even if their nodes were omitted.
        On failure or cancellation, drain this run's children before propagating
        the original exception. Other runs continue independently.
        """
        run = _Run(nodes, execute, completed)
        if not run.graph.is_active():
            return run.results
        self._runs += 1
        try:
            self._enqueue(run)
            self._schedule()
            await run.done
            return run.results
        except BaseException:
            run.done.cancel()
            self._ready = [entry for entry in self._ready if entry[2] is not run]
            heapq.heapify(self._ready)
            if not self._ready and self._wake is not None:
                self._wake.cancel()
                self._wake = None
            for task in run.running:
                task.cancel()
            if run.running:
                drain = asyncio.gather(*run.running, return_exceptions=True)
                # Repeated cancellation must not interrupt asynchronous finalizers.
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError:
                        continue
            raise
        finally:
            self._runs -= 1

    def _enqueue(self, run: _Run) -> None:
        for key in run.graph.get_ready():
            node = run.nodes[key]
            heapq.heappush(self._ready, (-node.priority, next(self._sequence), run, node))

    def _schedule(self) -> None:
        # Finish admitted work in wake-up order before admitting new nodes.
        # This also works when the next bucket token is several seconds away.
        while self._resuming and self._running < self.concurrency:
            task, gate = self._resuming.popitem(last=False)
            if gate.done():
                continue
            self._parked.remove(task)
            self._running += 1
            self._peak = max(self._peak, self._running)
            gate.set_result(None)
        if self._ready and self._running < self.concurrency and self._wake is None:
            self._wake = asyncio.get_running_loop().call_soon(self._dispatch, context=Context())

    def _dispatch(self) -> None:
        self._wake = None
        while self._ready and self._running < self.concurrency:
            _, _, run, node = self._ready[0]
            if run.done.done():
                heapq.heappop(self._ready)
                continue
            # Sole consumer of this private bucket. One timer serves all DAGs.
            if delay := self._bucket._take_or_delay():
                self._wake = asyncio.get_running_loop().call_later(delay, self._dispatch)
                return
            heapq.heappop(self._ready)
            self._running += 1
            self._started += 1
            self._peak = max(self._peak, self._running)
            task = run.context.run(asyncio.create_task, run.invoke(node))
            self._workers.add(task)
            run.running.add(task)
            task.add_done_callback(partial(self._finish, run, node))

    def _finish(self, run: _Run, node: Node, task: asyncio.Task[Any]) -> None:
        self._workers.remove(task)
        if task in self._parked:
            self._parked.remove(task)
            self._resuming.pop(task, None)
        else:
            self._running -= 1
        run.running.remove(task)
        try:
            value = task.result()
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                self._cancelled += 1
                # On CPython 3.10 Task.result() wraps a provider cancellation
                # in a message-less CancelledError. Keep its original reason.
                if not error.args and isinstance(error.__context__, asyncio.CancelledError):
                    error = error.__context__
            else:
                self._failed += 1
            if not run.done.done():
                run.done.set_exception(error)
        else:
            self._completed += 1
            if not run.done.done():
                run.results[node.key] = value
                run.graph.done(node.key)
                self._enqueue(run)
                if not run.graph.is_active():
                    run.done.set_result(None)
        self._schedule()
