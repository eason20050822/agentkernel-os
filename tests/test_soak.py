import json
import tracemalloc
from pathlib import Path

import pytest

from backend.chaos import soak
from backend.models import FaultRates

NO_RANDOM = "--rate-limit 0 --timeout 0 --tool-crash 0 --malformed-json 0 --worker-kill 0".split()


def test_long_dag_connected_fan_out_fan_in_and_rotating_crash():
    cfg = soak.SoakConfig(width=2, steps=50)
    steps = soak._steps(cfg.steps)
    ancestors = {}
    depths = {}
    for node in steps:
        ancestors[node.key] = set(node.deps).union(*(ancestors[d] for d in node.deps))
        depths[node.key] = 1 + max((depths[d] for d in node.deps), default=0)
    assert len(ancestors[steps[-1].key]) == 49
    assert depths[steps[-1].key] == 40
    assert len({node.agent for node in steps}) == 5
    assert steps[1].deps == steps[2].deps == (steps[0].key,)
    assert steps[3].deps == (steps[1].key, steps[2].key)
    first, second = [list(soak._workload(cfg, i, steps).values()) for i in range(2)]
    assert first[0].injections[0].step == "s003" and not first[1].injections
    assert second[1].injections[0].step == "s008" and not second[0].injections
    assert len({spec.seed for spec in first + second}) == 4


def test_cli_reopens_one_private_store_and_audits_all_batches(tmp_path, monkeypatch):
    opens = []

    class ObservedStore(soak.EventStore):
        def __init__(self, path):
            opens.append(Path(path))
            super().__init__(path)

    monkeypatch.setattr(soak, "EventStore", ObservedStore)
    monkeypatch.setattr(soak.tempfile, "tempdir", str(tmp_path))
    output = tmp_path / "reports" / "soak.json"
    args = "--rounds 2 --batches 1 --width 2 --steps 8 --concurrency 3 --budget 96".split()
    assert soak.main([*args, "--seed", "2147483647", *NO_RANDOM, "--output", str(output)]) == 0
    assert len(opens) == 5 and len(set(opens)) == 1
    assert tmp_path in opens[0].parents and not opens[0].parent.exists()
    assert list(tmp_path.iterdir()) == [output.parent]
    doc = json.loads(output.read_text(encoding="utf-8"))
    summary, audit, rows = doc["summary"], doc["audit"], doc["trials"]
    assert [r["seed"] for r in rows] == [2147483647, 0, 1, 2]
    assert all(r["completed_steps"] == 8 and r["committed_effects"] == 16 for r in rows)
    assert all(len(row["head_hash"]) == 64 for row in rows)
    assert summary["completed"] == audit["verified_runs"] == 4
    assert summary["committed_effects"] == 64
    assert summary["forced_kills"] == summary["recoveries"] == audit["resumed_after_reopen"] == 2
    assert summary["random_kills"] == summary["failed"] == 0
    assert summary["faults"] == {"worker_kill": 2}
    assert summary["throughput"] > 0
    assert 0 < summary["latency_ms"]["p50"] <= summary["latency_ms"]["p95"]
    assert audit["provider_calls"] == audit["tool_calls"] == audit["archive_rows"] == 32
    assert audit["duplicate_effects"] == audit["pending_runs"] == 0
    assert audit["event_count"] == sum(r["event_count"] for r in rows)
    assert audit["event_count"] == sum(audit["event_kinds"].values())
    assert audit["checkpoint_rows"] == audit["event_kinds"]["step.started"] == 32
    assert audit["memory_images"] == sum(r["memory_images"] for r in rows)
    assert audit["event_kinds"]["step.resumed"] == 2
    assert audit["sqlite_check"] == "ok" and audit["reopens"] == 4
    assert 0 < audit["max_window_tokens"] <= 96
    assert 0 < audit["max_resident_tokens"] <= 96
    assert (
        0 < audit["final_disk"]["db_bytes"] <= audit["peak_disk_bytes"] <= audit["disk_limit_bytes"]
    )
    assert audit["peak_running"] == 3
    assert [b["round"] for b in doc["batches"]] == [1, 2]
    for batch in doc["batches"]:
        assert [p["runs"] for p in batch["phases"]] == [2, 1]
        for phase in batch["phases"]:
            scheduler = phase["scheduler"]
            assert scheduler["ready"] == scheduler["running"] == scheduler["active_runs"] == 0
            assert phase["wal"]["busy"] == 0
            assert phase["wal"]["checkpointed"] == phase["wal"]["frames"]
            assert phase["before_checkpoint"]["wal_bytes"] > 0


@pytest.mark.parametrize(
    ("rates", "failure", "recoveries", "effects"),
    [
        (FaultRates(timeout=1), "timeout", 0, 1),
        (FaultRates(tool_crash=1), "tool_crash", 0, 0),
        (FaultRates(worker_kill=1), "recovery_limit", 1, 2),
    ],
)
async def test_terminal_failures_and_partial_receipts_counted(rates, failure, recoveries, effects):
    config = soak.SoakConfig(batches=1, width=1, steps=4, attempts=2, recoveries=1, rates=rates)
    doc = await soak.run_soak(config)
    summary = doc["summary"]
    assert summary["failures_by_reason"] == {failure: 1}
    assert summary["completed"] == summary["completed_steps"] == summary["throughput"] == 0
    assert summary["failed"] == 1
    assert summary["latency_ms"]["success_p95"] is None
    assert summary["recoveries"] == recoveries
    assert summary["committed_effects"] == effects
    if recoveries:
        assert summary["random_kills"] == 2
        assert doc["audit"]["provider_calls"] == doc["audit"]["tool_calls"] == 1
    else:
        assert summary["faults"] == {failure: 2}
        assert summary["retries"] == 1
    assert doc["audit"]["duplicate_effects"] == doc["audit"]["pending_runs"] == 0


def test_no_recovery_budget_does_not_report_a_successful_resume(capsys):
    args = "--batches 1 --width 1 --steps 4 --recoveries 0 --trace-memory".split()
    prior = tracemalloc.is_tracing()
    assert soak.main([*args, *NO_RANDOM]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["summary"]["failures_by_reason"] == {"recovery_limit": 1}
    assert doc["summary"]["forced_kills"] == doc["audit"]["pending_on_reopen"] == 1
    assert doc["summary"]["recoveries"] == doc["audit"]["resumed_after_reopen"] == 0
    assert doc["summary"]["completed_steps"] == 3
    assert doc["summary"]["committed_effects"] == 8
    if not prior:
        assert doc["measurement"]["peak_traced_python_bytes_including_audit"] > 0
    assert tracemalloc.is_tracing() == prior


async def test_audit_rejects_duplicate_effect_and_cleans_up(tmp_path, monkeypatch):
    events = soak.EventStore.events

    def duplicate(self, *args, **kwargs):
        log = events(self, *args, **kwargs)
        log.insert(-1, next(e for e in log if e["kind"] == "tool.completed"))
        return log

    monkeypatch.setattr(soak.EventStore, "events", duplicate)
    monkeypatch.setattr(soak.tempfile, "tempdir", str(tmp_path))
    prior = tracemalloc.is_tracing()
    cfg = soak.SoakConfig(batches=1, width=1, steps=4, rates=FaultRates(), trace_memory=True)
    with pytest.raises(soak.IntegrityError, match="duplicate committed effect"):
        await soak.run_soak(cfg)
    assert not list(tmp_path.iterdir())
    assert tracemalloc.is_tracing() == prior


def test_disk_limit_aborts_mid_batch_without_publishing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(soak.tempfile, "tempdir", str(tmp_path))
    output = tmp_path / "failed.json"
    args = "--max-disk-mb 1 --batches 1 --width 2 --steps 24".split()
    with pytest.raises(SystemExit) as error:
        soak.main([*args, *NO_RANDOM, "--output", str(output)])
    assert error.value.code == 1
    assert "disk limit 1 MiB" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "args",
    [
        "--steps 3",
        "--steps 129",
        "--max-disk-mb 0",
        "--delay-ms -1",
        "--worker-kill nan",
        "--width 0",
        "--rounds 0",
        "--output existing.json",
        "--output data.db",
    ],
)
def test_invalid_settings_and_conflicting_outputs_rejected(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "existing.json"
    existing.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        soak.main(args.split())
    assert error.value.code == 2
    assert existing.read_text(encoding="utf-8") == "keep"
    assert list(tmp_path.iterdir()) == [existing]
