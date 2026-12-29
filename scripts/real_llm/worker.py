"""Child process for scripts.run_real_llm_recovery. No synthetic provider or fault tape."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.scheduler import Scheduler
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import ForkRequest, RunSpec, Step
from backend.providers.openai_compatible import Endpoint, OpenAICompatibleProvider

MODEL = "qwen2.5-coder-7b-instruct-q4_k_m"
GGUF_SHA256 = "509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c"
# Public, fictional evidence. Only the model inference and runtime measurements are real.
INCIDENT = (
    ("observe", "metrics", "归纳范围", "支付网关 P95 从 180 ms 增至 820 ms，订单查询正常。"),
    ("compare", "release", "核对时序", "14:00 灰度发布 v18。14:08 首次报警。没有分版本错误率。"),
    ("diagnose", "analyst", "提出假设", "上游未见限流，连接池等待 P95 为 460 ms。因果未确认。"),
    ("decision", "commander", "拟定方案", "只允许暂停灰度，版本回滚需要单独审批。"),
    ("verify", "reviewer", "设计验证", "要求连续观察 15 分钟，按版本对照延迟和错误率。"),
    ("handoff", "writer", "交接摘要", "接班人要知道当前决策、待确认项和下一步。"),
)
STEPS = [row[0] for row in INCIDENT]
FORK_PROMPT = "变更审批已拒绝。保持当前灰度比例，仅做只读分版本观测。写出决策和理由。"
SHARED = "请写一份支付网关高延迟的排查清单。按先后列出八项，每项各写检查动作和预期信号，约 280 字。"
INDEPENDENT = ("只用一句话解释数据库索引的作用。", "一句话说明 DNS 缓存的用途。")


def incident() -> RunSpec:
    steps = tuple(
        Step(
            key=key,
            agent=agent,
            label=label,
            deps=(STEPS[i - 1],) if i else (),
            prompt=label + "。结合本步证据和已有记录，写出判断、依据和仍未知的事实。",
            tool="read",
            evidence=evidence,
        )
        for i, (key, agent, label, evidence) in enumerate(INCIDENT)
    )
    return RunSpec(
        title="支付网关灰度排障",
        steps=steps,
        system="你是值班工程师。只引用给出的演练记录，不虚构操作结果。中文回答，限 100 字。",
        budget=2048,
    )


def batch(group: str) -> dict[str, RunSpec]:
    prompts = [SHARED] * 8 + list(INDEPENDENT)
    return {
        f"{group}-{i}": RunSpec(
            title="相同提示与独立提示",
            system="你是工程师，请准确回答，使用中文。",
            steps=(Step(key="answer", agent="engineer", label="回答", prompt=prompt),),
        )
        for i, prompt in enumerate(prompts)
    }


def signal_parent(path: Path, **data) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(pid=os.getpid(), **data)), encoding="utf-8")
    temp.replace(path)


class AtFourthDispatch(EventStore):
    """Only the writer can see this uncommitted event. Never simulate a crash."""

    @contextmanager
    def edit(self, run_id):
        with super().edit(run_id) as tx:
            yield tx
            event = tx.event(tx.head_seq)
            if event["step"] == STEPS[3] and event["kind"] == "llm.started":
                signal_parent(
                    self.barrier,
                    staged_seq=event["seq_id"],
                    staged_kind=event["kind"],
                    staged_step=event["step"],
                    transaction=self.db.in_transaction,
                    synchronous=self.db.execute("PRAGMA synchronous").fetchone()[0],
                )
                threading.Event().wait(timeout=60)
                raise TimeoutError("parent failed to kill the writer")


async def work(stage: str, db: Path, notice: Path, port: int) -> None:
    endpoint = Endpoint(f"http://127.0.0.1:{port}/v1", MODEL, os.environ.pop("AK_DRILL_TOKEN"))
    provider = OpenAICompatibleProvider(fast=[endpoint], strong=[endpoint], timeout=180)
    store_type = AtFourthDispatch if stage == "kill" else EventStore
    try:
        with store_type(db, full_sync=True) as store:
            if isinstance(store, AtFourthDispatch):
                store.barrier = notice
            runtime = Runtime(
                store,
                provider,
                scheduler=Scheduler(concurrency=2, max_parked=0 if stage == "hold" else None),
                tools=Tools(0),
                retry=RetryPolicy(attempts=1),
            )
            if stage in ("kill", "fresh"):
                await runtime.run(incident(), run_id="case" if stage == "kill" else "fresh")
            elif stage == "resume":
                if await runtime.recover_pending() != ["case"]:
                    raise RuntimeError("expected one interrupted run")
            elif stage == "fork":
                request = ForkRequest(step=STEPS[3], prompt=FORK_PROMPT)
                await runtime.fork("case", request, run_id="branch")
            elif stage in ("hold", "lend"):
                await asyncio.gather(
                    *(runtime.run(spec, run_id=rid) for rid, spec in batch(stage).items())
                )
            else:
                raise ValueError("unknown stage")
            if stage == "kill" or any(row["status"] != "completed" for row in store.recent()):
                raise RuntimeError(f"{stage}: incomplete DAG, check the model service")
            signal_parent(notice, scheduler=runtime.scheduler.snapshot())
    finally:
        await provider.aclose()


if __name__ == "__main__":
    _, phase, database, notification, proxy_port = sys.argv
    asyncio.run(work(phase, Path(database), Path(notification), int(proxy_port)))
