"""Combine separately measured studies without mixing cohorts, devices or clocks."""

from __future__ import annotations

from .report import render

POLICIES = {"queryable": "可查询", "idempotent": "幂等", "non_idempotent": "不可查且不幂等"}
SOURCES = {
    "legacy": "调用后记回执",
    "idempotent_replay": "同键取回",
    "reconcile": "对账回填",
    "review": "挂起待审",
}


def paired_inputs(study: dict) -> str:
    """Show actual matching inputs. Never assume two model generations were identical."""
    lines = [
        "| 组内 v2 与 v3 对照 | 前三步模型请求体相同 | 前三步模型输出相同 | 首次支付请求体相同 |",
        "|---|---:|---:|---:|",
    ]
    for policy, label in POLICIES.items():
        posts = [
            [p for p in study["model_proxy"] if p["stage"] == f"{policy}/{arm}/kill"]
            for arm in ("v2", "v3")
        ]
        inputs, answers = (
            sum(a[key] == b[key] for a, b in zip(*posts, strict=True))
            for key in ("request_sha256", "output_sha256")
        )
        commands = [
            case["payment_proxy"][0]["request_sha256"]
            for case in study["cases"]
            if case["policy"] == policy
        ]
        same = "是" if len(commands) == 2 and commands[0] == commands[1] else "否"
        lines.append(f"| {label} | {inputs}/3 | {answers}/3 | {same} |")
    return "\n".join(lines)


def combine(legacy: dict, study: dict) -> str:
    title, _, earlier = render(legacy).partition("\n")
    summary, engine = study["summary"], study["engine"]
    details = summary["comparisons"]
    q2, q3 = details["queryable"]["v2"], details["queryable"]["v3"]
    opaque = details["non_idempotent"]["v3"]
    rows, cuts = [], []
    for policy, label in POLICIES.items():
        for arm in ("v2", "v3"):
            x = details[policy][arm]
            rows.append(
                f"| {label} | {arm} | {x['executes']} / {x['queries']} | {x['debits']} | "
                f"{x['debited_cents']} | {SOURCES[x['source']]} | {x['completed_steps']}/6 | "
                f"{x['model_posts']} | {x['restart_ms']:.1f} |"
            )
    for case in study["cases"]:
        policy, arm = case["policy"], case["arm"]
        result = details[policy][arm]
        k, r = [case["workers"][stage] for stage in ("kill", "resume")]
        seqs = " → ".join(f"#{s}" for s in result["intent_seq"]) or "—"
        cuts.append(
            f"| {POLICIES[policy]} · {arm} | {k['pid']} → {r['pid']} | "
            f"{k['wal_bytes_after_kill']:,} | {seqs} | #{result['cut_seq']} | "
            f"{result['kill_gap_ms']:.3f} | #{result['recover_seq']} → #{result['decision_seq']} | "
            f"{' → '.join(result['operations'])} |"
        )
    receiver = engine.get("offload") or "未记录 GPU 层数"
    flags = engine["flags"]
    device = "cpu" if "--no-op-offload" in flags else flags[flags.index("--device") + 1]
    return f"""{title}

[Study v3 · 已扣账，未记回执](#study-v3) · [早期 7B 续传、让槽和分叉](#study-v2) · [逐单混沌对照](OUTBOX_BENCHMARK_REPORT.md)

<a id="study-v3"></a>

## Study v3 · 网关先记账，进程随后被杀

同一笔 {summary["amount_cents"]} 分的**沙箱订单**，可查询组 v2 记了 {q2["debits"]} 笔，一共 {q2["debited_cents"]} 分。本地仍然只有一张工具回执。v3 重启后只发了一次状态查询，从账本取回原回执，总计 {q3["debited_cents"]} 分。账本有真实 SQLite 写入，没有转移真实资金。

[完整 JSON](../backend/chaos/real_llm_outbox.json) · [复跑入口](../scripts/run_study_v3.py) · [支付代理](../scripts/real_llm/payment_proxy.py) · [父进程](../scripts/real_llm/payment_experiment.py) · [离线核对](../scripts/real_llm/payment_audit.py) · [打开实验室](https://eason20050822.github.io/agentkernel-os/#/outbox)

### 实际请求与入账

| 上游能力 | 路径 | 执行 / 查询 | 入账笔数 | 累计分 | 本地结果 | 完成步数 | 模型 POST | 重启耗时 ms |
|---|---|---:|---:|---:|---|---:|---:|---:|
{chr(10).join(rows)}

- **可查询**组 v3 的准备代次从 #{q3["intent_seq"][0]} 增至 #{q3["intent_seq"][1]}。查询发现原单，#{q3["decision_seq"]} 记录 `source=reconcile`。恢复期没有重发扣款。
- **幂等**组两条路径都带相同的 `Idempotency-Key`。第二次执行请求由上游返回已有回执，所以两条路径都只记一笔。不能把幂等上游提供的保护全部归给 v3。
- **不可查且不幂等**组 v3 在 #{opaque["decision_seq"]} 进入 `AMBIGUOUS_SIDE_EFFECT`。只跑完 {opaque["completed_steps"]} 步，模型没有为扣账生成确认，也没有执行后两步。这里的恢复用时到入队为止，不包括人工核实或补偿。

### 同一组两条路径收到的内容一样吗？

{paired_inputs(study)}

按两个代理记录的正文 SHA-256 比较。首次支付请求体含订单证据和审批步骤的模型输出。请求头单独核对，v3 多带围栏代次。每次试验从独立空账本开始，避免前一轮的入账或去重记录影响下一轮。模型输出只用于复述，接收端根据预置订单记账。

### 如何证明强杀切在正确的位置

1. 每组使用全新的运行库、网关库和两个独立进程。`order → limit → approve → pay → audit → notify` 每步调用本机 Qwen。第 4 步先用工具，再让模型复述回执。金额与授权由预置订单决定，模型只生成文本，最后一步也只拟通知稿。
2. 支付代理转发到另一个 HTTP 服务。网关事务提交并返回响应，代理截住第一次成功响应。父进程只读打开两个 WAL，检查恰好一条入账、三张模型回执、最后事件为 `pay / tool.started`，且没有本地工具回执。
3. 只对自己创建并核对过 PID 的句柄调用 `{summary["method"]}`。确认退出后才丢弃被拦住的响应。再次读库，检查本地日志头、回执与远端账目没有变化。新进程只靠持久状态调用 `recover_pending()`。
4. 第二个代理独立计数 Qwen 请求。共 {summary["kills"]} 次强杀、{summary["gateway_posts"]} 次网关 POST、{summary["model_posts"]} 次模型 POST，前三步恢复期重复请求为 0。模型服务合计 {summary["prompt_tokens"]:,} 个输入和 {summary["completion_tokens"]:,} 个输出 Token，串行请求墙钟合计 {summary["model_seconds"]:.3f} 秒。

| 组别 | 原 PID → 恢复 PID | 强杀后 WAL 字节 | 意图代次 | 中断前末事件 | 间隔 ms | 恢复 → 回执或挂起 | 上游观察 |
|---|---:|---:|---|---:|---:|---|---|
{chr(10).join(cuts)}

“间隔”从代理读完网关响应到发出强杀指令，含只读现场核对。屏障刻意扩大了窗口，不能据此估计自然崩溃概率。重启耗时从创建新进程到退出，包含 Python 启动、WAL 恢复及剩余推理。每组只做一次实机强杀，不用它推算 P95。耗时的配对区间另见 [100 单实验](OUTBOX_BENCHMARK_REPORT.md)。

六次实机强杀期间，上游一直保留原账本。若网关接管时丢失已确认的流水，原键和新代次也可能拦不住重复入账。另测的[旧副本反例](OUTBOX_PROTOCOL.md#gateway-failover)使用模拟模型，不能和本节的真实推理混为一组。

六次重启也都保留了已提交的本地 WAL。另一次[本地回档对照](OUTBOX_PROTOCOL.md#local-restore)在模拟环境下把任务库恢复到意图写入前。网关仍有全部 100 笔，先执行一个只读任务再恢复支付却多扣 73 笔。两类反例均不计入实机强杀次数或推理耗时。

### 归档与复现

- 采集区间为 `{study["started_utc"]}` 至 `{study["finished_utc"]}`。{study["host"]["os"]}，Python {study["host"]["python"]}，SQLite {study["host"]["sqlite"]}，设备 {engine["device"]}，`{receiver}`。
- 模型为 `{engine["model"]}`，{engine["bytes"]:,} 字节。GGUF SHA-256 为 `{engine["sha256"]}`。服务构建 `{engine["build"]}`，程序 SHA-256 为 `{engine["server_sha256"]}`。
- `model_proxy` 保留请求与响应正文、计量和微秒时钟。各组 `payment_proxy` 保留业务请求头、请求及响应、交付结果。`workers.kill` 保存两次只读快照和第一次入账，`ledger` 保存最终上游流水，`local.events` 供离线重放事件链。归档不含认证头、端口、机器路径或临时密钥。自洽性校验不能代替独立第三方现场审计。

```powershell
python -m scripts.run_study_v3 --check
python -m scripts.run_study_v3 --collect artifacts/study-v3-new --model ".local/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf" --server ".local/llama/llama-server.exe" --device {device}
python -m scripts.run_study_v3 --check --from-dir artifacts/study-v3-new
```

按本机文件位置调整模型和程序参数。采集目录必须是新目录。脚本在仓库父目录独占 `.gpu_infer.lock`，被占用时每隔 15 秒等一次。版本和设备探测也在锁内。推理结束立即停掉本次服务并释放锁，离线检查不启动模型。两份实机记录使用不同设备、任务和故障点，请分别引用。

---

<a id="study-v2"></a>

## 早期 7B 研究 · 本地工具回执已经提交
{earlier}"""
