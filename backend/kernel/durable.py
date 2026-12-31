"""An asyncio durable DAG runner with explicit, durable effect boundaries.

Recovery skips completed DAG nodes. For the remaining nodes the input,
tool and model receipts are reused independently. A worker can die after
inference and before the step checkpoint without paying for inference twice.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from contextlib import nullcontext
from graphlib import TopologicalSorter

from ..chaos.injector import Injector
from ..models import ForkRequest, RunSpec, Step
from ..providers.base import Provider
from .cache import SemanticCache
from .effects import Effects, Exhausted, RetryPolicy, elapsed
from .intent_log import pending_effects
from .journal import QUIESCENT, Doc, IntegrityError
from .outbox import Outbox, ReviewRequired, WorkerKilled, suspend, terminate
from .router import Router
from .scheduler import Node, Scheduler
from .side_effects import Dispatch, SideEffectAdapter
from .store import EventStore
from .tools import Tools


class AlreadyRunning(RuntimeError):
    pass


class Execution:
    """Per-run topology and input preparation. Mutable progress lives in SQLite."""

    def __init__(self, run_id: str, spec: RunSpec, effects: Effects):
        self.run_id = run_id
        self.spec = spec
        self.effects = effects
        self.store = effects.store
        self.injector = Injector(spec.seed, spec.rates, spec.injections)
        self.steps = {s.key: s for s in spec.steps}
        self.nodes = [Node(s.key, s.deps, s.priority) for s in spec.steps]
        self.ancestors: dict[str, set[str]] = {}
        self.depth: dict[str, int] = {}
        for key in TopologicalSorter({s.key: s.deps for s in spec.steps}).static_order():
            deps = self.steps[key].deps
            self.ancestors[key] = set(deps).union(*(self.ancestors[d] for d in deps))
            self.depth[key] = 1 + max((self.depth[d] for d in deps), default=-1)

    def _prepare(self, step: Step) -> tuple[Doc, str, dict[str, str]]:
        with self.store.edit(self.run_id) as tx:
            steps = tx.state["steps"]
            info = steps.get(step.key, {})
            inputs = {
                key: tx.event(steps[key]["completed"])["payload"]["output"] for key in step.deps
            }
            if "start" in info:
                context = tx.event(info["start"])["payload"]["context"]
                tx.append(
                    "step.resumed",
                    step.key,
                    {
                        "reuse_tool": "tool" in info,
                        "reuse_llm": "llm" in info,
                    },
                )
                return info, context, inputs
            memory = tx.memory()
            # A concurrent sibling cannot become an undeclared data dependency.
            visible = [f"step.{key}" for key in self.steps if key in self.ancestors[step.key]]
            recalled = memory.recall(step.recall, allowed=set(visible)) if step.recall else []
            window = memory.window(step.recall, recalled[0] if recalled else None, order=visible)
            context = window.text
            transitions = memory.drain_events()
            if window.excerpt_key:
                transitions.append(
                    {"kind": "excerpt", "key": window.excerpt_key, "tokens": window.excerpt_tokens}
                )
            tx.append(
                "step.started",
                step.key,
                {
                    "agent": step.agent,
                    "label": step.label,
                    "deps": step.deps,
                    "priority": step.priority,
                    "context": context,
                    "recalled": [p.key for p in recalled],
                },
                memory=memory if step.recall else None,
            )
            for event in transitions:
                tx.append(f"memory.{event['kind']}", step.key, event)
            return tx.state["steps"][step.key], context, inputs

    async def execute_node(self, node: Node) -> str:
        start = time.perf_counter()
        step = self.steps[node.key]
        info, context, inputs = self._prepare(step)
        tool_result = await self.effects.tool(self.run_id, step, info, inputs, self.injector)
        receipt = await self.effects.model(
            self.run_id,
            step,
            info,
            self.spec,
            self.injector,
            context,
            tool_result,
            depth=max(0, self.depth[step.key] - 1),
        )
        attempt = info.get("commit_attempt", 0) + 1
        lost = self.injector.at(step.key, "commit", attempt) == "worker_kill"
        with self.store.edit(self.run_id) as tx:
            tx.append("commit.started", step.key, {"attempt": attempt})
            if lost:
                tx.append("worker.killed", step.key, {"attempt": attempt, "reason": "worker_kill"})
            else:
                memory = tx.memory()
                output = receipt["output"]
                memory.put(f"step.{step.key}", f"[{step.key}] {output}", importance=step.importance)
                for event in memory.drain_events():
                    tx.append(f"memory.{event['kind']}", step.key, event)
                tx.append(
                    "step.completed",
                    step.key,
                    {
                        "agent": step.agent,
                        "label": step.label,
                        "tier": receipt["tier"],
                        "output": output,
                        "cached": receipt["cached"],
                        "model": receipt["model"],
                        "tool_result": tool_result,
                    },
                    duration_ms=elapsed(start),
                    memory=memory,
                )
        if lost:
            raise WorkerKilled(step.key)
        return output


class Runtime:
    """One dispatcher per database; all its DAGs share scheduling and inference pools."""

    def __init__(
        self,
        store: EventStore,
        provider: Provider | None = None,
        *,
        scheduler: Scheduler | None = None,
        router: Router | None = None,
        cache: SemanticCache | None = None,
        tools: Tools | None = None,
        retry: RetryPolicy | None = None,
        side_effects: SideEffectAdapter | None = None,
        before_outbox_commit: Callable[[Dispatch], None] | None = None,
    ):
        if provider is None:
            from ..providers.simulator import Simulator

            provider = Simulator()
        self.store, self.provider = store, provider
        self.scheduler = scheduler or Scheduler()
        self.router = router or Router(cooldown=0.2)
        self.cache = cache or SemanticCache()
        self.tools = tools or Tools()
        self.retry = retry or RetryPolicy()
        self.outbox = (
            Outbox(store, side_effects, before_commit=before_outbox_commit)
            if side_effects is not None
            else None
        )
        self.effects = Effects(
            store,
            provider,
            self.tools,
            self.router,
            self.cache,
            self.retry,
            self.scheduler,
            self.outbox,
        )
        self._active: set[str] = set()

    def snapshot(self) -> Doc:
        return {
            "scheduler": self.scheduler.snapshot(),
            "circuits": self.router.snapshot(),
            "cache": self.cache.snapshot(),
            "provider": self.provider.version,
        }

    async def run(self, spec: RunSpec, *, run_id: str | None = None, recover: bool = True) -> str:
        if spec.side_effects and self.outbox is None:
            raise ValueError("side effects require an explicit adapter")
        run_id = self.store.create(spec, run_id=run_id)
        await self.execute(run_id, recover=recover)
        return run_id

    async def fork(self, parent_id: str, request: ForkRequest, *, run_id: str | None = None) -> str:
        branch_id = self.store.fork(parent_id, request, run_id=run_id)
        await self.execute(branch_id)
        return branch_id

    async def recover_pending(self) -> list[str]:
        ids = [rid for rid in self.store.pending() if rid not in self._active]
        await asyncio.gather(*(self.execute(rid) for rid in ids))
        return ids

    async def execute(self, run_id: str, *, recover: bool = True) -> Doc:
        if run_id in self._active:
            raise AlreadyRunning(run_id)
        self._active.add(run_id)
        try:
            await self._drive(run_id, recover=recover)
            return self.store.get(run_id)
        finally:
            self._active.remove(run_id)

    def _begin(self, run_id: str) -> tuple[dict[str, str], int | None] | None:
        run = self.store.get(run_id)
        if run["status"] in QUIESCENT:
            return None
        if run["status"] != "pending" or run["state"].get("owner_epoch"):
            self.store.replay(run_id)
        with self.store.edit(run_id) as tx:
            state = tx.state
            if state["status"] in QUIESCENT:
                return None
            if "terminal_failure" in state:
                seq = state["terminal_failure"]
                reason = tx.event(seq)["payload"]["reason"]
                terminate(tx, "run.failed", reason=reason, cause_seq=seq)
                return None
            if state["status"] != "pending" and state["recoveries"] >= self.retry.recoveries:
                terminate(tx, "run.failed", reason="recovery_limit")
                return None
            steps = state["steps"]
            completed = {
                k: tx.event(v["completed"])["payload"]["output"]
                for k, v in steps.items()
                if "completed" in v
            }
            if state["status"] == "pending":
                tx.append("run.started", payload={"inherited": len(completed)})
            else:
                receipts = [tx.event(v["llm"]) for v in steps.values() if "llm" in v]
                tx.append(
                    "run.recovered",
                    payload={
                        "completed": list(completed),
                        "reused_llm": len(receipts),
                        "reused_tools": sum("tool" in v for v in steps.values()),
                        "replay_tokens": sum(
                            r["input_tokens"] + r["output_tokens"] for r in receipts
                        ),
                    },
                )
            if state.get("side_effects"):
                unresolved = pending_effects(state)
                if unresolved and self.outbox is None:
                    suspend(tx, "missing_side_effect_adapter")
                    return None
                if any(r["policy"] == "non_idempotent" for r in unresolved.values()):
                    suspend(tx, "non_idempotent")
                    return None
                return completed, tx.state["owner_epoch"]
            return completed, None

    async def _drive(self, run_id: str, *, recover: bool) -> None:
        spec = RunSpec.model_validate(self.store.get(run_id)["spec"])
        if spec.side_effects:
            self.store.require_durable_writes()
        execution = Execution(run_id, spec, self.effects)
        while (claim := self._begin(run_id)) is not None:
            completed, epoch = claim
            with self.store.owned(run_id, epoch) if epoch else nullcontext():
                try:
                    await self.scheduler.run(
                        execution.nodes, execution.execute_node, completed=completed
                    )
                except WorkerKilled as lost:
                    with self.store.edit(run_id) as tx:
                        tx.append(
                            "run.crashed", payload={"step": str(lost), "reason": "worker_kill"}
                        )
                    if not recover:
                        raise
                    await asyncio.sleep(0)
                except ReviewRequired as error:
                    with self.store.edit(run_id) as tx:
                        suspend(tx, str(error))
                    return
                except Exhausted as failed:
                    with self.store.edit(run_id) as tx:
                        terminate(tx, "run.failed", reason=str(failed))
                    return
                except (IntegrityError, sqlite3.Error):
                    # Never append a guessed outcome to a damaged or superseded log.
                    raise
                except Exception:
                    if epoch is not None:
                        # Keep the owner check active even on unexpected failures.
                        with self.store.edit(run_id) as tx:
                            terminate(tx, "run.failed", reason="internal_error")
                    raise
                else:
                    with self.store.edit(run_id) as tx:
                        steps = tx.state["steps"]
                        if any("completed" not in steps.get(s.key, {}) for s in spec.steps):
                            raise IntegrityError("DAG finished with uncommitted steps")
                        tx.append("run.completed", payload={"steps": len(spec.steps)})
                    return
