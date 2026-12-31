"""Adversarial schedules with two WAL connections and a separately committed ledger."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.chaos.ledger import DESTINATION, Ledger, Order
from backend.chaos.outbox_bench import run_arm, workflow
from backend.chaos.windows import AFTER, ARMS, CLEAN, ZOMBIE, Case, Gateway, Window
from backend.kernel.durable import Runtime, WorkerKilled
from backend.kernel.intent_log import AMBIGUOUS, RECONCILING, StaleFence
from backend.kernel.outbox import Review, resolve
from backend.kernel.side_effects import Dispatch, Proof, command
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator


def make_dispatch(case, token):
    spec = workflow(case, "v3")
    return Dispatch(case.key, token, command(DESTINATION, spec.steps[0], {}))


def upstream(ledger, operation, action="execute", generation=1):
    return ledger.handle(
        action,
        operation.idempotency_key,
        operation.fencing_token,
        operation.request_hash,
        operation.body if action == "execute" else "{}",
        generation=generation,
    )


@pytest.mark.parametrize("stall", ["request", "receipt"])
async def test_dual_fence_blocks_both_old_packet_and_stale_local_writer(tmp_path, stall):
    path = tmp_path / "local.db"
    case = Case(0, "queryable", 600, 0, ZOMBIE, stall)
    spec = workflow(case, "v3")
    gate = Window(case)
    gates = {case.key: gate}
    with (
        Ledger(tmp_path / "ledger.db") as ledger,
        EventStore(path) as first,
        EventStore(path) as second,
    ):
        ledger.provision([Order(case.key, case.policy, case.cents, True)])
        old = Runtime(first, Simulator(0, 0), side_effects=Gateway(ledger, gates, 1))
        fresh = Runtime(second, Simulator(0, 0), side_effects=Gateway(ledger, gates, 2))
        a = asyncio.create_task(old.run(spec, run_id="0"))
        await asyncio.wait_for(gate.waiting[1].wait(), 2)
        row = first.outbox("0")[0]
        stale = make_dispatch(case, row["fencing_token"])
        assert stale.request_hash == row["request_hash"]
        b = asyncio.create_task(fresh.execute("0"))
        if stall == "receipt":
            await asyncio.wait_for(gate.waiting[2].wait(), 2)
            assert second.outbox("0")[0]["phase"] == RECONCILING
        else:
            await asyncio.wait_for(b, 2)
        assert second.outbox("0")[0]["fencing_token"] > stale.fencing_token
        # A new attempt must be stopped before any network operation.
        before = ledger.snapshot()
        with pytest.raises(StaleFence):
            await old.outbox.dispatch("0", spec.steps[0], stale, "execute")
        assert ledger.snapshot() == before
        # A packet that was already in transport can only be rejected by the receiver.
        gate.release[1].set()
        with pytest.raises(StaleFence):
            await asyncio.wait_for(a, 2)
        if stall == "receipt":
            assert not any(e["kind"] == "tool.completed" for e in first.events())
            gate.release[2].set()
            await asyncio.wait_for(b, 2)
        outcome = ledger.snapshot()
        assert outcome["orders"][0]["debited"] == case.cents
        assert len(outcome["debits"]) == 1
        assert [e["outcome"] for e in outcome["operations"]] == (
            ["ABSENT_FENCED", "APPLIED", "STALE_FENCE"]
            if stall == "request"
            else ["APPLIED", "FOUND"]
        )
        assert first.replay("0") == second.replay("0")
        assert first.replay("0")["status"] == "completed"
        assert sum(e["kind"] == "tool.completed" for e in second.events()) == 1
        assert old.provider.calls == 0 and fresh.provider.calls == 2


@pytest.mark.parametrize("arm", ARMS)
async def test_same_adversarial_tape_distinguishes_first_receipt_from_unique_receipt(arm):
    result = await run_arm(0, ZOMBIE, arm, size=8, slots=4)
    for row in result["trials"]:
        key = f"{row['index']}:pay:tool"
        payments = [d for d in result["ledger"]["debits"] if d["key"] == key]
        generations = [p["generation"] for p in payments]
        if arm == "v3":
            assert row["workers"] == ["fenced", "completed"]
            assert generations == ([2] if row["stall"] == "request" else [1])
        else:
            assert generations == ([2, 1] if row["stall"] == "request" else [1, 2])
        if arm != "standard":
            (receipt,) = [e for e in row["local"]["events"] if e["kind"] == "tool.completed"]
            assert receipt["receipt"] == payments[0]["id"]
            if arm == "v2" and row["stall"] == "receipt":
                assert receipt["attempt"] == 1 and row["workers"][1] == "terminal_conflict"


async def test_new_run_epoch_revokes_the_sender_before_any_new_prepare(tmp_path):
    case = Case(0, "queryable", 600, 0, AFTER)
    spec = workflow(case, "v3")
    path = tmp_path / "local.db"
    with (
        Ledger(tmp_path / "ledger.db") as ledger,
        EventStore(path) as first,
        EventStore(path) as second,
    ):
        ledger.provision([Order(case.key, case.policy, case.cents, True)])
        gateway = Gateway(ledger, {case.key: Window(case)}, 1)
        old = Runtime(first, Simulator(0, 0), side_effects=gateway)
        with pytest.raises(WorkerKilled):
            await old.run(spec, run_id="0", recover=False)
        row = first.outbox("0")[0]
        request = make_dispatch(case, row["fencing_token"])
        proof = Proof(
            **request.identity, status="APPLIED", output=ledger.snapshot()["debits"][0]["receipt"]
        )
        next_runtime = Runtime(
            second, Simulator(0, 0), side_effects=Gateway(ledger, gateway.windows, 2)
        )
        # Pause immediately after takeover, before the replacement has reached its tool.
        _, epoch = next_runtime._begin("0")
        assert epoch > request.fencing_token
        with pytest.raises(StaleFence):
            await old.outbox.dispatch("0", spec.steps[0], request, "execute")
        with pytest.raises(StaleFence):
            old.outbox.commit("0", spec.steps[0], request, proof, "execute", 1)
        assert second.outbox("0")[0] == row
        await next_runtime.execute("0")
        assert len(ledger.snapshot()["debits"]) == 1
        assert second.replay("0")["status"] == "completed"


async def test_preparation_and_receipt_are_atomic_even_if_sql_component_fails(tmp_path):
    case = Case(0, "queryable", 600, 0, CLEAN)
    with Ledger(tmp_path / "ledger.db") as ledger, EventStore(tmp_path / "local.db") as store:
        ledger.provision([Order(case.key, case.policy, case.cents, True)])
        run = Runtime(
            store, Simulator(0, 0), side_effects=Gateway(ledger, {case.key: Window(case)}, 1)
        )
        for op in ["INSERT", "UPDATE"]:
            store.db.execute(f"""CREATE TRIGGER reject BEFORE {op} ON side_effect_outbox
                                 BEGIN SELECT RAISE(ABORT,'injected rollback'); END""")
            with pytest.raises(sqlite3.IntegrityError, match="rollback"):
                if op == "INSERT":
                    await run.run(workflow(case, "v3"), run_id="0")
                else:
                    await run.execute("0")
            store.db.execute("DROP TRIGGER reject")
            assert store.replay("0")["status"] == "running"
            assert not any(e["kind"] == "tool.completed" for e in store.events())
            assert len(ledger.snapshot()["debits"]) == len(store.outbox("0")) == int(op == "UPDATE")
        await run.recover_pending()
        assert store.outbox("0")[0]["phase"] == "COMMITTED"
        assert len(ledger.snapshot()["debits"]) == 1


def test_query_and_stalled_send_linearize_in_either_order(tmp_path):
    """No sleep-based ordering. Each connection is owned by a different thread."""
    path = tmp_path / "remote.db"
    cases = [Case(i, "queryable", 600, 0, CLEAN) for i in range(100)]
    with Ledger(path) as one, Ledger(path) as two, ThreadPoolExecutor(max_workers=2) as pool:
        one.provision(Order(c.key, c.policy, c.cents, True) for c in cases)
        for case in cases:
            gate = threading.Barrier(2, timeout=10)
            old, current = make_dispatch(case, 1), make_dispatch(case, 2)

            def send(dispatch=old, barrier=gate):
                barrier.wait()
                return upstream(one, dispatch)

            def reconcile(dispatch=current, barrier=gate):
                barrier.wait()
                return upstream(two, dispatch, "reconcile", 2)

            a = pool.submit(send)
            b = pool.submit(reconcile)
            reply, proof = a.result(timeout=15), b.result(timeout=15)
            if proof.outcome == "ABSENT_FENCED":
                assert reply.outcome == "STALE_FENCE"
                assert upstream(two, current, generation=2).outcome == "APPLIED"
            else:
                assert proof.outcome == "FOUND" and reply.outcome == "APPLIED"
        snapshot = one.snapshot()
        assert len(snapshot["debits"]) == len(cases)
        assert all(o["high_water"] == 2 and o["debited"] == 600 for o in snapshot["orders"])


@pytest.mark.parametrize("token", [True, 0, -1, 2**63, 1.5, "7"])
def test_invalid_tokens_cannot_advance_the_receiver_or_debit(tmp_path, token):
    case = Case(0, "queryable", 600, 0, CLEAN)
    with Ledger(tmp_path / "bank.db") as bank:
        bank.provision([Order(case.key, case.policy, case.cents, True)])
        before = bank.snapshot()
        with pytest.raises(ValueError, match="invalid token"):
            upstream(bank, make_dispatch(case, token))
        assert bank.snapshot() == before


def test_invalid_sender_cannot_reserve_a_high_epoch_by_sending_a_bad_body(tmp_path):
    case = Case(0, "queryable", 600, 0, CLEAN)
    with Ledger(tmp_path / "bank.db") as bank:
        bank.provision([Order(case.key, case.policy, case.cents, True)])
        req = make_dispatch(case, 91)
        with pytest.raises(ValueError, match="invalid lab request"):
            upstream(bank, req, "invalid")
        with pytest.raises(ValueError, match="unprovisioned"):
            upstream(bank, Dispatch("other:pay:tool", 91, req.body))
        reply = bank.handle("execute", case.key, 91, req.request_hash, "{}", generation=1)
        assert reply.code == 409 and reply.outcome == "INVALID_BODY" and reply.proof is None
        snapshot = bank.snapshot()
        assert snapshot["orders"][0]["high_water"] == 0 and not snapshot["debits"]
        assert upstream(bank, make_dispatch(case, 1)).outcome == "APPLIED"
        assert len(bank.snapshot()["debits"]) == 1


@pytest.mark.parametrize("policy", ["idempotent", "queryable", "non_idempotent"])
def test_remote_guard_before_any_balance_change(tmp_path, policy):
    case = Case(0, policy, 600, 0, CLEAN)
    with Ledger(tmp_path / "db") as ledger:
        ledger.provision([Order(case.key, case.policy, case.cents, True)])
        req = make_dispatch(case, 7)
        assert upstream(ledger, req).outcome == "APPLIED"
        assert upstream(ledger, make_dispatch(case, 6)).outcome == "STALE_FENCE"
        assert (
            ledger.handle(
                "execute", case.key, None, req.request_hash, req.body, generation=2
            ).outcome
            == "MISSING_FENCE"
        )
        assert upstream(ledger, req).outcome == (
            "REPLAYED" if policy == "idempotent" else "FENCE_REUSE"
        )
        altered = Dispatch(case.key, 10, req.body.replace("600", "900"))
        assert upstream(ledger, altered).outcome == "KEY_CONFLICT"
        assert ledger.snapshot()["orders"][0]["high_water"] == 7
        assert upstream(ledger, make_dispatch(case, 12), "reconcile").outcome == (
            "FOUND" if policy == "queryable" else "UNSUPPORTED"
        )
        assert len(ledger.snapshot()["debits"]) == 1
        with pytest.raises(sqlite3.IntegrityError):
            ledger.db.execute("DELETE FROM debits")


async def test_no_claimed_guarantee_against_an_unfenceable_late_packet(tmp_path):
    """An opaque receiver can still commit a previously sent request after quarantine."""
    case = Case(0, "non_idempotent", 600, 0, ZOMBIE, "request")
    window = Window(case)
    path = tmp_path / "local.db"
    with Ledger(tmp_path / "ledger.db") as ledger, EventStore(path) as one, EventStore(path) as two:
        ledger.provision([Order(case.key, case.policy, case.cents, True)])
        old = Runtime(one, Simulator(0, 0), side_effects=Gateway(ledger, {case.key: window}, 1))
        current = Runtime(two, Simulator(0, 0), side_effects=Gateway(ledger, {case.key: window}, 2))
        first = asyncio.create_task(old.run(workflow(case, "v3"), run_id="0"))
        await asyncio.wait_for(window.waiting[1].wait(), 3)
        await current.execute("0")
        assert two.review_queue() and not ledger.snapshot()["operations"]
        window.release[1].set()
        with pytest.raises(StaleFence):
            await first
        assert one.replay("0")["status"] == AMBIGUOUS
        assert len(ledger.snapshot()["debits"]) == 1 and current.provider.calls == 0


def test_one_review_wins_between_two_connections(tmp_path):
    case = Case(0, "non_idempotent", 600, 0, AFTER)
    path = tmp_path / "local.db"
    with (
        Ledger(tmp_path / "ledger.db") as ledger,
        EventStore(path) as a,
        EventStore(path) as b,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        ledger.provision([Order(case.key, case.policy, case.cents, True)])
        rt = Runtime(a, Simulator(0, 0), side_effects=Gateway(ledger, {case.key: Window(case)}, 1))
        asyncio.run(rt.run(workflow(case, "v3"), run_id="0"))
        token = a.review_queue()[0]["fencing_token"]
        barrier = threading.Barrier(2, timeout=5)

        def reviewer(db, actor):
            barrier.wait()
            try:
                return resolve(
                    db,
                    "0",
                    "pay",
                    Review(
                        decision="CONFIRMED",
                        actor=actor,
                        evidence_ref="ticket",
                        output="confirmed",
                        fencing_token=token,
                    ),
                )
            except StaleFence:
                return "stale"

        assert sorted(pool.map(reviewer, [a, b], ["one", "two"])) == ["pending", "stale"]
        assert a.replay("0") == b.replay("0")
        assert sum(e["kind"] == "tool.completed" for e in b.events()) == 1
