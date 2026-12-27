import json
import re
from copy import deepcopy

import pytest

from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import ForkRequest, Injection, RunSpec, Step
from backend.providers.simulator import Simulator
from backend.telemetry import chrome_trace, derive_spans
from backend.workflows import scenario


@pytest.fixture
def runtime():
    with EventStore() as store:
        yield Runtime(store, Simulator(0, 0), tools=Tools(0), retry=RetryPolicy(base_ms=0))


async def test_demo_recovery_accounts_once_and_exports_separate_parallel_lanes(runtime):
    spec = scenario()
    rid = await runtime.run(spec, run_id="demo")
    run, events = runtime.store.get(rid), runtime.store.events(rid)
    original = deepcopy((run, events))
    spans = derive_spans(run, events)
    assert spans == derive_spans(run, events)
    assert (run, events) == original
    assert len({s["trace_id"] for s in spans}) == 1
    assert re.fullmatch("[a-f0-9]{32}", spans[0]["trace_id"])
    by_id = {s["span_id"]: s for s in spans}
    assert len(by_id) == len(spans)
    assert all(re.fullmatch("[a-f0-9]{16}", sid) for sid in by_id)
    assert (
        sum(s["tokens"] for s in spans)
        == run["state"]["input_tokens"] + run["state"]["output_tokens"]
    )
    assert sum(s["cost_nano"] for s in spans) == run["state"]["cost_nano"]
    for span in spans:
        assert span["start_seq"] <= span["end_seq"]
        if span["kind"] == "step":
            assert span["parent_id"] is None
        else:
            parent = by_id[span["parent_id"]]
            assert parent["kind"] == "step" and parent["step"] == span["step"]
            assert parent["start_seq"] < span["start_seq"] <= span["end_seq"] < parent["end_seq"]
    assert [(s["name"], s["fault"]) for s in spans if s["kind"] == "retry"] == [
        ("retry.llm", "rate_limit"),
        ("retry.tool", "tool_crash"),
    ]
    lost, tool, llm, resumed = [s for s in spans if s["step"] == "mitigation"]
    assert (lost["status"], lost["fault"], lost["attempt"]) == ("error", "worker_kill", 1)
    assert tool["parent_id"] == llm["parent_id"] == lost["span_id"]
    assert resumed["status"] == "ok" and resumed["attempt"] == 2
    assert resumed["name"] == lost["name"] and resumed["tokens"] == 0

    trace = chrome_trace(run, events)
    raw = json.dumps(trace, ensure_ascii=False)
    assert all(step.prompt not in raw for step in spec.steps)
    assert all(step.evidence not in raw for step in spec.steps if step.evidence)
    assert all(k not in raw for k in ("effect_key", "tool_result", "context", "output"))
    records = json.loads(raw)["traceEvents"]
    assert [r["args"] for r in records] == spans
    assert len({r["tid"] for r in records}) == len(spec.steps)
    for record, span in zip(records, spans, strict=True):
        assert record["ph"] == "X" and record["cat"] == span["kind"]
        assert record["ts"] == span["start_ms"] * 1000
        assert record["dur"] == span["duration_ms"] * 1000


async def test_cache_and_fork_are_zero_charge_and_have_distinct_traces(runtime):
    spec = scenario(inject_demo=False)
    await runtime.run(spec)
    rid = await runtime.run(spec)
    store = runtime.store
    run, events = store.get(rid), store.events(rid)
    spans = derive_spans(run, events)
    assert all(s["cached"] == (s["kind"] != "tool") for s in spans)
    assert all(s["tokens"] == s["cost_nano"] == 0 for s in spans)
    hit = next(i for i, e in enumerate(events) if e["kind"] == "cache.hit")
    live = derive_spans(run, events[: hit + 1])
    assert live[-1]["cached"] and live[-1]["status"] == "running"
    assert live[-1]["span_id"] == spans[1]["span_id"] and live[-1]["end_seq"] is None

    fork = await runtime.fork(rid, ForkRequest(step="report", tier="strong"))
    branch = derive_spans(store.get(fork), store.events(fork))
    assert branch[0]["trace_id"] != spans[0]["trace_id"]
    inherited = [s for s in branch if s["status"] == "inherited"]
    assert len(inherited) == len(spec.steps) - 1
    for span in inherited:
        assert span["kind"] == "step" and span["start_seq"] == span["end_seq"]
        assert span["duration_ms"] == span["tokens"] == span["cost_nano"] == 0
    assert all(s["step"] == "report" for s in branch if s["status"] != "inherited")


async def test_repeated_billable_failures_stay_on_their_own_attempts(runtime):
    spec = RunSpec(
        title="retries",
        steps=(Step(key="a", label="A", prompt="private", agent="planner"),),
        injections=tuple(Injection(step="a", fault="malformed_json", attempt=i) for i in (1, 2)),
    )
    rid = await runtime.run(spec)
    run = runtime.store.get(rid)
    parent, first, wait1, second, wait2, success = derive_spans(run, runtime.store.events(rid))
    assert parent["status"] == "ok" and parent["fault"] is None
    for i, (failed, wait) in enumerate(((first, wait1), (second, wait2)), 1):
        assert failed["attempt"] == wait["attempt"] == i
        assert failed["status"] == "error" and failed["tokens"] and failed["cost_nano"]
        assert wait["fault"] == failed["fault"] == "malformed_json"
        assert wait["status"] == "ok"
    assert success["status"] == "ok" and success["attempt"] == 3
    assert (
        first["cost_nano"] + second["cost_nano"] + success["cost_nano"] == run["state"]["cost_nano"]
    )


def timeline(*rows):
    """Sparse global sequence numbers, fixed millisecond offsets for boundary checks."""
    return [
        dict(
            seq_id=i * 3,
            at_ms=100 + offset,
            kind=kind,
            step=key,
            payload=data,
            input_tokens=0,
            output_tokens=0,
            cost_nano=0,
        )
        for i, (offset, kind, key, data) in enumerate(rows, 1)
    ]


RUN = {"run_id": "test", "created_ms": 100}


def test_interleaved_retries_end_on_their_own_dispatch_and_siblings_cancel():
    events = timeline(
        (3, "step.started", "a", {"label": "A"}),
        (4, "circuit.open", "a", {"attempt": 1}),
        (6, "retry.scheduled", "a", {"phase": "route", "attempt": 1, "reason": "circuit_open"}),
        (7, "step.started", "b", {"label": "B"}),
        (8, "tool.started", "b", {"tool": "read", "attempt": 1}),
        (10, "circuit.open", "a", {"attempt": 2}),
        (12, "retry.scheduled", "a", {"phase": "route", "attempt": 2, "reason": "circuit_open"}),
        (24, "circuit.open", "a", {"attempt": 3}),
        (25, "run.failed", None, {"reason": "circuit_open"}),
    )
    assert derive_spans(RUN, []) == []
    live = derive_spans(RUN, events[:5])
    assert [s["duration_ms"] for s in live] == [5, 2, 1, 0]
    assert all(s["status"] == "running" and s["end_seq"] is None for s in live)
    a, first, b, tool, second = derive_spans(RUN, events)
    assert a["status"] == "error" and a["fault"] == "circuit_open"
    assert first["start_ms"] == 6 and first["duration_ms"] == 4
    assert second["start_ms"] == 12 and second["duration_ms"] == 12
    assert first["end_seq"] == 18 and second["end_seq"] == 24
    assert tool["status"] == b["status"] == "cancelled"
    assert b["end_seq"] == tool["end_seq"] == a["end_seq"] == 27


def test_process_loss_excludes_downtime_and_cancel_closes_resumed_attempt():
    events = timeline(
        (2, "step.started", "a", {"label": "A"}),
        (3, "llm.started", "a", {"attempt": 1, "tier": "fast"}),
        (4, "memory.swap_out", "b", {}),
        (500, "run.recovered", None, {}),
        (510, "step.resumed", "a", {}),
        (511, "llm.started", "a", {"attempt": 2, "tier": "strong"}),
        (513, "run.cancelled", None, {}),
    )
    spans = derive_spans(RUN, events)
    assert [s["duration_ms"] for s in spans] == [2, 1, 3, 2]
    assert [s["attempt"] for s in spans] == [1, 1, 2, 2]
    assert all(s["status"] == "cancelled" for s in spans)
    assert spans[3]["parent_id"] == spans[2]["span_id"] != spans[0]["span_id"]


async def test_resume_at_attempt_limit_cancels_inflight_sibling(runtime):
    store = runtime.store
    rid = store.create(
        RunSpec(
            title="interrupted",
            steps=(
                Step(key="b", label="B", agent="critic", prompt="busy"),
                Step(key="a", label="A", agent="planner", prompt="exhausted"),
            ),
        )
    )
    with store.edit(rid) as tx:
        tx.append("run.started")
        tx.append("step.started", "a", {"label": "A", "context": "checkpoint"})
        tx.append("llm.started", "a", {"attempt": 1, "tier": "fast"})
    worker = Runtime(store, Simulator(100, 100), retry=RetryPolicy(attempts=1))
    run = await worker.execute(rid)
    _, _, sibling, call, resumed = derive_spans(run, store.events(rid))
    assert resumed["status"] == "error" and resumed["fault"] == "model_attempt_limit"
    assert sibling["status"] == call["status"] == "cancelled"


def test_run_failure_without_effect_receipt_propagates_to_open_spans():
    events = timeline(
        (2, "step.started", "a", {"label": "A"}),
        (3, "tool.started", "a", {"attempt": 1, "tool": "read"}),
        (5, "run.failed", None, {"reason": "internal_error"}),
    )
    parent, child = derive_spans(RUN, events)
    assert parent["status"] == child["status"] == "error"
    assert parent["fault"] == child["fault"] == "internal_error"
