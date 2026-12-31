"""Kill the independent payment writer on each side of its own COMMIT.

The HTTP proxy and runtime stay alive. Both cases look like a dropped TCP
response to the client. Only a fresh reader of the bank can distinguish them.
"""

import asyncio
import multiprocessing as mp
import os
import secrets
import signal
import threading

import pytest

from backend.chaos.ledger import DESTINATION, Ledger, Order
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import CLEAN, Case
from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.intent_log import AMBIGUOUS, PREPARED
from backend.kernel.journal import encode
from backend.kernel.side_effects import HttpSideEffects
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from scripts.real_llm.payment_proxy import _listen
from scripts.real_llm.payment_worker import CENTS, ORDER_KEY, RUN_ID

TIMEOUT = 30


def writer(path, committed, pipe):
    with Ledger(path) as bank:

        def stop():
            db = bank.db
            row = db.execute(
                "SELECT debited, high_water, latest, (SELECT COUNT(*) FROM operations) FROM orders"
            ).fetchone()
            pipe.send((os.getpid(), db.in_transaction, tuple(row)))
            pipe.poll(2 * TIMEOUT)
            raise RuntimeError("gateway was never killed")

        if not committed:
            bank.db.create_function("park_writer", 0, stop)
            bank.db.execute(
                """CREATE TEMP TRIGGER barrier AFTER INSERT ON operations
                   BEGIN SELECT park_writer(); END"""
            )
        bank.handle(*pipe.recv(), generation=1)
        stop()


@pytest.mark.stress
@pytest.mark.parametrize(
    ("policy", "committed", "operations"),
    [
        ("queryable", False, ["ABSENT_FENCED", "APPLIED"]),
        ("queryable", True, ["APPLIED", "FOUND"]),
        ("idempotent", False, ["APPLIED"]),
        ("idempotent", True, ["APPLIED", "REPLAYED"]),
        ("non_idempotent", False, []),
        ("non_idempotent", True, ["APPLIED"]),
    ],
)
async def test_bank_failure_is_atomic_but_unknown_to_the_caller(
    tmp_path, policy, committed, operations
):
    ctx = mp.get_context("spawn")
    path = tmp_path / "bank.db"
    with Ledger(path) as bank:
        bank.provision([Order(ORDER_KEY, policy, CENTS, True)])

    proxy, child = ctx.Pipe()
    credential = secrets.token_hex(32)
    lost = threading.Event()
    sent = []

    def receive(generation, action, headers, packet):
        args = (
            action,
            headers["Idempotency-Key"],
            int(headers["X-Fencing-Token"]),
            headers["X-Request-SHA256"],
            packet.decode(),
        )
        sent.append(args)
        if len(sent) == 1:
            proxy.send(args)
            lost.wait(2 * TIMEOUT)
            return None
        with Ledger(path) as restarted:
            reply = restarted.handle(*args, generation=generation)
            return reply.code, encode(reply.body()).encode()

    with _listen({1: credential}, receive) as port, EventStore(tmp_path / "local.db") as store:
        async with HttpSideEffects(
            f"http://127.0.0.1:{port}", DESTINATION, bearer=credential, timeout=3 * TIMEOUT
        ) as gateway:
            model = Simulator(0, 0)
            runtime = Runtime(store, model, retry=RetryPolicy(base_ms=0), side_effects=gateway)
            spec = workflow(Case(0, policy, CENTS, 0, CLEAN), "v3")
            proc = ctx.Process(target=writer, args=(path, committed, child))
            proc.start()
            child.close()
            job = asyncio.create_task(runtime.run(spec, run_id=RUN_ID))
            try:
                assert await asyncio.to_thread(proxy.poll, TIMEOUT)
                (intent,) = store.outbox(RUN_ID)
                token = intent["fencing_token"]
                assert intent["phase"] == PREPARED and sent[0][2] == token
                assert proxy.recv() == (proc.pid, not committed, (CENTS, token, 1, 1))
                assert model.calls == 0
                proc.kill()
                proc.join(TIMEOUT)
                # multiprocessing maps Windows TerminateProcess to -SIGTERM.
                assert proc.exitcode == (-signal.SIGTERM if os.name == "nt" else -signal.SIGKILL)
                with Ledger(path) as reopened:
                    account = reopened.snapshot()
                    order = account["orders"][0]
                    assert len(account["operations"]) == len(account["debits"]) == int(committed)
                    assert order["high_water"] == (token if committed else 0)
                    assert order["latest"] == (1 if committed else None)
                    assert order["debited"] == (CENTS if committed else 0)
                    assert order["request_hash"] == (intent["request_hash"] if committed else None)
                lost.set()
                await asyncio.wait_for(job, TIMEOUT)
            finally:
                lost.set()
                if proc.is_alive():
                    proc.kill()
                    proc.join(TIMEOUT)
                proc.close()
                proxy.close()
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        manual = policy == "non_idempotent"
        assert store.replay(RUN_ID)["status"] == (AMBIGUOUS if manual else "completed")
        assert len(store.review_queue()) == int(manual)
        assert model.calls == (0 if manual else 2)
        assert len(sent) == 1 + int(not manual) + int(policy == "queryable" and not committed)
        with Ledger(path) as bank:
            final = bank.snapshot()
            assert [o["outcome"] for o in final["operations"]] == operations
            assert len(final["debits"]) == int(committed or not manual)
            assert bank.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert bank.db.execute("PRAGMA foreign_key_check").fetchone() is None
