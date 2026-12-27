import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend.chaos import memory_bench
from backend.chaos import run_stress_bench as cli
from backend.chaos.experiment import without_trials
from backend.chaos.metrics import RUNNERS, BenchConfig
from backend.chaos.report import APPENDIX_MARKER, render_report

FAST = (
    "--tasks 3 --seed 24 --concurrency 2 --min-ms 0 --max-ms 0 --tool-ms 0 --backoff-ms 0".split()
)


def test_benchmark_writes_paired_trials_public_summary_and_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ROOT", tmp_path / "project")
    output = tmp_path / "run"
    rates = "--rate-limit 0 --timeout 0 --malformed-json 0 --tool-crash 0 --worker-kill 0".split()
    assert cli.main([*FAST, *rates, "--output-dir", str(output), "--database", "test.db"]) == 0
    assert not cli.ROOT.exists()
    results, public, markdown = cli.output_paths(output)
    assert set(output.iterdir()) == {results, public, markdown, output / "test.db"}
    raw = json.loads(results.read_text(encoding="utf-8"))
    summary = json.loads(public.read_text(encoding="utf-8"))
    report = markdown.read_text(encoding="utf-8")
    assert summary == without_trials(raw)
    assert report == render_report(summary)
    assert raw["config"]["seed"] == 24
    assert raw["config"]["concurrency"] == 2
    assert all(rate == 0 for rate in raw["config"]["rates"].values())
    assert list(raw["trials"]) == list(RUNNERS)
    console = capsys.readouterr().out
    for row in raw["runners"]:
        trials = raw["trials"][row["key"]]
        assert [r["index"] for r in trials] == [0, 1, 2]
        assert all(t["completed"] for t in trials)
        assert row["completed"] == 3 and row["label"] in console
        assert row["cost_usd"] == sum(t["cost_nano"] for t in trials) / 1e9
        assert f"| {row['label']} | 3 / 3 | 100.00% |" in report
        assert f"{row['cost_per_success_usd']:.9f}" in report
        assert f"{row['latency_ms']['success_p95']:.3f}" in report
    assert {r["policy"] for r in raw["vmm"]} == {"fifo", "lru", "importance"}
    assert all(r["steps"] == 50 and r["probes"] == 50 * r["trials"] for r in raw["vmm"])
    assert "每轮 50 步" in report
    assert "推理可见率" in report
    for row in summary["vmm"]:
        assert f"{row['report_visible']} / {row['report_probes']}" in report
        cold = row["middle_contested_probes"] - row["middle_contested_resident"]
        assert cold and f"{row['middle_contested_cold_recalled']} / {cold}" in report
    kernel = next(row for row in summary["runners"] if row["key"] == "kernel")
    strong_usd = (2.50 * kernel["input_tokens"] + 10 * kernel["output_tokens"]) / 1_000_000
    routing = round(1 - kernel["cost_usd"] / strong_usd, 6)
    assert f"仅路由节省 **{routing:.2%}**" in report
    assert f"综合节省 **{kernel['cost_saving']:.2%}**" in report
    with closing(sqlite3.connect(output / "test.db")) as db:
        assert (
            db.execute("SELECT count(*) FROM events").fetchone()[0] == raw["audit"]["event_count"]
        )
    assert raw["audit"]["verified_runs"] == 3
    assert raw["audit"]["sqlite_check"] == "ok"

    appendix = "\n## Wave 6 · v1 → v2\n\n保留本节。\n"
    markdown.write_text(f"旧正文\n{APPENDIX_MARKER}{appendix}", encoding="utf-8")
    cli.write_results(raw, output)
    updated = markdown.read_text(encoding="utf-8")
    assert updated.count(APPENDIX_MARKER) == 1 and updated.endswith(appendix)
    assert "旧正文" not in updated


def test_failed_jobs_have_no_success_latency_or_cost_per_success(tmp_path, monkeypatch, capsys):
    bench = memory_bench.run_memory_bench
    monkeypatch.setattr(memory_bench, "run_memory_bench", lambda seed: bench(seed=seed, trials=1))
    args = [*FAST, "--rate-limit", "1", "--attempts", "1", "--quiet", "--output-dir", str(tmp_path)]
    assert cli.main(args) == 0
    assert not capsys.readouterr().out
    results, _, markdown = cli.output_paths(tmp_path)
    raw = json.loads(results.read_text(encoding="utf-8"))
    report = markdown.read_text(encoding="utf-8")
    for row in raw["runners"]:
        assert row["survival"] == row["throughput"] == 0
        assert row["cost_per_success_usd"] is None
        assert row["latency_ms"]["success_p50"] is row["latency_ms"]["success_p95"] is None
        assert row["cost_saving"] is None
    assert sum("| — | — |" in line for line in report.split("## 模拟费用")[0].splitlines()) == 3
    assert report.count("| 0.000000000 | — | 0.000000000 | — |") == 3
    assert "仅路由节省 **—**" in report and "续传节省 **—**" in report


def test_default_paths_and_config_use_project_root(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)

    async def experiment(config, *, progress, database):
        assert config == BenchConfig() and config.tasks == 100
        assert database is progress is None
        return {"trials": {}}

    monkeypatch.setattr(cli, "run_experiment", experiment)
    monkeypatch.setattr(cli, "render_report", lambda report, previous: "report")
    assert cli.main(["--quiet"]) == 0
    assert (tmp_path / "backend/chaos/results.json").is_file()
    assert (tmp_path / "frontend/src/data/benchmark.json").is_file()
    assert (tmp_path / "docs/CHAOS_BENCHMARK_REPORT.md").is_file()


@pytest.mark.parametrize(
    "arguments",
    [
        "--tasks 0",
        "--concurrency 0",
        "--seed -1",
        "--min-ms 2 --max-ms 1",
        "--rate-limit 1.1",
        "--worker-kill nan",
        "--timeout -1",
        "--database ../escape.db",
        "--database .",
        "--database results.json",
        "--database benchmark.json/run.db",
        "--database existing.db",
    ],
)
def test_invalid_settings_and_unsafe_database_paths_fail_early(tmp_path, arguments):
    original = tmp_path / "existing.db"
    original.write_bytes(b"unchanged")
    with pytest.raises(SystemExit) as exiting:
        cli.main(["--output-dir", str(tmp_path), *arguments.split()])
    assert exiting.value.code == 2
    assert list(tmp_path.iterdir()) == [original]
    assert original.read_bytes() == b"unchanged"


def test_atomic_publish_cleans_up_temporary_files_on_failure(tmp_path, monkeypatch):
    paths = cli.output_paths(tmp_path)
    for path in paths:
        path.write_text("old", encoding="utf-8")

    def fail_replace(source, destination):
        assert source.parent == destination.parent
        assert source.read_text(encoding="utf-8").endswith("\n")
        raise PermissionError("in use")

    monkeypatch.setattr(Path, "replace", fail_replace)
    monkeypatch.setattr(cli, "render_report", lambda report, previous: "new\n")
    with pytest.raises(PermissionError, match="in use"):
        cli.write_results({"trials": {}}, tmp_path)
    assert set(tmp_path.iterdir()) == set(paths)
    assert all(path.read_text(encoding="utf-8") == "old" for path in paths)
