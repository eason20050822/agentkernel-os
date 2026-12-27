"""Contracts for paired VMM memory traces, gold answers and pooled measurements."""

import json
import sqlite3
from dataclasses import replace

import pytest

from backend.chaos import memory_bench as bench
from backend.kernel.tokens import count_tokens
from backend.kernel.vmm import VMM


def test_trace_has_unique_held_out_answers_and_real_distractors():
    kinds = set()
    for seed in range(7):
        facts, trace = bench._workload(seed, 50)
        assert (facts, trace) == bench._workload(seed, 50)
        assert (facts, trace) != bench._workload(seed + 1, 50)
        assert len(trace) == 50
        for fact in facts:
            assert [other.key for other in facts if fact.answer in other.text] == [fact.key]
            assert all(fact.answer not in step.noise for step in trace)
            assert all(fact.answer not in step.target.query for step in trace)
            assert fact.key not in fact.query
            if fact.location == "report":
                assert count_tokens(fact.text) > 256
            if fact.location == "middle":
                assert 0.33 < fact.text.index(fact.answer) / len(fact.text) < 0.67

        for start in range(0, 50, 10):
            hot = {
                p.target.key for i, p in enumerate(trace) if start <= i < start + 10 and i % 4 != 3
            }
            assert len(hot) <= 2
        seen = []
        for probe in trace:
            kinds.add(probe.group)
            seen.append(probe.noise)
            service, setting = probe.target.query.split()
            assert service in probe.target.text and setting in probe.target.text
            assert all(setting not in text for text in seen)
            if probe.target.location == "middle":
                competition = any(service in text for text in seen)
                assert competition == (probe.group == "middle_contested")
    assert kinds == {"lead", "middle_clean", "middle_contested", "report"}


def test_default_memory_bench_counts_and_context():
    rows = bench.run_memory_bench()
    assert [row["policy"] for row in rows] == ["fifo", "lru", "importance"]
    json.dumps(rows, allow_nan=False)
    groups = ("lead", "middle_clean", "middle_contested", "report")
    for row in rows:
        assert (row["seed"], row["steps"], row["trials"], row["budget"]) == (20261228, 50, 10, 256)
        n = row["probes"]
        assert n == row["hits"] + row["faults"] + row["misses"] == 500
        assert row["faults"] >= row["swap_ins"] > 0
        assert row["swap_outs"] >= row["evictions"] > 0
        assert row["hit_rate"] == row["hits"] / n
        assert row["l1_residency_rate"] == row["resident"] / n
        assert row["recall_rate"] == row["recalled"] / n
        assert row["retention_rate"] == row["retained"] / n
        assert all(0 <= value <= 1 for key, value in row.items() if key.endswith("_rate"))
        assert row["compression_ratio"] == row["l2_original_tokens"] / row["l2_tokens"] > 1
        assert 0 < row["p50_ms"] <= row["p95_ms"]
        for metric in ("probes", "resident", "recalled", "cold_recalled", "retained"):
            assert row[metric] == sum(row[f"{group}_{metric}"] for group in groups)
        assert 0 <= row["cold_recalled"] <= n - row["resident"]
        assert row["middle_clean_recalled"] == row["middle_clean_probes"] > 0
        assert row["middle_contested_probes"] > 0
        assert row["report_recalled"] == row["report_probes"] > 0
        assert row["report_resident"] == row["report_retained"] == 0
    for group in groups:
        assert len({row[f"{group}_probes"] for row in rows}) == 1


def test_paired_sqlite_runs_and_nearest_rank_latency(monkeypatch):
    runs = []

    class RecordingVMM(VMM):
        def __init__(self, budget, policy, *, connection):
            assert isinstance(connection, sqlite3.Connection)
            super().__init__(budget, policy, connection=connection)
            self.trace = []
            runs.append((policy, connection, self.trace))

        def put(self, key, text, *, importance):
            self.trace.append((key, text, importance))
            return super().put(key, text, importance=importance)

        def recall(self, query, k):
            assert k == 1
            self.trace.append(query)
            return super().recall(query, k)

    # Each policy gets 1..10 ms then 11..20 ms. Pool requests across trials.
    ticks = iter(
        t
        for start in (1, 11)
        for _ in range(3)
        for ms in range(start, start + 10)
        for t in (0, ms * 1_000_000)
    )
    monkeypatch.setattr(bench, "VMM", RecordingVMM)
    monkeypatch.setattr(bench, "perf_counter_ns", ticks.__next__)
    rows = bench.run_memory_bench(seed=17, trials=2, steps=10)
    assert len(runs) == 6
    for i in (0, 3):
        assert runs[i][2] == runs[i + 1][2] == runs[i + 2][2]
    assert runs[0][2] != runs[3][2]
    for _, db, _ in runs:
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
    for row in rows:
        assert (row["p50_ms"], row["p95_ms"]) == (10, 19)
    assert next(ticks, None) is None


def test_small_budget_replays_identically_except_wall_time():
    params = dict(seed=41, budget=1, trials=2, steps=15)
    first = bench.run_memory_bench(**params)
    second = bench.run_memory_bench(**params)
    for row in first + second:
        assert row["l1_residency_rate"] == row["retention_rate"] == row["hit_rate"] == 0
        assert row["recalled"] == row["cold_recalled"] > 0
        del row["p50_ms"], row["p95_ms"]
    assert first == second


@pytest.mark.parametrize("corruption", [{"key": "other"}, {"text": "excerpt without the value"}])
def test_top_one_requires_both_id_and_answer_even_on_a_hit(monkeypatch, corruption):
    class CorruptResult(VMM):
        def recall(self, query, k):
            (page,) = super().recall(query, k)
            return [replace(page, **corruption)]

    monkeypatch.setattr(bench, "VMM", CorruptResult)
    for row in bench.run_memory_bench(steps=1, trials=1, budget=8192):
        assert row["recalled"] == 0
        assert row["hits"] == row["resident"] == row["retained"] == 1
        assert row["l2_tokens"] == row["l2_original_tokens"] == 0
        assert row["compression_ratio"] == 1
        assert row["compression_saving_rate"] == 0


@pytest.mark.parametrize(
    "name,value",
    [("seed", 1.0), ("steps", False), ("steps", 0), ("trials", -1), ("budget", 0)],
)
def test_invalid_experiment_parameters(name, value):
    with pytest.raises(ValueError, match=name):
        bench.run_memory_bench(**{name: value})
