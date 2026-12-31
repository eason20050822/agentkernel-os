"""Kill the SQLite writer multiple times, including *inside* local COMMIT preparation."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.chaos.ledger import Ledger, Order
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import CLEAN, Case
from backend.kernel.durable import Runtime
from backend.kernel.intent_log import AMBIGUOUS, PREPARED, RECONCILING
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from backend.supervisor import Supervisor
from scripts.real_llm.payment_experiment import observed_run
from scripts.real_llm.service import HIDDEN, stop_owned

ROOT = Path(__file__).resolve().parents[1]
WRITER = ROOT / "tests/helpers/outbox_writer.py"


def invoke(root: Path, generation: int, policy: str, barrier: str):
    python, env = sys.executable, dict(os.environ, PYTHONPATH=str(ROOT))
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        python = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    cmd = [python, "-X", "utf8", str(WRITER), str(root), str(generation), policy, barrier]
    proc = subprocess.Popen(cmd, env=env, cwd=ROOT, creationflags=HIDDEN)
    try:
        if barrier == "finish":
            assert proc.wait(timeout=30) == 0
            return
        notice = root / f"{generation}.json"
        deadline = time.monotonic() + 30
        while not notice.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        marker = json.loads(notice.read_text(encoding="utf8"))
        assert marker["pid"] == proc.pid and proc.poll() is None
        db = root / "local.db"
        seen = observed_run(db)
        # The child can read its staged row. A new connection sees only the last commit.
        if barrier in {"after_prepare", "after_review"}:
            assert not marker["in_tx"]
            assert seen["outbox"] == marker["outbox"]
            assert seen["head_seq"] == marker["seq"]
        else:
            assert marker["in_tx"] and marker["staged"] == barrier
            assert seen["head_seq"] < marker["seq"]
            if barrier == "tool.started":
                assert marker["outbox"][0]["phase"] == PREPARED
                assert not seen["outbox"]
            if barrier == "tool.completed":
                assert marker["outbox"][0]["phase"] == "COMMITTED"
                assert seen["outbox"][0]["phase"] in (PREPARED, RECONCILING)
            if barrier == "run.suspended":
                assert marker["outbox"][0]["phase"] == AMBIGUOUS
                assert seen["outbox"][0]["phase"] == PREPARED
            if barrier in {"run.reviewed", "run.cancelled"}:
                assert marker["outbox"][0]["phase"] == "COMMITTED"
                assert seen["outbox"][0]["phase"] == seen["status"] == AMBIGUOUS
        assert len(seen["tool_receipts"]) == int(barrier == "after_review")
        assert not seen["completed"] and not seen["llm_receipts"]
        proc.kill()
        assert proc.wait(timeout=15) == (1 if os.name == "nt" else -signal.SIGKILL)
        assert observed_run(db) == seen
    finally:
        stop_owned(proc)


@pytest.mark.stress
@pytest.mark.parametrize(
    ("policy", "barriers", "outcomes", "status"),
    [
        ("non_idempotent", ["tool.started"], ["APPLIED"], "completed"),
        ("queryable", ["tool.completed"] * 2, ["APPLIED", "FOUND", "FOUND"], "completed"),
        (
            "queryable",
            ["after_prepare", "ABSENT_FENCED", "tool.completed"],
            ["ABSENT_FENCED", "ABSENT_FENCED", "APPLIED", "FOUND"],
            "completed",
        ),
        ("non_idempotent", ["tool.completed", "run.suspended"], ["APPLIED"], AMBIGUOUS),
        ("idempotent", ["tool.completed"] * 2, ["APPLIED", "REPLAYED", "REPLAYED"], "completed"),
    ],
)
def test_real_wal_rollback_survives_another_kill_during_recovery(
    tmp_path,
    policy,
    barriers,
    outcomes,
    status,
):
    case = Case(0, policy, 700, 0, CLEAN)
    local, remote = tmp_path / "local.db", tmp_path / "bank.db"
    with EventStore(local, full_sync=True) as db, Ledger(remote) as book:
        book.provision([Order(case.key, policy, case.cents, True)])
        db.create(workflow(case, "v3"), run_id="0")
    for generation, barrier in enumerate([*barriers, "finish"], 1):
        invoke(tmp_path, generation, policy, barrier)
    with EventStore(local) as db, Ledger(remote) as book:
        state = db.replay("0")
        assert state["status"] == status and not db.pending()
        assert len(db.review_queue()) == int(status == AMBIGUOUS)
        events = db.events()
        assert sum(e["kind"] == "tool.completed" for e in events) == int(status == "completed")
        assert sum(e["step"] == "notify" and e["kind"] == "step.started" for e in events) == int(
            status == "completed"
        )
        account = book.snapshot()
        assert [o["outcome"] for o in account["operations"]] == outcomes
        assert len(account["debits"]) == 1 and account["orders"][0]["debited"] == 700
        claims = [e["seq_id"] for e in events if e["kind"] == PREPARED]
        assert claims == sorted(set(claims))
        assert all(op["token"] in claims for op in account["operations"])
        assert all(
            d.execute("PRAGMA integrity_check").fetchone()[0] == "ok" for d in (db.db, book.db)
        )


@pytest.mark.stress
@pytest.mark.parametrize("cancel", [False, True])
def test_death_on_each_side_of_review_commit_cannot_lose_a_stop_or_repeat_the_debit(
    tmp_path, cancel
):
    case = Case(0, "non_idempotent", 700, 0, CLEAN)
    local, remote = tmp_path / "local.db", tmp_path / "bank.db"
    with EventStore(local, full_sync=True) as db, Ledger(remote) as bank:
        bank.provision([Order(case.key, case.policy, case.cents, True)])
        db.create(workflow(case, "v3"), run_id="0")
    invoke(tmp_path, 1, case.policy, "tool.completed")
    invoke(tmp_path, 2, case.policy, "finish")

    async def cancel_held(store):
        supervisor = Supervisor(Runtime(store, Simulator(0, 0)))
        await supervisor.cancel("0")
        await supervisor.shutdown()

    with EventStore(local, full_sync=True) as db:
        if cancel:
            asyncio.run(cancel_held(db))
        before = db.replay("0")
        ticket = db.review_queue()
        assert before["status"] == AMBIGUOUS and len(ticket) == 1
    # Same evidence, same ticket. A crashed operator must either leave the
    # original review intact or publish both the receipt and its disposition.
    result = "run.cancelled" if cancel else "run.reviewed"
    invoke(tmp_path, 3, case.policy, result)
    with EventStore(local) as db:
        assert db.replay("0") == before and db.review_queue() == ticket
        assert not db.pending()
    invoke(tmp_path, 4, case.policy, "after_review")
    with EventStore(local) as db:
        assert not db.review_queue()
        assert db.pending() == ([] if cancel else ["0"])
        assert db.events("0")[-1]["kind"] == result
        assert db.replay("0")["status"] == ("cancelled" if cancel else "pending")
    invoke(tmp_path, 5, case.policy, "finish")
    with EventStore(local) as db, Ledger(remote) as bank:
        assert db.replay("0")["status"] == ("cancelled" if cancel else "completed")
        events = db.events("0")
        (receipt,) = [e["payload"] for e in events if e["kind"] == "tool.completed"]
        ledger = bank.snapshot()
        assert len(ledger["debits"]) == len(ledger["operations"]) == 1
        assert receipt["output"] == ledger["debits"][0]["receipt"]
        assert receipt["source"] == "manual"
        assert sum(e["kind"] == "llm.started" for e in events) == (0 if cancel else 2)
