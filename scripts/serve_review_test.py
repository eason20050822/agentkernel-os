"""One isolated, held payment for Playwright. Control via stdin, never HTTP."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from backend.chaos.ledger import Ledger
from backend.config import Settings
from backend.kernel.store import EventStore
from backend.main import create_app
from examples.durable_outbox import exercise
from scripts.review_outbox import queue


def confirm(folder: Path) -> None:
    db = folder / "local.db"
    (row,) = queue(db)
    with Ledger(folder / "sandbox.db") as bank:
        (debit,) = bank.snapshot()["debits"]
    if debit["key"] != row["idempotency_key"]:
        raise ValueError("ledger belongs to a different order")
    ticket = folder / "ticket.json"
    ticket.write_text(
        json.dumps(
            {
                "run_id": row["run_id"],
                "step": row["step"],
                "review": {
                    "decision": "CONFIRMED",
                    "actor": "e2e",
                    "evidence_ref": "sandbox-1",
                    "output": debit["receipt"],
                    "fencing_token": row["fencing_token"],
                },
            }
        ),
        encoding="utf8",
    )
    subprocess.run(
        [sys.executable, "-m", "scripts.review_outbox", "--db", db, "--resolve", ticket],
        check=True,
        stdout=subprocess.DEVNULL,
    )


async def serve(folder: Path, sock: socket.socket) -> None:
    result = await exercise(folder, "non_idempotent")
    cfg = Settings(db=folder / "local.db", provider="simulator", sim_min_ms=0, sim_max_ms=0)
    sock.bind(("127.0.0.1", 0))
    # Reserve the live socket before telling Playwright its port. The OS queues
    # the first connection until uvicorn finishes the application lifespan.
    sock.listen()
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        print(sock.getsockname()[1], result["review_queue"][0]["run_id"], flush=True)
        if await asyncio.to_thread(sys.stdin.readline) != "confirm\n":
            return
        await asyncio.to_thread(confirm, folder)
        with EventStore(cfg.db, full_sync=True) as store:
            await cfg.build_runtime(store).recover_pending()
        with Ledger(folder / "sandbox.db") as bank:
            if len(bank.snapshot()["operations"]) != 1 or queue(cfg.db):
                raise RuntimeError("repeated gateway call or unresolved review")
        # Parent closes stdin after observing the change.
        await asyncio.to_thread(sys.stdin.readline)
    finally:
        server.should_exit = True
        await task


if __name__ == "__main__":
    with TemporaryDirectory(prefix="ak-review-") as tmp, socket.socket() as sock:
        asyncio.run(serve(Path(tmp) / "case", sock))
