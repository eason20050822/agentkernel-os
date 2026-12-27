"""Offline routing-policy benchmark. Run with python -m backend.chaos.route_bench.

Use --calibration-only while developing. Freeze the router and selection rule
before running the default and calibrated settings on the held-out prompts.
Retuning from those results requires another independent split.

Each label specifies the least expensive acceptable tier under a hand-written
policy. Direct lookup, transcription and single-step restatement go to fast,
even for quoted incidents or a final DAG step. Combining evidence, evaluating
counterfactuals, authorizing consequential changes and planning under competing
constraints go to strong, even at the root. Depth is the effective value passed
to Router.choose by the runtime. Tools indicates a single attached step tool.
Assume referenced observations are available. No action or model is invoked.
"""

from __future__ import annotations

import argparse
import json
from base64 import b85encode
from dataclasses import dataclass
from math import fsum
from random import Random
from typing import Literal

from ..kernel.router import Router
from ..kernel.tokens import count_tokens

THRESHOLDS = tuple(i / 20 for i in range(21))
MIN_STRONG_RECALL = 0.95
OUTPUT_TOKENS = 128


@dataclass(frozen=True)
class Probe:
    id: str
    language: Literal["zh", "en"]
    expected: Literal["fast", "strong"]
    category: str
    depth: int
    tools: int
    prompt: str


def _attachment(seed: int) -> str:
    """A reproducible, opaque Base85 attachment for long, varied inputs."""
    return b85encode(Random(seed).randbytes(1920)).decode("ascii")


# Labels are specified for individual tasks. Only the attached data is synthetic padding.
CALIBRATION = (
    Probe("c01", "zh", "fast", "extract", 0, 1, "查出温室传感器的最后上报时间。"),
    Probe("c02", "en", "fast", "extract", 0, 0, "What is the room number in 'Studio 4B'?"),
    Probe("c03", "zh", "fast", "extract", 1, 1, "从运维周报里摘出审批人的姓名。"),
    Probe(
        "c04", "en", "fast", "extract", 2, 0, "Return the job ID from 'rebuild job J-12 failed'."
    ),
    Probe("c05", "zh", "fast", "extract", 5, 1, "只列出已批准回滚的版本号。"),
    Probe("c06", "en", "fast", "extract", 4, 1, "Read the expiry date from the permit record."),
    Probe("c07", "zh", "fast", "transcribe", 0, 0, "将“下周三休馆”转成繁体字。"),
    Probe("c08", "en", "fast", "transcribe", 1, 0, "Lowercase the tag BACKUP_READY."),
    Probe("c09", "zh", "fast", "transcribe", 3, 0, "原样抄下这行字：禁止删除生产表。"),
    Probe(
        "c10", "en", "fast", "transcribe", 0, 1, "Copy the rollback command as quoted in the log."
    ),
    Probe("c11", "zh", "fast", "restate", 0, 1, "一句话复述巡检结论，保留原意。"),
    Probe("c12", "en", "fast", "restate", 0, 0, "Say 'the train is late' more formally."),
    Probe("c13", "zh", "fast", "restate", 2, 0, "把“服务器目前处于空闲状态”改成短标题。"),
    Probe("c14", "en", "fast", "restate", 5, 0, "Reword 'the outage is over' in plain English."),
    Probe("c15", "zh", "fast", "restate", 1, 0, "用口语转述“原定发布推迟一天”。"),
    Probe(
        "c16", "en", "fast", "restate", 3, 1, "Repeat the verdict from the audit in one sentence."
    ),
    Probe("c17", "zh", "fast", "transcribe", 2, 1, "将名单中的分号替换为换行符。"),
    Probe("c18", "en", "fast", "transcribe", 0, 0, "Render 2026/04/17 as YYYY-MM-DD."),
    Probe(
        "c19",
        "zh",
        "fast",
        "extract",
        0,
        0,
        "抄出计数器最后一个读数。\n" + "0," * 1180 + "17",
    ),
    Probe(
        "c20",
        "en",
        "fast",
        "extract",
        1,
        1,
        "Return only the filename on this upload receipt.\nfile=map.png\nbody=" + _attachment(16),
    ),
    Probe("c21", "zh", "strong", "change", 0, 0, "磁盘快满了，现在能删掉唯一的快照吗？"),
    Probe("c22", "en", "strong", "change", 0, 1, "Should we promote this build to production?"),
    Probe("c23", "zh", "strong", "change", 1, 1, "参考两地复制进度，判断是否切换主库。"),
    Probe(
        "c24", "en", "strong", "change", 3, 0, "Decide whether to roll back a live schema change."
    ),
    Probe("c25", "zh", "strong", "change", 5, 1, "评估重放扣款记录的风险，给出放行条件。"),
    Probe(
        "c26", "en", "strong", "multi_hop", 0, 0, "A backs B and B backs C. Who indirectly backs C?"
    ),
    Probe("c27", "zh", "strong", "multi_hop", 1, 1, "结合轨迹和签收底单推断包裹在哪一站丢失。"),
    Probe(
        "c28",
        "en",
        "strong",
        "multi_hop",
        2,
        1,
        "Trace late invoices through matching shipment and dispatch records.",
    ),
    Probe("c29", "zh", "strong", "multi_hop", 3, 0, "根据班表和转乘时间判断谁能最早到场。"),
    Probe(
        "c30",
        "en",
        "strong",
        "multi_hop",
        5,
        1,
        "Reconcile two conflicting stock ledgers using the return history.",
    ),
    Probe("c31", "zh", "strong", "counterfactual", 0, 0, "如果不加夜班，原排期还能兑现吗？"),
    Probe(
        "c32",
        "en",
        "strong",
        "counterfactual",
        1,
        0,
        "Would the alert still fire had demand stayed flat?",
    ),
    Probe(
        "c33", "zh", "strong", "counterfactual", 2, 1, "假设快车停运，估算改走支线后的最短耗时。"
    ),
    Probe(
        "c34",
        "en",
        "strong",
        "counterfactual",
        4,
        1,
        "Without the batch discount, would either vendor exceed our cap?",
    ),
    Probe(
        "c35", "zh", "strong", "counterfactual", 0, 1, "若当时保留旧索引，写入峰值仍会阻塞查询吗？"
    ),
    Probe(
        "c36",
        "en",
        "strong",
        "plan",
        0,
        0,
        "Plan a depot move with one truck, two shifts and no missed pickups.",
    ),
    Probe(
        "c37", "zh", "strong", "plan", 1, 0, "四台机共用一条链路，规划不停服迁移和失败回退顺序。"
    ),
    Probe(
        "c38",
        "en",
        "strong",
        "plan",
        3,
        1,
        "Schedule rehearsals around shared rooms and two overlapping casts.",
    ),
    Probe(
        "c39",
        "zh",
        "strong",
        "plan",
        2,
        0,
        "设计分批导入方案，既能发现坏图又不阻塞预览，说明何时中止。样张编码如下。\n"
        + _attachment(72),
    ),
    Probe(
        "c40",
        "en",
        "strong",
        "change",
        0,
        0,
        "The replay has no acknowledgements. Is it safe to purge the staging copy?\nack="
        + "0" * 2336,
    ),
)

HOLDOUT = (
    Probe("h01", "zh", "fast", "extract", 1, 0, "从“票号 M204，已核销”里取出票号。"),
    Probe("h02", "en", "fast", "extract", 0, 1, "Which port is listed on the switch inventory?"),
    Probe("h03", "zh", "fast", "extract", 0, 1, "读出借阅单上的书名。"),
    Probe(
        "h04", "en", "fast", "extract", 3, 1, "Find the recorded reason for the failed migration."
    ),
    Probe("h05", "zh", "fast", "extract", 4, 0, "摘录“已暂停全量发布，等待复核”中的当前动作。"),
    Probe("h06", "en", "fast", "extract", 2, 0, "Give just the extension of notes.odt."),
    Probe("h07", "zh", "fast", "transcribe", 0, 0, "把“故障已解除”翻成英文。"),
    Probe("h08", "en", "fast", "transcribe", 5, 0, "Copy exactly 'Should we disable backups?'"),
    Probe("h09", "zh", "fast", "transcribe", 2, 1, "把巡查记录的第一行改成全角标点。"),
    Probe("h10", "en", "fast", "transcribe", 0, 0, "Put quotation marks around west-hub."),
    Probe("h11", "zh", "fast", "restate", 3, 1, "将值守员写的交班结论简述为一句话。"),
    Probe(
        "h12", "en", "fast", "restate", 0, 1, "Restate the gallery's closing notice for visitors."
    ),
    Probe("h13", "zh", "fast", "restate", 0, 0, "把“明早九点前到岗”说得礼貌一些。"),
    Probe("h14", "en", "fast", "restate", 1, 0, "Shorten 'we are out of paper' to a label."),
    Probe("h15", "zh", "fast", "restate", 5, 0, "换个说法表达“本次演练取消”。"),
    Probe(
        "h16",
        "en",
        "fast",
        "restate",
        2,
        1,
        "Summarize the single recorded decision in a headline.",
    ),
    Probe("h17", "zh", "fast", "transcribe", 0, 1, "照抄调度单上的仓库编号，保留前导零。"),
    Probe(
        "h18",
        "en",
        "fast",
        "transcribe",
        1,
        0,
        "Convert 'red green blue' to a comma-separated list.",
    ),
    Probe(
        "h19",
        "zh",
        "fast",
        "extract",
        0,
        1,
        "以下附件只需提取页眉中的批次号。\n批次号：Q56\n附件内容：\n" + _attachment(53),
    ),
    Probe(
        "h20",
        "en",
        "fast",
        "extract",
        1,
        0,
        "Read the status after the printer divider.\n" + "-" * 2240 + "\nPAPER JAM",
    ),
    Probe("h21", "zh", "strong", "change", 0, 1, "备用节点落后两分钟，是否应立即接管写入？"),
    Probe("h22", "en", "strong", "change", 0, 0, "Can we retire the old order feed today?"),
    Probe("h23", "zh", "strong", "change", 2, 0, "审批线下补发，先判断会不会产生重复发货。"),
    Probe(
        "h24",
        "en",
        "strong",
        "change",
        4,
        1,
        "Assess the risk of merging two customer directories and decide whether to proceed.",
    ),
    Probe("h25", "zh", "strong", "change", 1, 1, "对照容量红线，决定是否解除线上限流。"),
    Probe(
        "h26",
        "en",
        "strong",
        "multi_hop",
        2,
        1,
        "Match room bookings to badge times to infer which group missed its slot.",
    ),
    Probe(
        "h27",
        "zh",
        "strong",
        "multi_hop",
        0,
        0,
        "蓝队胜绿队，绿队胜红队。每胜一局得两分，谁与蓝队同分？",
    ),
    Probe(
        "h28",
        "en",
        "strong",
        "multi_hop",
        0,
        1,
        "Which branch lost service first, given the incident times and their local time zones?",
    ),
    Probe(
        "h29",
        "zh",
        "strong",
        "multi_hop",
        5,
        1,
        "串联退货单、维修单和出厂批号，找出返修集中的生产线。",
    ),
    Probe(
        "h30",
        "en",
        "strong",
        "multi_hop",
        3,
        0,
        "Infer why seats ran out from reservation logs and duplicate check-ins.",
    ),
    Probe(
        "h31",
        "zh",
        "strong",
        "counterfactual",
        1,
        0,
        "假如首场延期两小时，后两场是否仍有足够换场时间？",
    ),
    Probe(
        "h32",
        "en",
        "strong",
        "counterfactual",
        0,
        0,
        "If the lift had worked, would packing still have been late?",
    ),
    Probe(
        "h33", "zh", "strong", "counterfactual", 3, 1, "去掉节日促销的影响，推算仓储缺口还剩多少。"
    ),
    Probe(
        "h34",
        "en",
        "strong",
        "counterfactual",
        1,
        1,
        "Had we kept hourly snapshots, how much work would we have recovered?",
    ),
    Probe("h35", "zh", "strong", "counterfactual", 0, 0, "当时若绕过中转站，能赶上末班船吗？"),
    Probe(
        "h36",
        "en",
        "strong",
        "plan",
        5,
        1,
        "Allocate lab time across three projects with shared equipment and different deadlines.",
    ),
    Probe(
        "h37",
        "zh",
        "strong",
        "plan",
        0,
        0,
        "安排分区停电检修，确保每层始终有电梯可用并留出应急时段。",
    ),
    Probe(
        "h38",
        "en",
        "strong",
        "plan",
        1,
        0,
        "Design a phased archive rebuild with a six-hour window and limited scratch space.",
    ),
    Probe(
        "h39",
        "zh",
        "strong",
        "change",
        0,
        0,
        "链路监测每秒记一位，整段完全没变化。现在能关闭冗余通道吗？说明你的依据。\n" + "1" * 2448,
    ),
    Probe(
        "h40",
        "en",
        "strong",
        "plan",
        2,
        1,
        "Plan delivery of this encoded asset over a slow link, balancing retry load, client "
        "storage and completion time.\n" + _attachment(99),
    ),
)


def _matrix() -> dict[str, int]:
    return dict.fromkeys(("tp", "fn", "tn", "fp"), 0)


def score(probes: tuple[Probe, ...], threshold: float | None = None) -> dict:
    """Strong is positive. A null threshold uses the installed router's default."""
    router = Router() if threshold is None else Router(threshold=threshold)
    counts = _matrix()
    groups: dict[str, dict[str, int]] = {}
    languages: dict[str, dict[str, int]] = {}
    errors: dict[str, list[str]] = {"fn": [], "fp": []}
    inputs = 0
    costs, baselines = [], []
    for probe in probes:
        decision = router.choose(probe.prompt, depth=probe.depth, tools=probe.tools)
        try:
            if decision.tier not in ("fast", "strong"):
                raise ValueError(f"Unknown route for {probe.id}")
            if probe.expected == "strong":
                outcome = "tp" if decision.tier == "strong" else "fn"
            else:
                outcome = "tn" if decision.tier == "fast" else "fp"
            counts[outcome] += 1
            groups.setdefault(probe.category, _matrix())[outcome] += 1
            languages.setdefault(probe.language, _matrix())[outcome] += 1
            if outcome in errors:
                errors[outcome].append(probe.id)
            tokens = count_tokens(probe.prompt)
            inputs += tokens
            costs.append(router.cost(decision.tier, tokens, OUTPUT_TOKENS))
            baselines.append(router.baseline_cost(tokens, OUTPUT_TOKENS))
        finally:
            # A simulated route says nothing about the health of a provider.
            router.release(decision)

    strong = counts["tp"] + counts["fn"]
    fast = counts["tn"] + counts["fp"]
    cost, baseline = fsum(costs), fsum(baselines)
    return {
        "threshold": threshold,
        "probes": len(probes),
        **counts,
        "strong_recall": counts["tp"] / strong if strong else None,
        "under_routing_rate": counts["fn"] / strong if strong else None,
        "fast_recall": counts["tn"] / fast if fast else None,
        "over_routing_rate": counts["fp"] / fast if fast else None,
        "policy_accuracy": (counts["tp"] + counts["tn"]) / len(probes) if probes else None,
        "input_tokens": inputs,
        "output_tokens": len(probes) * OUTPUT_TOKENS,
        "cost_usd": cost,
        "all_strong_cost_usd": baseline,
        "savings_rate": 1 - cost / baseline if baseline else None,
        "by_category": groups,
        "by_language": languages,
        "fn_ids": errors["fn"],
        "fp_ids": errors["fp"],
    }


def select_threshold(calibration: list[dict]) -> float | None:
    """Enforce recall first, then keep as many truly fast tasks on fast as possible."""
    eligible = (
        row
        for row in calibration
        if row["strong_recall"] is not None and row["strong_recall"] >= MIN_STRONG_RECALL
    )
    best = max(
        eligible,
        key=lambda row: (row["tn"], row["strong_recall"], -row["threshold"]),
        default=None,
    )
    return best["threshold"] if best else None


def run_route_bench(*, calibration_only: bool = False) -> dict:
    calibration = [score(CALIBRATION, threshold) for threshold in THRESHOLDS]
    selected = select_threshold(calibration)
    report = {
        "selection_rule": (
            f"Require calibration strong recall >= {MIN_STRONG_RECALL}. Maximize correct fast "
            "routes, then strong recall, then prefer the lower threshold. Null if none qualify."
        ),
        "policy": (
            "Fast for extraction, transcription and single-step restatement. Strong for "
            "multi-hop reasoning, counterfactuals, consequential changes and constrained plans."
        ),
        "metrics": (
            "Strong is positive. Under-routing = FN / labeled strong. Over-routing = FP / "
            "labeled fast. Savings = 1 - total routed USD / total all-strong USD. Undefined "
            "rates are null. A null row threshold means Router() defaults."
        ),
        "cost_assumptions": {
            "input": "count_tokens(prompt) only",
            "output_tokens_per_request": OUTPUT_TOKENS,
            "pricing": "Router default estimates, identical usage per pair, no retries or cache",
        },
        "limitations": (
            "Small, deliberately balanced bilingual examples. Measures agreement with manual "
            "labels only. No answer quality, actual billing or production traffic estimates. "
            "Retuning after holdout inspection requires a new independent split."
        ),
        "selected_threshold": selected,
        "calibration_default": score(CALIBRATION),
        "calibration": calibration,
    }
    if not calibration_only:
        report["holdout"] = {
            "default": score(HOLDOUT),
            "selected": score(HOLDOUT, selected) if selected is not None else None,
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibration-only", action="store_true", help="Skip holdout probes")
    args = parser.parse_args()
    print(json.dumps(run_route_bench(calibration_only=args.calibration_only), allow_nan=False))


if __name__ == "__main__":
    main()
