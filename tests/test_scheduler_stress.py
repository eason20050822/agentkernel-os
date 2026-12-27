"""Exercise shared scheduler capacity with real, event-blocked provider calls."""

import asyncio

import pytest

from backend.kernel.scheduler import Node, Scheduler

pytestmark = pytest.mark.stress
LIMIT = 200
TIMEOUT = 10


def assert_drained(scheduler, *, completed, failed=0, cancelled=0):
    stats = scheduler.snapshot()
    assert stats["active_runs"] == stats["running"] == stats["ready"] == 0
    assert stats["peak_running"] == LIMIT
    assert stats["started"] == completed + failed + cancelled
    assert (stats["completed"], stats["failed"], stats["cancelled"]) == (
        completed,
        failed,
        cancelled,
    )


async def test_200_slots_shared_by_240_runs_with_identical_node_keys():
    total = LIMIT + 40
    scheduler = Scheduler(concurrency=LIMIT, burst=total)
    full, release_one, refilled, release_all = (asyncio.Event() for _ in range(4))
    active, submitted, starts = set(), [], []
    peak = 0

    async def submit(label):
        async def execute(node):
            nonlocal peak
            assert label not in active
            starts.append(label)
            active.add(label)
            peak = max(peak, len(active))
            try:
                if len(active) == LIMIT:
                    full.set()
                if len(starts) == LIMIT + 1:
                    refilled.set()
                await (release_one if len(starts) == 1 else release_all).wait()
                return label
            finally:
                active.remove(label)

        submitted.append(label)
        return await scheduler.run([Node("shared")], execute)

    runs = asyncio.gather(*(submit(i) for i in range(total)))
    try:
        await asyncio.wait_for(full.wait(), TIMEOUT)
        saturated = scheduler.snapshot()
        assert saturated["active_runs"] == total
        assert saturated["running"] == saturated["started"] == len(active) == LIMIT
        assert saturated["ready"] == total - LIMIT
        assert not refilled.is_set()

        release_one.set()
        await asyncio.wait_for(refilled.wait(), TIMEOUT)
        stats = scheduler.snapshot()
        assert stats["running"] == len(active) == LIMIT
        assert stats["ready"] == total - LIMIT - 1
        assert stats["completed"] == 1
        assert active == set(submitted[1 : LIMIT + 1])
    finally:
        release_one.set()
        release_all.set()
        results = await asyncio.wait_for(runs, TIMEOUT)

    assert not active
    assert peak == LIMIT
    assert starts == submitted
    assert results == [{"shared": i} for i in range(total)]
    assert_drained(scheduler, completed=total)
    print(
        f"scheduler runs={saturated['active_runs']} provider_peak={peak} "
        f"queued_at_peak={saturated['ready']} queued_after_one={stats['ready']} "
        f"completed={scheduler.snapshot()['completed']}"
    )


async def test_priority_exclusive_updates_and_fan_in_with_199_slots_occupied():
    roots = tuple(f"read-{i}" for i in range(LIMIT))
    writes = [Node(f"write-{i}", (key,), priority=5) for i, key in enumerate(roots)]
    nodes = [
        Node("join", tuple(node.key for node in writes), priority=10),
        Node("low", priority=-1),
        Node("tie-a"),
        Node("tie-b"),
        *writes,
        *(Node(key, priority=1) for key in roots),
    ]
    scheduler = Scheduler(concurrency=LIMIT, burst=len(nodes))
    full, release_one, low_started, release_all = (asyncio.Event() for _ in range(4))
    started, finished, busy = [], set(), set()

    async def execute(node):
        # Each read/write pair owns the same resource. Only its DAG edge serializes access.
        resource = node.key.removeprefix("read-").removeprefix("write-")
        assert resource not in busy
        busy.add(resource)
        assert finished.issuperset(node.deps)
        started.append(node.key)
        if len(started) == LIMIT:
            full.set()
        if node.key == roots[0]:
            await release_one.wait()
        elif node.key in roots:
            await release_all.wait()
        elif node.key == "low":
            low_started.set()
            await release_all.wait()
        busy.remove(resource)
        finished.add(node.key)
        return node.key

    run = asyncio.create_task(scheduler.run(nodes, execute))
    try:
        await asyncio.wait_for(full.wait(), TIMEOUT)
        assert set(started) == set(roots)
        assert scheduler.snapshot()["ready"] == 3
        release_one.set()
        await asyncio.wait_for(low_started.wait(), TIMEOUT)
        assert started[LIMIT:] == ["write-0", "tie-a", "tie-b", "low"]
        assert busy == {str(i) for i in range(1, LIMIT)} | {"low"}
        assert scheduler.snapshot()["running"] == LIMIT
    finally:
        release_one.set()
        release_all.set()
        result = await asyncio.wait_for(run, TIMEOUT)

    assert not busy
    assert started[-1] == "join"
    assert result == {node.key: node.key for node in nodes}
    assert_drained(scheduler, completed=len(nodes))


@pytest.mark.parametrize("fail", [False, True], ids=["cancel", "provider-error"])
async def test_one_run_drains_its_children_while_another_makes_progress(fail):
    half = LIMIT // 2
    victims = tuple(f"victim-{i}" for i in range(half))
    doomed = [
        *(Node(key, priority=1) for key in victims),
        Node("queued"),
        Node("blocked", victims, priority=10),
    ]
    healthy = [Node(f"healthy-{i}", priority=int(i < half)) for i in range(LIMIT)]
    scheduler = Scheduler(concurrency=LIMIT, burst=len(doomed) + len(healthy))
    full, crash, cleaning, finalize, release = (asyncio.Event() for _ in range(5))
    started, draining, cleaned = set(), set(), set()
    error = RuntimeError("provider failure")
    siblings = set(victims[1:] if fail else victims)

    async def execute(node):
        started.add(node.key)
        if len(started) == LIMIT:
            full.set()
        if fail and node.key == victims[0]:
            await crash.wait()
            raise error
        if node.key in siblings:
            try:
                await release.wait()
            finally:
                draining.add(node.key)
                if draining == siblings:
                    cleaning.set()
                await finalize.wait()
                cleaned.add(node.key)
        else:
            await release.wait()
        return node.key

    victim = asyncio.create_task(scheduler.run(doomed, execute))
    survivor = asyncio.create_task(scheduler.run(healthy, execute))
    try:
        await asyncio.wait_for(full.wait(), TIMEOUT)
        assert started == set(victims) | {node.key for node in healthy[:half]}
        assert scheduler.snapshot()["ready"] == half + 1
        if fail:
            crash.set()
        else:
            victim.cancel()
        await asyncio.wait_for(cleaning.wait(), TIMEOUT)

        # The other run must finish even with all sibling finalizers still blocked.
        release.set()
        assert await asyncio.wait_for(survivor, TIMEOUT) == {n.key: n.key for n in healthy}
        assert not victim.done() and not cleaned
        stats = scheduler.snapshot()
        assert stats["running"] == len(siblings)
        assert stats["active_runs"] == 1
        assert stats["ready"] == 0
    finally:
        crash.set()
        release.set()
        finalize.set()
        outcome, _ = await asyncio.wait_for(
            asyncio.gather(victim, survivor, return_exceptions=True), TIMEOUT
        )

    if fail:
        assert outcome is error
    else:
        assert isinstance(outcome, asyncio.CancelledError)
    assert cleaned == siblings
    assert started.isdisjoint({"queued", "blocked"})
    assert_drained(scheduler, completed=LIMIT, failed=int(fail), cancelled=len(siblings))
