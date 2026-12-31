"""Separate, prespecified latency replication on new seeds. Never publish over the primary."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from backend.chaos.ledger_audit import require
from backend.chaos.outbox_bench import FIRST_SEED, ORDERS, QUERY_ONLY, REPEATS, schedule, seeds
from backend.chaos.windows import AFTER, CLEAN
from scripts.benchmark_outbox import DESIGN, ROOT, StudyPlan, collect, reconstruct, sources
from scripts.outbox_report import COHORTS, ci, contrasts, counts

RAW = ROOT / "docs/data/outbox-holdout.jsonl.xz"
REPORT = ROOT / "docs/OUTBOX_REPLICATION.md"
GROUPS = (CLEAN, AFTER, QUERY_ONLY)


def plan() -> StudyPlan:
    start = FIRST_SEED + REPEATS
    rounds = {}
    for original in seeds():
        seed = original + REPEATS
        position = ((seed - start) // len(ORDERS)) % len(GROUPS)
        rotation = GROUPS[position:] + GROUPS[:position]
        orders = dict(schedule(seed))
        rounds[seed] = [(name, orders[name]) for name in rotation]
    design = {**DESIGN, "first_seed": start, "cohorts": list(GROUPS)}
    return StudyPlan(RAW.name, design, rounds)


def render(result: dict) -> str:
    lines = [
        "# 换一批订单，P95 差值还能复现吗？",
        "",
        "这是[预先约定的复核](OUTBOX_PROTOCOL.md#holdout)，与[主实验](OUTBOX_BENCHMARK_REPORT.md)分开报告。"
        "同一机器，同一套运行代码，使用未参加主实验的种子。固定三种负载、三种实现、每批 100 单和 8 个入场名额。"
        "均使用模拟模型与独立 SQLite 账本。",
        "",
        f"采集时间 `{result['started_utc']}` 至 `{result['finished_utc']}`。"
        f"共 {result['tasks_total']:,} 次订单运行，保留全部 {result['design']['rounds']} 个配对轮次。",
        "",
        "首列差值从获得名额开始计时。第二列先逐单加上排队时间，再排名。"
        "两列只比较各实现都能自动完成的相同订单。其余列也以入场为起点。"
        "单位为毫秒，正值表示 v3 更慢。括号内为 10,000 次整轮重采样的 95% 区间。",
        "",
        "| 负载 | v3 − v2 共同 P95 | 含排队 P95 差 | 配对中位差 | v3 更慢轮数 | 差值绝对值最大的一轮 | 当轮 v2 / v3 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, group in result["cohorts"].items():
        gap = group["sensitivity"]
        lines.append(
            f"| {COHORTS[name]} | {ci(group['paired']['v2'], 'p95_ms')} | "
            f"{ci(group['batch_origin_ms']['paired'], 'v2')} | {gap['paired_median_ms']:+.2f} | "
            f"{gap['slower_rounds']} / {gap['total_rounds']} | {gap['max_abs_gap_seed']} | "
            f"{gap['peak_v2_ms']:.2f} / {gap['peak_v3_ms']:.2f} |"
        )
    lines.extend(
        [
            "",
            "混合负载下，转人工会减少后续工作。即使共同样本更快，也不能解释成相同吞吐下的提速。"
            "全可查询负载没有此因素。判定 P95 包含挂起，不含人工核实耗时。",
        ]
    )
    for name, group in result["cohorts"].items():
        lines.extend(
            [
                "",
                f"## {COHORTS[name]}",
                "",
                f"每组共同计时 {group['arms']['v3']['common']:,} 单。时间单位为毫秒。",
                "",
                counts(group["arms"]),
                "",
                contrasts(group["paired"]),
            ]
        )
    lines.extend(
        [
            "",
            "## 核对原始记录",
            "",
            f"[逐批事件与账本](data/{RAW.name})的 SHA-256 为 `{result['raw_sha256']}`。",
            "",
            "```powershell",
            "python -m scripts.replicate_outbox --check",
            "# 可选复跑，写入不存在的新目录，不修改任一已发布报告",
            "python -m scripts.replicate_outbox --collect artifacts/outbox-holdout",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true")
    action.add_argument("--collect", type=Path, metavar="NEW_DIR")
    args = parser.parse_args()
    design = plan()
    path = asyncio.run(collect(args.collect, design)) if args.collect else RAW
    data = reconstruct(path, design)
    require(data["sources"] == sources(), "replication source mismatch")
    markdown = render(data)
    report = path.with_name(REPORT.name) if args.collect else REPORT
    if args.collect:
        report.write_text(markdown, encoding="utf8", newline="\n")
    require(report.read_text(encoding="utf8") == markdown, "replication report drift")
    print(
        f"Verified {data['tasks_total']:,} holdout trials, including paired service and queue P95."
    )


if __name__ == "__main__":
    main()
