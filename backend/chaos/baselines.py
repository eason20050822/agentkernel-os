"""Paired, strong-only baselines for the DAG benchmark."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from graphlib import TopologicalSorter
from itertools import count

from ..kernel.durable import WorkerKilled
from ..kernel.effects import Exhausted, RetryPolicy, elapsed, nano
from ..kernel.router import Router
from ..kernel.scheduler import Node, Scheduler
from ..kernel.tools import ToolError, Tools
from ..models import Fault, RunSpec, Step
from ..providers.base import Completion, ProviderError, Request
from ..providers.simulator import Simulator
from .injector import Injector, Phase
from .metrics import BenchConfig, Trial


class _Job:
    def __init__(
        self,
        index: int,
        spec: RunSpec,
        provider: Simulator,
        tools: Tools,
        prices: Router,
        retry: RetryPolicy,
    ):
        self.row = Trial(index)
        self.spec = spec
        self.provider, self.tools, self.prices, self.retry = provider, tools, prices, retry
        self.injector = Injector(spec.seed, spec.rates, spec.injections)
        self.steps = {step.key: step for step in spec.steps}
        self.nodes = [Node(s.key, s.deps, s.priority) for s in spec.steps]
        self.ancestors: dict[str, set[str]] = {}
        for key in TopologicalSorter({s.key: s.deps for s in spec.steps}).static_order():
            deps = self.steps[key].deps
            self.ancestors[key] = set(deps).union(*(self.ancestors[d] for d in deps))

        self.outputs: dict[str, str] = {}
        # Only benchmark instrumentation survives a worker loss. Nothing here
        # can supply a previous answer or skip an operation on the next run.
        self.draws: Counter[tuple[str, Phase]] = Counter()
        self.finished_tools: set[str] = set()
        self.finished_llm: set[str] = set()

    def _draw(self, key: str, phase: Phase) -> Fault | None:
        self.draws[key, phase] += 1
        return self.injector.at(key, phase, self.draws[key, phase])

    async def _backoff(self, attempt: int, kind: str, *, retryable: bool = True) -> None:
        self.row.fault(kind)
        if not retryable or attempt >= self.retry.attempts:
            raise Exhausted(kind)
        await asyncio.sleep(self.retry.delay(attempt) / 1000)

    async def _tool(self, step: Step) -> str:
        if step.tool is None:
            return ""
        inputs = {key: self.outputs[key] for key in step.deps}
        for attempt in count(1):
            self.row.tool_calls += 1
            try:
                result = await self.tools.execute(
                    step,
                    inputs,
                    idempotency_key=f"{self.row.index}:{step.key}:tool",
                    crash=self._draw(step.key, "tool") == "tool_crash",
                )
            except ToolError:
                await self._backoff(attempt, "tool_crash")
            else:
                self.row.duplicate_tools += int(step.key in self.finished_tools)
                self.finished_tools.add(step.key)
                return result

    def _bill(self, source: Completion | ProviderError) -> None:
        self.row.input_tokens += source.input_tokens
        self.row.output_tokens += source.output_tokens
        price = nano(self.prices.baseline_cost(source.input_tokens, source.output_tokens))
        self.row.cost_nano += price
        self.row.baseline_nano += price

    async def _model(self, step: Step, context: str, tool_result: str) -> str:
        request = Request(
            step.prompt,
            context,
            step.agent,
            "strong",
            tool_result,
            f"{self.row.index}:{step.key}:llm",
        )
        for attempt in count(1):
            self.row.llm_calls += 1
            try:
                result = await self.provider.complete(request, fault=self._draw(step.key, "llm"))
            except ProviderError as exc:
                self._bill(exc)
                await self._backoff(attempt, exc.kind, retryable=exc.retryable)
            else:
                self._bill(result)
                self.row.duplicate_llm += int(step.key in self.finished_llm)
                self.finished_llm.add(step.key)
                return result.text

    async def _execute(self, node: Node) -> str:
        step = self.steps[node.key]
        context = "\n".join(
            [self.spec.system]
            + [f"[{k}] {self.outputs[k]}" for k in self.steps if k in self.ancestors[node.key]]
        )
        tool_result = await self._tool(step)
        output = await self._model(step, context, tool_result)
        if self._draw(node.key, "commit") == "worker_kill":
            self.row.fault("worker_kill")
            raise WorkerKilled(node.key)
        self.outputs[node.key] = output
        return output

    async def run(self, scheduler: Scheduler, started: float) -> Trial:
        while True:
            try:
                await scheduler.run(self.nodes, self._execute)
            except WorkerKilled:
                if self.row.recoveries >= self.retry.recoveries:
                    break
                self.row.recoveries += 1
                # Scheduler.run has drained this DAG's siblings before returning.
                self.outputs.clear()
                await asyncio.sleep(0)
            except Exhausted:
                break
            else:
                self.row.completed = True
                break
        self.row.latency_ms = elapsed(started)
        return self.row


async def run_baseline(config: BenchConfig, specs: list[RunSpec], *, retries: bool) -> list[Trial]:
    """Submit every job together, retaining input order and time spent in the queue."""
    scheduler = Scheduler(concurrency=config.concurrency, rate=100000, burst=config.concurrency)
    provider = Simulator(config.min_ms, config.max_ms, config.seed)
    tools = Tools(config.tool_ms)
    prices = Router()
    policy = RetryPolicy(
        attempts=config.attempts if retries else 1,
        recoveries=config.recoveries if retries else 0,
        base_ms=config.backoff_ms,
    )
    started = time.perf_counter()
    jobs = [_Job(i, spec, provider, tools, prices, policy) for i, spec in enumerate(specs)]
    try:
        return await asyncio.gather(*(job.run(scheduler, started) for job in jobs))
    finally:
        await provider.aclose()
