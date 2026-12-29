"""Independently reconcile the paired benchmark ledger, public JSON and report.

This read-only check uses only the standard library. The published artifacts
contain SQLite audit counters and VMM percentiles, but no journal or individual
VMM timings. Check their bounds and publication consistency as such.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "backend/chaos/results.json",
    "frontend/src/data/benchmark.json",
    "docs/CHAOS_BENCHMARK_REPORT.md",
)
RUNNERS = {"naive": "Naive-Runner", "retry": "Standard-Retry", "kernel": "AgentKernel-OS"}
COUNTERS = (
    "input_tokens",
    "output_tokens",
    "llm_calls",
    "tool_calls",
    "duplicate_llm",
    "duplicate_tools",
    "cache_hits",
    "cache_lookups",
    "cache_saved_tokens",
    "recoveries",
    "replay_tokens",
    "page_hits",
    "page_requests",
)
GROUPS = ("lead", "middle_clean", "middle_contested", "report")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _same(path: str, actual, expected) -> None:
    """Compare JSON recursively so failures identify the field, including booleans."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        keys = sorted(actual.keys() ^ expected.keys())
        _require(not keys, f"{path}: missing or extra fields {keys}")
        for key, value in expected.items():
            _same(f"{path}.{key}", actual[key], value)
    elif isinstance(expected, list) and isinstance(actual, list):
        _same(f"{path}.length", len(actual), len(expected))
        for i, value in enumerate(expected):
            _same(f"{path}[{i}]", actual[i], value)
    elif type(actual) is not type(expected) or actual != expected:
        raise ValueError(f"{path}: expected {str(expected)[:120]}, got {str(actual)[:120]}")


def _fields(path: str, row: dict, **expected) -> None:
    for key, value in expected.items():
        _require(key in row, f"{path}.{key}: missing")
        _same(f"{path}.{key}", row[key], value)


def _counts(path: str, row: dict, *names: str) -> None:
    for name in names:
        value = row.get(name)
        _require(type(value) is int and value >= 0, f"{path}.{name}: expected nonnegative integer")


def _duration(path: str, row: dict, name: str) -> float:
    value = row.get(name)
    _require(
        type(value) in (int, float) and math.isfinite(value) and value >= 0,
        f"{path}.{name}: expected finite nonnegative number",
    )
    return value


def _ratio(numerator: float, denominator: float) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _rank(sorted_ms: list[float], percent: int) -> float | None:
    if not sorted_ms:
        return None
    # One-based ceiling rank, using integer arithmetic.
    index = (percent * len(sorted_ms) - 1) // 100
    return round(sorted_ms[index], 3)


def _throughput(path: str, summary: dict, completed: int, latest: float) -> None:
    # The producer divides by unrounded wall time, then stores time to 0.001 ms.
    wall = _duration(path, summary, "wall_ms")
    _require(wall == round(wall, 3) and latest <= wall + 0.0005, f"{path}.wall_ms: invalid")
    if wall == 0 and summary["throughput"] is None:
        return
    rate = _duration(path, summary, "throughput")
    lower = round(completed * 1000 / (wall + 0.0005), 6)
    upper = round(completed * 1000 / (wall - 0.0005), 6) if wall else math.inf
    _require(
        rate == round(rate, 6) and lower <= rate <= (upper if completed else 0),
        f"{path}.throughput: {rate} inconsistent with {completed} completions in {wall} ms",
    )


def _strong_nano(row: dict) -> int:
    # Published USD per million tokens: 2.50 input and 10.00 output.
    return 2500 * row["input_tokens"] + 10000 * row["output_tokens"]


def _billing(pos: str, row: dict, *, kernel: bool) -> None:
    strong = _strong_nano(row)
    if not kernel:
        _fields(
            pos,
            row,
            baseline_nano=strong,
            cost_nano=strong,
            cache_hits=0,
            cache_lookups=0,
            cache_saved_tokens=0,
            replay_tokens=0,
            page_hits=0,
            page_requests=0,
        )
        return

    _fields(pos, row, cache_lookups=row["cache_hits"] + row["llm_calls"])
    saved = row["cache_saved_tokens"]
    _require(not saved or row["cache_hits"] > 0, f"{pos}.cache_saved_tokens without hits")
    # Both tariffs price one output as four inputs. Substituting a strong
    # input for a fast input adds exactly 2350 nano-USD to the minimum bill.
    fast = 150 * row["input_tokens"] + 600 * row["output_tokens"]
    cost = row["cost_nano"]
    _require(
        fast <= cost <= strong and (cost - fast) % 2350 == 0,
        f"{pos}.cost_nano inconsistent with fast/strong prices and billed tokens",
    )
    # Unknown input/output split, but each cached output adds 7500 over an input.
    cached = row["baseline_nano"] - strong
    _require(
        2500 * saved <= cached <= 10000 * saved and (cached - 2500 * saved) % 7500 == 0,
        f"{pos}.baseline_nano inconsistent with cache_saved_tokens",
    )


def _runner(summary: dict, trials: list, config: dict) -> None:
    key = summary["key"]
    path = f"runners.{key}"
    _same(f"trials.{key}.length", len(trials), config["tasks"])
    totals, faults = Counter(), Counter()
    all_ms, success_ms = [], []
    for i, row in enumerate(trials):
        pos = f"trials.{key}[{i}]"
        _fields(pos, row, index=i)
        _require(type(row.get("completed")) is bool, f"{pos}.completed: expected boolean")
        all_ms.append(_duration(pos, row, "latency_ms"))
        if row["completed"]:
            success_ms.append(all_ms[-1])
        _counts(pos, row, *COUNTERS, "cost_nano", "baseline_nano")
        _require(isinstance(row.get("faults"), dict), f"{pos}.faults: expected object")
        _counts(f"{pos}.faults", row["faults"], *row["faults"])
        _require(row["faults"].keys() <= config["rates"].keys(), f"{pos}.faults unknown type")
        faults.update(row["faults"])
        for name in (*COUNTERS, "cost_nano", "baseline_nano"):
            totals[name] += row[name]
        _require(row["duplicate_llm"] <= row["llm_calls"], f"{pos}.duplicate_llm exceeds calls")
        _require(
            row["duplicate_tools"] <= row["tool_calls"], f"{pos}.duplicate_tools exceeds calls"
        )
        _require(row["page_hits"] <= row["page_requests"], f"{pos}.page_hits exceeds requests")
        _require(
            row["recoveries"] <= min(config["recoveries"], row["faults"].get("worker_kill", 0)),
            f"{pos}.recoveries exceeds budget or worker losses",
        )
        _require(
            row["replay_tokens"]
            <= row["recoveries"] * (row["input_tokens"] + row["output_tokens"]),
            f"{pos}.replay_tokens exceeds billed tokens across recoveries",
        )
        _billing(pos, row, kernel=key == "kernel")

    all_ms.sort()
    success_ms.sort()
    done = len(success_ms)
    _throughput(path, summary, done, all_ms[-1])
    cost, baseline = totals["cost_nano"], totals["baseline_nano"]
    tokens = totals["input_tokens"] + totals["output_tokens"]
    replay = totals["replay_tokens"]
    _fields(
        path,
        summary,
        label=RUNNERS[key],
        tasks=len(trials),
        completed=done,
        survival=_ratio(done, len(trials)),
        tokens=tokens,
        cost_usd=cost / 1e9,
        baseline_usd=baseline / 1e9,
        cost_per_success_usd=round(cost / 1e9 / done, 9) if done else None,
        cost_saving=_ratio(baseline - cost, baseline),
        cache_hit_rate=_ratio(totals["cache_hits"], totals["cache_lookups"]),
        page_hit_rate=_ratio(totals["page_hits"], totals["page_requests"]),
        replay_saving=_ratio(replay, tokens + replay) if key == "kernel" else None,
        faults=dict(faults),
        **{name: totals[name] for name in COUNTERS},
    )
    _fields(
        f"{path}.latency_ms",
        summary["latency_ms"],
        p50=_rank(all_ms, 50),
        p95=_rank(all_ms, 95),
        success_p50=_rank(success_ms, 50),
        success_p95=_rank(success_ms, 95),
    )


def _audit(data: dict, kernel: dict) -> None:
    audit, config = data["audit"], data["config"]
    tasks, steps = config["tasks"], data["steps"]
    _fields(
        "audit",
        audit,
        sqlite_check="ok",
        verified_runs=tasks,
        provider_calls=kernel["llm_calls"],
        tool_calls=kernel["tool_calls"],
    )
    _counts("audit", audit, "archive_rows", "event_count", "peak_running")
    _require(1 <= audit["peak_running"] <= config["concurrency"], "audit.peak_running out of range")
    if "max_parked" in audit:
        _counts("audit", audit, "max_parked", "peak_parked", "slot_yields")
        _require(
            audit["peak_parked"] <= min(audit["max_parked"], audit["slot_yields"]),
            "audit.peak_parked out of range",
        )
    _require(
        steps * kernel["completed"] <= audit["archive_rows"] <= steps * tasks,
        "audit.archive_rows inconsistent with completed steps",
    )
    minimum = tasks * 3 + audit["archive_rows"] + kernel["cache_lookups"] + kernel["tool_calls"]
    _require(audit["event_count"] >= minimum, f"audit.event_count below minimum {minimum}")
    cache = audit["cache"]
    hits, lookups = kernel["cache_hits"], kernel["cache_lookups"]
    _counts(
        "audit.cache",
        cache,
        "exact_hits",
        "semantic_hits",
        "size",
        "capacity",
        "puts",
        "evictions",
        "expirations",
    )
    if "coalesced_hits" in cache:
        _counts("audit.cache", cache, "coalesced_hits")
    _require(
        cache["size"] <= cache["capacity"]
        and cache["size"] + cache["expirations"] + cache["evictions"] <= cache["puts"],
        "audit.cache.size inconsistent with capacity, puts, evictions or expirations",
    )
    _same(
        "audit.cache.hits (exact_hits + semantic_hits + coalesced_hits)",
        cache["exact_hits"] + cache["semantic_hits"] + cache.get("coalesced_hits", 0),
        hits,
    )
    _fields(
        "audit.cache",
        cache,
        lookups=lookups,
        hits=hits,
        misses=kernel["llm_calls"],
        hit_rate=hits / lookups if lookups else 0.0,
    )


def _memory(data: dict) -> None:
    rows = data["vmm"]
    _same("vmm.policies", sorted(r["policy"] for r in rows), ["fifo", "importance", "lru"])
    reference = rows[0]
    measures = {
        "resident": "l1_residency_rate",
        "recalled": "recall_rate",
        "retained": "retention_rate",
    }
    if data["version"] == "v2" or "visible" in reference:
        measures["visible"] = "visible_rate"
    for row in rows:
        path = f"vmm.{row['policy']}"
        _counts(
            path,
            row,
            "steps",
            "trials",
            "budget",
            "hits",
            "faults",
            "misses",
            "evictions",
            "swap_ins",
            "swap_outs",
            "l2_original_tokens",
            "l2_tokens",
        )
        _fields(
            path,
            row,
            seed=data["config"]["seed"],
            steps=reference["steps"],
            trials=reference["trials"],
            budget=reference["budget"],
        )
        probes = row["steps"] * row["trials"]
        _require(probes > 0 and row["budget"] > 0, f"{path}: invalid workload")
        _fields(path, row, probes=probes, hit_rate=row["hits"] / probes)
        _same(f"{path}.hits + faults + misses", row["hits"] + row["faults"] + row["misses"], probes)
        _require(
            row["swap_ins"] <= row["faults"] and row["evictions"] <= row["swap_outs"],
            f"{path}: inconsistent swap_ins or swap_outs",
        )
        _require(
            _duration(path, row, "p50_ms") <= _duration(path, row, "p95_ms"),
            f"{path}.p50_ms exceeds p95_ms",
        )
        original, compact = row["l2_original_tokens"], row["l2_tokens"]
        _require(compact <= original, f"{path}.l2_tokens exceeds original")
        _fields(
            path,
            row,
            compression_ratio=original / compact if compact else 1.0,
            compression_saving_rate=1 - compact / original if original else 0.0,
        )
        totals = Counter()
        for group in GROUPS:
            counts = {}
            for name in ("probes", "cold_recalled", *measures):
                field = f"{group}_{name}"
                _counts(path, row, field)
                counts[name] = row[field]
            _same(f"{path}.{group}_probes", counts["probes"], reference[f"{group}_probes"])
            _require(max(counts.values()) <= counts["probes"], f"{path}.{group}: exceeds probes")
            cold = counts["cold_recalled"]
            _require(
                cold <= counts["probes"] - counts["resident"]
                and 0 <= counts["recalled"] - cold <= counts["resident"],
                f"{path}.{group}_cold_recalled inconsistent with residency and recall",
            )
            totals.update(counts)
        _fields(path, row, **totals)
        _fields(path, row, **{rate: totals[name] / probes for name, rate in measures.items()})


def _fmt(value, spec=".3f") -> str:
    return "—" if value is None else format(value, spec)


def _pct(value) -> str:
    return _fmt(value, ".2%")


def _markdown(document: str, data: dict) -> None:
    body = document.partition("<!-- WAVE6_APPENDIX -->")[0]
    tables = {}
    section = None
    for line in body.splitlines():
        if not line.startswith("|"):
            section = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0] in ("执行器", "策略", "故障") and len(cells) >= 2:
            section = cells[1]
        elif section and not cells[0].startswith("---"):
            key = section, cells[0]
            _require(key not in tables, f"Markdown: duplicate {key}")
            tables[key] = cells[1:]

    def table(header, label, *values):
        _same(f"Markdown {header} / {label}", tables.get((header, label)), list(map(str, values)))

    for row in data["runners"]:
        label, times = row["label"], row["latency_ms"]
        table(
            "成功 / 总数",
            label,
            f"{row['completed']} / {row['tasks']}",
            _pct(row["survival"]),
            *(_fmt(times[k]) for k in ("p50", "p95", "success_p50", "success_p95")),
            _fmt(row["wall_ms"]),
            _fmt(row["throughput"]),
        )
        table(
            "输入 token",
            label,
            row["input_tokens"],
            row["output_tokens"],
            row["tokens"],
            *(_fmt(row[k], ".9f") for k in ("cost_usd", "cost_per_success_usd", "baseline_usd")),
            _pct(row["cost_saving"]),
        )
        table(
            "模型调用",
            label,
            row["llm_calls"],
            row["tool_calls"],
            row["recoveries"],
            row["duplicate_llm"],
            row["duplicate_tools"],
        )
    config, audit = data["config"], data["audit"]
    for name, rate in config["rates"].items():
        table(
            "配置概率",
            f"`{name}`",
            _pct(rate),
            *(r["faults"].get(name, 0) for r in data["runners"]),
        )

    for row in data["vmm"]:
        label = row["policy"].upper()
        rates = ["hit_rate", "l1_residency_rate", "recall_rate", "retention_rate"]
        fractions = []
        for group in GROUPS:
            n = row[f"{group}_probes"] - row[f"{group}_resident"]
            fractions.append(f"{row[f'{group}_cold_recalled']} / {n}" if n else "—")
        if "visible_rate" in row:
            rates.append("visible_rate")
        for field in ("report_retained", "report_visible"):
            if field in row:
                n = row["report_probes"]
                fractions.append(f"{row[field]} / {n}" if n else "—")
        table("首段", label, *fractions)
        table(
            "探测数",
            label,
            row["probes"],
            *(_pct(row[k]) for k in rates),
            _fmt(row["p50_ms"]),
            _fmt(row["p95_ms"]),
        )
        table(
            "命中 / 缺页 / 未匹配",
            label,
            f"{row['hits']} / {row['faults']} / {row['misses']}",
            row["evictions"],
            f"{row['swap_ins']} / {row['swap_outs']}",
            f"{row['l2_original_tokens']} / {row['l2_tokens']}",
            _fmt(row["compression_ratio"], ".2f") if row["l2_tokens"] else "—",
            _pct(row["compression_saving_rate"]) if row["l2_original_tokens"] else "—",
        )

    _, retry, kernel = data["runners"]
    cache, vm = audit["cache"], data["vmm"][0]
    strong = _strong_nano(kernel) / 1e9
    saved, used = kernel["cache_saved_tokens"], kernel["tokens"]
    fragments = [
        f"混沌压测报告 · {data['version']}",
        f"`{data['generated_at']}`",
        f"同一批 {config['tasks']} 个任务",
        f"每个任务包含 {data['steps']} 个步骤",
        f"并发上限为 {config['concurrency']} 个节点",
        f"AgentKernel-OS 完成 {kernel['completed']} 个任务，Standard-Retry 完成 {retry['completed']} 个",
        f"缓存命中 **{_pct(kernel['cache_hit_rate'])}**",
        f"命中 {kernel['cache_hits']} / 查询 {kernel['cache_lookups']}",
        f"精确匹配 {cache['exact_hits']} 次",
        f"近似匹配 {cache['semantic_hits']} 次",
        f"少用 {saved} token",
        f"（{used + saved} token）为分母，节省 **{_pct(_ratio(saved, used + saved))}**",
        f"续传节省 **{_pct(kernel['replay_saving'])}**",
        f"多用 {kernel['replay_tokens']} token",
        f"估计重算量（{used + kernel['replay_tokens']} token）",
        f"仅路由节省 **{_pct(_ratio(strong - kernel['cost_usd'], strong))}**",
        f"全部按 strong 计价为 {strong:.9f} USD",
        f"综合节省 **{_pct(kernel['cost_saving'])}**",
        f"共 {kernel['baseline_usd']:.9f} USD",
        f"回放校验了 {audit['verified_runs']} 个任务，共 {audit['event_count']} 条事件",
        f"SQLite `quick_check` 返回 `{audit['sqlite_check']}`",
        f"实测峰值并发为 {audit['peak_running']}。",
        f"VMM 命中 {kernel['page_hits']} / 请求 {kernel['page_requests']}，命中率为 {_pct(kernel['page_hit_rate'])}",
        f"每轮 {vm['steps']} 步",
        f"起始种子为 {vm['seed']}。",
        f"每种策略跑 {vm['trials']} 轮",
    ]
    if "coalesced_hits" in cache or "并发合并" in body:
        fragments.append(f"并发合并 {cache.get('coalesced_hits', 0)} 次")
    if retry["completed"] and kernel["completed"]:
        delta = kernel["latency_ms"]["success_p95"] - retry["latency_ms"]["success_p95"]
        cost = kernel["cost_per_success_usd"] - retry["cost_per_success_usd"]
        fragments.extend(
            [f"成功任务 P95 相差 {delta:+.3f} ms", f"每成功任务模拟费用相差 {cost:+.9f} USD"]
        )
    for fragment in fragments:
        _require(fragment in body, f"Markdown: expected {fragment!r} before appendix")


def parse_report(source: str | bytes, *, name: str) -> dict:
    """Reject ambiguous or non-finite data in a raw report or comparison archive."""

    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result, f"duplicate key {key!r}")
            result[key] = value
        return result

    def finite(value):
        number = float(value)
        _require(math.isfinite(number), f"non-finite value {value}")
        return number

    try:
        obj = json.loads(
            source,
            object_pairs_hook=unique,
            parse_constant=finite,
            parse_float=finite,
        )
        _require(isinstance(obj, dict), "expected a JSON object")
        return obj
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc


def _load(path: Path) -> dict:
    return parse_report(path.read_bytes(), name=str(path))


def verify_trials(data: dict) -> None:
    """Recalculate every runner's roll-up and check the audit and VMM evidence."""
    config = data["config"]
    _require(data["version"] in ("v1", "v2"), "unsupported benchmark version")
    _counts("config", config, "tasks", "concurrency", "seed", "recoveries")
    _counts("results.json", data, "steps")
    _require(config["tasks"] > 0 and data["steps"] > 0, "tasks and steps must be positive")
    _same("trials", sorted(data["trials"]), sorted(RUNNERS))
    _same("runners", [r["key"] for r in data["runners"]], list(RUNNERS))
    for summary in data["runners"]:
        _runner(summary, data["trials"][summary["key"]], config)
    _audit(data, data["runners"][-1])
    _memory(data)


def verify(output_dir: Path | None = None) -> str:
    raw, public, markdown = (
        ROOT / name if output_dir is None else output_dir / Path(name).name for name in FILES
    )
    data = _load(raw)
    verify_trials(data)
    config = data["config"]
    _same(public.name, _load(public), {k: v for k, v in data.items() if k != "trials"})
    _markdown(markdown.read_text(encoding="utf-8"), data)
    return (
        f"Verified {data['version']}: {len(RUNNERS)} runners x {config['tasks']} tasks, "
        f"{len(data['vmm'])} VMM policies, SQLite audit fields, public JSON and Markdown."
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--output-dir",
        type=Path,
        metavar="DIR",
        help="directory containing the three run_stress_bench outputs",
    )
    args = parser.parse_args(argv)
    try:
        print(verify(args.output_dir))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        print(f"Benchmark verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
