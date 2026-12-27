import asyncio
import json
import time
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.kernel import scheduler as scheduler_module
from backend.kernel.scheduler import Node, Scheduler, TokenBucket


def assert_idle(scheduler: Scheduler) -> None:
    snapshot = scheduler.snapshot()
    assert snapshot["running"] == snapshot["active_runs"] == snapshot["ready"] == 0
    assert snapshot["started"] == sum(snapshot[k] for k in ("completed", "failed", "cancelled"))
    json.dumps(snapshot, allow_nan=False)


@pytest.mark.parametrize(
    "options",
    [
        {"concurrency": 0},
        {"concurrency": 1.5},
        {"rate": 0},
        {"rate": float("nan")},
        {"rate": float("inf")},
        {"burst": -1},
        {"burst": 0.5},
    ],
)
def test_invalid_limits(options):
    with pytest.raises(ValueError):
        Scheduler(**options)


@pytest.mark.parametrize(
    ("nodes", "message"),
    [
        ([Node("a"), Node("a")], "duplicate"),
        ([Node("")], "key"),
        ([Node("a", priority=1.5)], "priority"),
        ([Node("a", ("missing",))], "unknown dependency"),
        ([Node("a", ("b",)), Node("b", ("a",))], "cycle"),
        ([Node("a", ("a",))], "cycle"),
    ],
)
async def test_invalid_graph_cannot_start_independent_work(nodes, message):
    execute = AsyncMock()
    scheduler = Scheduler()
    with pytest.raises(ValueError, match=message):
        await scheduler.run([Node("ready"), *nodes], execute)
    execute.assert_not_called()
    assert_idle(scheduler)


async def test_priority_ties_forward_references_and_fan_in():
    scheduler = Scheduler(concurrency=1)
    order = []

    async def execute(node):
        order.append(node.key)
        return len(order)

    nodes = [
        Node("join", ("b", "a"), 9),
        Node("a"),
        Node("b"),
        Node("later", priority=-1),
        Node("first", priority=1),
        Node("new", ("a",), 2),
    ]
    result = await scheduler.run(nodes, execute)
    assert order == ["first", "a", "new", "b", "join", "later"]
    assert result == dict(zip(order, range(1, 7), strict=True))
    assert_idle(scheduler)


async def test_checkpoint_can_supply_omitted_dependencies_without_modifying_input():
    scheduler = Scheduler()
    checkpoint = {"saved": None, "external": 0}
    execute = AsyncMock(return_value="new")
    tail = Node("tail", ("saved", "external"))
    nodes = [Node("saved", ("old",)), tail]
    assert await scheduler.run(nodes, execute, completed=checkpoint) == {
        **checkpoint,
        "tail": "new",
    }
    assert await scheduler.run([], execute, completed=checkpoint) == checkpoint
    assert await scheduler.run([nodes[0]], execute, completed=checkpoint) == checkpoint
    assert checkpoint == {"saved": None, "external": 0}
    execute.assert_awaited_once_with(tail)
    assert scheduler.snapshot()["started"] == 1
    assert_idle(scheduler)


async def test_concurrency_is_global_but_context_and_results_are_local():
    scheduler = Scheduler(concurrency=3, burst=20)
    identity = ContextVar("identity")
    saturated = asyncio.Event()
    release = asyncio.Event()
    active = peak = 0

    async def run(label):
        identity.set(label)

        async def execute(node):
            nonlocal active, peak
            assert identity.get() == label
            identity.set("node-local")
            active += 1
            peak = max(peak, active)
            if active == 3:
                saturated.set()
            await release.wait()
            active -= 1
            return label

        return await scheduler.run([Node(str(i)) for i in range(5)], execute)

    runs = asyncio.gather(*(run(i) for i in range(4)))
    try:
        await asyncio.wait_for(saturated.wait(), 3)
        stats = scheduler.snapshot()
        assert stats["running"] == 3
        assert stats["ready"] == 17
        assert stats["active_runs"] == 4
    finally:
        release.set()
    results = await asyncio.wait_for(runs, 3)
    assert results == [{str(key): label for key in range(5)} for label in range(4)]
    assert peak == scheduler.snapshot()["peak_running"] == 3
    assert_idle(scheduler)


async def test_later_dag_passes_queued_work_but_does_not_interrupt_a_running_node():
    scheduler = Scheduler(concurrency=1)
    started, release = asyncio.Event(), asyncio.Event()
    order = []

    async def execute(node):
        order.append(node.key)
        if node.key == "busy":
            started.set()
            await release.wait()
            order.append("finished")

    first = asyncio.create_task(scheduler.run([Node("busy"), Node("queued")], execute))
    await asyncio.wait_for(started.wait(), 3)
    second = asyncio.create_task(
        scheduler.run([Node("equal"), Node("urgent", priority=9)], execute)
    )
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 3)
    assert order == ["busy", "finished", "urgent", "queued", "equal"]
    assert_idle(scheduler)


async def test_crash_drains_siblings_preserves_exception_and_spares_other_runs():
    class Crash(BaseException):
        pass

    crash = Crash("simulated crash")
    scheduler = Scheduler(concurrency=2)
    started, cleaned = asyncio.Event(), asyncio.Event()
    seen = []

    async def execute(node):
        seen.append(node.key)
        if node.key == "slow":
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
        if node.key == "crash":
            await started.wait()
            raise crash
        return node.key

    failed = [Node("slow"), Node("crash"), Node("queued"), Node("blocked", ("crash",))]
    other = asyncio.create_task(scheduler.run([Node("other", priority=-1)], execute))
    with pytest.raises(Crash) as exc:
        await asyncio.wait_for(scheduler.run(failed, execute), 3)
    assert exc.value is crash
    assert cleaned.is_set()
    assert await asyncio.wait_for(other, 3) == {"other": "other"}
    assert seen == ["slow", "crash", "other"]
    stats = scheduler.snapshot()
    assert stats["failed"] == stats["completed"] == stats["cancelled"] == 1
    assert_idle(scheduler)


async def test_repeated_cancellation_waits_for_async_finalizers_and_releases_capacity():
    scheduler = Scheduler(concurrency=1)
    started, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))

    async def execute(node):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    task = asyncio.create_task(scheduler.run([Node("active"), Node("queued")], execute))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel("stop")
    await asyncio.wait_for(cleaning.wait(), 3)
    try:
        task.cancel("again")
        await asyncio.sleep(0)
        assert scheduler.snapshot()["running"] == 1
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert cleaned.is_set()
    assert_idle(scheduler)
    assert await scheduler.run([Node("retry")], AsyncMock(return_value=1)) == {"retry": 1}
    assert scheduler.snapshot()["started"] == 2


@pytest.mark.parametrize("after_dispatch", [False, True])
async def test_cancellation_before_execute_never_calls_provider(after_dispatch):
    scheduler = Scheduler()
    execute = AsyncMock()
    task = asyncio.create_task(scheduler.run([Node("root")], execute))
    await asyncio.sleep(0)  # Enqueued, before dispatch.
    if after_dispatch:
        await asyncio.sleep(0)  # Dispatched, before the provider starts.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    execute.assert_not_called()
    assert_idle(scheduler)


async def test_late_result_during_cancellation_does_not_unlock_children():
    scheduler = Scheduler()
    started = asyncio.Event()
    seen = []

    async def execute(node):
        seen.append(node.key)
        try:
            started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "already committed"

    nodes = [Node("root"), Node("child", ("root",))]
    task = asyncio.create_task(scheduler.run(nodes, execute))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert seen == ["root"]
    assert_idle(scheduler)


async def test_child_cancellation_is_propagated():
    scheduler = Scheduler(concurrency=1)
    execute = AsyncMock(side_effect=asyncio.CancelledError("cancelled by provider"))
    with pytest.raises(asyncio.CancelledError, match="cancelled by provider"):
        await scheduler.run([Node("root"), Node("tail", ("root",))], execute)
    execute.assert_awaited_once()
    assert scheduler.snapshot()["cancelled"] == 1
    assert_idle(scheduler)


async def test_bucket_fifo_and_cancellation_do_not_reserve_future_tokens(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 10.0)
    monkeypatch.setattr(scheduler_module, "time", clock)
    bucket = TokenBucket(rate=10, burst=2)
    await bucket.acquire()
    await bucket.acquire()
    assert bucket.tokens == 0
    order = []

    async def wait(index):
        await bucket.acquire()
        order.append(index)

    tasks = [asyncio.create_task(wait(i)) for i in range(4)]
    await asyncio.sleep(0)
    assert order == []
    tasks[0].cancel()
    tasks[2].cancel()
    clock.monotonic = lambda: 100.0
    assert bucket.tokens == 2
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[2], asyncio.CancelledError)
    assert order == [1, 3]
    assert bucket.tokens == 0


async def test_bucket_enforces_elapsed_time_after_initial_burst():
    bucket = TokenBucket(rate=25, burst=2)
    before = time.monotonic()
    for _ in range(4):
        await asyncio.wait_for(bucket.acquire(), 3)
    assert time.monotonic() - before >= 2 / 25 - 0.001


async def test_shared_rate_limit_reconsiders_priority_at_refill(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 10.0)
    monkeypatch.setattr(scheduler_module, "time", clock)
    scheduler = Scheduler(concurrency=4, rate=100, burst=1)
    order = []
    started, urgent_started = asyncio.Event(), asyncio.Event()

    async def execute(node):
        order.append(node.key)
        if node.key == "urgent":
            urgent_started.set()
        started.set()

    first = asyncio.create_task(scheduler.run([Node("first"), Node("queued")], execute))
    await asyncio.wait_for(started.wait(), 3)
    urgent = asyncio.create_task(scheduler.run([Node("urgent", priority=2)], execute))
    await asyncio.sleep(0)
    assert scheduler.snapshot()["ready"] == 2
    clock.monotonic = lambda: 11.0
    await asyncio.wait_for(urgent_started.wait(), 3)
    clock.monotonic = lambda: 12.0
    await asyncio.wait_for(asyncio.gather(first, urgent), 3)
    assert order == ["first", "urgent", "queued"]
    assert_idle(scheduler)


async def test_cancel_while_throttled_removes_the_last_wakeup():
    scheduler = Scheduler(rate=0.01, burst=1)
    started = asyncio.Event()

    async def execute(node):
        started.set()

    task = asyncio.create_task(scheduler.run([Node("one"), Node("two")], execute))
    await asyncio.wait_for(started.wait(), 3)
    assert scheduler.snapshot()["ready"] == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert scheduler._wake is None
    assert_idle(scheduler)
