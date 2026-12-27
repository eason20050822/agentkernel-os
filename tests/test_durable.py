import asyncio
from collections import Counter

import pytest

from backend.kernel.durable import AlreadyRunning, Runtime, WorkerKilled
from backend.kernel.effects import RetryPolicy
from backend.kernel.router import Router
from backend.kernel.scheduler import Scheduler
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import FaultRates, ForkRequest, Injection, RunSpec, Step
from backend.providers.base import ProviderError
from backend.providers.simulator import Simulator


def basic(**options):
    return RunSpec(
        title="支付服务巡检",
        steps=(
            Step(key="plan", label="确定范围", agent="planner", prompt="检查支付服务"),
            Step(
                key="measure",
                label="分析延迟",
                agent="metrics",
                prompt="检查主链路时延",
                deps=("plan",),
                tool="read",
                evidence="支付 P95 超过 810 ms",
            ),
            Step(
                key="verify",
                label="再次核验",
                agent="critic",
                prompt="交叉确认观测依据",
                deps=("measure",),
                tool="verify",
                evidence="比较机房数据",
                recall="P95",
            ),
            Step(
                key="report",
                label="处置决策",
                agent="commander",
                prompt="判断回滚条件",
                deps=("verify",),
                tool="aggregate",
            ),
        ),
        **options,
    )


def runtime(db, **options):
    return Runtime(
        db,
        options.pop("provider", Simulator(0, 0)),
        tools=Tools(0),
        scheduler=Scheduler(16, 10000, 100),
        retry=options.pop("retry", RetryPolicy(base_ms=0)),
        **options,
    )


@pytest.fixture
def db():
    with EventStore() as store:
        yield store


async def test_crash_reopen_exact_receipts(tmp_path):
    path = tmp_path / "history.db"
    spec = basic(injections=(Injection(step="measure", fault="worker_kill"),))
    with EventStore(path) as store:
        worker = runtime(store)
        with pytest.raises(WorkerKilled):
            await worker.run(spec, run_id="A", recover=False)
        assert store.get("A")["status"] == "crashed"
        assert worker.provider.calls == 2 and worker.tools.calls == 1
    with EventStore(path) as store:
        fresh = runtime(store)
        assert await fresh.recover_pending() == ["A"]
        assert fresh.provider.calls == 2 and fresh.tools.calls == 2
        events = store.events("A")
        recovery = next(e for e in events if e["kind"] == "run.recovered")
        assert recovery["payload"]["reused_llm"] == 2
        assert recovery["payload"]["replay_tokens"] == sum(
            e["input_tokens"] + e["output_tokens"]
            for e in events
            if e["seq_id"] < recovery["seq_id"]
        )
        for kind in ("tool.completed", "llm.completed", "step.completed"):
            assert max(Counter(e["step"] for e in events if e["kind"] == kind).values()) == 1
        assert store.replay("A")["status"] == "completed"
        await fresh.execute("A")
        assert store.events("A") == events and not await fresh.recover_pending()


async def test_all_fault_classes_with_cost_accounting(db):
    spec = basic(
        injections=[
            Injection(step="measure", fault="tool_crash"),
            Injection(step="measure", fault="rate_limit"),
            Injection(step="plan", fault="bad_gateway"),
            Injection(step="verify", fault="timeout"),
            Injection(step="report", fault="malformed_json"),
            Injection(step="verify", fault="worker_kill"),
        ]
    )
    worker = runtime(db)
    rid = await worker.run(spec)
    state = db.replay(rid)
    assert state["status"] == "completed"
    assert state["steps"]["measure"]["tool_attempt"] == 2
    assert worker.tools.calls == 4 and worker.provider.calls == 8
    events = db.events(rid)
    assert sum(e["kind"] == "retry.scheduled" for e in events) == 5
    assert sum(e["kind"] == "step.completed" for e in events) == 4
    assert state["cost_nano"] == sum(e["cost_nano"] for e in events)
    assert state["cost_nano"] < state["baseline_nano"]
    malformed = next(e for e in events if e["payload"].get("reason") == "malformed_json")
    assert malformed["output_tokens"] and malformed["cost_nano"] > 0


async def test_fork_changes_prompt_tier_tool_and_isolates_parent(db):
    worker = runtime(db)
    original = await worker.run(basic())
    parent, events = db.get(original), db.events(original)
    child = await worker.fork(
        original,
        ForkRequest(
            step="measure",
            prompt="检查低延迟时段",
            tier="strong",
            tool_result="P95 回落至 92 ms",
            fault="timeout",
        ),
    )
    fork = db.get(child)
    assert fork["parent_id"] == original and fork["status"] == "completed"
    assert fork["spec"]["steps"][1]["prompt"] == "检查低延迟时段"
    steps = db.replay(child)["steps"]
    assert steps["measure"]["llm_attempt"] == 2
    assert "llm" not in steps["plan"]
    assert steps["plan"]["output_hash"] == parent["state"]["steps"]["plan"]["output_hash"]
    assert steps["measure"]["output_hash"] != parent["state"]["steps"]["measure"]["output_hash"]
    assert db.event(child, steps["measure"]["llm"])["payload"]["tier"] == "strong"
    assert db.get(original) == parent and db.events(original) == events
    assert db.replay(original) == parent["state"]


async def test_fork_can_repair_failed_run(db):
    worker = runtime(db, retry=RetryPolicy(attempts=1))
    rid = await worker.run(basic(injections=[Injection(step="verify", fault="tool_crash")]))
    assert db.get(rid)["status"] == "failed"
    fork = await worker.fork(rid, ForkRequest(step="verify", tool_result="证据已收齐"))
    assert db.replay(fork)["status"] == "completed"
    assert db.get(rid)["status"] == "failed"
    with pytest.raises(ValueError, match="checkpoint"):
        await worker.fork(rid, ForkRequest(step="report"))


async def test_repeat_cache_context_and_tenant_isolation(db):
    worker = runtime(db)
    run = await worker.run(basic())
    billed = db.replay(run)
    assert billed["saved_tokens"] == 0 and billed["input_tokens"] > 0
    repeated = db.replay(await worker.run(basic()))
    assert repeated["input_tokens"] == repeated["output_tokens"] == repeated["cost_nano"] == 0
    assert repeated["saved_tokens"] == billed["input_tokens"] + billed["output_tokens"]
    assert repeated["baseline_nano"] == billed["baseline_nano"]
    assert worker.provider.calls == 4 and worker.cache.snapshot()["hits"] == 4
    await worker.run(basic(cache_scope="isolated"))
    await worker.run(basic(system="Use a new operational procedure"))
    assert worker.provider.calls == 12
    assert worker.snapshot()["scheduler"]["running"] == 0


@pytest.mark.parametrize("fault", ["worker_kill", "tool_crash", "timeout", "malformed_json"])
async def test_permanent_chaos_has_finite_budget(db, fault):
    worker = runtime(db, retry=RetryPolicy(attempts=2, recoveries=2, base_ms=0))
    rid = await worker.run(basic(rates=FaultRates(**{fault: 1.0})))
    assert db.replay(rid)["status"] == "failed"
    assert not db.pending() and len(db.events(rid)) < 45
    assert worker.provider.calls <= 2


async def test_open_circuits_bound_retries(db):
    router = Router(failure_threshold=1, cooldown=90)
    worker = runtime(db, router=router)
    rid = await worker.run(basic(rates=FaultRates(rate_limit=1)))
    assert db.replay(rid)["status"] == "failed"
    failures = [e["payload"]["tier"] for e in db.events(rid) if e["kind"] == "llm.failed"]
    assert failures == ["fast", "strong"]
    assert db.events(rid)[-1]["payload"]["reason"] == "circuit_open"


async def test_fatal_reply_does_not_spin(db):
    class Denied(Simulator):
        async def complete(self, request, *, fault=None):
            raise ProviderError("authentication", retryable=False)

    rid = await runtime(db, provider=Denied()).run(basic())
    assert db.get(rid)["status"] == "failed"
    assert db.events(rid)[-1]["payload"]["reason"] == "authentication"
    assert not any(e["kind"] == "retry.scheduled" for e in db.events())


async def test_async_cancel_recovers_key_and_respects_single_owner(db):
    seen = []
    entered = asyncio.Event()

    class BlocksOnce(Simulator):
        async def complete(self, request, *, fault=None):
            seen.append(request.idempotency_key)
            if len(seen) == 1:
                entered.set()
                await asyncio.Future()
            return await super().complete(request, fault=fault)

    worker = runtime(db, provider=BlocksOnce(0, 0))
    rid = db.create(basic())
    task = asyncio.create_task(worker.execute(rid))
    await asyncio.wait_for(entered.wait(), timeout=3)
    with pytest.raises(AlreadyRunning):
        await worker.execute(rid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert db.get(rid)["status"] == "running"
    assert await worker.recover_pending() == [rid]
    assert seen[0] == seen[1]
    assert db.replay(rid)["recoveries"] == 1


def test_retry_policy_is_bounded():
    assert RetryPolicy(base_ms=3, cap_ms=15).delay(4) == 15
    for params in (
        {"attempts": 0},
        {"recoveries": -1},
        {"base_ms": 1001},
        {"cap_ms": float("nan")},
    ):
        with pytest.raises(ValueError):
            RetryPolicy(**params)
