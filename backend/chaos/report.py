"""Render a Chinese benchmark report from the public summary, without rerunning jobs."""

from __future__ import annotations

from collections.abc import Iterable

from ..kernel.journal import Doc
from ..kernel.router import DEFAULT_PRICES, Router
from .metrics import ratio

APPENDIX_MARKER = "<!-- WAVE6_APPENDIX -->"


def _number(value: float | None, spec: str = ".3f") -> str:
    return format(value, spec) if value is not None else "—"


def _pct(value: float | None) -> str:
    return _number(value, ".2%")


def _table(header: str, rows: Iterable[tuple]) -> str:
    lines = [f"| {header} |", "| --- |" + " ---: |" * header.count("|")]
    lines.extend("| " + " | ".join(map(str, row)) + " |" for row in rows)
    return "\n".join(lines)


def _comparison(kernel: Doc, retry: Doc) -> str:
    """Show the trade-offs against the runner that can also recover."""
    lines = [
        f"AgentKernel-OS 完成 {kernel['completed']} 个任务，"
        f"Standard-Retry 完成 {retry['completed']} 个。"
    ]
    if kernel["completed"] and retry["completed"]:
        p95 = kernel["latency_ms"]["success_p95"] - retry["latency_ms"]["success_p95"]
        cost = kernel["cost_per_success_usd"] - retry["cost_per_success_usd"]
        lines.append(
            f"以内核组减去标准重试组，成功任务 P95 相差 {p95:+.3f} ms，"
            f"每成功任务模拟费用相差 {cost:+.9f} USD。"
        )
    lines.append(
        f"两组重复成功的模型调用分别为 {kernel['duplicate_llm']} 和 {retry['duplicate_llm']} 次，"
        f"工具调用分别为 {kernel['duplicate_tools']} 和 {retry['duplicate_tools']} 次。"
    )
    return "".join(lines)


def _timings(rows: list[Doc]) -> str:
    return _table(
        "执行器 | 成功 / 总数 | 生存率 | 全部 P50 | 全部 P95 | 成功 P50 | 成功 P95 | 组耗时 | 成功任务/秒",
        (
            (
                row["label"],
                f"{row['completed']} / {row['tasks']}",
                _pct(row["survival"]),
                *(
                    _number(row["latency_ms"][k])
                    for k in ("p50", "p95", "success_p50", "success_p95")
                ),
                _number(row["wall_ms"]),
                _number(row["throughput"]),
            )
            for row in rows
        ),
    )


def _billing(rows: list[Doc]) -> str:
    return _table(
        "执行器 | 输入 token | 输出 token | 总 token | 总费用 | 每成功任务费用 | 全 strong 基准费用 | 综合节省率",
        (
            (
                row["label"],
                row["input_tokens"],
                row["output_tokens"],
                row["tokens"],
                _number(row["cost_usd"], ".9f"),
                _number(row["cost_per_success_usd"], ".9f"),
                _number(row["baseline_usd"], ".9f"),
                _pct(row["cost_saving"]),
            )
            for row in rows
        ),
    )


def _savings(kernel: Doc, cache: Doc) -> str:
    used, saved, replay = (kernel[k] for k in ("tokens", "cache_saved_tokens", "replay_tokens"))
    strong = Router().baseline_cost(kernel["input_tokens"], kernel["output_tokens"])
    cost = kernel["cost_usd"]
    baseline = kernel["baseline_usd"]
    return f"""### 缓存、断点续传与模型路由

- 缓存命中 **{_pct(kernel["cache_hit_rate"])}**。命中 {kernel["cache_hits"]} / 查询 {kernel["cache_lookups"]}，其中精确匹配 {cache["exact_hits"]} 次，近似匹配 {cache["semantic_hits"]} 次，并发合并 {cache["coalesced_hits"]} 次。按缓存回执估算，少用 {saved} token。以计费量加缓存回执量（{used + saved} token）为分母，节省 **{_pct(ratio(saved, used + saved))}**。
- 续传节省 **{_pct(kernel["replay_saving"])}**。每次恢复累加已有模型回执的计费 token，估算从头重跑会多用 {replay} token，分母为计费量加估计重算量（{used + replay} token）。多次恢复可重复计入同一回执，缓存回执记零。
- 仅路由节省 **{_pct(ratio(strong - cost, strong))}**。固定实际计费的输入、输出 token，全部按 strong 计价为 {strong:.9f} USD。节省率为 `1 − cost_usd / 同量全 strong 费用`。
- 综合节省 **{_pct(kernel["cost_saving"])}**。`baseline_usd` 还计入缓存回执按 strong 折算的费用，共 {baseline:.9f} USD。按 `cost_saving = 1 − cost_usd / baseline_usd` 计算。不同节省率的分母不同，不能相加。"""


def _failures(rows: list[Doc], rates: Doc) -> str:
    faults = _table(
        "故障 | 配置概率 | " + " | ".join(r["label"] for r in rows),
        (
            (f"`{key}`", _pct(rate), *(r["faults"].get(key, 0) for r in rows))
            for key, rate in rates.items()
        ),
    )
    effects = _table(
        "执行器 | 模型调用 | 工具调用 | 恢复次数 | 重复成功的模型调用 | 重复成功的工具调用",
        (
            (
                r["label"],
                r["llm_calls"],
                r["tool_calls"],
                r["recoveries"],
                r["duplicate_llm"],
                r["duplicate_tools"],
            )
            for r in rows
        ),
    )
    return f"""{faults}

表内是观测事件次数。相同任务、步骤、故障类型和尝试序号共享随机抽样。模型依次检查限流、超时和 JSON 损坏，每次最多触发一种。工具失败在执行时注入，worker 中断在模型返回后、步骤提交前注入。重试、提前失败和缓存命中会改变各组实际遇到的故障数。

{effects}

调用次数含失败尝试，模型调用剔除缓存命中。重复数只统计同一任务、同一步骤、同类操作第二次及之后的成功完成，失败后首次成功不计重复。"""


def _cold_recall(rows: list[Doc]) -> str:
    def fraction(row: Doc, group: str) -> str:
        probes = row[f"{group}_probes"] - row[f"{group}_resident"]
        return f"{row[f'{group}_cold_recalled']} / {probes}" if probes else "—"

    return _table(
        "策略 | 首段 | 中段无干扰 | 中段有干扰 | 超长报告 | 整页保留 | 推理可见",
        (
            (
                row["policy"].upper(),
                *(
                    fraction(row, group)
                    for group in ("lead", "middle_clean", "middle_contested", "report")
                ),
                f"{row['report_retained']} / {row['report_probes']}"
                if row["report_probes"]
                else "—",
                f"{row['report_visible']} / {row['report_probes']}"
                if row["report_probes"]
                else "—",
            )
            for row in rows
        ),
    )


def _memory(rows: list[Doc]) -> str:
    config = rows[0]
    quality = _table(
        "策略 | 探测数 | L1 命中率 | 检索前驻留率 | 正确召回率 | 整页保留率 | 推理可见率 | P50 (ms) | P95 (ms)",
        (
            (
                r["policy"].upper(),
                r["probes"],
                _pct(r["hit_rate"]),
                _pct(r["l1_residency_rate"]),
                _pct(r["recall_rate"]),
                _pct(r["retention_rate"]),
                _pct(r["visible_rate"]),
                _number(r["p50_ms"]),
                _number(r["p95_ms"]),
            )
            for r in rows
        ),
    )
    paging = _table(
        "策略 | 命中 / 缺页 / 未匹配 | 淘汰 | 换入 / 换出 | L2 原文 / 摘要 token | 压缩倍数 | 节省率",
        (
            (
                r["policy"].upper(),
                f"{r['hits']} / {r['faults']} / {r['misses']}",
                r["evictions"],
                f"{r['swap_ins']} / {r['swap_outs']}",
                f"{r['l2_original_tokens']} / {r['l2_tokens']}",
                _number(r["compression_ratio"] if r["l2_tokens"] else None, ".2f"),
                _pct(r["compression_saving_rate"] if r["l2_original_tokens"] else None),
            )
            for r in rows
        ),
    )
    return f"""## VMM 独立实验 · 每轮 {config["steps"]} 步

三种策略共享同一批检索序列，起始种子为 {config["seed"]}。每种策略跑 {config["trials"]} 轮，预算为 {config["budget"]} token。每步先写入一条干扰记录，再检索一条原始设置。仅计时 `recall(k=1)`，SQLite 数据库位于内存中。

{quality}

L1 命中率为命中次数除以命中、缺页和未匹配之和，命中可能无关。其余四项均以全部探测为分母。驻留和保留分别检查检索前后 L1 中是否有目标值，正确召回要求首个结果同时匹配来源页和目标值。推理可见率检查实际组装出的上下文中是否有答案，包含单次请求借用的原文片段。计时不含写入、增量索引更新和取回页后的片段组装。

### 未驻留目标的召回

前四列按目标值所在位置分组，列出正确召回数 / 检索前未驻留的探测数。中段两列区分是否已有同一服务的巡检记录。最后两列以全部超长报告探测为分母，分别检查原文是否进入 L1、答案是否出现在单次推理窗口中。

{_cold_recall(rows)}

### 换页与压缩

{paging}

各轮结束后分别汇总 L2 原文和摘要 token。压缩倍数为原文量除以摘要量，节省率为 `1 − 摘要量 / 原文量`。"""


def render_report(report: Doc, *, previous: str = "") -> str:
    """Keep hand-authored Wave 6 comparisons separate from regenerated observations."""
    rows, config, audit = report["runners"], report["config"], report["audit"]
    runners = {row["key"]: row for row in rows}
    kernel = runners["kernel"]
    fast, strong = DEFAULT_PRICES["fast"], DEFAULT_PRICES["strong"]
    options = {k: v for k, v in config.items() if k != "rates"} | config["rates"]
    flags = " ".join(f"--{k.replace('_', '-')} {v}" for k, v in options.items())
    _, marker, appendix = previous.partition(APPENDIX_MARKER)
    if not marker:
        appendix = "\n<!-- Wave 6 的 v1 → v2 对比附录写在此处，重跑时保留。 -->\n"
    return f"""# AgentKernel-OS 混沌压测报告 · {report["version"]}

本次实验于 `{report["generated_at"]}` 开始。三组依次运行同一批 {config["tasks"]} 个任务，每个任务包含 {report["steps"]} 个步骤，并发上限为 {config["concurrency"]} 个节点。下表耗时均为本机实测毫秒，费用均为本地模拟估算。`—` 表示无样本或分母为零。

## 生存率、延迟与成功吞吐

{_comparison(kernel, runners["retry"])}

{_timings(rows)}

生存率为完整执行所有步骤的任务数除以提交数。延迟从该组批量提交起算，含排队、退避和恢复。全部任务列包括失败，成功列只取成功任务。P50、P95 按最近秩法取升序样本第 `ceil(p × n)` 项。成功吞吐为 `1000 × 成功数 / 组耗时(ms)`，不计事后日志校验和 VMM 独立实验。

- **Naive-Runner** 全程使用 strong，遇到故障即停止该任务。
- **Standard-Retry** 使用 strong 和指数退避，worker 中断后从头执行整个任务。
- **AgentKernel-OS** 使用分层路由、共享缓存、{config["budget"]} token 上下文预算和 SQLite 回执，恢复时复用已完成的操作。

后两组单次执行中每项操作最多尝试 {config["attempts"]} 次，退避起点为 {config["backoff_ms"]} ms，每任务最多恢复 {config["recoveries"]} 次。

## 模拟费用（USD）

{_billing(rows)}

总费用包含失败任务已产生的费用。每成功任务费用等于总费用除以成功数。每百万输入 / 输出 token 的示例单价为 fast {fast[0]:.2f} / {fast[1]:.2f} USD，strong {strong[0]:.2f} / {strong[1]:.2f} USD。逐任务的 `cost_nano` 求和后除以 10⁹ 可复算总费用。

{_savings(kernel, audit["cache"])}

## 故障与实际重复执行

{_failures(rows, config["rates"])}

内核组逐条回放校验了 {audit["verified_runs"]} 个任务，共 {audit["event_count"]} 条事件。SQLite `quick_check` 返回 `{audit["sqlite_check"]}`，实测峰值并发为 {audit["peak_running"]}。主任务的 VMM 命中 {kernel["page_hits"]} / 请求 {kernel["page_requests"]}，命中率为 {_pct(kernel["page_hit_rate"])}。

等待同键结果的节点共让出调度槽位 {audit.get("slot_yields", 0)} 次，等待峰值 {audit.get("peak_parked", 0)}，上限 {audit.get("max_parked", 0)}。这些节点仍占用内存。收到结果后须重新取得槽位才能继续，复用前还会复查 TTL。等待者可因取消或上游失败而无法复用，所以让出次数与合并命中次数可以不同。

{_memory(report["vmm"])}

## 复现与测量局限

```bash
python -m backend.chaos.run_stress_bench {flags} --output-dir .local/chaos-rerun
```

`results.json` 保留各组逐任务数据，`benchmark.json` 省略 `trials`。加 `--database journal.db` 可保留内核事件日志，需使用新的文件名。

- 模型延迟设为 {config["min_ms"]}–{config["max_ms"]} ms，工具延迟为 {config["tool_ms"]} ms。计时包含实际异步调度及内核持久化开销。本次未调用外部 API，token 来自本地估算，不能据此推算线上账单或服务延迟。
- 任务模板来自三类故障场景、两个机房和三种提示写法。重复请求有利于缓存预热。业务流量更分散时命中率可能下降。
- 主实验每组运行一次。种子固定抽样序列，调度次序、缓存预热、熔断和磁盘负载仍会影响结果。生存率只衡量流程完成情况，未评估模型答案质量。

{APPENDIX_MARKER}{appendix}"""
