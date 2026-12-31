"""Disposable writer for the physical WAL rollback tests, with no network or model service."""

import asyncio
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from backend.chaos.ledger import Ledger
from backend.chaos.windows import CLEAN, Case, Gateway, Window
from backend.kernel.durable import Runtime
from backend.kernel.outbox import Review, resolve
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from scripts.real_llm.worker import signal_parent


def run(root: Path, generation: int, policy: str, barrier: str) -> None:
    case = Case(0, policy, 700, 0, CLEAN)

    class PausingStore(EventStore):
        def stop(self, event):
            signal_parent(
                root / f"{generation}.json",
                staged=event["kind"],
                seq=event["seq_id"],
                in_tx=self.db.in_transaction,
                outbox=self.outbox("0"),
            )
            threading.Event().wait(timeout=60)
            raise TimeoutError("writer was not killed")

        @contextmanager
        def edit(self, run_id):
            with super().edit(run_id) as tx:
                yield tx
                event = tx.event(tx.head_seq)
                if event["kind"] == barrier:
                    self.stop(event)
            if event["kind"] == "tool.started" and barrier == "after_prepare":
                self.stop(event)
            if event["kind"] in {"run.reviewed", "run.cancelled"} and barrier == "after_review":
                self.stop(event)

    with Ledger(root / "bank.db") as ledger, PausingStore(root / "local.db") as db:
        if barrier in {"run.reviewed", "run.cancelled", "after_review"}:
            (row,) = db.review_queue()
            (debit,) = ledger.snapshot()["debits"]
            if row["idempotency_key"] != debit["key"]:
                raise ValueError("wrong order for this queue item")
            resolve(
                db,
                "0",
                "pay",
                Review(
                    fencing_token=row["fencing_token"],
                    decision="CONFIRMED",
                    actor="cashier",
                    evidence_ref="ledger-1",
                    output=debit["receipt"],
                ),
            )
            raise RuntimeError("review barrier missed")
        adapter = Gateway(ledger, {case.key: Window(case)}, generation)
        rt = Runtime(db, Simulator(0, 0), side_effects=adapter)
        asyncio.run(rt.recover_pending())


if __name__ == "__main__":
    _, folder, generation, policy, barrier = sys.argv
    run(Path(folder), int(generation), policy, barrier)
