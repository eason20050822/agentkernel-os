"""Paired 100-order cohorts. Every arm talks to a separate physical SQLite ledger."""

from __future__ import annotations

import asyncio
import json
import random
import time
from contextlib import ExitStack
from dataclasses import asdict
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory

from ..kernel.durable import Runtime, WorkerKilled
from ..kernel.effects import RetryPolicy
from ..kernel.intent_log import INTENT_EVENTS, StaleFence
from ..kernel.journal import IntegrityError
from ..kernel.router import Router
from ..kernel.scheduler import Scheduler
from ..kernel.store import EventStore
from ..models import RunSpec, SideEffect, Step
from ..providers.simulator import Simulator
from .baselines import _Job
from .ledger import Ledger, Order
from .windows import (
    AFTER,
    ARMS,
    CLEAN,
    NO_SEND,
    WINDOWS,
    ZOMBIE,
    Arm,
    Case,
    Gateway,
    UnfencedTools,
    Window,
)

TASKS = 100
SLOTS = 8
ORDERS = tuple(permutations(ARMS))
QUERY_ONLY = "QUERY_ONLY"
COHORTS = (*WINDOWS, QUERY_ONLY, NO_SEND)
FIRST_SEED = 20270101
REPEATS = 72


def seeds(n: int = REPEATS) -> list[int]:
    """One reproducible permutation, independent of measured outcomes."""
    rng = random.Random(FIRST_SEED)
    return sorted(range(FIRST_SEED, FIRST_SEED + n), key=lambda _: rng.random())


def cases(seed: int, window: str, size: int = TASKS) -> list[Case]:
    """Independent of arm and scheduling order. Every pair shares its exact inputs."""
    if window not in COHORTS:
        raise ValueError("unknown window")
    rng = random.Random(seed)
    workload = []
    for index in range(size):
        draw = rng.random()
        policy: SideEffect = "queryable"
        stall = None
        if window == ZOMBIE:
            # Both races require a cooperating receiver. Keep the two schedules balanced.
            stall = "request" if index % 2 == 0 else "receipt"
        elif window == QUERY_ONLY:
            policy = "queryable"
        elif window == NO_SEND:
            policy = "non_idempotent"
        elif draw < 0.25:
            policy = "idempotent"
        elif draw >= 0.75:
            policy = "non_idempotent"
        cents = 100 + int(9000 * rng.random())
        latency = 1000 + int(4000 * rng.random())
        workload.append(
            Case(index, policy, cents, latency, AFTER if window == QUERY_ONLY else window, stall)
        )
    return workload


def schedule(seed: int) -> list[tuple[str, tuple[Arm, ...]]]:
    """Counterbalance all six arm orders and rotate cohort positions."""
    block, within = divmod(seed - FIRST_SEED, len(ORDERS))
    start = block % len(COHORTS)
    rotation = COHORTS[start:] + COHORTS[:start]
    return [(w, ORDERS[(within + COHORTS.index(w)) % len(ORDERS)]) for w in rotation]


def workflow(case: Case, arm: Arm) -> RunSpec:
    marked = arm == "v3"
    return RunSpec(
        title="沙箱支付",
        cache_scope=f"lab-{case.index}",
        steps=(
            Step(
                key="pay",
                agent="cashier",
                label="扣账",
                prompt="读取沙箱回执",
                tier="strong",
                tool="payment" if marked else "read",
                side_effect=case.policy if marked else None,
                evidence=f"cents={case.cents}",
            ),
            Step(
                key="notify",
                agent="clerk",
                label="通知草稿",
                deps=("pay",),
                prompt="写入对账摘要",
                tier="strong",
            ),
        ),
    )


class Worker:
    """One dispatcher/connection per generation. Real baseline job and Runtime paths."""

    def __init__(
        self,
        root: Path,
        stack: ExitStack,
        arm: Arm,
        generation: int,
        ledger: Ledger,
        windows: dict[str, Window],
        slots: int,
        seed: int,
    ):
        self.arm = arm
        self.generation = generation
        self.scheduler = Scheduler(concurrency=slots, rate=100000, burst=slots)
        self.tools = UnfencedTools(ledger, windows, generation)
        self.model = Simulator(0, 0, seed)
        self.router = Router()
        if arm != "standard":
            self.store = stack.enter_context(EventStore(root / "runtime.db", full_sync=True))
            gateway = Gateway(ledger, windows, generation)
            self.runtime = Runtime(
                self.store,
                self.model,
                scheduler=self.scheduler,
                router=self.router,
                tools=self.tools,
                side_effects=gateway if arm == "v3" else None,
                before_outbox_commit=gateway.before_commit if arm == "v3" else None,
            )

    async def run(self, case: Case, spec: RunSpec) -> str:
        if self.arm == "standard":
            # External controller launches the replacement, exactly once, on the same tape.
            job = _Job(
                case.index, spec, self.model, self.tools, self.router, RetryPolicy(recoveries=0)
            )
            trial = await job.run(self.scheduler, time.perf_counter())
            if not trial.completed and not (
                self.generation == 1
                and self.tools.windows[case.key].marks[-1:]
                in (["before_commit"], ["lost_after_debit"], ["lost_before_send"])
            ):
                raise AssertionError("unexpected standard-retry failure")
            return "completed" if trial.completed else "lost"
        try:
            if self.generation == 1:
                await self.runtime.run(spec, run_id=case.run_id, recover=False)
            else:
                await self.runtime.execute(case.run_id, recover=False)
        except WorkerKilled:
            return "lost"
        except StaleFence:
            if case.window != ZOMBIE:
                raise
            return "fenced"
        except IntegrityError as exc:
            # v2 already rejects a late second *local* receipt on a completed run.
            if (
                self.arm != "v2"
                or case.window != ZOMBIE
                or str(exc) != "unexpected event during completed: tool.completed"
            ):
                raise
            return "terminal_conflict"
        return self.store.get(case.run_id)["status"]


async def _parked(task: asyncio.Task, gate: asyncio.Event) -> None:
    waiter = asyncio.create_task(gate.wait())
    try:
        await asyncio.wait([task, waiter], return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            raise RuntimeError(f"worker exited before reaching gate: {task.result()}")
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def race(window: Window, a: Worker, b: Worker, spec: RunSpec) -> list[str]:
    """Release an in-flight request after B commits, or A's receipt before B commits."""
    case = window.case
    primary = asyncio.create_task(a.run(case, spec))
    tasks = [primary]
    try:
        await _parked(primary, window.waiting[1])
        replacement = asyncio.create_task(b.run(case, spec))
        tasks.append(replacement)
        if case.stall == "request":
            await replacement
            window.release[1].set()
        else:
            await _parked(replacement, window.waiting[2])
            window.release[1].set()
            await primary
            window.release[2].set()
        return [await primary, await replacement]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def elapsed_us(start: int) -> int:
    return (time.perf_counter_ns() - start) // 1000


def local_record(store: EventStore, case: Case) -> dict:
    state = store.replay(case.run_id)
    log = store.events(case.run_id, limit=-1)
    events = []
    for event in log:
        kind, payload = event["kind"], event["payload"]
        if kind not in INTENT_EVENTS and kind not in {
            "tool.completed",
            "tool.started",
            "run.crashed",
            "run.recovered",
            "step.completed",
            "run.suspended",
            "run.completed",
        }:
            continue
        row = {"seq": event["seq_id"], "kind": kind}
        if kind == "step.completed":
            row["step"] = event["step"]
        if "fencing_token" in payload:
            row["token"] = payload["fencing_token"]
        if kind == "tool.completed":
            row.update(
                receipt=json.loads(payload["output"])["receipt"],
                source=payload.get("source", "legacy"),
                attempt=payload["attempt"],
            )
        events.append(row)
    return {
        "status": state["status"],
        "head": log[-1]["event_hash"],
        "events": events,
        "outbox": store.outbox(case.run_id),
    }


async def run_arm(
    seed: int, window: str, arm: Arm, *, size: int = TASKS, slots: int = SLOTS
) -> dict:
    if arm not in ARMS or slots < 1 or size < 1:
        raise ValueError("invalid arm, slots or size")
    workload = cases(seed, window, size)
    gates = {case.key: Window(case) for case in workload}
    specs = [workflow(case, arm) for case in workload]
    with TemporaryDirectory(prefix="ak-outbox-") as directory, ExitStack() as stack:
        root = Path(directory)
        ledger = stack.enter_context(Ledger(root / "upstream.db"))
        ledger.provision(Order(c.key, c.policy, c.cents, arm == "v3") for c in workload)
        a, b = [Worker(root, stack, arm, i, ledger, gates, slots, seed) for i in (1, 2)]
        semaphore = asyncio.Semaphore(slots)

        async def task(case: Case) -> dict:
            gate, spec = gates[case.key], specs[case.index]
            async with semaphore:
                start = time.perf_counter_ns()
                if window == ZOMBIE:
                    outcomes = await race(gate, a, b, spec)
                else:
                    outcomes = [await a.run(case, spec)]
                    if window != CLEAN:
                        outcomes.append(await b.run(case, spec))
                duration = elapsed_us(start)
                return {
                    **asdict(case),
                    "elapsed_us": duration,
                    "admit_us": (start - origin) // 1000,
                    "workers": outcomes,
                    "marks": gate.marks,
                }

        origin = time.perf_counter_ns()
        tasks = [asyncio.create_task(task(case)) for case in workload]
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=180)
            wall = elapsed_us(origin)
        finally:
            for pending in tasks:
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await a.model.aclose()
            await b.model.aclose()
        # Replays, consistency checks and export are outside all measured intervals.
        if arm != "standard":
            for case, row in zip(workload, results, strict=True):
                row["local"] = local_record(a.store, case)
        for db in [ledger.db] if arm == "standard" else [ledger.db, a.store.db]:
            if (
                db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                raise RuntimeError("damaged study database")
        return {
            "seed": seed,
            "window": window,
            "arm": arm,
            "slots": slots,
            "wall_us": wall,
            "trials": results,
            "ledger": ledger.snapshot(),
            "model_calls": a.model.calls + b.model.calls,
        }
