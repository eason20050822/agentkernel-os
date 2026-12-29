"""Deterministic contention tests for sharing a slot during a cache wait."""

from __future__ import annotations

import asyncio

import pytest

from backend.config import Settings
from backend.kernel.durable import Runtime
from backend.kernel.scheduler import Node, Scheduler
from backend.kernel.store import EventStore
from backend.models import RunSpec, Step
from backend.providers.base import Completion


def assert_idle(scheduler):
    snapshot = scheduler.snapshot()
    for key in ("active_runs", "running", "ready", "parked"):
        assert snapshot[key] == 0
    assert snapshot["peak_running"] <= snapshot["concurrency"]
    assert snapshot["peak_parked"] <= snapshot["max_parked"]
    assert snapshot["started"] == sum(snapshot[k] for k in ("completed", "failed", "cancelled"))
    assert not scheduler._resuming and not scheduler._workers


@pytest.mark.parametrize("value", [-1, 1.5, False])
def test_reject_invalid_cap(value):
    with pytest.raises(ValueError, match="max_parked"):
        Scheduler(max_parked=value)


def test_configuration_uses_bounded_defaults_and_has_an_explicit_opt_out():
    assert Scheduler(7).max_parked == 28
    with EventStore() as store:
        settings = Settings.load({"AK_MAX_PARKED": "0"})
        assert settings.build_runtime(store).scheduler.max_parked == 0


class GatedProvider:
    version = "fixture"

    def __init__(self):
        self.start = asyncio.Event()
        self.different = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = []

    async def complete(self, request, *, fault=None):
        self.calls.append(request.prompt)
        if request.prompt == "original":
            self.start.set()
            await self.finish.wait()
        else:
            self.different.set()
        return Completion(request.prompt, 5, 3, "local")


def spec(prompt):
    return RunSpec(title="work", steps=[Step(key="read", agent="r", prompt=prompt, label="read")])


async def test_an_independent_model_can_finish_while_100_dags_share_one_provider_call():
    with EventStore() as store:
        scheduler = Scheduler(2, rate=10000, burst=101, max_parked=99)
        provider = GatedProvider()
        runtime = Runtime(store, provider, scheduler=scheduler)
        tasks = [asyncio.create_task(runtime.run(spec("original"))) for _ in range(100)]
        different = asyncio.create_task(runtime.run(spec("different")))
        try:
            other_id = await asyncio.wait_for(different, 5)
            assert store.replay(other_id)["status"] == "completed"
            assert provider.calls == ["original", "different"]
            snapshot = scheduler.snapshot()
            assert snapshot["running"] == 1
            assert snapshot["parked"] == snapshot["slot_yields"] == 99
            assert snapshot["peak_running"] == 2
        finally:
            provider.finish.set()
        ids = await asyncio.wait_for(asyncio.gather(*tasks), 8)
        states = [store.replay(rid) for rid in ids]
        assert len({state["steps"]["read"]["llm"] for state in states}) == 100
        assert sum(s["saved_tokens"] for s in states) == 99 * 8
        assert runtime.cache.snapshot()["coalesced_hits"] == 99
        assert_idle(scheduler)


async def test_cap_bounds_live_stacks_and_repeated_cancellation_does_not_cancel_owner():
    scheduler = Scheduler(2, rate=10000, burst=20, max_parked=3)
    shared = asyncio.get_running_loop().create_future()
    full = asyncio.Event()
    entered = []

    async def join(node):
        entered.append(node.key)
        if len(entered) == 5:
            full.set()
        return await scheduler.wait_shared(shared)

    tasks = [asyncio.create_task(scheduler.run([Node(str(i))], join)) for i in range(10)]
    await asyncio.wait_for(full.wait(), 2)
    assert len(entered) == 5
    assert scheduler.snapshot()["parked"] == 3
    assert scheduler.snapshot()["running"] == 2
    assert scheduler.snapshot()["ready"] == 5
    tasks[0].cancel()
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert not shared.done()
    shared.set_result("committed")
    results = await asyncio.wait_for(asyncio.gather(*tasks[1:]), 4)
    assert results == [{str(i): "committed"} for i in range(1, 10)]
    assert scheduler.snapshot()["cancelled"] == 1
    assert_idle(scheduler)


async def test_cancel_during_reacquisition_never_releases_an_unowned_permit():
    scheduler = Scheduler(1, rate=1000, burst=3)
    shared = asyncio.get_running_loop().create_future()
    occupying = asyncio.Event()
    release = asyncio.Event()

    async def wait(node):
        return await scheduler.wait_shared(shared)

    async def occupy(node):
        occupying.set()
        await release.wait()

    borrower = asyncio.create_task(scheduler.run([Node("follower")], wait))
    other = asyncio.create_task(scheduler.run([Node("independent")], occupy))
    try:
        await asyncio.wait_for(occupying.wait(), 2)
        shared.set_result("paid")
        for _ in range(10):
            await asyncio.sleep(0)
            if scheduler._resuming:
                break
        assert len(scheduler._resuming) == 1
        borrower.cancel()
        with pytest.raises(asyncio.CancelledError):
            await borrower
        assert scheduler.snapshot()["running"] == 1
        assert scheduler.snapshot()["parked"] == 0
        assert not scheduler._resuming
    finally:
        release.set()
    await other
    assert_idle(scheduler)


async def test_paid_continuation_is_not_delayed_by_the_next_admission_token():
    scheduler = Scheduler(1, rate=0.001, burst=1)
    shared = asyncio.get_running_loop().create_future()
    entered = asyncio.Event()

    async def job(node):
        entered.set()
        return await scheduler.wait_shared(shared)

    task = asyncio.create_task(scheduler.run([Node("first")], job))
    pending = asyncio.create_task(scheduler.run([Node("second")], job))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert scheduler.snapshot()["parked"] == 1
        shared.set_result("receipt")
        assert await asyncio.wait_for(task, 2) == {"first": "receipt"}
        assert not pending.done() and scheduler.snapshot()["started"] == 1
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert_idle(scheduler)


async def test_foreign_tasks_cannot_loan_a_slot_and_exception_resumes_before_cleanup():
    scheduler = Scheduler(1)
    loop = asyncio.get_running_loop()
    shared = loop.create_future()
    foreign = asyncio.create_task(scheduler.wait_shared(shared))
    await asyncio.sleep(0)
    assert scheduler.snapshot()["slot_yields"] == 0
    shared.set_result(None)
    assert await foreign is None
    rejected = loop.create_future()

    async def job(node):
        loop.call_soon(rejected.set_exception, ValueError("refusal"))
        try:
            await scheduler.wait_shared(rejected)
        finally:
            assert scheduler.snapshot()["running"] == 1

    with pytest.raises(ValueError, match="refusal"):
        await scheduler.run([Node("reader")], job)
    assert_idle(scheduler)
