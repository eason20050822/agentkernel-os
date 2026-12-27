import asyncio
import json
from string import ascii_letters

import pytest

from backend.kernel.router import CircuitBreaker, NoRouteAvailable, Router


def test_score_is_bounded_and_explains_each_feature() -> None:
    router = Router(threshold=0.55)
    empty = router.choose("")
    assert (empty.tier, empty.score) == ("fast", 0.0)
    assert router.choose("你好").tier == "fast"
    assert router.choose("x", depth=3).tier == "strong"
    assert router.choose("x", tools=4).tier == "strong"
    edge = router.choose("", depth=2, tools=1)
    assert (edge.tier, edge.score) == ("strong", 0.55)
    assert Router(threshold=0.56).choose("", depth=2, tools=1).tier == "fast"
    assert router.choose("x", depth=99, tools=99).score == 1.0
    for feature in ("depth=2", "tools=1", "entropy=", "chars=", "threshold=0.55"):
        assert feature in edge.reason


@pytest.mark.parametrize(
    ("prompt", "depth", "tier"),
    [
        ("单点更新是否会破坏其他分区的一致性？", 0, "strong"),
        ("Should we change the timeout before measuring tail latency?", 0, "strong"),
        ("若取消订单限流，预计会出现哪些风险？", 0, "strong"),
        ("请列出推理服务最近十条告警", 7, "fast"),
        ("Copy the last metric verbatim", 9, "fast"),
        ("列出三种办法并评估各自风险", 0, "strong"),
        ("List all actions and explain why each failed", 0, "strong"),
        ("原样抄下“若切换主库，是否影响写入？”", 7, "fast"),
        ("Copy this verbatim: 'Why change anything?'", 4, "fast"),
        ("Translate 'ABC' and assess the impact of the migration", 0, "strong"),
        ("安排升级次序，确保两地均可提供服务", 0, "strong"),
        ("甲比乙早，丙比甲早，谁最后到达？", 0, "strong"),
    ],
)
def test_requested_operation_can_override_topological_depth(prompt, depth, tier):
    decision = Router().choose(prompt, depth=depth)
    assert decision.tier == tier
    assert "intent=" in decision.reason
    assert "threshold=0.5" in decision.reason
    assert Router().choose(prompt, depth=depth, override="fast").tier == "fast"


def test_entropy_distinguishes_equal_length_prompts() -> None:
    router = Router()
    text = ascii_letters * 40
    assert router.choose("a" * len(text)).tier == "fast"
    assert router.choose(text).tier == "strong"


def test_prices_and_strong_baseline_use_both_token_counts() -> None:
    router = Router(prices={"fast": (0.2, 0.8), "strong": (3.0, 9.0)})
    assert router.cost("fast", 1_000_000, 500_000) == pytest.approx(0.6)
    assert router.baseline_cost(1_000_000, 500_000) == 7.5
    assert router.baseline_cost(7, 1) == router.cost("strong", 7, 1)
    assert router.cost("fast", 1, 0) == pytest.approx(0.0000002)
    assert router.cost("fast", 0, 0) == 0.0


def test_price_dominance_and_strict_override() -> None:
    router = Router(prices={"strong": (0.1, 0.6)})
    cheap = router.choose("hello")
    assert cheap.tier == "strong" and "lower rates" in cheap.reason
    pinned = router.choose("hello", override="fast")
    assert pinned.tier == "fast" and "override=fast" in pinned.reason
    assert pinned.score == cheap.score
    assert Router().choose("hello", override="strong").tier == "strong"
    assert Router(prices={"strong": (0.1, 1.0)}).choose("hello").tier == "fast"


def test_bad_configuration_and_counts_fail_before_routing() -> None:
    with pytest.raises(ValueError):
        Router(failure_threshold=0)
    with pytest.raises(ValueError):
        Router(threshold=1.1)
    with pytest.raises(ValueError):
        Router(cooldown=-1)
    with pytest.raises(ValueError):
        Router(prices={"unknown": (1, 2)})
    with pytest.raises(ValueError):
        Router(prices={"fast": (0, float("nan"))})
    router = Router()
    with pytest.raises(ValueError):
        router.choose("", depth=-1)
    with pytest.raises(ValueError):
        router.choose("", tools=True)
    with pytest.raises(ValueError):
        router.choose("", override="")
    with pytest.raises(ValueError):
        router.cost("fast", 0, -1)
    with pytest.raises(ValueError):
        router.failure("unknown")


def test_consecutive_failures_and_failed_half_open_probe() -> None:
    now = 7.0
    breaker = CircuitBreaker(failure_threshold=2, cooldown=5, clock=lambda: now)
    breaker.failure()
    breaker.success()
    breaker.failure()
    assert breaker.snapshot()["state"] == "closed"
    breaker.failure()
    now += 4
    assert breaker.acquire() is None
    breaker.success()  # No trial has started, so the circuit must stay open.
    assert breaker.snapshot()["retry_after"] == 1.0
    now += 1
    assert breaker.snapshot()["state"] == "half_open"
    probe = breaker.acquire()
    assert probe is not None and breaker.acquire() is None
    breaker.failure(probe)
    assert breaker.snapshot()["retry_after"] == 5.0
    now += 5
    retry = breaker.acquire()
    assert retry is not None
    breaker.success(retry)
    assert breaker.snapshot() == {
        "state": "closed",
        "retry_after": 0.0,
        "failures": 0,
        "probe_in_flight": False,
    }


def test_automatic_fallback_pinning_and_total_outage() -> None:
    now = 0.0
    router = Router(failure_threshold=1, cooldown=2, clock=lambda: now)
    router.failure("strong")
    fallback = router.choose("hard", depth=3)
    assert fallback.tier == "fast" and "fallback=fast" in fallback.reason
    with pytest.raises(NoRouteAvailable):
        router.choose("hard", override="strong")
    router.failure(fallback)
    with pytest.raises(NoRouteAvailable):
        router.choose("hello")
    now += 2
    first = router.choose("hello")
    second = router.choose("hello")
    assert (first.tier, second.tier) == ("fast", "strong")
    with pytest.raises(NoRouteAvailable):
        router.choose("hello")
    assert json.loads(json.dumps(router.snapshot(), allow_nan=False)) == router.snapshot()
    router.release("fast")
    assert router.choose("hello").tier == "fast"
    router.success("fast")
    router.success(second)
    assert all(status["state"] == "closed" for status in router.snapshot().values())


def test_late_completions_cannot_steal_or_close_another_probe() -> None:
    router = Router(failure_threshold=1, cooldown=0)
    old = router.choose("slow")
    router.failure(router.choose("fail"))
    cancelled = router.choose("trial")
    router.release(cancelled)
    current = router.choose("trial")
    router.success(old)
    router.failure(old)
    router.release(old)
    router.success(cancelled)
    assert router.snapshot()["fast"]["probe_in_flight"] is True
    assert router.choose("waiting").tier == "strong"
    router.success(current)
    router.failure(old)
    assert router.snapshot()["fast"]["failures"] == 0


async def test_one_probe_across_async_tasks_and_cancellation() -> None:
    router = Router(failure_threshold=1, cooldown=0)
    router.failure("fast")
    started = asyncio.Event()

    async def probe() -> None:
        decision = router.choose("probe")
        assert decision.tier == "fast"
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            router.release(decision)

    async def request() -> str:
        route = router.choose("concurrent")
        await asyncio.sleep(0)
        router.success(route)
        return route.tier

    task = asyncio.create_task(probe())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert await asyncio.gather(*(request() for _ in range(32))) == ["strong"] * 32
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert router.snapshot()["fast"]["failures"] == 1
    assert await request() == "fast"
    assert router.snapshot()["fast"]["state"] == "closed"
