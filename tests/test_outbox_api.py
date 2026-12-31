"""Test the local HTTP boundary independently of the console's button states."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from backend.chaos.ledger import Ledger
from backend.config import Settings
from backend.kernel.intent_log import AMBIGUOUS
from backend.kernel.outbox import Review, resolve
from backend.kernel.store import EventStore
from backend.main import create_app
from examples.durable_outbox import exercise
from scripts.review_outbox import queue


def simulator(db):
    return create_app(Settings(db=db, provider="simulator", sim_min_ms=0, sim_max_ms=0))


@pytest.mark.parametrize("policy", ["idempotent", "queryable", "non_idempotent"])
def test_a_browser_cannot_grant_itself_a_write_adapter(tmp_path, policy):
    step = {"key": "send", "agent": "bot", "label": "send", "prompt": "send", "side_effect": policy}
    with TestClient(simulator(tmp_path / "db")) as client:
        for tool in ("read", "payment", "external"):
            body = {"title": "write", "steps": [{**step, "tool": tool}]}
            response = client.post("/api/runs", json=body)
            assert response.status_code == 422
            assert "trusted programmatic adapter" in response.json()["detail"]
        assert client.get("/api/runs").json() == []


def test_a_forged_fork_or_tool_result_cannot_reopen_a_settled_payment(tmp_path):
    folder = tmp_path / "case"
    asyncio.run(exercise(folder, "queryable"))
    with TestClient(simulator(folder / "local.db")) as client:
        original = client.get("/api/runs/0").json()
        assert original["status"] == "completed"
        for data in ({"step": "pay", "prompt": "try again"}, {"step": "pay", "tool_result": "ok"}):
            assert client.post("/api/runs/0/fork", json=data).status_code == 422
        assert client.get("/api/runs/0").json() == original
        assert len(client.get("/api/runs").json()) == 1
    with Ledger(folder / "sandbox.db") as bank:
        assert [op["outcome"] for op in bank.snapshot()["operations"]] == ["APPLIED", "FOUND"]


def test_held_stream_ends_and_cancel_survives_two_restarts_and_manual_confirmation(tmp_path):
    folder = tmp_path / "case"
    asyncio.run(exercise(folder, "non_idempotent"))
    db = folder / "local.db"
    (before,) = queue(db)
    with TestClient(simulator(db)) as client:
        current = client.get("/api/runs/0").json()
        assert current["status"] == AMBIGUOUS
        response = client.get(
            "/api/runs/0/events", headers={"Last-Event-ID": str(current["head_seq"])}
        )
        event, data = response.text.strip().splitlines()
        assert event == "event: end" and json.loads(data.removeprefix("data: ")) == {
            "status": AMBIGUOUS
        }
        assert client.post("/api/runs/0/fork", json={"step": "pay"}).status_code == 422
        assert client.post("/api/runs/0/cancel").json()["status"] == AMBIGUOUS
        head = client.get("/api/runs/0").json()["head_hash"]
    with TestClient(simulator(db)) as client:
        # Repeating a cancel cannot revoke the ticket or enqueue a second stop.
        assert client.post("/api/runs/0/cancel").json()["status"] == AMBIGUOUS
        assert client.get("/api/runs/0").json()["head_hash"] == head
        assert queue(db) == [{**before, "stop_after_review": "run.cancelled"}]
    with Ledger(folder / "sandbox.db") as bank:
        (debit,) = bank.snapshot()["debits"]
    decision = Review(
        decision="CONFIRMED",
        actor="auditor",
        evidence_ref="ledger-1",
        fencing_token=before["fencing_token"],
        output=debit["receipt"],
    )
    with EventStore(db, full_sync=True) as store:
        assert resolve(store, "0", "pay", decision) == "cancelled"
        assert not store.pending() and not store.review_queue()
    with TestClient(simulator(db)) as client:
        state = client.get("/api/runs/0/verify").json()["state"]
        assert state["status"] == "cancelled"
        events = client.get("/api/runs/0").json()["events"]
        kinds = [e["kind"] for e in events]
        assert kinds[-3:] == ["run.stop_requested", "tool.completed", "run.cancelled"]
        assert "llm.started" not in kinds and all(e["step"] != "note" for e in events)
        assert client.post("/api/runs/0/fork", json={"step": "pay"}).status_code == 422
    with Ledger(folder / "sandbox.db") as bank:
        assert len(bank.snapshot()["operations"]) == 1
