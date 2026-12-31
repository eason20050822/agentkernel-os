"""Lose one sandbox reply, reopen the WAL, then inspect the independent ledger."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.chaos.ledger import Ledger, Order
from backend.chaos.windows import AFTER, Case, Gateway, Window
from backend.kernel.durable import Runtime
from backend.kernel.outbox import WorkerKilled
from backend.kernel.store import EventStore
from backend.models import RunSpec, SideEffect, Step
from backend.providers.simulator import Simulator


async def exercise(folder: Path, policy: SideEffect) -> dict:
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=False)
    order = Case(0, policy, 1250, 0, AFTER)
    spec = RunSpec(
        title="沙箱对账",
        steps=(
            Step(
                key="pay",
                agent="cashier",
                label="扣账",
                prompt="摘录回执",
                tool="payment",
                side_effect=policy,
                evidence="cents=1250",
            ),
            Step(key="note", agent="clerk", label="草稿", prompt="拟对账说明", deps=("pay",)),
        ),
    )
    db = folder / "local.db"
    with Ledger(folder / "sandbox.db") as ledger:
        ledger.provision([Order(order.key, policy, order.cents, True)])
        for generation in (1, 2):
            gateway = Gateway(ledger, {order.key: Window(order)}, generation)
            with EventStore(db, full_sync=True) as store:
                runtime = Runtime(store, Simulator(0, 0), side_effects=gateway)
                if generation == 1:
                    try:
                        await runtime.run(spec, run_id=order.run_id, recover=False)
                    except WorkerKilled:
                        continue
                    raise RuntimeError("fault barrier was not reached")
                await runtime.recover_pending()
                state = store.replay(order.run_id)
                account = ledger.snapshot()
                return {
                    "status": state["status"],
                    "upstream": [op["outcome"] for op in account["operations"]],
                    "debits": len(account["debits"]),
                    "downstream": "completed" in state["steps"].get("note", {}),
                    "review_queue": store.review_queue(),
                }
    raise RuntimeError("missing recovery")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--policy", choices=("queryable", "idempotent", "non_idempotent"), default="queryable"
    )
    parser.add_argument("--save", type=Path, help="retain both databases in a new directory")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="outbox-example-") as tmp:
        result = await exercise(args.save or Path(tmp) / "demo", args.policy)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
