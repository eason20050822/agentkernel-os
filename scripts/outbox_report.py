"""Build the reviewable Markdown view from the same audited aggregate as the UI."""

from __future__ import annotations

from backend.chaos.outbox_bench import QUERY_ONLY
from backend.chaos.windows import AFTER, ARMS, BEFORE, CLEAN, NO_SEND, ZOMBIE

LABELS = {"standard": "Standard-Retry", "v2": "AgentKernel v2", "v3": "AgentKernel v3"}
COHORTS = {
    AFTER: "已入账，未交回执",
    QUERY_ONLY: "同一窗口，只测可查询工具",
    ZOMBIE: "旧请求或旧回执迟到",
    CLEAN: "无故障",
    BEFORE: "准备事务提交前中断",
    NO_SEND: "已准备，未发出，且上游不可查",
}


def pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}%"


def ms(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def ci(row: dict, key: str, unit: str = "") -> str:
    value = row[key]
    if value is None:
        return "—"
    point = value["delta"]
    lo, hi = value["low"], value["high"]
    return f"{point:+.2f}{unit} [{lo:+.2f}, {hi:+.2f}]"


def counts(rows: dict) -> str:
    body = [
        "| 运行方式 | 完成 / 挂起 | 执行 / 对账 | 入账 / 额外入账 | 上游旧写覆盖 | 本地采纳旧回执 | 共同 P95 | 判定 P95 | 批耗时 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        r = rows[arm]
        old = r["old_local_receipts"] if arm != "standard" else "—"
        body.append(
            f"| {LABELS[arm]} | {r['completed']} / {r['held']} | "
            f"{r['executions']} / {r['lookups']} | {r['debits']} / {r['duplicates']} | "
            f"{r['overwrites']} | {old} | {ms(r['p95_ms'])} | "
            f"{ms(r['decision_p95_ms'])} | {ms(r['wall_ms'])} |"
        )
    body.extend(
        [
            "",
            "| 运行方式 | 自动调和 | 高危挂起 | 挂起精确率 | 未入账却挂起 | 取回幂等回执 | 完成率 |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for arm in ARMS:
        r = rows[arm]
        body.append(
            f"| {LABELS[arm]} | {r['reconciled']} / {r['queryable_paid']} · {pct(r['reconcile_pct'])} | "
            f"{r['risk_held']} / {r['risky']} · {pct(r['risk_hold_pct'])} | "
            f"{pct(r['hold_precision_pct'])} | {r['held_without_debit']} | "
            f"{r['idempotent_replays']} | {pct(r['completion_pct'])} |"
        )
    return "\n".join(body)


def contrasts(pairs: dict) -> str:
    fields = [
        ("duplicates", "额外入账 / 百单"),
        ("overwrites", "旧写覆盖 / 百单"),
        ("old_local_receipts", "本地采纳旧回执 / 百单"),
        ("held_without_debit", "未入账挂起 / 百单"),
        ("reconcile_pct", "自动调和率变化 · 百分点"),
        ("risk_hold_pct", "高危挂起率变化 · 百分点"),
        ("completion_pct", "完成率变化 · 百分点"),
        ("p95_ms", "共同 P95 · ms"),
        ("p95_change_pct", "共同 P95 相对变化 · %"),
        ("decision_p95_ms", "判定 P95 · ms"),
        ("decision_p95_change_pct", "判定 P95 相对变化 · %"),
        ("wall_ms", "批耗时 · ms"),
    ]
    return "\n".join(
        [
            "| 配对指标 | v3 − Standard-Retry [95% CI] | v3 − v2 [95% CI] |",
            "|---|---:|---:|",
            *[
                f"| {label} | {ci(pairs['standard'], name)} | {ci(pairs['v2'], name)} |"
                for name, label in fields
                if any(p[name] is not None for p in pairs.values())
            ],
        ]
    )


def sensitivity(cohorts: dict) -> str:
    if "sensitivity" not in cohorts[AFTER]:
        return ""
    lines = [
        "## 慢轮会把均值推多远",
        "",
        "看到秒级慢轮后补做这项检查。主表保留所有轮次，最后一列只用于检查单个极端值的影响。"
        "每行找出共同 P95 配对差绝对值最大的种子，未发包组改用判定 P95。时间单位为 ms。",
        "",
        "| 负载 | 全部配对均差 | 配对中位差 | v3 更慢轮数 | 最大绝对差种子 | 该轮 v2 / v3 | 假设仅去掉该轮的均差 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for group, label in COHORTS.items():
        s = cohorts[group]["sensitivity"]
        lines.append(
            f"| {label} | {s['paired_mean_ms']:+.2f} | {s['paired_median_ms']:+.2f} | "
            f"{s['slower_rounds']} / {s['total_rounds']} | {s['max_abs_gap_seed']} | "
            f"{s['peak_v2_ms']:.2f} / {s['peak_v3_ms']:.2f} | {s['mean_without_peak_ms']:+.2f} |"
        )
    lines.extend(
        [
            "",
            "采集时主机也运行其他工作，无法把某一轮的慢速归因到单个组件。若区间含零，不能凭均差符号宣称更快。"
            "绝对差与每轮相对变化也可能异号，因为每轮的基线耗时不同。",
            "",
        ]
    )
    return "\n".join(lines)


def queue_table(cohorts: dict) -> str:
    lines = [
        "## 把入场排队也算进去",
        "",
        "这是一项事后补充分析。主表从拿到名额开始计时，用户可能从提交整批任务起就在等。"
        "把每单的入场等待 `admit_us` 与执行时间 `elapsed_us` 相加，再对相同的自动完成候选取 P95。"
        "两段各自向下取整到微秒，合计误差小于 2 微秒。单位为毫秒，差值仍用同一批整轮重采样。"
        "部分订单提前挂起会改变排队长度，混合组需对照全部可查询组阅读。没有共同候选的负载留空。",
        "",
        "| 负载 | Standard-Retry | v2 | v3 | v3 − Retry [95% 区间] | v3 − v2 [95% 区间] |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, caption in COHORTS.items():
        row = cohorts[key]["batch_origin_ms"]
        if row is None:
            lines.append(f"| {caption} | — | — | — | — | — |")
            continue
        values = " | ".join(ms(row["means"][a]) for a in ARMS)
        gaps = " | ".join(ci(row["paired"], a) for a in ("standard", "v2"))
        lines.append(f"| {caption} | {values} | {gaps} |")
    return "\n".join(lines)


def first_round(series: dict, tasks: int) -> str:
    seed = series["seeds"][0]
    lines = [
        f"## 单独看一批 {tasks} 单",
        "",
        f"示例固定取编号最小的种子 `{seed}`，故障点为已入账、未交回执。三组共同计时的"
        f"订单各有 {series['common'][0]} 笔。这一批用于核对流水，所有区间仍按全部轮次估计。",
        "",
        "| 运行方式 | 重复入账 | 转人工 | 共同 P95 · ms |",
        "|---|---:|---:|---:|",
    ]
    for arm in ARMS:
        r = series[arm]
        lines.append(
            f"| {LABELS[arm]} | {r['duplicates'][0]} | {r['held'][0]} | "
            f"{r['time_us'][0] / 1000:.3f} |"
        )
    lines.extend(
        [
            "",
            "在[实验室](https://eason20050822.github.io/agentkernel-os/#/outbox)中切换故障窗口，"
            "选择种子查看同一批订单。图按种子编号排列，采集时的执行顺序经过打乱。",
        ]
    )
    return "\n".join(lines)


def render(data: dict) -> str:
    cohorts, design, host = data["cohorts"], data["design"], data["host"]
    v2, v3 = (cohorts[AFTER]["arms"][arm] for arm in ("v2", "v3"))
    zombie = cohorts[ZOMBIE]["arms"]
    late, rejected = zombie["v2"], zombie["v3"]
    negative = cohorts[NO_SEND]["arms"]["v3"]
    query = cohorts[QUERY_ONLY]["paired"]["v2"]
    normal = cohorts[CLEAN]["paired"]["v2"]
    after = cohorts[AFTER]["paired"]["v2"]
    n = v3["orders"]
    sections = "\n\n".join(
        f"### {title}\n\n`{key}` · 三组共同计时样本各 {cohorts[key]['arms']['v3']['common']:,} 单。\n\n"
        f"{counts(cohorts[key]['arms'])}\n\n{contrasts(cohorts[key]['paired'])}"
        for key, title in COHORTS.items()
    )
    return f"""# v3 崩溃窗口实验 · 钱记了两次，本地仍只有一张回执

本页专测外部写操作，用独立 SQLite 沙箱账本逐笔计数，全程没有真实资金流转。大样本使用可控的 Worker 中断与并发屏障，[7B 实机报告](REAL_LLM_RECOVERY_REPORT.md#study-v3) 另用 Windows 强杀独立进程。

此页使用保留用户取消决定后的完整复跑。修复前的[第一轮报告和原件](https://github.com/eason20050822/agentkernel-os/blob/8af8a4f8524eabb8fb553a0864fe14f6e3cb1d7c/docs/OUTBOX_BENCHMARK_REPORT.md)独立封存。当时无故障共同 P95 配对差为 +7.94 ms，已扣账混合组为 +1.12 ms。两次都保留全部轮次，不合并延迟，也不把两次差异归因于修复本身。见[复跑原因](OUTBOX_PROTOCOL.md#复跑记录)。

## 账本给出的结论

- **已入账、未记回执**的 {n:,} 单中，v2 多记 {v2["duplicates"]:,} 笔，合计 {v2["duplicate_cents"]:,} 沙箱分，v3 多记 {v3["duplicates"]:,} 笔。v3 对账取回 {v3["reconciled"]:,} 份回执，同键重发取回 {v3["idempotent_replays"]:,} 份，另有 {v3["held"]:,} 单停在人工队列。自动完成率为 {pct(v3["completion_pct"])}。
- **代价**见同任务配对差。相对 v2，无故障共同 P95 为 {ci(normal, "p95_ms", " ms")}，混合故障为 {ci(after, "p95_ms", " ms")}，全可查询故障为 {ci(query, "p95_ms", " ms")}。括号内为 95% 区间，正值表示 v3 更慢。混合组的挂起也会释放资源，所以另测全可查询组。
- **两种迟到**分开核对。v2 有 {late["overwrites"]:,} 次旧包覆盖较新账目，另有 {late["old_local_receipts"]:,} 次旧 Worker 抢先写入唯一的本地回执。v3 在网关拒绝 {rejected["remote_rejections"]:,} 次，在本地拒绝 {rejected["local_rejections"]:,} 次。查询确认没有入账并同时封住旧代次后，发出 {rejected["absent_fenced"]:,} 次受保护的新请求。
- **保守挂起的反例**中，{negative["held_without_debit"]:,} 单在发包前中断，v3 没有重发，也没有完成。观察员知道尚未入账，恢复方只知道已经准备。该组挂起精确率为 {pct(negative["hold_precision_pct"])}。单看已入账组的命中率会高估自动化程度。

{first_round(cohorts[AFTER]["rounds"], design["tasks"])}

## 怎么读这些表

每格先列 {design["rounds"]} 轮合计次数或合并分母的比率。时间单位为毫秒，列出各轮值的均值。每轮每组 {design["tasks"]} 单，最多同时接纳 {design["slots"]} 单。合计 **{data["tasks_total"]:,} 次订单运行**。所有金额都是固定沙箱整数分，模型无权改变金额。

- **入账**只数上游 `debits` 新行。同键重发、状态查询、本地回执各自独立计数。旧写覆盖指较旧代次的扣账替换了较新代次的最后一张回执。本地一列只统计刻意延迟回执的那半组。Standard-Retry 没有持久回执。
- **自动调和率**用查询命中且本地提交的单数除以已入账、未提交且可查询的单数。**高危挂起率**用真实已入账且挂起的不透明订单除以该类风险订单总数。**挂起精确率**用这些命中数除以全部挂起数。“—”表示没有适用分母或没有对应能力。
- **共同 P95**只取事前确定的三组均能自动跑完的订单。混合故障剔除不可查询且不可幂等的订单，纯未发包组没有共同样本。**判定 P95**取全部订单，含进入人工队列，未包含人工处理时间。计时从取得入场名额到任务退出或挂起，包含重启逻辑及迟到者退出。批耗时另含外层排队。
- 差值先按同一轮同一负载计算，再报告均值与 **95% 配对 bootstrap 区间**。每轮用最近秩 P95。相对变化取每轮 `100 × (v3 / 基线 − 1)` 的均值。比率差用每轮百分点差，可能与合并分母的差略有不同。区间只反映本机这组工作负载，零宽区间代表各轮同值。

{sections}

{sensitivity(cohorts)}
{queue_table(cohorts)}

## 复查与复跑

若恢复进程也丢了响应，见[整批连续强杀](OUTBOX_PROTOCOL.md#batch-kill)。换一批种子后延迟差值如何变化，见[独立复核](OUTBOX_REPLICATION.md)。网关接管时丢失已确认的历史，见[旧副本反例](OUTBOX_PROTOCOL.md#gateway-failover)。这三组数据均未计入上表。

[预设实验方案](OUTBOX_PROTOCOL.md) · [原始逐单记录](data/outbox-v3.jsonl.xz) · [前端同源汇总](../backend/chaos/outbox_results.json) · [账本复核](../backend/chaos/ledger_audit.py) · [计分](../backend/chaos/outbox_metrics.py) · [配对统计](../scripts/outbox_stats.py)

```bash
python -m scripts.benchmark_outbox --check
python -m scripts.inspect_outbox --tails
python -m scripts.inspect_outbox --window ZOMBIE_STALE_WRITE --seed 20270101 --order 0
python -m scripts.benchmark_outbox --collect .local/outbox-new
```

第一条只读压缩归档，按预设轮次、订单、账本、回执与状态重算，再逐字核对汇总和本页。中间两条复查慢轮和单笔订单，索引从 0 开始。最后一条必须指定新目录，不会覆盖已发布数据。重跑时调度、存储与负载会改变实际耗时。采集环境为 {host["os"]}、Python {host["python"]}、SQLite {host["sqlite"]}，两个数据库都使用 WAL 和 FULL 同步。

- UTC 采集时间从 `{data["started_utc"]}` 到 `{data["finished_utc"]}`。
- 原始归档 SHA-256 为 `{data["raw_sha256"]}`。
- 归档保留计分事件摘要、日志头摘要、完整上游操作和扣账行。采集时另做全量本地事件回放与 SQLite 完整性检查。摘要不能替代原库重放，文件哈希也不能证明采集方的身份。
"""
