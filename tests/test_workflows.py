import pytest

from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import FaultRates, ForkRequest, RunSpec
from backend.providers.simulator import Simulator
from backend.workflows import SCENARIOS, scenario


@pytest.fixture
def runtime():
    with EventStore() as store:
        yield Runtime(store, Simulator(0, 0), tools=Tools(0), retry=RetryPolicy(base_ms=0))


def report(store, run_id):
    state = store.replay(run_id)
    assert state["status"] == "completed"
    return store.event(run_id, state["steps"]["report"]["completed"])["payload"]["output"]


def test_scenarios_share_a_serializable_graph():
    assert set(SCENARIOS) == {"gateway", "inference", "warehouse"}
    default = scenario()
    assert default == scenario("gateway")
    assert (default.seed, default.policy, default.budget) == (42, "importance", 256)
    probes = {"metrics", "logs", "change", "capacity"}
    graph = [(s.key, s.agent, s.deps, s.tool) for s in default.steps]
    for name, title in SCENARIOS.items():
        spec = scenario(name)
        assert spec.title == title
        assert RunSpec.model_validate_json(spec.model_dump_json()) == spec
        assert [(s.key, s.agent, s.deps, s.tool) for s in spec.steps] == graph
        steps = {s.key: s for s in spec.steps}
        assert len(steps) == 12
        assert spec.steps[0].key == "plan" and spec.steps[-1].key == "report"
        assert {s.key for s in spec.steps if s.deps == ("plan",)} == probes
        assert set(steps["triage"].deps) == probes
        assert steps["triage"].tool == "aggregate" and steps["verify"].tool == "verify"
        for key in probes | {"mitigation"}:
            assert steps[key].tool == "read" and steps[key].evidence
            assert steps[key].importance > steps["plan"].importance
    with pytest.raises(ValueError, match="unknown scenario"):
        scenario("missing")


@pytest.mark.parametrize("name", SCENARIOS)
async def test_demo_recovers_and_reports_the_incident(runtime, name):
    spec = scenario(name)
    rid = await runtime.run(spec)
    output = report(runtime.store, rid)
    events = runtime.store.events(rid)
    assert runtime.scheduler.snapshot()["peak_running"] >= 4
    assert [
        (e["step"], e["payload"]["reason"]) for e in events if e["kind"] == "retry.scheduled"
    ] == [
        ("metrics", "rate_limit"),
        ("triage", "tool_crash"),
    ]
    assert [e["step"] for e in events if e["kind"] == "worker.killed"] == ["mitigation"]
    resumed = [e["payload"] for e in events if e["kind"] == "step.resumed"]
    assert len(resumed) == 1 and resumed[0]["reuse_tool"] and resumed[0]["reuse_llm"]
    assert runtime.provider.calls == len(spec.steps) + 1
    assert runtime.tools.calls == sum(s.tool is not None for s in spec.steps) + 1
    assert any(e["kind"] == "memory.swap_in" for e in events)
    for step in spec.steps:
        if step.key in {"metrics", "change", "capacity", "mitigation"}:
            assert step.evidence in output


@pytest.mark.parametrize("policy", ["fifo", "lru", "importance"])
async def test_quiet_drill_recalls_evidence_under_pressure(runtime, policy):
    spec = scenario(policy=policy, budget=96, seed=11, inject_demo=False)
    assert (spec.policy, spec.budget, spec.seed) == (policy, 96, 11)
    assert spec.rates == FaultRates() and not spec.injections
    assert spec.steps == scenario().steps
    rid = await runtime.run(spec)
    output = report(runtime.store, rid)
    assert all(value in output for value in ("182 ms", "846 ms", "97%", "v3.8", "回滚"))
    events = runtime.store.events(rid)
    assert not any(e["kind"] in {"retry.scheduled", "run.recovered"} for e in events)
    assert any(e["kind"] == "memory.swap_in" for e in events)


async def test_editing_release_and_mitigation_changes_the_recommendation(runtime):
    parent = await runtime.run(scenario())
    original = report(runtime.store, parent)
    assert "小流量回滚" in original

    for step, replacement in (
        ("change", "最近两周未发布，连接池配置不变"),
        ("mitigation", "尚未取得审批，暂缓回滚"),
    ):
        child = await runtime.fork(parent, ForkRequest(step=step, tool_result=replacement))
        revised = report(runtime.store, child)
        assert replacement in revised and "小流量回滚" not in revised
        if step == "change":
            assert "v3.8" not in revised
        else:
            assert "v3.8" in revised
    assert report(runtime.store, parent) == original
