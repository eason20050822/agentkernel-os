"""The writer creates temporary fixtures only. The verifier must need no project imports."""

import json
import subprocess
import sys

import pytest

from backend.chaos import memory_bench, run_stress_bench
from scripts import verify_benchmark as verify


def _generate(directory, rate_limit=0):
    bench = memory_bench.run_memory_bench
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            memory_bench, "run_memory_bench", lambda seed: bench(seed=seed, trials=1, steps=6)
        )
        args = (
            "--quiet --tasks 4 --seed 24 --concurrency 2 --attempts 1 --min-ms 0 --max-ms 0 "
            "--tool-ms 0 --backoff-ms 0 --timeout 0 --malformed-json 0 --tool-crash 0 "
            "--worker-kill 0 --rate-limit"
        ).split()
        assert run_stress_bench.main([*args, str(rate_limit), "--output-dir", str(directory)]) == 0


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    folder = tmp_path_factory.mktemp("verified")
    _generate(folder)
    return {path.name: path.read_bytes() for path in folder.iterdir()}


@pytest.fixture
def sample(source, tmp_path):
    for name, contents in source.items():
        (tmp_path / name).write_bytes(contents)
    return json.loads(source["results.json"])


def _save_both(data, directory):
    # Matching public and private JSON cannot hide errors in the producer's calculations.
    for name in ("results.json", "benchmark.json"):
        doc = data if name == "results.json" else {k: v for k, v in data.items() if k != "trials"}
        (directory / name).write_text(json.dumps(doc), encoding="utf-8")


def _failure(directory, capsys, diagnostic):
    assert verify.main(["--output-dir", str(directory)]) == 1
    captured = capsys.readouterr()
    assert diagnostic in captured.err and "Traceback" not in captured.err
    assert not captured.out


def test_standalone_cli_read_only_without_site_packages(sample, tmp_path):
    def snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}

    before = snapshot()
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-S",
            "-m",
            "scripts.verify_benchmark",
            "--output-dir",
            str(tmp_path),
        ],
        cwd=verify.ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "3 runners x 4 tasks" in result.stdout
    assert snapshot() == before


def test_default_paths_metadata_and_appendix(sample, tmp_path, monkeypatch):
    sample["metadata"] = {"environment": {"python": "example"}}
    _save_both(sample, tmp_path)
    root = tmp_path / "project"
    for name in verify.FILES:
        path = root / name
        path.parent.mkdir(parents=True)
        path.write_bytes((tmp_path / path.name).read_bytes())
    with (root / verify.FILES[-1]).open("a", encoding="utf-8") as file:
        file.write("\n| 执行器 | 成功 / 总数 |\n| Naive-Runner | 999 / 999 |\n")
    monkeypatch.setattr(verify, "ROOT", root)
    assert verify.main([]) == 0


def test_nearest_rank_and_failed_jobs_still_billed(sample, tmp_path):
    for trial, elapsed in zip(sample["trials"]["naive"], (4.0, 1.0, 2.0, 3.0), strict=True):
        trial.update(latency_ms=elapsed, completed=elapsed in (1, 4))
    summary = sample["runners"][0]
    summary.update(
        completed=2,
        survival=0.5,
        wall_ms=10.0,
        throughput=200.0,
        cost_per_success_usd=round(summary["cost_usd"] / 2, 9),
        latency_ms={"p50": 2.0, "p95": 4.0, "success_p50": 1.0, "success_p95": 4.0},
    )
    run_stress_bench.write_results(sample, tmp_path)
    assert verify.main(["--output-dir", str(tmp_path)]) == 0


def test_all_failed_zero_cost_and_empty_denominators(tmp_path, capsys):
    _generate(tmp_path, rate_limit=1)
    data = json.loads((tmp_path / "results.json").read_bytes())
    assert all(r["completed"] == 0 and r["cost_usd"] == 0 for r in data["runners"])
    assert verify.main(["--output-dir", str(tmp_path)]) == 0
    capsys.readouterr()
    data["runners"][0]["latency_ms"]["success_p95"] = 0.0
    _save_both(data, tmp_path)
    _failure(tmp_path, capsys, "success_p95")


def test_v1_without_visibility_metrics(sample, tmp_path):
    # The v1 tables omit the visibility rate and the last report fraction.
    sample["version"] = "v1"
    sample["audit"]["cache"].pop("coalesced_hits", None)
    for vm in sample["vmm"]:
        for field in list(vm):
            if "visible" in field:
                del vm[field]
    _save_both(sample, tmp_path)
    report = tmp_path / "CHAOS_BENCHMARK_REPORT.md"
    lines = []
    column = None
    for line in report.read_text(encoding="utf-8").replace("报告 · v2", "报告 · v1").splitlines():
        if not line.startswith("|"):
            column = None
        elif line.startswith("| 策略 | 探测数"):
            column = -4
        elif line.startswith("| 策略 | 首段"):
            column = -2
        if column:
            cells = line.split("|")
            del cells[column]
            line = "|".join(cells)
        lines.append(line.replace("，并发合并 0 次", ""))
    report.write_text("\n".join(lines), encoding="utf-8")
    assert verify.main(["--output-dir", str(tmp_path)]) == 0


def test_coalesced_hit_reconciles_as_third_hit_category(sample, tmp_path, capsys):
    trial = sample["trials"]["kernel"][0]
    summary = sample["runners"][2]
    cache = sample["audit"]["cache"]
    for row in (trial, summary):
        row["cache_hits"] += 1
        row["cache_lookups"] += 1
        row["cache_saved_tokens"] += 1
    trial["baseline_nano"] += 2500
    baseline = sum(r["baseline_nano"] for r in sample["trials"]["kernel"])
    cost = sum(r["cost_nano"] for r in sample["trials"]["kernel"])
    summary["baseline_usd"] = baseline / 1e9
    summary["cost_saving"] = round((baseline - cost) / baseline, 6)
    cache["coalesced_hits"] = 1
    cache["hits"] += 1
    cache["lookups"] += 1
    cache["hit_rate"] = cache["hits"] / cache["lookups"]
    summary["cache_hit_rate"] = round(cache["hit_rate"], 6)
    _, _, path = run_stress_bench.write_results(sample, tmp_path)
    body = path.read_text(encoding="utf-8")
    if "并发合并" not in body:
        body = body.replace("。按缓存回执估算", "，并发合并 1 次。按缓存回执估算")
        path.write_text(body, encoding="utf-8")
    assert verify.main(["--output-dir", str(tmp_path)]) == 0
    capsys.readouterr()
    path.write_text(body.replace("并发合并 1 次", "并发合并 2 次"), encoding="utf-8")
    _failure(tmp_path, capsys, "并发合并")


def test_kernel_cost_cannot_be_redistributed_one_nano_at_a_time(sample, tmp_path, capsys):
    # Aggregate cost and the public summary are unchanged.
    left, right = sample["trials"]["kernel"][:2]
    left["cost_nano"] += 1
    right["cost_nano"] -= 1
    _save_both(sample, tmp_path)
    _failure(tmp_path, capsys, "trials.kernel[0].cost_nano")


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("trials.retry.0.index", 1, "trials.retry[0].index"),
        ("trials.naive.1.completed", 1, "trials.naive[1].completed"),
        ("trials.naive.2.cost_nano", 0, "cost_nano"),
        ("trials.kernel.0.cache_lookups", 999, "cache_lookups"),
        ("runners.0.latency_ms.p50", 99999.0, "runners.naive.latency_ms.p50"),
        ("runners.0.throughput", 0.0, "throughput"),
        ("runners.0.tokens", 0, "runners.naive.tokens"),
        ("runners.1.cost_usd", 0.0, "runners.retry.cost_usd"),
        ("runners.1.duplicate_tools", 7, "duplicate_tools"),
        ("runners.2.recoveries", 8, "recoveries"),
        ("runners.2.page_hits", 999, "page_hits"),
        ("audit.sqlite_check", "corrupt", "audit.sqlite_check"),
        ("audit.verified_runs", 0, "audit.verified_runs"),
        ("audit.archive_rows", 0, "audit.archive_rows"),
        ("audit.cache.coalesced_hits", 9999, "coalesced_hits"),
        ("vmm.0.hit_rate", 1.2, "vmm.fifo.hit_rate"),
        ("vmm.0.middle_clean_visible", 1000, "middle_clean"),
        ("vmm.1.cold_recalled", 1000, "vmm.lru.cold_recalled"),
        ("vmm.2.report_probes", -1, "report_probes"),
    ],
)
def test_tamper_both_json_files(sample, tmp_path, capsys, field, value, error):
    *parts, leaf = field.split(".")
    row = sample
    for part in parts:
        row = row[int(part)] if part.isdigit() else row[part]
    row[leaf] = value
    _save_both(sample, tmp_path)
    _failure(tmp_path, capsys, error)


def test_public_summary_mismatch(sample, tmp_path, capsys):
    summary = tmp_path / "benchmark.json"
    doc = json.loads(summary.read_bytes())
    doc["config"]["tasks"] = 1
    summary.write_text(json.dumps(doc), encoding="utf-8")
    _failure(tmp_path, capsys, "benchmark.json.config.tasks")


@pytest.mark.parametrize("text", ["| Naive-Runner | 4 / 4 |", "实测峰值并发为", "| FIFO | 6 |"])
def test_stale_markdown_body_cannot_use_appendix_as_proof(sample, tmp_path, capsys, text):
    report = tmp_path / "CHAOS_BENCHMARK_REPORT.md"
    original = report.read_text(encoding="utf-8")
    assert text in original
    report.write_text(original.replace(text, text + "99", 1) + original, encoding="utf-8")
    _failure(tmp_path, capsys, "Markdown")


def test_missing_and_malformed_input(tmp_path, capsys):
    _failure(tmp_path, capsys, "results.json")
    for broken in ("{", '{"a": 0, "a": 1}', '{"tokens": NaN}'):
        (tmp_path / "results.json").write_text(broken, encoding="utf-8")
        _failure(tmp_path, capsys, "results.json")
