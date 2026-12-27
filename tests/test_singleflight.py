"""One committed answer can satisfy concurrent callers without coupling failure."""

import asyncio

import pytest

from backend.kernel.cache import Hit, SemanticCache
from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.scheduler import Scheduler
from backend.kernel.store import EventStore
from backend.models import Injection, RunSpec, Step
from backend.providers.base import Completion, ProviderError
from backend.telemetry import derive_spans

KEY = {"scope": "tenant-A", "version": "pool-1"}


async def test_waiter_cancellation_leaves_owner_and_other_waiters_running():
    cache = SemanticCache()
    joined = asyncio.Event()

    async def follower():
        async with cache.reserve("a", on_wait=joined.set, **KEY) as reservation:
            return reservation.hit

    async with cache.reserve("a", **KEY) as owner:
        assert owner.hit is None
        first = asyncio.create_task(follower())
        second = asyncio.create_task(follower())
        await asyncio.wait_for(joined.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        owner.publish(False)
        assert not second.done()
    assert await asyncio.wait_for(second, 2) == Hit(False, 1, coalesced=True)
    assert cache.snapshot()["coalesced_hits"] == 1
    assert cache.lookup("a", **KEY) == Hit(False, 1)
    assert cache.snapshot()["in_flight"] == 0


@pytest.mark.parametrize("error", [RuntimeError("uncommitted"), asyncio.CancelledError()])
async def test_cancelled_or_failed_producer_releases_key_and_discards_uncommitted_value(error):
    cache = SemanticCache()
    joined = asyncio.Event()

    async def replacement():
        async with cache.reserve("a", on_wait=joined.set, **KEY) as next_owner:
            assert next_owner.hit is None
            next_owner.publish("committed")
            with pytest.raises(RuntimeError):
                next_owner.publish("duplicate")

    with pytest.raises(type(error)):
        async with cache.reserve("a", **KEY) as owner:
            waiter = asyncio.create_task(replacement())
            await asyncio.wait_for(joined.wait(), 2)
            owner.publish("discard me")
            raise error
    await asyncio.wait_for(waiter, 2)
    assert cache.lookup("a", **KEY) == Hit("committed", 1)
    assert cache.snapshot()["misses"] == 2
    assert cache.snapshot()["in_flight"] == 0


async def test_different_contexts_scopes_and_raw_queries_do_not_join_in_flight():
    cache = SemanticCache()
    query = "列出网关昨天每小时的吞吐量"
    async with cache.reserve(query, **KEY) as owner:
        for text, ns in [
            (query, dict(KEY, scope="other")),
            (query, dict(KEY, version="pool-2")),
            ("请" + query, KEY),
        ]:
            async with cache.reserve(text, **ns) as separate:
                assert separate.hit is None and cache.snapshot()["in_flight"] == 2
        owner.publish("result")
    async with cache.reserve("请" + query, **KEY) as completed:
        assert completed.hit.value == "result" and not completed.hit.coalesced
        with pytest.raises(RuntimeError):
            completed.publish("bad")


class BlockingProvider:
    version = "test-flight"

    def __init__(self, *, fail_first=False):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.fail_first = fail_first

    async def complete(self, request, *, fault=None):
        self.calls += 1
        call = self.calls
        self.started.set()
        await self.release.wait()
        if fault or (self.fail_first and call == 1):
            raise ProviderError(fault or "timeout")
        return Completion("shared result", 12, 7, "fixture")


def spec(*, injections=()):
    return RunSpec(
        title="共享只读查询",
        steps=[Step(key="read", agent="Reader", prompt="列出网关每小时的吞吐量", label="读取")],
        injections=injections,
    )


def watch_waiters(runtime, expected, monkeypatch):
    ready = asyncio.Event()
    original = runtime.effects._mark_wait
    count = 0

    def observe(*args):
        nonlocal count
        original(*args)
        count += 1
        if count == expected:
            ready.set()

    monkeypatch.setattr(runtime.effects, "_mark_wait", observe)
    return ready


async def test_one_paid_call_for_100_simultaneous_dags_with_independent_receipts(monkeypatch):
    with EventStore() as db:
        provider = BlockingProvider()
        runtime = Runtime(db, provider, scheduler=Scheduler(100, 500, 100))
        joined = watch_waiters(runtime, 99, monkeypatch)
        tasks = [asyncio.create_task(runtime.run(spec(), run_id=f"r-{i}")) for i in range(100)]
        try:
            await asyncio.wait_for(joined.wait(), 5)
            assert runtime.scheduler.snapshot()["running"] == 100
            assert provider.calls == 1
        finally:
            provider.release.set()
        ids = await asyncio.wait_for(asyncio.gather(*tasks), 8)
        states = [db.replay(rid) for rid in ids]
        assert all(s["status"] == "completed" for s in states)
        assert sum(s["input_tokens"] for s in states) == 12
        assert sum(s["output_tokens"] for s in states) == 7
        assert sum(s["saved_tokens"] for s in states) == 99 * 19
        assert len({s["steps"]["read"]["llm"] for s in states}) == 100
        stats = runtime.cache.snapshot()
        assert stats["hits"] == stats["coalesced_hits"] == 99
        assert stats["in_flight"] == 0
        assert stats["lookups"] == 100 and stats["misses"] == 1
        sample = next(e for e in db.events() if e["kind"] == "cache.wait")
        rid = sample["run_id"]
        spans = derive_spans(db.get(rid), db.events(rid))
        assert [s["kind"] for s in spans] == ["step", "cache", "llm"]
        assert spans[1]["end_seq"] == spans[2]["start_seq"]
        assert all(s["status"] == "ok" for s in spans)


async def test_failed_owner_is_not_shared_and_forced_fault_bypasses_cache(monkeypatch):
    with EventStore() as db:
        provider = BlockingProvider(fail_first=True)
        runtime = Runtime(db, provider, retry=RetryPolicy(attempts=1))
        joined = watch_waiters(runtime, 3, monkeypatch)
        owner = asyncio.create_task(runtime.run(spec(), run_id="first"))
        await asyncio.wait_for(provider.started.wait(), 2)
        followers = [asyncio.create_task(runtime.run(spec())) for _ in range(3)]
        try:
            await asyncio.wait_for(joined.wait(), 5)
        finally:
            provider.release.set()
        assert db.replay(await owner)["status"] == "failed"
        ids = await asyncio.wait_for(asyncio.gather(*followers), 4)
        assert all(db.replay(rid)["status"] == "completed" for rid in ids)
        assert provider.calls == 2
        failed = await runtime.run(spec(injections=[Injection(step="read", fault="timeout")]))
        assert db.replay(failed)["status"] == "failed"
        assert provider.calls == 3
        assert runtime.cache.snapshot()["in_flight"] == 0
