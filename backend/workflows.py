"""Incident drills shared by the interactive runtime and the static trace exporter."""

from __future__ import annotations

from dataclasses import dataclass

from .models import Injection, Policy, RunSpec, Step


@dataclass(frozen=True)
class _Observation:
    label: str
    prompt: str
    evidence: str


@dataclass(frozen=True)
class _Incident:
    title: str
    plan: str
    metrics: _Observation
    logs: _Observation
    change: _Observation
    capacity: _Observation
    triage: str
    impact: str
    countercheck: str
    verify: str
    mitigation: _Observation
    watch: str
    report: str


# Keep observations in the read tools. A fork can replace one result without
# leaking the original finding through another agent's instructions.
_INCIDENTS = {
    "gateway": _Incident(
        title="支付网关延迟突增",
        plan="排查支付网关延迟，明确回滚所需的证据",
        metrics=_Observation(
            "对比延迟", "对比告警前后的支付耗时", "14:08 支付网关 P95 从 182 ms 升至 846 ms"
        ),
        logs=_Observation(
            "追踪慢请求",
            "定位支付请求在哪一步等待",
            "慢请求主要在等待数据库连接，查询耗时平稳，未见下游超时",
        ),
        change=_Observation(
            "核对发布",
            "检查网关发布记录和连接池配置",
            "14:05 发布 v3.8，将最大连接数从 100 降低至 40",
        ),
        capacity=_Observation(
            "检查连接池", "对照连接池占用和请求量", "连接池占用 97%，请求量与上周同期持平"
        ),
        triage="结合发布记录解释支付请求为何变慢",
        impact="判断支付延迟是否集中在新版本",
        countercheck="检查流量突增或慢查询能否解释等待",
        verify="复核连接池拥塞与版本变化的因果证据",
        mitigation=_Observation(
            "评估回滚", "核对支付网关回滚的前置条件", "旧版仍在运行，可先切回 5% 流量做对照"
        ),
        watch="列出支付网关恢复时要复测的指标",
        report="判断支付网关是否需要回滚并给出验证方法",
    ),
    "inference": _Incident(
        title="推理服务请求排队",
        plan="拆解推理首包延迟，定位请求积压环节",
        metrics=_Observation(
            "拆分首包耗时", "比较推理请求的排队时长", "推理排队 P95 从 120 ms 升至 2.4 s"
        ),
        logs=_Observation(
            "追踪批次", "检查请求进入推理批次前后的耗时", "请求积压在组批阶段，单批推理耗时平稳"
        ),
        change=_Observation(
            "核对调度", "核查调度器批量配置的发布历史", "调度器 v2.1 将最大批量从 32 调低至 8"
        ),
        capacity=_Observation(
            "查看显存", "检查推理副本还有多少资源余量", "GPU 利用率 43%，显存余量 38%"
        ),
        triage="分析推理吞吐受组批还是计算能力限制",
        impact="区分排队增长和单批推理变慢的影响",
        countercheck="核查长请求和显存压力是否拖慢组批",
        verify="判断现有证据能否排除推理算力不足",
        mitigation=_Observation(
            "评估调参", "核对恢复原批量前的显存约束", "可在一个推理副本上试验原批量，需监控显存峰值"
        ),
        watch="列出复测推理排队情况时要比较的指标",
        report="判断是否回退组批设置并说明如何验证",
    ),
    "warehouse": _Incident(
        title="数据仓库同步延迟",
        plan="沿订单同步链路核查源端和目标端进度",
        metrics=_Observation(
            "比对水位", "量化订单表的同步滞后", "订单表同步延迟从 3 分钟升至 47 分钟"
        ),
        logs=_Observation(
            "追踪重试", "定位反复重试的写入批次", "分区 p07 写入重试，源端水位持续推进"
        ),
        change=_Observation(
            "核对作业", "检查同步作业和表结构的变动记录", "本班次未发布，同步作业和表结构均未变更"
        ),
        capacity=_Observation(
            "检查队列", "比较各分区的写入队列占用", "分区 p07 写入队列占用 96%，其余分区低于 35%"
        ),
        triage="分析同步延迟源于上游断流还是写入受阻",
        impact="判断订单积压涉及哪些分区",
        countercheck="排查源端断流和分区写入瓶颈",
        verify="复核滞后分区及最近一次成功提交的位点",
        mitigation=_Observation(
            "评估补跑",
            "核对分区补跑的范围与去重条件",
            "已保存 p07 的提交位点，补跑前需确认写入幂等性",
        ),
        watch="列出同步追平后需要复测的指标",
        report="判断是否补跑订单分区并给出对账方法",
    ),
}
SCENARIOS: dict[str, str] = {name: case.title for name, case in _INCIDENTS.items()}

# Separate the three recovery boundaries so retry and resume are distinguishable.
_DEMO = (
    Injection(step="metrics", fault="rate_limit"),
    Injection(step="triage", fault="tool_crash"),
    Injection(step="mitigation", fault="worker_kill"),
)


def _read(key: str, observation: _Observation, priority: int, importance: float) -> Step:
    return Step(
        key=key,
        agent=key,
        label=observation.label,
        prompt=observation.prompt,
        deps=("plan",),
        priority=priority,
        tool="read",
        evidence=observation.evidence,
        importance=importance,
    )


def scenario(
    name: str = "gateway",
    *,
    seed: int = 42,
    policy: Policy = "importance",
    budget: int = 256,
    inject_demo: bool = True,
) -> RunSpec:
    """Build a fresh graph with four independent probes and a second review pair."""
    if name not in _INCIDENTS:
        raise ValueError(f"unknown scenario: {name}")
    case = _INCIDENTS[name]
    steps = (
        Step(key="plan", agent="planner", label="制定排查计划", prompt=case.plan, importance=0.2),
        _read("metrics", case.metrics, priority=10, importance=0.98),
        _read("logs", case.logs, priority=6, importance=0.7),
        _read("change", case.change, priority=9, importance=1.0),
        _read("capacity", case.capacity, priority=8, importance=0.95),
        Step(
            key="triage",
            agent="triage",
            label="分析原因",
            prompt=case.triage,
            deps=("metrics", "logs", "change", "capacity"),
            tool="aggregate",
            importance=0.9,
        ),
        Step(
            key="impact",
            agent="metrics",
            label="评估影响",
            prompt=case.impact,
            deps=("triage",),
            recall="metrics",
            importance=0.45,
        ),
        Step(
            key="countercheck",
            agent="critic",
            label="检验其他解释",
            prompt=case.countercheck,
            deps=("triage",),
            recall="logs",
            importance=0.6,
        ),
        Step(
            key="verify",
            agent="critic",
            label="交叉核验",
            prompt=case.verify,
            deps=("impact", "countercheck"),
            tool="verify",
            recall="capacity",
            importance=0.65,
        ),
        Step(
            key="mitigation",
            agent="triage",
            label=case.mitigation.label,
            prompt=case.mitigation.prompt,
            deps=("verify",),
            tool="read",
            evidence=case.mitigation.evidence,
            recall="change",
            importance=1.0,
        ),
        Step(
            key="watch",
            agent="metrics",
            label="规划复测",
            prompt=case.watch,
            deps=("mitigation",),
            recall="metrics",
            importance=0.45,
        ),
        Step(
            key="report",
            agent="commander",
            label="提交处置建议",
            prompt=case.report,
            deps=("mitigation", "watch"),
            tool="aggregate",
            recall="capacity",
            importance=1.0,
        ),
    )
    return RunSpec(
        title=case.title,
        steps=steps,
        seed=seed,
        policy=policy,
        budget=budget,
        injections=_DEMO if inject_demo else (),
    )
