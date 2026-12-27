import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from backend.chaos import baselines
from backend.chaos.baselines import run_baseline
from backend.chaos.injector import Injector
from backend.chaos.metrics import BenchConfig
from backend.kernel.effects import nano
from backend.kernel.router import Router
from backend.models import FaultRates, Injection, RunSpec, Step
from backend.providers.simulator import Simulator
from backend.workflows import scenario


def config(**options):
    return BenchConfig(min_ms=0, max_ms=0, tool_ms=0, **{"backoff_ms": 0, **options})


def step(key, **options):
    return Step(key=key, agent="metrics", label=key, prompt=key, **options)


def job(*steps, **options):
    return RunSpec(title="baseline", steps=steps, **options)


@pytest.mark.parametrize("retries", [False, True])
async def test_identical_jobs_are_billed_independently_without_cache_or_paging(retries):
    spec = scenario(inject_demo=False)
    rows = await run_baseline(config(), [spec, spec], retries=retries)
    assert [r.index for r in rows] == [0, 1]
    for row in rows:
        assert row.completed and row.latency_ms > 0 and not row.faults
        assert row.llm_calls == len(spec.steps)
        assert row.tool_calls == sum(s.tool is not None for s in spec.steps)
        assert row.cache_lookups == row.cache_hits == row.page_requests == row.replay_tokens == 0
        assert row.duplicate_llm == row.duplicate_tools == 0
        expected = nano(Router().cost("strong", row.input_tokens, row.output_tokens))
        assert row.cost_nano == row.baseline_nano == rows[0].cost_nano == expected > 0


async def test_full_context_follows_spec_order_and_only_includes_ancestors(monkeypatch):
    requests, answers = {}, {}
    complete = Simulator.complete

    async def observe(self, request, *, fault):
        requests[request.prompt] = request
        result = await complete(self, request, fault=fault)
        answers[request.prompt] = result.text
        return result

    monkeypatch.setattr(Simulator, "complete", observe)
    spec = job(
        step("end", deps=("left", "right"), tool="aggregate"),
        step("left", deps=("root",), tier="fast"),
        step("root", tool="read", tool_result="观测值" * 50),
        step("right", deps=("root",), priority=5),
        step("unrelated", priority=10),
        system="指令",
        budget=32,
    )
    (row,) = await run_baseline(config(concurrency=1), [spec], retries=True)
    assert row.completed and list(requests) == ["unrelated", "root", "right", "left", "end"]
    assert all(r.tier == "strong" for r in requests.values())
    assert requests["root"].context == spec.system
    assert (
        requests["left"].context == requests["right"].context == f"指令\n[root] {answers['root']}"
    )
    assert requests["end"].context == "\n".join(
        ["指令"] + [f"[{k}] {answers[k]}" for k in ("left", "root", "right")]
    )
    assert requests["end"].tool_result == "\n".join(
        f"[{k}] {answers[k][:90]}" for k in ("left", "right")
    )


async def test_naive_uses_each_specs_seed_and_stops_at_first_error():
    rates = FaultRates(timeout=0.5)
    specs = [job(step("a"), step("b", deps=("a",)), rates=rates, seed=i) for i in range(20)]
    rows = await run_baseline(config(concurrency=3), specs, retries=False)
    assert [row.index for row in rows] == list(range(len(specs)))
    for row, spec in zip(rows, specs, strict=True):
        tape = Injector(spec.seed, rates)
        first = tape.at("a", "llm", 1)
        failed = first or tape.at("b", "llm", 1)
        assert row.llm_calls == (1 if first else 2)
        assert row.completed == (failed is None)
        assert row.faults == ({"timeout": 1} if failed else {})
        assert row.latency_ms > 0


async def test_invalid_answers_are_billed_even_on_failure_and_never_count_as_duplicates():
    clean = job(step("a", tool="read"))
    bad = job(*clean.steps, injections=[Injection(step="a", fault="malformed_json")])
    ok, failed = await run_baseline(config(), [clean, bad], retries=False)
    (recovered,) = await run_baseline(config(), [bad], retries=True)
    assert ok.completed and not failed.completed and recovered.completed
    assert failed.faults == recovered.faults == {"malformed_json": 1}
    assert failed.cost_nano == ok.cost_nano > 0
    assert recovered.llm_calls == 2 and recovered.tool_calls == 1
    assert recovered.cost_nano == 2 * ok.cost_nano
    assert recovered.duplicate_llm == recovered.duplicate_tools == 0


async def test_restarts_replay_entire_dag_but_advance_every_fault_tape():
    steps = (step("a", tool="read"), step("b", deps=("a",)))
    spec = job(
        *steps,
        injections=[
            Injection(step="a", fault=fault, attempt=n)
            for n in (1, 3)
            for fault in ("tool_crash", "timeout")
        ]
        + [Injection(step="b", fault="worker_kill", attempt=n) for n in (1, 2)],
    )
    clean, row = await run_baseline(
        config(attempts=2, recoveries=2), [job(*steps), spec], retries=True
    )
    assert row.completed and row.recoveries == 2
    assert row.faults == {"worker_kill": 2, "tool_crash": 2, "timeout": 2}
    assert (row.llm_calls, row.tool_calls) == (8, 5)
    assert (row.duplicate_llm, row.duplicate_tools) == (4, 2)
    assert row.cost_nano == clean.cost_nano * 3


@pytest.mark.parametrize("retries, restarts", [(False, 0), (True, 2)])
async def test_worker_loss_has_its_own_limit(retries, restarts):
    spec = job(step("a", tool="read"), rates=FaultRates(worker_kill=1))
    (row,) = await run_baseline(config(attempts=1, recoveries=2), [spec], retries=retries)
    assert not row.completed and row.recoveries == restarts
    assert row.llm_calls == row.tool_calls == restarts + 1
    assert row.duplicate_llm == row.duplicate_tools == restarts
    assert row.faults == {"worker_kill": restarts + 1}


async def test_rate_limit_retries_use_only_exponential_backoff(monkeypatch):
    pause = AsyncMock()
    monkeypatch.setattr(baselines, "asyncio", SimpleNamespace(gather=asyncio.gather, sleep=pause))
    spec = job(step("a"), rates=FaultRates(rate_limit=1))
    (row,) = await run_baseline(config(attempts=5, backoff_ms=10), [spec], retries=True)
    assert not row.completed and row.llm_calls == 5 and row.cost_nano == 0
    assert row.faults == {"rate_limit": 5}
    assert pause.await_args_list == [call(t) for t in (0.01, 0.02, 0.04, 0.08)]


async def test_restart_drains_cancelled_sibling_and_only_duplicates_finished_effects(monkeypatch):
    pending, cleaned = asyncio.Event(), asyncio.Event()
    complete = Simulator.complete

    async def block_once(self, request, *, fault):
        if request.prompt == "slow" and not pending.is_set():
            pending.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
        if request.prompt == "kill":
            await pending.wait()
        elif request.prompt == "slow":
            assert cleaned.is_set()
        return await complete(self, request, fault=fault)

    monkeypatch.setattr(Simulator, "complete", block_once)
    spec = job(
        step("slow", tool="read"),
        step("kill"),
        injections=[Injection(step="kill", fault="worker_kill")],
    )
    rows = await asyncio.wait_for(
        run_baseline(config(concurrency=2), [spec, job(step("other"))], retries=True), 3
    )
    row, other = rows
    assert row.completed and other.completed and cleaned.is_set()
    assert row.recoveries == 1 and row.faults == {"worker_kill": 1}
    assert row.llm_calls == 4 and row.tool_calls == 2
    assert row.duplicate_llm == row.duplicate_tools == 1
    assert other.llm_calls == 1 and not other.faults


async def test_shared_capacity_priority_and_queue_time_on_failed_trial(monkeypatch):
    complete = Simulator.complete
    order = []
    active = peak = 0
    start = queued_ms = 0.0

    async def observe(self, request, *, fault):
        nonlocal active, peak, start, queued_ms
        if not order:
            start = time.perf_counter()
        order.append(request.prompt)
        active += 1
        peak = max(peak, active)
        try:
            if request.prompt == "last":
                queued_ms = (time.perf_counter() - start) * 1000
            else:
                await asyncio.sleep(0.01)
            return await complete(self, request, fault=fault)
        finally:
            active -= 1

    monkeypatch.setattr(Simulator, "complete", observe)
    specs = [
        job(step("last"), rates=FaultRates(timeout=1)),
        job(step("first", priority=9)),
        job(step("second", priority=5)),
    ]
    rows = await run_baseline(config(concurrency=2), specs, retries=False)
    assert peak == 2 and order == ["first", "second", "last"]
    assert [r.completed for r in rows] == [False, True, True]
    assert rows[0].latency_ms >= queued_ms > 0
