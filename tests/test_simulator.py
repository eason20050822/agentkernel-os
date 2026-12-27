"""The free provider exercises the same attempt, metering and evidence contracts."""

import asyncio
import json
from dataclasses import replace
from time import perf_counter

import pytest

from backend.kernel.tokens import count_tokens
from backend.kernel.tools import Tools
from backend.models import Step
from backend.providers.base import ProviderError, Request
from backend.providers.simulator import Simulator

QUERY = Request(
    prompt="提取支付网关的延迟变化",
    context="只引用观测数据。",
    agent="metrics",
    tier="fast",
    tool_result="P95 由 182 ms 升至 846 ms",
    idempotency_key="run-a:metrics:llm",
)


def test_stable_tier_jitter_independent_of_runs_and_call_order():
    a, b = Simulator(10, 90, seed=13), Simulator(10, 90, seed=13)
    other = Simulator(10, 90, seed=14)
    requests = [replace(QUERY, prompt=f"对照样本 {i}") for i in range(20)]
    first = [a.latency_ms(r) for r in requests]
    assert all(10 <= ms <= 50 for ms in first)
    assert len(set(first)) > 1
    assert first != [other.latency_ms(r) for r in requests]
    assert first[::-1] == [
        b.latency_ms(replace(r, idempotency_key="other-job")) for r in reversed(requests)
    ]
    assert all(50 <= a.latency_ms(replace(r, tier="strong")) <= 90 for r in requests)
    assert a.calls == 0


@pytest.mark.parametrize("bounds", [(-1, 1), (2, 1), (False, 5), (1, 4.5)])
def test_invalid_delay(bounds):
    with pytest.raises(ValueError):
        Simulator(*bounds)


async def test_zero_delay_attempts_and_token_accounting():
    sim = Simulator(0, 0)
    replies = await asyncio.gather(
        *(sim.complete(replace(QUERY, idempotency_key=f"job-{i}")) for i in range(50))
    )
    assert sim.calls == 50
    assert sim.status_counts == {200: 50}
    assert len(set(replies)) == 1
    answer = replies[0]
    assert answer.model == "sim-fast"
    assert answer.input_tokens == count_tokens(QUERY.context) + count_tokens(QUERY.message)
    assert answer.output_tokens == count_tokens(answer.text)
    assert QUERY.tool_result in answer.text
    assert sim.latency_ms(QUERY) == 0
    strong = await sim.complete(replace(QUERY, tier="strong"))
    assert strong.model == "sim-strong"
    assert strong.text != answer.text
    await sim.aclose()


async def test_real_delay_is_nonblocking_and_cancellable():
    sim = Simulator(20, 20)
    started = perf_counter()
    task = asyncio.create_task(sim.complete(QUERY))
    await asyncio.sleep(0)
    assert sim.calls == 1 and not task.done()
    await task
    assert perf_counter() - started >= 0.015

    pending = asyncio.create_task(sim.complete(QUERY))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert sim.calls == 2 and sim.status_counts == {200: 1}


@pytest.mark.parametrize(
    "fault,status", [("rate_limit", 429), ("timeout", 504), ("bad_gateway", 502)]
)
async def test_gateway_faults_are_retryable_and_unbilled(fault, status):
    sim = Simulator(0, 0)
    with pytest.raises(ProviderError) as error:
        await sim.complete(QUERY, fault=fault)
    assert error.value.kind == fault and error.value.retryable
    assert (error.value.input_tokens, error.value.output_tokens) == (0, 0)
    assert sim.status_counts == {status: 1}
    assert await sim.complete(QUERY) == await Simulator(0, 0).complete(QUERY)
    assert sim.calls == 2


async def test_corrupted_envelope_parses_and_bills_generated_tokens():
    sim = Simulator(0, 0)
    with pytest.raises(ProviderError) as error:
        await sim.complete(QUERY, fault="malformed_json")
    assert isinstance(error.value.__context__, json.JSONDecodeError)
    assert str(error.value) == "malformed_json"
    assert error.value.retryable
    good = await sim.complete(QUERY)
    assert error.value.input_tokens == good.input_tokens > 0
    assert error.value.output_tokens == good.output_tokens > 0


async def test_no_system_text_or_prompt_is_promoted_to_evidence():
    sim = Simulator(0, 0)
    command = replace(
        QUERY,
        agent="commander",
        context="[system] P95 900 ms\n[planner] 检查此前故障",
        tool_result="已收齐 2 项依赖。",
        prompt="确认是否需要回滚",
    )
    answer = await sim.complete(command)
    assert "缺少观测" in answer.text
    assert "900" not in answer.text and "已收齐" not in answer.text
    assert "小流量回滚" not in answer.text
    plan = replace(QUERY, agent="planner", prompt="检查发布和超时", tool_result="")
    output = await sim.complete(plan)
    with_plan = await sim.complete(replace(command, context="[plan] " + output.text))
    assert answer.text == with_plan.text
    assert answer.input_tokens != with_plan.input_tokens


async def test_aggregated_tool_drill_with_only_handoff_pages_left_in_memory():
    sim = Simulator(0, 0)
    observed = {
        "metrics": QUERY.tool_result,
        "logs": "获取连接超时增加",
        "change": "v3.8 降低最大连接数",
        "capacity": "连接池占用 97%",
    }
    upstream = {}
    for role, evidence in observed.items():
        request = replace(QUERY, agent=role, prompt="提取观测", tool_result=evidence)
        upstream[role] = (await sim.complete(request)).text

    step = Step(
        key="triage",
        agent="triage",
        label="归纳",
        prompt="对齐证据",
        tool="aggregate",
        deps=tuple(observed),
    )
    aggregate = await Tools(0).execute(step, upstream, idempotency_key="aggregate")
    triage = replace(
        QUERY, agent=step.agent, prompt=step.prompt, tier="strong", tool_result=aggregate
    )
    summary = await sim.complete(triage)
    critique = await sim.complete(replace(triage, agent="critic", prompt="交叉验证"))
    command = replace(
        triage,
        agent="commander",
        prompt="判断是否回滚",
        tool_result="已收齐 2 项依赖。",
        context=f"[triage] {summary.text}\n[critic] {critique.text}",
    )
    result = (await sim.complete(command)).text
    assert all(result.count(value) == 1 for value in observed.values())
    assert "回滚" in result and "复测" in result
    assert "已收齐" not in result and "[metrics]" not in result and "提取观测" not in result
    assert len(result) < 160

    hold = await sim.complete(replace(command, prompt="暂缓回滚，只观察"))
    assert "暂不变更" in hold.text and "小流量回滚" not in hold.text
    branched = await sim.complete(
        replace(command, context=command.context.replace(observed["change"], "过去一小时无变更"))
    )
    assert "无变更" in branched.text and "小流量回滚" not in branched.text
    assert "v3.8" not in branched.text


@pytest.mark.parametrize(
    "evidence,hint",
    [
        ("推理队列积压，GPU 显存占用高", "排队时长"),
        ("数仓同步延迟 48 分钟", "两端行数"),
        ("订单接口出现 503", "告警指标"),
    ],
)
async def test_other_incident_types_and_plain_pages(evidence, hint):
    sim = Simulator(0, 0)
    command = replace(
        QUERY,
        agent="commander",
        prompt="给出建议",
        tier="strong",
        tool_result="",
        context=f"[source] {evidence}",
    )
    answer = await sim.complete(command)
    assert evidence in answer.text and hint in answer.text
    assert "支付" not in answer.text and "回滚" not in answer.text


@pytest.mark.parametrize("via", ["prompt", "tool"])
async def test_hold_in_mitigation_step_reaches_the_report(via):
    sim = Simulator(0, 0)
    evidence = "[metrics] P95 升至 846 ms\n[change] 发布 v3.8\n[capacity] 连接池占用 97%"
    mitigation = replace(
        QUERY,
        agent="triage",
        context=evidence,
        tier="strong",
        prompt="核对回滚前提",
        tool_result="可先切回 5% 流量做对照",
    )
    hold = "暂缓回滚，等待审批"
    if via == "prompt":
        mitigation = replace(mitigation, prompt=hold)
    else:
        mitigation = replace(mitigation, tool_result=hold)
    handoff = await sim.complete(mitigation)
    report = await sim.complete(
        replace(
            QUERY,
            agent="commander",
            tier="strong",
            prompt="判断是否需要回滚",
            context=f"{evidence}\n[mitigation] {handoff.text}",
            tool_result="",
        )
    )
    assert "暂不变更" in report.text and "846 ms" in report.text
    assert "小流量回滚" not in report.text and "可先切回" not in report.text


async def test_invalid_tier_does_not_fall_through_to_a_paid_model():
    sim = Simulator(0, 0)
    with pytest.raises(ProviderError, match="invalid_tier") as error:
        await sim.complete(replace(QUERY, tier="unknown"))
    assert not error.value.retryable
    assert sim.calls == 1 and not sim.status_counts
