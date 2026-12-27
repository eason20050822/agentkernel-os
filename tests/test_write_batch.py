"""The journal remains replayable even when a caller swallows a failed append."""

from __future__ import annotations

import sqlite3

import pytest

from backend.kernel.journal import IntegrityError
from backend.kernel.store import EventStore
from backend.kernel.vmm import VMM
from backend.models import RunSpec, Step

SPEC = RunSpec(
    title="evidence", steps=(Step(key="a", label="first", prompt="test", agent="reader"),)
)


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"input_tokens": -1}, IntegrityError),
        ({"output_tokens": 2**64}, OverflowError),
        ({"payload": {"bad": object()}}, TypeError),
        ({"duration_ms": float("nan")}, ValueError),
        ({"duration_ms": -1}, ValueError),
        ({"payload": {"checkpoint_hash": "fake"}}, ValueError),
    ],
)
def test_caught_append_error_aborts_the_whole_batch(tmp_path, options, error):
    path = tmp_path / "atomic.sqlite"
    with EventStore(path) as db:
        rid = db.create(SPEC)
        before = db.get(rid)
        with pytest.raises(IntegrityError, match="failed write batch"):
            with db.edit(rid) as tx:
                tx.append("run.started")
                tx.append("step.started", "a", {"context": ""})
                with pytest.raises(error):
                    tx.append("llm.started", "a", **options)
                with pytest.raises(IntegrityError, match="failed write batch"):
                    tx.append("run.failed")
        assert db.get(rid) == before
        assert not db.db.in_transaction
    with EventStore(path) as db:
        assert db.replay(rid) == before["state"]
        assert db.db.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 0
        with db.edit(rid) as tx:
            tx.append("run.started")
        assert db.replay(rid)["status"] == "running"


def test_rolled_back_auxiliary_insert_never_publishes_the_event():
    with EventStore() as db:
        rid = db.create(SPEC)
        db.db.execute(
            """CREATE TRIGGER stop_checkpoint BEFORE INSERT ON checkpoints
               BEGIN SELECT RAISE(ABORT, 'simulated full disk'); END"""
        )
        with pytest.raises(IntegrityError, match="failed write batch"):
            with db.edit(rid) as tx:
                tx.append("run.started")
                with pytest.raises(sqlite3.IntegrityError, match="full disk"):
                    tx.append("step.started", "a")
        assert db.replay(rid)["status"] == "pending"
        assert len(db.events(rid)) == 1


def test_batch_state_is_detached_and_the_writer_cannot_escape_its_transaction():
    with EventStore() as db:
        rid = db.create(SPEC)
        with db.edit(rid) as tx:
            tx.append("run.started")
            observed = tx.state
            observed["steps"]["a"] = {"llm_attempt": 10}
            observed["status"] = "completed"
            tx.append("step.started", "a")
        assert db.replay(rid)["steps"]["a"].keys() == {"start"}
        with db.edit(rid) as next_batch:
            with pytest.raises(IntegrityError, match="closed"):
                tx.append("llm.started", "a")
            with pytest.raises(IntegrityError, match="closed"):
                tx.memory()
            next_batch.append("run.failed")
        assert db.replay(rid)["status"] == "failed"


def test_archive_writes_need_a_matching_snapshot_even_if_other_events_follow():
    with EventStore() as db:
        rid = db.create(SPEC)
        with pytest.raises(IntegrityError, match="without a memory"):
            with db.edit(rid) as tx:
                tx.memory().put("orphan", "must be rolled back")
                tx.append("run.started")
        assert db.replay(rid)["status"] == "pending"
        assert VMM(namespace=rid, connection=db.db).stats()["l3_pages"] == 0
        with pytest.raises(ValueError, match="different run"):
            with db.edit(rid) as tx:
                tx.append("run.started", memory=VMM(namespace="elsewhere"))
        with db.edit(rid) as tx:
            vm = tx.memory()
            vm.put("archive", "saved")
            tx.append("run.started")
            tx.append("step.started", "a", memory=vm)
        assert "archive" in db.read_image(db.replay(rid)["memory"])["archive"]
