"""A failed transition must leave both the event log and the SQL projection unchanged."""

import pytest

from backend.chaos.ledger import Ledger
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import CLEAN, Case, Gateway, Window
from backend.kernel.intent_log import AMBIGUOUS, IntegrityError, StaleFence, delivery_action
from backend.kernel.outbox import Outbox, identity, suspend
from backend.kernel.store import EventStore


@pytest.fixture
def prepared(tmp_path):
    case = Case(0, "queryable", 600, 0, CLEAN)
    with Ledger(tmp_path / "bank") as bank, EventStore(tmp_path / "local", full_sync=True) as db:
        spec = workflow(case, "v3")
        db.create(spec, run_id="0")
        with db.edit("0") as tx:
            tx.append("run.started")
            tx.append("step.started", "pay")
        adapter = Gateway(bank, {case.key: Window(case)}, 1)
        sender = Outbox(db, adapter)
        step = spec.steps[0]
        request, action = sender.prepare("0", step, {})
        assert action == "execute"
        yield db, step, sender, request
        assert not bank.snapshot()["operations"]


def reject(db, kind, step, payload, reason, error=IntegrityError):
    before = db.events("0"), db.outbox("0"), db.replay("0")
    with pytest.raises(error, match=reason), db.edit("0") as tx:
        tx.append(kind, step, payload)
    assert (db.events("0"), db.outbox("0"), db.replay("0")) == before


def test_an_open_intent_is_neither_a_receipt_nor_permission_to_finish(prepared):
    db, _, _, request = prepared
    reject(db, "run.suspended", None, {}, "durable review queue")
    for transition in ("run.completed", "run.failed", "run.cancelled"):
        reject(db, transition, None, {}, "unresolved side effects")
    for transition in ("llm.started", "llm.completed", "step.completed"):
        reject(db, transition, "pay", {}, "before effect commit")
    reject(db, "RECONCILING", "pay", request.identity, "invalid reconciliation")
    reject(db, "ABSENT_FENCED", "pay", request.identity, "absence certificate")
    reject(db, AMBIGUOUS, None, request.identity, "missing intent step")
    reject(
        db, AMBIGUOUS, "pay", {**request.identity, "request_hash": "f" * 64}, "identity mismatch"
    )
    for token in (request.fencing_token - 1, str(request.fencing_token), True):
        reject(
            db,
            AMBIGUOUS,
            "pay",
            {**request.identity, "fencing_token": token},
            "stale outbox token",
            StaleFence,
        )
    with pytest.raises(IntegrityError, match="unsafe redelivery"):
        delivery_action("non_idempotent", 2)


def test_query_receipt_cannot_claim_a_new_send_without_a_one_use_negative_proof(prepared):
    db, step, sender, original = prepared
    request, action = sender.prepare("0", step, {})
    assert action == "reconcile" and request.fencing_token > original.fencing_token
    receipt = {
        **request.identity,
        "attempt": 2,
        "effect_key": request.idempotency_key,
        "overridden": False,
        "output": "untrusted",
    }
    reject(db, "tool.completed", "pay", {**receipt, "source": "fenced_send"}, "absence")
    with pytest.raises(StaleFence):
        db.check_dispatch("0", "pay", request.identity, "fenced_send")
    with db.edit("0") as tx:
        tx.append("ABSENT_FENCED", "pay", request.identity)
    db.check_dispatch("0", "pay", request.identity, "fenced_send")
    reject(db, "ABSENT_FENCED", "pay", request.identity, "absence certificate")
    reject(db, "tool.completed", "pay", {**receipt, "source": "reconcile"}, "query receipt")
    next_claim, action = sender.prepare("0", step, {})
    assert action == "reconcile"
    for token in (request, next_claim):
        with pytest.raises(StaleFence):
            db.check_dispatch("0", "pay", token.identity, "fenced_send")


def test_only_a_review_can_close_a_held_intent_and_cannot_undo_a_cancel(prepared):
    db, step, sender, _ = prepared
    with db.edit("0") as tx:
        suspend(tx, "unconfirmed_delivery")
    (item,) = db.review_queue()
    with pytest.raises(StaleFence, match="inactive claim"):
        sender.prepare("0", step, {})
    reject(db, "run.reviewed", None, {}, "unresolved side effects")
    reject(db, "run.stop_requested", None, {"terminal": "run.completed"}, "invalid stop")
    reject(
        db,
        "SIDE_EFFECT_CLOSED",
        "pay",
        {**identity(item), "decision": "NOT_APPLIED"},
        "invalid manual closure",
    )
    with db.edit("0") as tx:
        tx.append("run.stop_requested", payload={"terminal": "run.cancelled", "reason": "user"})
    stop = {"terminal": "run.failed"}
    reject(db, "run.stop_requested", None, stop, "invalid stop")
    with pytest.raises(IntegrityError, match="cannot override a stop"), db.edit("0") as tx:
        close = {"decision": "NOT_APPLIED", **identity(item)}
        tx.append(
            "SIDE_EFFECT_CLOSED",
            "pay",
            {
                **close,
                "review": {**close, "actor": "operator", "evidence_ref": "ticket"},
            },
        )
        tx.append("run.reviewed")
    assert db.review_queue() == [item]
    assert db.replay("0")["stop_after_review"]["terminal"] == "run.cancelled"
