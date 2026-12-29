"""Run with python -m examples.durable_deepresearch_dag. Fictional offline sources."""

import asyncio
import sys
from collections import Counter
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.kernel.durable import Runtime, WorkerKilled
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import ForkRequest, Injection, RunSpec, Step
from examples._writer import TemplateWriter

SOURCES = {"archive": "2023", "catalog": "2024", "registry": "2023 首发，2024 收录"}


class Research(Tools):
    async def execute(self, step, inputs, *, idempotency_key, crash=False):
        if crash or step.tool_result is not None:
            return await super().execute(step, inputs, idempotency_key=idempotency_key, crash=crash)
        if step.key == "check":
            a, b = inputs["archive"], inputs["catalog"]
            if a != b:
                return f"档案 {a} 与目录 {b} 冲突。补查登记表，{SOURCES['registry']}。"
            return f"两份记录一致，均为 {a}。"
        if step.key == "report":
            return inputs["check"]
        return await super().execute(step, inputs, idempotency_key=idempotency_key, crash=crash)


def workflow() -> RunSpec:
    def node(key, prompt, *deps, tool="read"):
        source = dict(evidence=SOURCES.get(key, ""), recall="Atlas" if key == "report" else "")
        return Step(key=key, agent=key, label=key, prompt=prompt, deps=deps, tool=tool, **source)

    return RunSpec(
        title="Atlas 首发年份",
        budget=64,
        policy="lru",
        system="核对资料来源。",
        steps=(
            node("plan", "查 Atlas 首次公开年份，区分首发与目录收录，保留来源。"),
            node("archive", "{evidence}", "plan"),
            node("catalog", "{evidence}", "plan"),
            node("check", "{evidence}", "archive", "catalog", tool="verify"),
            node("report", "研究简报｜{evidence}", "check", tool="aggregate"),
        ),
        injections=(Injection(step="check", fault="worker_kill"),),  # 教学故障
    )


async def demo(path: Path):
    with EventStore(path, full_sync=True) as store, suppress(WorkerKilled):
        app = Runtime(store, TemplateWriter(), tools=Research())
        await app.run(workflow(), run_id="review", recover=False)
    with EventStore(path, full_sync=True) as store:
        runtime = Runtime(store, TemplateWriter(), tools=Research())
        await runtime.recover_pending()
        edit = ForkRequest(step="report", prompt="审稿意见｜请注明年份口径。{evidence}")
        await runtime.fork("review", edit, run_id="revision")
        for rid in ("review", "revision"):
            seq = store.replay(rid)["steps"]["report"]["completed"]
            print(rid, store.event(rid, seq)["payload"]["output"])
        counts = Counter(e["kind"] for e in store.events("review"))
        for kind in ("run.recovered", "memory.swap_out", "memory.fault", "step.resumed"):
            print(kind, counts[kind])


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(demo(Path(directory) / "research.db"))
