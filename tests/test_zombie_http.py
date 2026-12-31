"""Two OS processes, one file WAL, independently timed HTTP requests and replies.

The first process remains alive across takeover. Neither a Python object shared
by the workers nor a mocked clock can make the old write lose the race.
"""

import asyncio
import multiprocessing as mp
import os
import secrets
import threading

import pytest

from backend.chaos.ledger import DESTINATION, Ledger, Order
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import CLEAN, Case
from backend.kernel.durable import Runtime
from backend.kernel.intent_log import AMBIGUOUS, PREPARED, RECONCILING, StaleFence
from backend.kernel.journal import encode
from backend.kernel.side_effects import HttpSideEffects
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from scripts.real_llm.payment_proxy import _listen
from scripts.real_llm.payment_worker import CENTS, ORDER_KEY, RUN_ID

TIMEOUT = 30


def execute(db, endpoint, credential, output):
    async def worker():
        async with HttpSideEffects(
            endpoint, DESTINATION, bearer=credential, timeout=3 * TIMEOUT
        ) as gateway:
            with EventStore(db) as store:
                model = Simulator(0, 0)
                runtime = Runtime(store, model, side_effects=gateway)
                try:
                    status = (await runtime.execute(RUN_ID))["status"]
                except StaleFence:
                    status = "fenced"
                output.send((os.getpid(), status, model.calls))

    asyncio.run(worker())


def join(process, reader):
    process.join(TIMEOUT)
    assert process.exitcode == 0
    assert reader.poll(TIMEOUT)
    pid, status, calls = reader.recv()
    assert pid == process.pid
    return status, calls


@pytest.mark.stress
@pytest.mark.parametrize("policy", ["queryable", "idempotent", "non_idempotent"])
@pytest.mark.parametrize("stall", ["request", "receipt"])
def test_live_process_cannot_commit_after_takeover(tmp_path, policy, stall):
    ctx = mp.get_context("spawn")
    local = tmp_path / "local.db"
    with EventStore(local, full_sync=True) as db:
        db.create(workflow(Case(0, policy, CENTS, 0, CLEAN), "v3"), run_id=RUN_ID)
    with Ledger(tmp_path / "bank.db") as bank:
        bank.provision([Order(ORDER_KEY, policy, CENTS, True)])
        credentials = {n: secrets.token_hex(32) for n in (1, 2)}
        parked = {n: threading.Event() for n in credentials}
        release = {n: threading.Event() for n in credentials}

        def pause(generation):
            parked[generation].set()
            if not release[generation].wait(2 * TIMEOUT):
                raise TimeoutError("test did not release the HTTP barrier")

        def receive(generation, action, headers, packet):
            if generation == 1 and stall == "request":
                pause(1)
            reply = bank.handle(
                action,
                headers["Idempotency-Key"],
                int(headers["X-Fencing-Token"]),
                headers["X-Request-SHA256"],
                packet.decode(),
                generation=generation,
            )
            # Keep B's response outstanding until A really tried to commit.
            # This tests the empty local receipt slot, not a UNIQUE collision.
            if stall == "receipt":
                pause(generation)
            return reply.code, encode(reply.body()).encode()

        procs = {}
        readers = {}
        with _listen(credentials, receive) as port, EventStore(local) as observer:
            try:
                for n in (1, 2):
                    reader, writer = ctx.Pipe(duplex=False)
                    readers[n] = reader
                    proc = ctx.Process(
                        target=execute,
                        args=(local, f"http://127.0.0.1:{port}", credentials[n], writer),
                    )
                    proc.start()
                    procs[n] = proc
                    writer.close()
                    if n == 1:
                        assert parked[1].wait(TIMEOUT)
                        old = observer.outbox(RUN_ID)[0]
                        assert old["phase"] == PREPARED
                        assert len(bank.snapshot()["debits"]) == int(stall == "receipt")
                assert len({p.pid for p in procs.values()} | {os.getpid()}) == 3
                manual = policy == "non_idempotent"
                dual_wait = stall == "receipt" and not manual
                if dual_wait:
                    assert parked[2].wait(TIMEOUT)
                    expected = RECONCILING if policy == "queryable" else PREPARED
                    assert observer.outbox(RUN_ID)[0]["phase"] == expected
                    assert not any(e["kind"] == "tool.completed" for e in observer.events())
                else:
                    assert join(procs[2], readers[2]) == (
                        (AMBIGUOUS, 0) if manual else ("completed", 2)
                    )
                assert observer.outbox(RUN_ID)[0]["fencing_token"] > old["fencing_token"]
                head = observer.get(RUN_ID)["head_seq"]
                assert procs[1].is_alive()
                release[1].set()
                assert join(procs[1], readers[1]) == ("fenced", 0)
                assert observer.get(RUN_ID)["head_seq"] == head
                if dual_wait:
                    release[2].set()
                    assert join(procs[2], readers[2]) == ("completed", 2)
                assert observer.replay(RUN_ID)["status"] == (AMBIGUOUS if manual else "completed")
                assert len(observer.review_queue()) == int(manual)
                assert sum(e["kind"] == "tool.completed" for e in observer.events()) == int(
                    not manual
                )
            finally:
                for event in release.values():
                    event.set()
                for proc in procs.values():
                    if proc.is_alive():
                        proc.kill()
                    proc.join(TIMEOUT)
                    proc.close()
                for reader in readers.values():
                    reader.close()
        account = bank.snapshot()
        assert len(account["debits"]) == 1 and account["orders"][0]["debited"] == CENTS
        if manual:
            # No request from B, so even a delayed packet from A can arrive after quarantine.
            expected = ["APPLIED"]
        elif stall == "request":
            prefix = ["ABSENT_FENCED"] if policy == "queryable" else []
            expected = [*prefix, "APPLIED", "STALE_FENCE"]
        else:
            expected = ["APPLIED", "FOUND" if policy == "queryable" else "REPLAYED"]
        assert [op["outcome"] for op in account["operations"]] == expected
