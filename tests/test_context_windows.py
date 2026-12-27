"""A query-local extract can be used for inference without becoming resident."""

import pytest

from backend.chaos.memory_bench import run_memory_bench
from backend.kernel.durable import Runtime
from backend.kernel.store import EventStore
from backend.kernel.tokens import count_tokens
from backend.kernel.vmm import VMM
from backend.models import ForkRequest, Injection, RunSpec, Step
from backend.providers.base import Completion

SOURCE = "回放已完成。" * 28 + "租户橙子的冷却时间为 237 秒。" + "报告结束。" * 25
QUERY = "租户橙子 冷却时间"


@pytest.mark.parametrize("policy", ["fifo", "lru", "importance"])
def test_window_preserves_pins_and_does_not_poison_l1(policy):
    vm = VMM(38, policy)
    vm.put("other", "生成中文", pinned=True)
    vm.put("system", "禁止写入")
    vm.put("source", SOURCE)
    vm.put("seen", "公开")
    vm.put("hidden", "隔离")
    (match,) = vm.recall(QUERY, allowed={"source", "seen"})
    before = vm.dump()
    window = vm.window(QUERY, match, order=["source", "seen", "seen"])
    assert window.text.startswith("禁止写入\n生成中文\n")
    assert "237 秒" in window.text and "隔离" not in window.text
    assert window.text.count("公开") <= 1
    assert count_tokens(window.text) <= vm.budget
    assert window.excerpt_key == "source" and window.excerpt_tokens > 0
    assert vm.window(QUERY, match, order=["seen"]).text == "禁止写入\n生成中文\n公开"
    assert "237 秒" not in vm.context()
    assert vm.dump() == before
    vm.put("source", SOURCE.replace("237", "938"))
    assert "938 秒" in vm.window(QUERY, match).text


def test_pin_can_consume_all_capacity():
    vm = VMM(2)
    vm.put("system", "规则")
    match = vm.put("source", SOURCE)
    window = vm.window(QUERY, match)
    assert window.text == "规则"
    assert window.excerpt_key is None and window.excerpt_tokens == 0


def test_end_to_end_visible_probes_are_distinct_from_residency():
    for row in run_memory_bench():
        assert row["visible"] == row["probes"] == 500
        assert row["report_visible"] == row["report_probes"] > 0
        assert row["report_retained"] == 0
        assert row["retained"] + row["report_visible"] == row["visible"]


async def test_provider_sees_excerpt_once_across_recovery_and_again_on_fork():
    class Spy:
        version = "spy"

        def __init__(self):
            self.inputs = []

        async def complete(self, req, *, fault=None):
            self.inputs.append(req)
            if req.agent == "Source":
                answer = SOURCE
            else:
                assert "237 秒" in req.context
                assert count_tokens(req.context) <= 38
                answer = "237 秒"
            return Completion(answer, 2, count_tokens(answer), "spy")

    provider = Spy()
    spec = RunSpec(
        title="extract",
        budget=38,
        system="禁止写入",
        steps=(
            Step(key="evidence", agent="Source", label="记录", prompt="read"),
            Step(
                key="report",
                agent="Reader",
                label="引用",
                prompt="summarize",
                recall=QUERY,
                deps=("evidence",),
            ),
        ),
        injections=(Injection(step="report", fault="worker_kill"),),
    )
    with EventStore() as store:
        runtime = Runtime(store, provider)
        parent = await runtime.run(spec)
        assert store.replay(parent)["recoveries"] == 1
        assert len(provider.inputs) == 2
        child = await runtime.fork(parent, ForkRequest(step="report", prompt="verify"))
        assert len(provider.inputs) == 3
        assert provider.inputs[1].context == provider.inputs[2].context
        for run in [parent, child]:
            assert store.replay(run)["status"] == "completed"
            extracts = [e for e in store.events(run) if e["kind"] == "memory.excerpt"]
            assert len(extracts) == 1 and extracts[0]["payload"]["key"] == "step.evidence"
            with store.edit(run) as tx:
                assert tx.memory().recall(QUERY, allowed={"step.evidence"})[0].text.endswith(SOURCE)
