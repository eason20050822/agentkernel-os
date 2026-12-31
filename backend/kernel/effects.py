"""Effect boundary. Each successful external operation has one durable receipt."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from functools import partial

from ..chaos.injector import Injector
from ..models import RunSpec, Step
from ..providers.base import Completion, Provider, ProviderError, Request
from .cache import SemanticCache
from .journal import Doc, digest
from .outbox import Outbox
from .router import Decision, NoRouteAvailable, Router
from .scheduler import Scheduler
from .store import EventStore
from .tools import ToolError, Tools


class Exhausted(RuntimeError):
    """A permanent provider failure or a bounded retry budget was exhausted."""


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 4
    recoveries: int = 4
    base_ms: float = 40
    cap_ms: float = 1000

    def __post_init__(self) -> None:
        if type(self.attempts) is not int or not 1 <= self.attempts <= 32:
            raise ValueError("attempts must be between 1 and 32")
        if type(self.recoveries) is not int or not 0 <= self.recoveries <= 32:
            raise ValueError("recoveries must be between 0 and 32")
        if not 0 <= self.base_ms <= self.cap_ms or not math.isfinite(self.cap_ms):
            raise ValueError("invalid backoff")

    def delay(self, attempt: int) -> float:
        return min(self.cap_ms, self.base_ms * 2 ** (attempt - 1))


def elapsed(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def nano(usd: float) -> int:
    return round(usd * 1_000_000_000)


class Effects:
    """Shared model, circuit and cache pool for all DAGs owned by a Runtime."""

    def __init__(
        self,
        store: EventStore,
        provider: Provider,
        tools: Tools,
        router: Router,
        cache: SemanticCache,
        retry: RetryPolicy,
        scheduler: Scheduler,
        outbox: Outbox | None = None,
    ):
        self.store, self.provider = store, provider
        self.tools, self.router, self.cache, self.retry = tools, router, cache, retry
        self.scheduler = scheduler
        self.outbox = outbox

    async def _backoff(self, run_id: str, step: Step, phase: str, attempt: int, kind: str) -> None:
        if attempt >= self.retry.attempts:
            raise Exhausted(kind)
        delay = self.retry.delay(attempt)
        with self.store.edit(run_id) as tx:
            tx.append(
                "retry.scheduled",
                step.key,
                {"phase": phase, "attempt": attempt, "reason": kind, "delay_ms": delay},
            )
        await asyncio.sleep(delay / 1000)

    async def tool(
        self, run_id: str, step: Step, info: Doc, inputs: dict[str, str], injector: Injector
    ) -> str:
        if step.tool is None:
            return ""
        if "tool" in info:
            return self.store.event(run_id, info["tool"])["payload"]["output"]
        if step.side_effect:
            if self.outbox is None:
                raise Exhausted("missing_side_effect_adapter")
            return await self.outbox.deliver(
                run_id,
                step,
                inputs,
                attempts=self.retry.attempts,
                delay=self.retry.delay,
                inject_failure=lambda n: (
                    injector.at(step.key, "tool", info.get("tool_attempt", 0) + n) == "tool_crash"
                ),
            )
        effect_key = f"{run_id}:{step.key}:tool"
        for attempt in range(info.get("tool_attempt", 0) + 1, self.retry.attempts + 1):
            with self.store.edit(run_id) as tx:
                tx.append(
                    "tool.started",
                    step.key,
                    {
                        "attempt": attempt,
                        "tool": step.tool,
                        "effect_key": effect_key,
                    },
                )
            started = time.perf_counter()
            try:
                result = await self.tools.execute(
                    step,
                    inputs,
                    idempotency_key=effect_key,
                    crash=injector.at(step.key, "tool", attempt) == "tool_crash",
                )
            except ToolError:
                with self.store.edit(run_id) as tx:
                    tx.append(
                        "tool.failed",
                        step.key,
                        {"reason": "tool_crash", "attempt": attempt},
                        duration_ms=elapsed(started),
                    )
                await self._backoff(run_id, step, "tool", attempt, "tool_crash")
            else:
                with self.store.edit(run_id) as tx:
                    tx.append(
                        "tool.completed",
                        step.key,
                        {
                            "tool": step.tool,
                            "attempt": attempt,
                            "effect_key": effect_key,
                            "output": result,
                            "overridden": step.tool_result is not None,
                        },
                        duration_ms=elapsed(started),
                    )
                return result
        raise Exhausted("tool_attempt_limit")

    async def _route(self, run_id: str, step: Step, depth: int) -> Decision:
        for n in range(1, self.retry.attempts + 1):
            try:
                return self.router.choose(
                    step.prompt, depth=depth, tools=int(step.tool is not None), override=step.tier
                )
            except NoRouteAvailable:
                with self.store.edit(run_id) as tx:
                    tx.append("circuit.open", step.key, {"attempt": n})
                await self._backoff(run_id, step, "route", n, "circuit_open")
        raise Exhausted("circuit_open")

    def _usage(self, tier: str, source: Completion | ProviderError, cached: bool) -> dict[str, int]:
        before, after = source.input_tokens, source.output_tokens
        return {
            "input_tokens": 0 if cached else before,
            "output_tokens": 0 if cached else after,
            "cost_nano": 0 if cached else nano(self.router.cost(tier, before, after)),
            "baseline_nano": nano(self.router.baseline_cost(before, after)),
            "saved_tokens": before + after if cached else 0,
        }

    def _mark_wait(self, run_id: str, step: str, tier: str, attempt: int) -> None:
        with self.store.edit(run_id) as tx:
            tx.append("cache.wait", step, {"tier": tier, "attempt": attempt})

    async def model(
        self,
        run_id: str,
        step: Step,
        info: Doc,
        spec: RunSpec,
        injector: Injector,
        context: str,
        tool_result: str,
        depth: int,
    ) -> Doc:
        if "llm" in info:
            return self.store.event(run_id, info["llm"])["payload"]
        effect_key = f"{run_id}:{step.key}:llm"
        for attempt in range(info.get("llm_attempt", 0) + 1, self.retry.attempts + 1):
            route = await self._route(run_id, step, depth)
            metadata = {
                "attempt": attempt,
                "tier": route.tier,
                "score": route.score,
                "reason": route.reason,
                "effect_key": effect_key,
            }
            request = Request(step.prompt, context, step.agent, route.tier, tool_result, effect_key)
            # Soft prompt matching is legal only with identical context, tools,
            # model pool, role and tenant. Forced model faults bypass old answers.
            version = digest([self.provider.version, route.tier, step.agent, context, tool_result])
            forced = any(
                x.step == step.key
                and x.fault in {"timeout", "malformed_json", "bad_gateway", "rate_limit"}
                for x in spec.injections
            )
            start = time.perf_counter()
            try:
                async with self.cache.reserve(
                    step.prompt,
                    scope=spec.cache_scope,
                    version=version,
                    bypass=forced,
                    on_wait=partial(self._mark_wait, run_id, step.key, route.tier, attempt),
                    wait_shared=self.scheduler.wait_shared,
                ) as reservation:
                    hit = reservation.hit
                    if hit is None:
                        with self.store.edit(run_id) as tx:
                            tx.append("llm.started", step.key, metadata)
                        answer = await self.provider.complete(
                            request, fault=injector.at(step.key, "llm", attempt)
                        )
                    else:
                        answer = hit.value
                    receipt = {
                        **metadata,
                        "model": answer.model,
                        "output": answer.text,
                        "cached": bool(hit),
                        "similarity": hit.similarity if hit else None,
                        "coalesced": bool(hit and hit.coalesced),
                    }
                    # A hit has no external side effect. Its start, lookup and
                    # receipt can commit together with separate event sequence IDs.
                    with self.store.edit(run_id) as tx:
                        if hit:
                            tx.append("llm.started", step.key, metadata)
                            tx.append(
                                "cache.hit",
                                step.key,
                                {"similarity": hit.similarity, "coalesced": hit.coalesced},
                            )
                        tx.append(
                            "llm.completed",
                            step.key,
                            receipt,
                            duration_ms=elapsed(start),
                            **self._usage(route.tier, answer, bool(hit)),
                        )
                    if not hit:
                        reservation.publish(answer)
            except ProviderError as exc:
                self.router.failure(route)
                with self.store.edit(run_id) as tx:
                    tx.append(
                        "llm.failed",
                        step.key,
                        {**metadata, "reason": exc.kind, "retryable": exc.retryable},
                        duration_ms=elapsed(start),
                        **self._usage(route.tier, exc, False),
                    )
                if not exc.retryable:
                    raise Exhausted(exc.kind) from exc
                await self._backoff(run_id, step, "llm", attempt, exc.kind)
                continue
            except BaseException:
                self.router.release(route)
                raise
            if hit:
                # A locally reused result says nothing about upstream health.
                self.router.release(route)
                await asyncio.sleep(0)
            else:
                self.router.success(route)
            return receipt
        raise Exhausted("model_attempt_limit")
