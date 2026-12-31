"""The WAL is the only bridge between disposable dispatchers in these tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from backend.chaos.ledger import DESTINATION, Ledger, Order
from backend.chaos.windows import AFTER, BEFORE, CLEAN, Case, Gateway, Window
from backend.kernel.durable import Runtime, WorkerKilled
from backend.kernel.effects import RetryPolicy
from backend.kernel.intent_log import AMBIGUOUS, PREPARED, RECONCILING, StaleFence, apply_intent
from backend.kernel.journal import IntegrityError, digest
from backend.kernel.outbox import Review, ReviewRequired, resolve
from backend.kernel.side_effects import Proof
from backend.kernel.store import EventStore
from backend.kernel.tools import ToolError
from backend.models import ForkRequest, Injection, RunSpec, Step
from backend.providers.simulator import Simulator
from backend.supervisor import Supervisor
from backend.telemetry import derive_spans

POLICIES = ("idempotent", "queryable", "non_idempotent")


def payment(policy="queryable", **options):
    return RunSpec(
        title="test",
        steps=(
            Step(
                key="pay",
                label="pay",
                agent="cashier",
                prompt="check",
                tool="payment",
                side_effect=policy,
                evidence="cents=600",
            ),
            Step(key="send", label="draft", agent="clerk", prompt="draft", deps=("pay",)),
        ),
        **options,
    )


def engine(store, adapter, **kwargs):
    return Runtime(
        store,
        Simulator(0, 0),
        side_effects=adapter,
        retry=kwargs.pop("retry", RetryPolicy(base_ms=0)),
        **kwargs,
    )


def kinds(store, rid="0"):
    return [e["kind"] for e in store.events(rid)]


def review(row, decision="CONFIRMED"):
    return Review(
        decision=decision,
        actor="oncall",
        evidence_ref="audit-7",
        output="verified-600" if decision == "CONFIRMED" else None,
        fencing_token=row["fencing_token"],
    )


class Adapter:
    destination = DESTINATION

    def __init__(self):
        self.executions = []
        self.queries = []

    async def execute(self, request):
        self.executions.append(request)
        return Proof(status="APPLIED", output="confirmed", **request.identity)

    async def reconcile(self, **identity):
        self.queries.append(identity)
        return Proof(status="APPLIED", output="found", **identity)


@pytest.mark.parametrize("mode", ["memory", "rollback", "refused_sync"])
async def test_no_send_when_a_connection_cannot_make_intents_durable(tmp_path, mode):
    """A connection can accept SQL while declining the requested durability level."""
    with EventStore(":memory:" if mode == "memory" else tmp_path / "log.db") as store:
        api = Adapter()
        runtime = engine(store, api)
        if mode != "memory":
            store.create(payment(), run_id="0")
        if mode == "rollback":
            assert store.db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        if mode == "refused_sync":

            def refuse_upgrade(action, setting, value, *unused):
                if action == sqlite3.SQLITE_PRAGMA and setting == "synchronous" and value:
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            store.db.set_authorizer(refuse_upgrade)
            with pytest.raises(IntegrityError, match="durable outbox writes"):
                await runtime.execute("0")
        else:
            with pytest.raises(ValueError, match="file-backed WAL"):
                if mode == "memory":
                    await runtime.run(payment(), run_id="0")
                else:
                    await runtime.execute("0")
        assert kinds(store) == ([] if mode == "memory" else ["run.created"])
        assert not store.outbox("0")
        assert not api.executions and not api.queries and runtime.provider.calls == 0


@pytest.mark.parametrize("policy", POLICIES)
async def test_fault_injected_after_prepare_but_before_io_obeys_the_declared_policy(
    tmp_path, policy
):
    case = Case(0, policy, 600, 0, CLEAN)
    with Ledger(tmp_path / "bank.db") as bank, EventStore(tmp_path / "local.db") as db:
        bank.provision([Order(case.key, policy, 600, True)])
        run = engine(db, Gateway(bank, {case.key: Window(case)}, 1))
        spec = payment(policy, injections=(Injection(step="pay", fault="tool_crash"),))
        await run.run(spec, run_id="0")
        orders = bank.snapshot()
        tokens = [e["seq_id"] for e in db.events("0") if e["kind"] == PREPARED]
        expected = {
            "non_idempotent": [],
            "queryable": ["ABSENT_FENCED", "APPLIED"],
            "idempotent": ["APPLIED"],
        }[policy]
        assert [op["outcome"] for op in orders["operations"]] == expected
        assert len(tokens) == 1 + int(bool(expected))
        assert all(op["token"] == tokens[-1] > tokens[0] for op in orders["operations"])
        assert len(orders["debits"]) == kinds(db).count("tool.completed") == int(bool(expected))
        assert db.replay("0")["status"] == ("completed" if expected else AMBIGUOUS)
        assert run.provider.calls == (2 if expected else 0)


async def test_invalid_destination_and_exhausted_delivery_budget_do_not_issue_permits(tmp_path):
    with EventStore(tmp_path / "local.db") as db:
        api = Adapter()
        run = engine(db, api)
        spec = payment()
        db.create(spec, run_id="0")
        with pytest.raises(ReviewRequired, match="no_delivery_budget"):
            await run.outbox.deliver("0", spec.steps[0], {}, attempts=0, delay=run.retry.delay)
        api.destination = "  "
        with pytest.raises(ValueError, match="destination"):
            await run.execute("0")
        assert db.replay("0")["status"] == "failed"
        assert PREPARED not in kinds(db) and not db.outbox("0")
        assert not api.executions and not api.queries


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("window", [CLEAN, BEFORE, AFTER])
async def test_exact_crash_boundaries_reopen_and_replay(tmp_path, policy, window):
    db, upstream = tmp_path / "runtime.db", tmp_path / "remote.db"
    case = Case(0, policy, 600, 0, window)
    gate = Window(case)
    with Ledger(upstream) as ledger, EventStore(db, full_sync=True) as store:
        ledger.provision([Order(case.key, policy, 600, True)])
        client = Gateway(ledger, {case.key: gate}, 1)
        primary = engine(store, client, before_outbox_commit=client.before_commit)
        if window == CLEAN:
            await primary.run(payment(policy), run_id="0")
        else:
            with pytest.raises(WorkerKilled):
                await primary.run(payment(policy), run_id="0", recover=False)
            assert store.replay("0")["status"] == "crashed"
            assert "tool.completed" not in kinds(store)
            assert len(store.outbox("0")) == int(window == AFTER)
            assert len(ledger.snapshot()["debits"]) == int(window == AFTER)
            assert primary.provider.calls == 0
            if window == BEFORE:
                assert PREPARED not in kinds(store)
            else:
                assert store.outbox("0")[0]["phase"] == PREPARED
    with Ledger(upstream) as ledger, EventStore(db, full_sync=True) as store:
        replacement = engine(store, Gateway(ledger, {case.key: gate}, 2))
        assert await replacement.recover_pending() == ([] if window == CLEAN else ["0"])
        snap = ledger.snapshot()
        assert len(snap["debits"]) == 1 and snap["orders"][0]["debited"] == 600
        held = window == AFTER and policy == "non_idempotent"
        assert bool(store.review_queue()) == held
        assert store.replay("0")["status"] == (AMBIGUOUS if held else "completed")
        assert store.pending() == []
        assert await replacement.recover_pending() == []
        await replacement.execute("0")
        events = store.events("0")
        assert ledger.snapshot() == snap
        assert store.events("0") == events
        assert kinds(store).count("tool.completed") == int(not held)
        assert [e["step"] for e in events if e["kind"] == "llm.completed"] == (
            [] if held else ["pay", "send"]
        )
        tokens = [e["payload"]["fencing_token"] for e in events if e["kind"] == PREPARED]
        assert tokens == [e["seq_id"] for e in events if e["kind"] == PREPARED]
        assert len(tokens) == 1 + int(window == AFTER and not held)
        assert [x["token"] for x in snap["operations"]] == tokens
        assert {x["key"] for x in snap["operations"]} == {case.key}
        if window == AFTER and policy == "queryable":
            assert kinds(store).index(RECONCILING) < kinds(store).index("tool.completed")
            assert [x["outcome"] for x in snap["operations"]] == ["APPLIED", "FOUND"]
        if window == AFTER and policy == "idempotent":
            assert [x["outcome"] for x in snap["operations"]] == ["APPLIED", "REPLAYED"]
        assert all(s["status"] != "running" for s in derive_spans(store.get("0"), events))


async def test_separate_connection_sees_atomic_intent_before_io(tmp_path):
    path = tmp_path / "db"
    points = []
    with EventStore(path, full_sync=True) as db, closing(sqlite3.connect(path)) as other:

        def before(request):
            assert db.db.in_transaction
            assert other.execute("SELECT COUNT(*) FROM side_effect_outbox").fetchone() == (0,)
            assert other.execute(
                "SELECT COUNT(*) FROM events WHERE kind='INTENT_PREPARED'"
            ).fetchone() == (0,)
            points.append(request.fencing_token)

        class Observer(Adapter):
            async def execute(self, request):
                assert not db.db.in_transaction
                other.execute("BEGIN IMMEDIATE")
                row = other.execute(
                    """SELECT e.kind,o.phase,e.seq_id,o.fencing_token,o.request_hash FROM events e
                       JOIN side_effect_outbox o ON e.seq_id=o.fencing_token"""
                ).fetchone()
                other.rollback()
                assert row == (PREPARED, PREPARED, points[0], points[0], request.request_hash)
                points.append(request.fencing_token)
                return await super().execute(request)

        await engine(db, Observer(), before_outbox_commit=before).run(payment(), run_id="0")
        assert len(points) == 2 and points[0] == points[1]
        row = db.outbox("0")[0]
        assert row["phase"] == "COMMITTED" and row["receipt_seq"] == row["updated_seq"]
        assert db.event("0", row["receipt_seq"])["kind"] == "tool.completed"


async def test_default_writer_upgrades_on_dispatch_and_after_restart(tmp_path):
    path = tmp_path / "db"
    observed = []

    class Interrupted(Adapter):
        async def execute(self, request):
            observed.append(db.db.execute("PRAGMA synchronous").fetchone()[0])
            raise WorkerKilled("pay")

    with EventStore(path) as db:
        assert db.db.execute("PRAGMA synchronous").fetchone()[0] == 1
        with pytest.raises(WorkerKilled):
            await engine(db, Interrupted()).run(payment(), run_id="0", recover=False)
        assert observed == [2]
    with EventStore(path) as db:
        assert db.db.execute("PRAGMA synchronous").fetchone()[0] == 1
        await engine(db, Adapter()).recover_pending()
        assert db.db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert db.replay("0")["status"] == "completed"


async def test_unexpected_late_failure_cannot_stop_replacement(tmp_path):
    path = tmp_path / "db"
    entered, unblock = asyncio.Event(), asyncio.Event()
    with EventStore(path) as old, EventStore(path) as new:
        runtime = engine(old, Adapter())
        supervisor = Supervisor(runtime)

        async def hang(*args, **kwargs):
            entered.set()
            await unblock.wait()
            raise RuntimeError("late internal error")

        runtime.scheduler.run = hang
        old.create(payment(), run_id="0")
        supervisor.start("0")
        task = supervisor.tasks["0"]
        await asyncio.wait_for(entered.wait(), 3)
        replacement = engine(new, Adapter())
        replacement._begin("0")
        head = new.get("0")["head_seq"]
        unblock.set()
        await asyncio.wait_for(task, 3)
        assert new.get("0")["head_seq"] == head
        await replacement.execute("0")
        assert new.replay("0")["status"] == "completed"
        await supervisor.shutdown()


@pytest.mark.parametrize("decision", ["CONFIRMED", "COMPENSATED", "NOT_APPLIED"])
async def test_queue_survives_restart_and_operator_is_fenced(tmp_path, decision):
    path = tmp_path / "db"

    class Disconnected(Adapter):
        async def execute(self, request):
            self.executions.append(request)
            raise ToolError("irretrievable")

    api = Disconnected()
    with EventStore(path) as db:
        await engine(db, api).run(payment("non_idempotent"), run_id="0")
        (row,) = db.review_queue()
        assert row["fencing_token"] > api.executions[0].fencing_token
        assert not db.pending() and db.get("0")["status"] == AMBIGUOUS
        with pytest.raises(ValueError, match="terminal"):
            db.fork("0", ForkRequest(step="pay"))
    with EventStore(path) as db:
        before = db.get("0")
        verdict = review(row, decision)
        with pytest.raises(StaleFence):
            resolve(db, "0", "pay", verdict.model_copy(update={"fencing_token": 1}))
        assert db.get("0") == before
        result = resolve(db, "0", "pay", verdict)
        assert result == ("pending" if decision == "CONFIRMED" else "cancelled")
        with pytest.raises(StaleFence):
            resolve(db, "0", "pay", verdict)
        assert not db.review_queue()
        await engine(db, api).recover_pending()
        state = db.replay("0")
        if decision == "CONFIRMED":
            assert state["status"] == "completed"
            assert db.event("0", state["steps"]["pay"]["tool"])["payload"]["source"] == "manual"
        else:
            assert state["status"] == "cancelled" and "send" not in state["steps"]
            assert db.outbox("0")[0]["phase"] == decision
        assert len(api.executions) == 1 and not api.queries
        assert any(
            e["payload"].get("review", {}).get("evidence_ref") == "audit-7" for e in db.events()
        )
        assert all(s["status"] != "running" for s in derive_spans(db.get("0"), db.events()))


@pytest.mark.parametrize(
    "fault",
    [
        "unknown",
        "timeout",
        "mismatched_key",
        "mismatched_hash",
        "old_generation",
        "malformed",
        "invalid_status",
        "remote_error",
        "absent_fenced",
    ],
)
async def test_absence_requires_a_bound_fence_barrier(tmp_path, fault):
    class Uncertain(Adapter):
        async def execute(self, request):
            answer = await super().execute(request)
            if len(self.executions) == 1:
                raise WorkerKilled("pay")
            return answer

        async def reconcile(self, **identity):
            self.queries.append(identity.copy())
            if fault == "timeout":
                raise TimeoutError
            if fault == "malformed":
                return None
            if fault == "remote_error":
                raise ValueError("secret-sample")
            if fault == "invalid_status":
                return Proof(**identity, status="MISSING")
            if fault == "mismatched_key":
                identity["idempotency_key"] = "wrong"
            if fault == "mismatched_hash":
                identity["request_hash"] = "e" * 64
            if fault == "old_generation":
                identity["fencing_token"] = self.executions[0].fencing_token
            return Proof(**identity, status="UNKNOWN" if fault == "unknown" else "ABSENT_FENCED")

    api = Uncertain()
    with EventStore(tmp_path / "db") as db:
        runtime = engine(db, api, retry=RetryPolicy(attempts=2, base_ms=0))
        await runtime.run(payment(), run_id="0")
        confirmed = fault == "absent_fenced"
        assert db.replay("0")["status"] == ("completed" if confirmed else AMBIGUOUS)
        assert ("ABSENT_FENCED" in kinds(db)) == confirmed
        assert len(api.executions) == 1 + int(confirmed)
        assert len(api.queries) == 1 + int(fault == "timeout")
        assert "secret-sample" not in json.dumps(db.events())
        assert runtime.provider.calls == 2 * int(confirmed)


@pytest.mark.parametrize("policy", POLICIES)
async def test_no_new_write_after_tool_receipt_even_on_model_failure(tmp_path, policy):
    with EventStore(tmp_path / "db") as db:
        api = Adapter()
        run = engine(db, api)
        await run.run(
            payment(policy, injections=(Injection(step="pay", fault="worker_kill"),)), run_id="0"
        )
        assert db.replay("0")["status"] == "completed" and len(api.executions) == 1
        assert not api.queries and not db.review_queue()
        with pytest.raises(ValueError, match="re-execute"):
            await run.fork("0", ForkRequest(step="pay", prompt="try again"))
        branch = await run.fork("0", ForkRequest(step="send", prompt="new report"))
        assert db.replay(branch)["status"] == "completed" and db.outbox(branch) == []
        assert len(api.executions) == 1


async def test_cancel_and_inflight_sibling_cannot_escape_review(tmp_path):
    active = asyncio.Event()

    class Waiting(Adapter):
        async def execute(self, request):
            self.executions.append(request)
            if len(self.executions) == 2:
                active.set()
            await asyncio.Event().wait()

    api = Waiting()
    step = payment("non_idempotent").steps[0]
    spec = RunSpec(title="parallel", steps=[step, step.model_copy(update={"key": "other"})])
    with EventStore(tmp_path / "db") as db:
        supervisor = Supervisor(engine(db, api))
        db.create(spec, run_id="0")
        supervisor.start("0")
        await asyncio.wait_for(active.wait(), 3)
        assert (await supervisor.cancel("0"))["status"] == AMBIGUOUS
        one, two = db.review_queue()
        assert resolve(db, "0", one["step"], review(one)) == AMBIGUOUS
        assert not db.pending()
        assert resolve(db, "0", two["step"], review(two, "COMPENSATED")) == "cancelled"
        assert db.replay("0")["status"] == "cancelled"
        assert len(api.executions) == 2
        await supervisor.shutdown()


@pytest.mark.parametrize("policy", POLICIES)
async def test_changed_destination_cannot_silently_redirect_a_retry(tmp_path, policy):
    class Lost(Adapter):
        async def execute(self, request):
            raise WorkerKilled("pay")

    with EventStore(tmp_path / "db") as db:
        with pytest.raises(WorkerKilled):
            await engine(db, Lost()).run(payment(policy), run_id="0", recover=False)
        api = Adapter()
        api.destination = "wrong-ledger"
        await engine(db, api).recover_pending()
        assert db.replay("0")["status"] == AMBIGUOUS
        assert not api.executions and not api.queries


@pytest.mark.parametrize("when", ["sending", "reviewing"])
async def test_manual_confirmation_cannot_resurrect_user_cancel_after_restart(tmp_path, when):
    dbfile = tmp_path / "db"
    in_flight = asyncio.Event()
    durable_in_finalizer = []

    class Lost(Adapter):
        async def execute(self, request):
            self.executions.append(request)
            in_flight.set()
            if when == "reviewing":
                raise ToolError("unknown")
            try:
                await asyncio.Event().wait()
            finally:
                with EventStore(dbfile) as reader:
                    durable_in_finalizer.append(reader.replay("0")["stop_after_review"])

    adapter = Lost()
    with EventStore(dbfile) as store:
        s = Supervisor(engine(store, adapter))
        store.create(payment("non_idempotent"), run_id="0")
        s.start("0")
        await asyncio.wait_for(in_flight.wait(), timeout=5)
        if when == "reviewing":
            await asyncio.gather(*s.tasks.values())
            assert store.review_queue()
        assert (await s.cancel("0"))["status"] == AMBIGUOUS
        assert (await s.cancel("0"))["status"] == AMBIGUOUS
        assert kinds(store).count("run.stop_requested") == 1
        stop = store.replay("0")["stop_after_review"]
        assert stop["terminal"] == "run.cancelled"
        assert durable_in_finalizer == ([stop] if when == "sending" else [])
        await s.shutdown()
    with EventStore(dbfile) as store:
        (row,) = store.review_queue()
        assert not store.pending()
        assert resolve(store, "0", "pay", review(row)) == "cancelled"
        assert not store.review_queue()
        assert await engine(store, adapter).recover_pending() == []
        state = store.replay("0")
        assert state["status"] == "cancelled" and "send" not in state["steps"]
        assert state["steps"]["pay"]["outbox"]["phase"] == "COMMITTED"
        assert "llm.started" not in kinds(store) and "run.reviewed" not in kinds(store)
        assert store.events()[-1]["payload"] == {"reason": "user"}
        assert len(adapter.executions) == 1


async def test_missing_adapter_and_recovery_limit_never_bury_unknown_debit(tmp_path):
    class Lost(Adapter):
        async def execute(self, request):
            raise WorkerKilled("pay")

    with EventStore(tmp_path / "db") as db:
        with pytest.raises(ValueError, match="adapter"):
            await Runtime(db).run(payment())
        for rid in ["a", "b"]:
            with pytest.raises(WorkerKilled):
                await engine(db, Lost()).run(payment(), run_id=rid, recover=False)
        await Runtime(db).execute("a")
        await engine(db, Adapter(), retry=RetryPolicy(recoveries=0)).execute("b")
        assert len(db.review_queue()) == 2
        assert all(db.replay(rid)["status"] == AMBIGUOUS for rid in ["a", "b"])
        a, b = db.review_queue()
        assert resolve(db, "b", "pay", review(b)) == "failed"
        assert db.replay("b")["status"] == "failed"
        assert db.events("b")[-1]["payload"]["reason"] == "recovery_limit"
        assert resolve(db, "a", "pay", review(a)) == "pending"
        assert db.pending() == ["a"]


def test_wire_compatibility_and_invalid_tool_contracts(tmp_path):
    step = Step(key="a", agent="a", label="a", prompt="x", tool="read")
    raw = step.model_dump(mode="json")
    assert "side_effect" not in raw and digest(raw) == digest(json.loads(step.model_dump_json()))
    for patch in (
        {"tool": "payment"},
        {"tool": "external"},
        {"tool": None, "side_effect": "queryable"},
        {"side_effect": "non_idempotent", "tool_result": "spoof"},
        {"side_effect": "unknown"},
    ):
        with pytest.raises(ValidationError):
            Step.model_validate({**raw, **patch})
    with EventStore() as db, pytest.raises(ValueError, match="WAL"):
        db.create(payment())
    with EventStore(tmp_path / "db") as db, pytest.raises(ValueError, match="header-safe"):
        db.create(payment(), run_id="unsafe\r\nheader")


@pytest.mark.parametrize("mutation", ["token", "phase", "missing", "digest", "attempt"])
async def test_materialized_outbox_is_checked_on_full_replay(tmp_path, mutation):
    with EventStore(tmp_path / "db") as db:
        await engine(db, Adapter()).run(payment(), run_id="0")
        cut = db.outbox("0")[0]["fencing_token"]
        assert db.replay("0", through=cut)["steps"]["pay"]["outbox"]["phase"] == PREPARED
        db.db.execute(
            {
                "token": "UPDATE side_effect_outbox SET fencing_token=1",
                "phase": "UPDATE side_effect_outbox SET phase='RECONCILING',receipt_seq=NULL",
                "missing": "DELETE FROM side_effect_outbox",
                "digest": "UPDATE side_effect_outbox SET request_hash='tampered'",
                "attempt": "UPDATE side_effect_outbox SET attempt=42",
            }[mutation]
        )
        with pytest.raises(IntegrityError, match="outbox"):
            db.replay("0")


@pytest.mark.parametrize(
    ("contract", "decision", "output"),
    [
        ("review", "CONFIRMED", None),
        ("review", "CONFIRMED", "  "),
        ("review", "COMPENSATED", "invented"),
        ("review", "NOT_APPLIED", "invented"),
        ("proof", "APPLIED", ""),
        ("proof", "UNKNOWN", "invented"),
        ("proof", "ABSENT_FENCED", "invented"),
    ],
)
def test_only_a_positive_decision_can_supply_a_nonempty_receipt(contract, decision, output):
    with pytest.raises(ValidationError):
        if contract == "review":
            Review(
                actor="staff",
                evidence_ref="external-ticket",
                decision=decision,
                fencing_token=5,
                output=output,
            )
        else:
            Proof(
                status=decision,
                idempotency_key="r:pay:tool",
                request_hash="0" * 64,
                fencing_token=5,
                output=output,
            )


@pytest.mark.parametrize("policy", POLICIES)
async def test_no_dispatch_with_altered_identity_action_or_unconfirmed_proof(tmp_path, policy):
    class Parked(Adapter):
        async def execute(self, request):
            self.executions.append(request)
            raise WorkerKilled("payment")

    step = payment(policy).steps[0]
    api = Parked()
    with EventStore(tmp_path / "db") as db:
        runtime = engine(db, api)
        with pytest.raises(WorkerKilled):
            await runtime.run(payment(policy), run_id="0", recover=False)
        (old,) = api.executions
        with db.edit("0") as tx:
            tx.append("run.recovered", payload={"completed": []})
        before = db.events()
        with pytest.raises(StaleFence):
            db.check_dispatch("0", "pay", old.identity, "execute")
        with pytest.raises(IntegrityError, match="policy mismatch"):
            runtime.outbox.prepare(
                "0",
                step.model_copy(
                    update={"side_effect": "queryable" if policy != "queryable" else "idempotent"}
                ),
                {},
            )
        if policy == "non_idempotent":
            with pytest.raises(ReviewRequired, match="non_idempotent"):
                runtime.outbox.prepare("0", step, {})
            assert db.events() == before
            return
        req, action = runtime.outbox.prepare("0", step, {})
        before = db.events()
        # A detached callback has no captured owner context. The receipt and
        # pure reducer must still reject a prior token and a repeated prepare.
        with pytest.raises(StaleFence, match="receipt superseded"):
            late = Proof(**old.identity, status="APPLIED", output="late")
            runtime.outbox.commit("0", step, old, late, "execute", 1)
        state = db.replay("0")
        repeated = next(e for e in reversed(before) if e["kind"] == PREPARED)
        with pytest.raises(StaleFence, match="non-increasing fence"):
            apply_intent(state, state["steps"]["pay"], repeated)
        for k, value in (
            ("request_hash", "0" * 64),
            ("idempotency_key", "other:pay:tool"),
            ("fencing_token", old.fencing_token),
        ):
            with pytest.raises(StaleFence, match="authorized request"):
                db.check_dispatch("0", "pay", {**req.identity, k: value}, action)
        with pytest.raises(StaleFence, match="wrong dispatch action"):
            await runtime.outbox.dispatch("0", step, req, "execute")
        unknown = Proof(**req.identity, status="UNKNOWN")
        with pytest.raises(ReviewRequired, match="unknown_outcome"):
            runtime.outbox.commit("0", step, req, unknown, action, 1)
        assert db.events() == before and api.executions == [old] and not api.queries
        assert db.replay("0")["status"] == "running"


async def test_receipt_cas_losing_its_projection_rolls_back_entire_event(tmp_path):
    """A concurrent projection mismatch cannot leave a receipt or unlock a child."""
    ready, resume = asyncio.Event(), asyncio.Event()

    class Waiting(Adapter):
        async def execute(self, request):
            ready.set()
            await resume.wait()
            return await super().execute(request)

    path = tmp_path / "db"
    with EventStore(path) as db, EventStore(path) as other:
        api = Waiting()
        run = engine(db, api)
        task = asyncio.create_task(run.run(payment(), run_id="0"))
        await asyncio.wait_for(ready.wait(), timeout=5)
        original = other.events()
        other.db.execute("UPDATE side_effect_outbox SET attempt=attempt+1")
        resume.set()
        with pytest.raises(StaleFence, match="compare-and-swap"):
            await asyncio.wait_for(task, timeout=5)
        assert original == other.events()
        assert "tool.completed" not in kinds(db)
        assert run.provider.calls == 0 and len(api.executions) == 1
        with pytest.raises(IntegrityError, match="outbox"):
            await engine(other, api).recover_pending()
        assert len(api.executions) == 1 and not api.queries
