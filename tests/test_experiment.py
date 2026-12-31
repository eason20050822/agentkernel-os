from collections import Counter
from pathlib import Path

import pytest

from backend.chaos.experiment import run_experiment, run_kernel, without_trials, workload
from backend.chaos.injector import Injector
from backend.chaos.metrics import BenchConfig, Trial, percentile, summarize
from backend.kernel.store import EventStore
from backend.models import FaultRates, Injection, RunSpec, Step


def test_statistics_distinguish_empty_success_set():
    stats = summarize("naive", [Trial(index=0, latency_ms=20)], 20)
    assert stats["survival"] == 0 and stats["throughput"] == 0
    assert stats["cost_per_success_usd"] is None
    assert stats["latency_ms"]["success_p50"] is None
    assert stats["latency_ms"]["p95"] == 20
    assert stats["cache_hit_rate"] is None
    assert percentile(list(range(1, 101)), 0.95) == 95


def test_workload_is_seeded_and_paired():
    jobs = workload(BenchConfig())
    assert jobs == workload(BenchConfig())
    assert len({run.seed for run in jobs}) == 100
    assert len({run.title for run in jobs}) == 3
    assert len({run.system for run in jobs}) == 2
    assert all(len(run.steps) == 12 and not run.injections for run in jobs)
    with pytest.raises(ValueError):
        BenchConfig(min_ms=51, max_ms=50)


async def test_unrecoverable_faults_consume_a_finite_budget(tmp_path):
    config = BenchConfig(
        tasks=3,
        concurrency=2,
        min_ms=0,
        max_ms=0,
        tool_ms=0,
        rates=FaultRates(worker_kill=1),
        recoveries=1,
    )
    path = tmp_path / "case.sqlite"
    result = await run_experiment(config, database=path)
    assert path.is_file()
    assert [r["completed"] for r in result["runners"]] == [0, 0, 0]
    assert result["runners"][1]["duplicate_llm"] == 3
    assert result["runners"][2]["duplicate_llm"] == 0
    with pytest.raises(FileExistsError):
        await run_experiment(config, database=Path(path))


def check_kernel_faults(path, config, reported):
    """Check the tape per attempt, including cache hits and interrupted siblings."""
    observed, draws = Counter(), set()
    failed = {"tool.failed": "tool", "llm.failed": "llm", "worker.killed": "commit"}
    completed = {"tool.completed": "tool", "llm.completed": "llm", "step.completed": "commit"}
    with EventStore(path) as store:
        for index, spec in enumerate(workload(config)):
            tape = Injector(spec.seed, spec.rates, spec.injections)
            pending, killed, hits = {}, set(), set()
            for event in store.events(f"job-{index:04}"):
                kind, step, data = event["kind"], event["step"], event["payload"]
                if kind in ("tool.started", "llm.started", "commit.started"):
                    assert step not in pending
                    phase = kind.split(".")[0]
                    fault = tape.at(step, phase, data["attempt"])
                    pending[step] = phase, data["attempt"], fault
                    if fault:
                        draws.add(fault)
                elif kind == "cache.hit":
                    assert pending[step][0] == "llm" and step not in hits
                    hits.add(step)
                elif kind in failed:
                    assert pending.pop(step) == (failed[kind], data["attempt"], data["reason"])
                    observed[data["reason"]] += 1
                    if kind == "worker.killed":
                        killed.add(step)
                elif kind in completed:
                    phase, attempt, fault = pending.pop(step)
                    assert phase == completed[kind] and data.get("attempt", attempt) == attempt
                    if kind == "llm.completed" and data["cached"]:
                        hits.remove(step)  # No provider call, so no provider failure.
                    else:
                        assert fault is None
                elif kind == "run.crashed":
                    # Sibling I/O may be cancelled before either a success or a failure.
                    assert data["step"] in killed and not hits
                    assert all(phase != "commit" for phase, _, _ in pending.values())
                    pending.clear()
                    killed.clear()
            assert not pending and not hits and not killed
    assert observed == reported
    assert draws == set(FaultRates.model_fields)


async def test_each_fault_is_really_delivered_and_recovered_without_duplicate_success(tmp_path):
    faults = tuple(FaultRates.model_fields)
    cfg = BenchConfig(tasks=len(faults), min_ms=0, max_ms=0, tool_ms=0, backoff_ms=0)
    specs = [
        RunSpec(
            title=fault,
            cache_scope=fault,
            steps=(Step(key="read", agent="reader", label="read", prompt="read", tool="read"),),
            injections=(Injection(step="read", fault=fault),),
        )
        for fault in faults
    ]
    with EventStore(tmp_path / "forced.db") as store:
        rows, _, audit = await run_kernel(cfg, specs, store)
    assert audit["verified_runs"] == len(faults)
    for fault, trial in zip(faults, rows, strict=True):
        assert trial.completed and trial.faults == {fault: 1}
        assert trial.duplicate_llm == trial.duplicate_tools == 0


async def test_seeded_model_failure_is_not_charged_on_a_warm_hit(tmp_path):
    cfg = BenchConfig(tasks=2, concurrency=1, min_ms=0, max_ms=0)
    warm = RunSpec(title="warm", steps=(Step(key="a", agent="reader", label="a", prompt="read"),))
    rates = FaultRates(malformed_json=1)
    second = warm.model_copy(update={"rates": rates})
    assert Injector(second.seed, rates).at("a", "llm", 1) == "malformed_json"
    with EventStore(tmp_path / "warm.db") as store:
        rows, _, audit = await run_kernel(cfg, [warm, second], store)
    first, hit = rows
    assert first.completed and hit.completed and audit["provider_calls"] == 1
    assert first.llm_calls == hit.cache_hits == 1
    assert not hit.faults and hit.llm_calls == hit.cost_nano == 0


@pytest.mark.stress
async def test_100_tasks_with_fault_tape_and_replay(tmp_path):
    """Exercise all three actual 100-job arms, including SQLite WAL and billing."""
    config = BenchConfig()
    database = tmp_path / "fault-tape.db"
    report = await run_experiment(config, database=database)
    naive, retry, kernel = report["runners"]
    assert [x["key"] for x in report["runners"]] == ["naive", "retry", "kernel"]
    assert "trials" not in without_trials(report)
    for summary in report["runners"]:
        rows = report["trials"][summary["key"]]
        assert len(rows) == summary["tasks"] == 100
        assert [r["index"] for r in rows] == list(range(100))
        assert sum(r["completed"] for r in rows) == summary["completed"]
        assert sum(r["cost_nano"] for r in rows) / 1e9 == summary["cost_usd"]
        assert summary["latency_ms"]["p50"] <= summary["latency_ms"]["p95"]
    assert naive["completed"] < retry["completed"]
    assert retry["duplicate_llm"] and retry["duplicate_tools"]
    assert kernel["completed"] == 100
    assert kernel["duplicate_llm"] == kernel["duplicate_tools"] == 0
    assert kernel["recoveries"] and kernel["replay_tokens"]
    assert kernel["cache_hits"] and kernel["cost_usd"] < retry["cost_usd"]
    assert set(retry["faults"]) == set(FaultRates.model_fields)
    check_kernel_faults(database, config, kernel["faults"])
    assert report["audit"]["verified_runs"] == 100
    assert report["audit"]["sqlite_check"] == "ok"
    assert 1 < report["audit"]["peak_running"] <= report["config"]["concurrency"]
    assert report["audit"]["archive_rows"] == 1200
    assert len(report["vmm"]) == 3
