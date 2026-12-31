"""A review is an explicit operator decision. It cannot itself issue an HTTP call."""

import json
import sys
from pathlib import Path

import pytest

from backend.chaos.ledger import Ledger
from backend.kernel.durable import Runtime
from backend.kernel.intent_log import AMBIGUOUS
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from examples.durable_outbox import exercise
from scripts.review_outbox import Ticket, apply_ticket, main, queue


@pytest.mark.parametrize(
    ("policy", "effects"),
    [("idempotent", ["APPLIED", "REPLAYED"]), ("queryable", ["APPLIED", "FOUND"])],
)
async def test_example_explains_the_two_automatic_paths(tmp_path, policy, effects):
    folder = tmp_path / "case"
    result = await exercise(folder, policy)
    assert result == {
        "status": "completed",
        "upstream": effects,
        "debits": 1,
        "downstream": True,
        "review_queue": [],
    }
    assert queue(folder / "local.db") == []
    with pytest.raises(FileExistsError):
        await exercise(folder, policy)


@pytest.mark.parametrize("decision", ["CONFIRMED", "COMPENSATED", "NOT_APPLIED"])
async def test_review_only_records_evidence_and_rejects_a_stale_operator(
    tmp_path,
    capsys,
    monkeypatch,
    decision,
):
    folder = tmp_path / "case"
    case = await exercise(folder, "non_idempotent")
    assert case["status"] == AMBIGUOUS and case["upstream"] == ["APPLIED"]
    assert not case["downstream"]
    db = folder / "local.db"
    argv = ["review", "--db", str(db)]
    monkeypatch.setattr(sys, "argv", argv)
    main()
    (row,) = json.loads(capsys.readouterr().out)
    assert row["stop_after_review"] is None and "state" not in row
    assert row["fencing_token"] == case["review_queue"][0]["fencing_token"]
    with Ledger(folder / "sandbox.db") as ledger:
        before = ledger.snapshot()
    review = {
        "decision": decision,
        "actor": "tester",
        "evidence_ref": "case-001",
        "fencing_token": row["fencing_token"],
    }
    if decision == "CONFIRMED":
        review["output"] = before["debits"][0]["receipt"]
    ticket = tmp_path / "review.json"
    ticket.write_text(json.dumps({"run_id": "0", "step": "pay", "review": review}), encoding="utf8")
    monkeypatch.setattr(sys, "argv", [*argv, "--resolve", str(ticket)])
    main()
    result = json.loads(capsys.readouterr().out)
    expected = "pending" if decision == "CONFIRMED" else "cancelled"
    assert result == {"run_id": "0", "step": "pay", "status": expected}
    assert queue(db) == []
    with pytest.raises(SystemExit, match="2"):
        main()
    assert "case-001" not in capsys.readouterr().err
    with EventStore(db) as store:
        assert store.replay("0")["status"] == expected
        # After confirmation even a dispatcher with no write adapter can finish the pure suffix.
        resumed = await Runtime(store, Simulator(0, 0)).recover_pending()
        assert resumed == (["0"] if decision == "CONFIRMED" else [])
        assert store.replay("0")["status"] == ("completed" if resumed else "cancelled")
    with Ledger(folder / "sandbox.db") as ledger:
        assert ledger.snapshot() == before


async def test_operator_can_see_that_a_cancelled_run_will_not_resume(tmp_path):
    from backend.supervisor import Supervisor

    d = tmp_path / "cancelled"
    await exercise(d, "non_idempotent")
    path = d / "local.db"
    with EventStore(path) as store:
        supervisor = Supervisor(Runtime(store, Simulator(0, 0)))
        await supervisor.cancel("0")
        await supervisor.shutdown()
    (row,) = queue(path)
    assert row["stop_after_review"] == "run.cancelled"
    assert "state" not in row


def test_review_never_creates_a_missing_database(tmp_path):
    path = tmp_path / "typo.db"
    with pytest.raises(FileNotFoundError):
        queue(path)
    assert not path.exists()


@pytest.fixture
def documented_ticket():
    readme = (Path(__file__).resolve().parents[1] / "examples/README.md").read_text(encoding="utf8")
    section = readme.split('id="outbox"', 1)[1]
    return Ticket.model_validate_json(section.split("```json", 1)[1].split("```", 1)[0])


async def test_documented_ticket_matches_the_example_before_and_after_resumption(
    tmp_path, documented_ticket
):
    ticket = documented_ticket
    folder = tmp_path / "review-demo"
    await exercise(folder, "non_idempotent")
    db = folder / "local.db"
    with Ledger(folder / "sandbox.db") as bank:
        before = bank.snapshot()
    assert ticket.review.output == before["debits"][0]["receipt"]
    assert apply_ticket(db, ticket)["status"] == "pending"
    with EventStore(db, full_sync=True) as store:
        await Runtime(store, Simulator(0, 0)).execute(ticket.run_id)
        assert store.replay(ticket.run_id)["status"] == "completed"
        assert [
            e["payload"]["source"]
            for e in store.events(ticket.run_id)
            if e["kind"] == "tool.completed"
        ] == ["manual"]
    with Ledger(folder / "sandbox.db") as bank:
        assert bank.snapshot() == before
