"""Fail local SQLite writes after staging the event, outbox row and new run head."""

import asyncio
import sqlite3
import threading

import pytest

from backend.chaos.ledger import Ledger, Order
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import AFTER, CLEAN, Case, Gateway, Window
from backend.kernel.durable import Runtime
from backend.kernel.intent_log import AMBIGUOUS, PREPARED, StaleFence
from backend.kernel.outbox import Review, resolve
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from backend.supervisor import Supervisor


def refuse_write(db, event, failure):
    """Limit the temporary DB only, or let SQLite itself reject the final COMMIT."""
    if failure == "full":
        size = db.execute("PRAGMA page_size").fetchone()[0]
        pages = db.execute("PRAGMA page_count").fetchone()[0] + 32
        assert db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] == pages
        db.execute("CREATE TABLE pressure(data BLOB)")
        action = f"INSERT INTO pressure VALUES (zeroblob({pages * size}))"
    else:
        db.execute(
            """CREATE TABLE deferred_check(
                 ref TEXT REFERENCES runs(run_id) DEFERRABLE INITIALLY DEFERRED)"""
        )
        action = "INSERT INTO deferred_check VALUES ('missing-run')"
    # WriteBatch.flush updates the head last. This is late enough that the
    # corresponding event and materialized intent are both visible to the writer.
    db.execute(
        f"""CREATE TEMP TRIGGER fail_write AFTER UPDATE OF head_seq ON runs
            WHEN (SELECT kind FROM events WHERE seq_id=NEW.head_seq) = '{event}'
            BEGIN {action}; END"""
    )


@pytest.mark.parametrize("policy", ["queryable", "idempotent", "non_idempotent"])
@pytest.mark.parametrize("event", ["tool.started", "tool.completed"])
@pytest.mark.parametrize("failure", ["full", "deferred"])
async def test_recover_from_a_refused_local_write(tmp_path, policy, event, failure):
    path, account = tmp_path / "local.db", tmp_path / "bank.db"
    case = Case(0, policy, 700, 0, CLEAN)
    charged = event == "tool.completed"
    with EventStore(path) as db, Ledger(account) as bank:
        bank.provision([Order(case.key, policy, case.cents, True)])
        refuse_write(db.db, event, failure)
        sql = []
        db.db.set_trace_callback(sql.append)
        model = Simulator(0, 0)
        runtime = Runtime(db, model, side_effects=Gateway(bank, {case.key: Window(case)}, 1))
        if failure == "full":
            error, message = sqlite3.OperationalError, "database or disk is full"
        else:
            error, message = sqlite3.IntegrityError, "FOREIGN KEY constraint failed"
        with pytest.raises(error, match=message):
            await runtime.run(workflow(case, "v3"), run_id=case.run_id)
        if failure == "deferred":
            assert sql[-2:] == ["COMMIT", "ROLLBACK"]
        assert not db.db.in_transaction and model.calls == 0
        assert len(bank.snapshot()["debits"]) == int(charged)

    # Lose all process-local state. The TEMP trigger vanished with its connection.
    with EventStore(path) as db, Ledger(account) as bank:
        assert db.replay(case.run_id)["status"] == "running"
        assert [row["phase"] for row in db.outbox(case.run_id)] == ([PREPARED] if charged else [])
        assert not any(e["kind"] == event for e in db.events())
        before = bank.snapshot()
        assert len(before["operations"]) == len(before["debits"]) == int(charged)
        runtime = Runtime(
            db, Simulator(0, 0), side_effects=Gateway(bank, {case.key: Window(case)}, 2)
        )
        assert await runtime.recover_pending() == [case.run_id]
        held = charged and policy == "non_idempotent"
        assert db.replay(case.run_id)["status"] == (AMBIGUOUS if held else "completed")
        assert len(db.review_queue()) == int(held)
        assert runtime.provider.calls == (0 if held else 2)
        assert sum(e["kind"] == "tool.completed" for e in db.events()) == int(not held)
        after = bank.snapshot()
        assert len(after["debits"]) == 1 and after["orders"][0]["debited"] == case.cents
        expected = ["APPLIED"]
        if charged and not held:
            expected.append("FOUND" if policy == "queryable" else "REPLAYED")
        assert [op["outcome"] for op in after["operations"]] == expected


async def held_order(path, account):
    case = Case(0, "non_idempotent", 700, 0, AFTER)
    with EventStore(path) as db, Ledger(account) as bank:
        bank.provision([Order(case.key, case.policy, case.cents, True)])
        runtime = Runtime(
            db, Simulator(0, 0), side_effects=Gateway(bank, {case.key: Window(case)}, 1)
        )
        await runtime.run(workflow(case, "v3"), run_id=case.run_id)
        assert db.replay(case.run_id)["status"] == AMBIGUOUS
        assert runtime.provider.calls == 0
        (row,) = db.review_queue()
        return row, bank.snapshot()


async def test_cancel_from_a_new_connection_fully_syncs_the_stop_record(tmp_path):
    path = tmp_path / "local.db"
    await held_order(path, tmp_path / "bank.db")
    # A supervisor that never ran the original DAG has its own synchronous setting.
    with EventStore(path) as db:
        seen = []

        def observe():
            seen.append(db.db.execute("PRAGMA synchronous").fetchone()[0])

        db.db.create_function("observe_stop", 0, observe)
        db.db.execute(
            """CREATE TEMP TRIGGER observe_cancel AFTER INSERT ON events
               WHEN NEW.kind='run.stop_requested' BEGIN SELECT observe_stop(); END"""
        )
        supervisor = Supervisor(Runtime(db, Simulator(0, 0)))
        await supervisor.cancel("0")
        await supervisor.shutdown()
        assert seen == [2]
    with EventStore(path) as db:
        assert db.replay("0")["stop_after_review"]["terminal"] == "run.cancelled"


@pytest.mark.parametrize("concurrent", [False, True])
async def test_stop_wins_if_two_reviewers_race_with_cancellation(tmp_path, concurrent):
    path, account = tmp_path / "local.db", tmp_path / "bank.db"
    row, snapshot = await held_order(path, account)
    barrier = threading.Barrier(3 if concurrent else 2, timeout=15)

    def cancel():
        with EventStore(path) as db:
            supervisor = Supervisor(Runtime(db, Simulator(0, 0)))
            if concurrent:
                barrier.wait()
            asyncio.run(supervisor.cancel("0"))

    def confirm(actor):
        with EventStore(path) as db:
            assert db.review_queue() == [row]
            review = Review(
                decision="CONFIRMED",
                actor=actor,
                evidence_ref=f"ticket-{actor}",
                fencing_token=row["fencing_token"],
                output=snapshot["debits"][0]["receipt"],
            )
            barrier.wait()
            try:
                return resolve(db, "0", "pay", review)
            except StaleFence:
                return "stale"

    actors = ["first", "second"]
    jobs = [asyncio.to_thread(confirm, name) for name in actors]
    if concurrent:
        jobs.append(asyncio.to_thread(cancel))
    else:
        await asyncio.to_thread(cancel)
    results = (await asyncio.gather(*jobs))[:2]
    assert results.count("stale") == 1
    winner = 1 - results.index("stale")
    # A confirmation can finish before the cancellation acquires the writer lock.
    # Even then the next dispatcher must see a terminal stop, never a pending DAG.
    assert results[winner] in ({"cancelled", "pending"} if concurrent else {"cancelled"})
    with EventStore(path) as db, Ledger(account) as bank:
        assert db.replay("0")["status"] == "cancelled" and not db.review_queue()
        (receipt,) = (e["payload"] for e in db.events() if e["kind"] == "tool.completed")
        assert receipt["review"]["actor"] == actors[winner]
        assert receipt["output"] == snapshot["debits"][0]["receipt"]
        runtime = Runtime(db, Simulator(0, 0))
        assert await runtime.recover_pending() == []
        assert runtime.provider.calls == 0
        assert bank.snapshot() == snapshot
