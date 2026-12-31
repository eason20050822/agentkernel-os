"""One disposable SQLite writer for the six-step sandbox payment study."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import httpx

from backend.chaos.ledger import DESTINATION
from backend.chaos.windows import legacy_command
from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.journal import digest_json
from backend.kernel.side_effects import HttpSideEffects
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import RunSpec, SideEffect, Step
from backend.providers.openai_compatible import Endpoint, OpenAICompatibleProvider

from .worker import MODEL, signal_parent

RUN_ID = "DEMO42"
ORDER_KEY = f"{RUN_ID}:pay:tool"
CENTS = 1250
PAIR_ORDER = (
    ("queryable", "v2"),
    ("queryable", "v3"),
    ("idempotent", "v3"),
    ("idempotent", "v2"),
    ("non_idempotent", "v2"),
    ("non_idempotent", "v3"),
)
FLOW = (
    ("order", "intake", "读取订单", "沙箱订单 DEMO42 应扣 1250 分。复述订单号和金额。"),
    ("limit", "risk", "核对限额", "测试单笔上限为 2000 分。核对这笔订单是否在限额内。"),
    ("approve", "review", "匹配授权", "沙箱已授权 DEMO42 一次扣账。复述授权范围，不宣称已扣账。"),
    ("pay", "cashier", "登记扣账", "摘录工具回执中的订单号、金额和回执编号。"),
    ("audit", "auditor", "核对回执", "只核对眼前回执的金额与订单，不推断实际扣账次数。"),
    ("notify", "clerk", "拟通知稿", "草拟一行内部对账提示，请经办人复核账本，不发送消息。"),
)
KEYS = [row[0] for row in FLOW]


def workflow(policy: SideEffect, arm: str) -> RunSpec:
    if (policy, arm) not in PAIR_ORDER:
        raise ValueError("unknown study contract")
    steps = []
    for index, (key, agent, label, prompt) in enumerate(FLOW):
        tool = {}
        if key == "pay":
            # The v2 arm installs its adapter at the old Tools.execute extension point.
            tool = {"tool": "read", "evidence": f"cents={CENTS}"}
            if arm == "v3":
                tool.update(tool="payment", side_effect=policy)
        steps.append(
            Step(
                key=key,
                agent=agent,
                label=label,
                prompt=prompt,
                tier="strong",
                deps=(KEYS[index - 1],) if index else (),
                **tool,
            )
        )
    return RunSpec(
        title="沙箱订单与回执复核",
        steps=tuple(steps),
        system="你在做沙箱对账演练。仅据当前证据，中文回答一句话，限 45 字。没有资金操作权限。",
        budget=2048,
    )


class LegacyPayment(Tools):
    """Send the same stable key and canonical command. No query or lease in v2."""

    def __init__(self, client: httpx.AsyncClient, policy: SideEffect):
        super().__init__(0)
        self.client, self.policy = client, policy

    async def execute(self, step, inputs, *, idempotency_key, crash=False):
        if crash or step.key != "pay" or idempotency_key != ORDER_KEY:
            raise RuntimeError("unexpected legacy call")
        self.calls += 1
        body = legacy_command(step, inputs, self.policy)
        result = await self.client.post(
            "execute",
            headers={
                "Idempotency-Key": idempotency_key,
                "X-Request-SHA256": digest_json(body),
                "Content-Type": "application/json",
            },
            content=body.encode(),
        )
        return result.raise_for_status().json()["receipt"]


async def work(
    phase: str, policy: SideEffect, arm: str, root: Path, model_port: int, payment_port: int
) -> None:
    spec = workflow(policy, arm)
    model = Endpoint(f"http://127.0.0.1:{model_port}/v1", MODEL, os.environ.pop("AK_STUDY_MODEL"))
    bearer = os.environ.pop("AK_STUDY_GATE")
    endpoint = f"http://127.0.0.1:{payment_port}"
    async with AsyncExitStack() as stack:
        store = stack.enter_context(EventStore(root / "local.db", full_sync=True))
        provider = OpenAICompatibleProvider(fast=[model], strong=[model], timeout=180)
        stack.push_async_callback(provider.aclose)
        tools, adapter = None, None
        if arm == "v2":
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=endpoint,
                    timeout=90,
                    trust_env=False,
                    follow_redirects=False,
                    headers={"Authorization": f"Bearer {bearer}"},
                )
            )
            tools = LegacyPayment(client, policy)
        else:
            adapter = await stack.enter_async_context(
                HttpSideEffects(endpoint, DESTINATION, bearer=bearer, timeout=90)
            )
        runtime = Runtime(
            store, provider, tools=tools, side_effects=adapter, retry=RetryPolicy(attempts=2)
        )
        facts = {
            "journal_mode": store.db.execute("PRAGMA journal_mode").fetchone()[0],
            "synchronous": store.db.execute("PRAGMA synchronous").fetchone()[0],
            "phase": phase,
            "policy": policy,
            "arm": arm,
        }
        if phase == "kill":
            signal_parent(root / "kill.json", **facts)
            await runtime.run(spec, run_id=RUN_ID)
            raise RuntimeError("missed the mandatory OS kill")
        if phase != "resume" or await runtime.recover_pending() != [RUN_ID]:
            raise RuntimeError("expected one interrupted DAG")
        state = store.replay(RUN_ID)
        signal_parent(
            root / "resume.json",
            **facts,
            status=state["status"],
            pending=store.pending(),
            queue=len(store.review_queue()),
        )


if __name__ == "__main__":
    _, phase, policy, arm, directory, model_port, gate_port = sys.argv
    asyncio.run(work(phase, policy, arm, Path(directory), int(model_port), int(gate_port)))
