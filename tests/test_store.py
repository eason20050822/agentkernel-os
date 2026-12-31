import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from backend.chaos.injector import Injector
from backend.kernel.journal import IntegrityError, digest, digest_json, encode
from backend.kernel.store import EventStore, MissingRun
from backend.models import FaultRates, ForkRequest, Injection, RunSpec, Step


def workflow(**kwargs):
    steps = [
        Step(key="read", agent="Reader", label="读数", prompt="提取峰值", tool="read"),
        Step(key="act", agent="Reviewer", label="决策", prompt="给出建议", deps=("read",)),
    ]
    return RunSpec(title="容量回顾", steps=steps, budget=64, **kwargs)


def write_prefix(store, rid):
    with store.edit(rid) as tx:
        tx.append("run.started")
        tx.append("step.started", "read")
        tx.append("tool.started", "read")
        tx.append("tool.completed", "read", {"output": "81%"})
        tx.append("llm.started", "read")
        tx.append("llm.completed", "read", {"output": "峰值 81%"}, input_tokens=2, output_tokens=3)
        memory = tx.memory()
        memory.put("read", "峰值 81%")
        tx.append("step.completed", "read", {"output": "峰值 81%"}, memory=memory)
        tx.append("step.started", "act")
        memory.put("future", "泄漏的未来")
        tx.append("llm.failed", "act", {"reason": "offline"}, memory=memory)
        tx.append("run.failed", payload={"reason": "offline"})


def test_replay_reopen_and_cut_at_input(tmp_path):
    path = tmp_path / "demo.db"
    with EventStore(path, full_sync=True) as store:
        assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        rid = store.create(workflow())
        write_prefix(store, rid)
    with EventStore(path) as store:
        assert store.pending() == []
        seq, checkpoint = store.checkpoint(rid, "act")
        assert store.replay(rid, through=seq - 1) == checkpoint
        assert store.replay(rid) == store.get(rid)["state"]
        original = store.events(rid)
        assert [e["seq_id"] for e in store.events(after=2, limit=3)] == [3, 4, 5]
        branch = store.fork(rid, ForkRequest(step="act", prompt="保守处理", tier="fast"))
        state = store.replay(branch)
        assert state["status"] == "pending"
        assert list(state["steps"]) == ["read"]
        assert store.get(branch)["spec"]["steps"][1]["prompt"] == "保守处理"
        assert store.get(branch)["fork_seq"] == seq
        assert state["input_tokens"] == state["output_tokens"] == 0
        assert store.pending() == [branch]
        with store.edit(branch) as tx:
            assert set(tx.memory().dump()["archive"]) == {"read"}
            assert tx.memory().namespace == branch
        assert store.events(rid) == original
        assert store.recent(1)[0]["run_id"] == branch


def test_rollback_includes_memory_and_projection():
    with EventStore() as store:
        rid = store.create(workflow())
        before = store.get(rid)
        with pytest.raises(RuntimeError, match="cut"):
            with store.edit(rid) as tx:
                tx.append("run.started")
                mem = tx.memory()
                mem.put("unsafe", "roll back")
                tx.append("step.started", "read", memory=mem)
                raise RuntimeError("cut")
        assert store.get(rid) == before
        assert len(store.events()) == 1
        for table in ("checkpoints", "vmm_archive"):
            assert store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("table", ["events", "memory_images", "checkpoints"])
@pytest.mark.parametrize("verb", ["DELETE FROM", "UPDATE"])
def test_journal_is_immutable(table, verb):
    with EventStore() as store:
        rid = store.create(workflow())
        write_prefix(store, rid)
        suffix = " SET seq_id = seq_id" if verb == "UPDATE" else ""
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            store.db.execute(f"{verb} {table}{suffix}")
        assert store.replay(rid)["status"] == "failed"


def test_replay_detects_offline_damage():
    with EventStore() as store:
        rid = store.create(workflow())
        write_prefix(store, rid)
        store.db.execute("DROP TRIGGER immutable_events_UPDATE")
        store.db.execute("UPDATE events SET input_tokens=987 WHERE kind='llm.completed'")
        with pytest.raises(IntegrityError, match="chain"):
            store.replay(rid)


def test_multiple_connections_serialize_sequences(tmp_path):
    path = tmp_path / "multi.db"
    with EventStore(path) as one, EventStore(path) as two:
        with ThreadPoolExecutor(max_workers=2) as workers:
            ids = list(workers.map(lambda db: db.create(workflow()), [one, two] * 20))
        assert len(set(ids)) == 40
        assert [x["seq_id"] for x in one.events()] == list(range(1, 41))
        assert one.pending() == two.pending()


def test_canonical_image_bytes_are_the_bytes_that_were_hashed():
    sample = {"z": ["中文", 3.0, None], "a": {"emoji": "🧠", "ratio": 2e-5}}
    expected = json.dumps(
        sample, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    assert encode(sample) == expected
    assert digest_json(expected) == digest(sample)
    with EventStore() as store:
        rid = store.create(workflow())
        write_prefix(store, rid)
        image = store.db.execute(
            "SELECT image FROM memory_images ORDER BY seq_id DESC LIMIT 1"
        ).fetchone()[0]
        state = store.replay(rid)
        assert digest_json(image) == state["memory"]["hash"]
        assert encode(state) == store.db.execute("SELECT state FROM runs").fetchone()[0]
        # replay() closes its read snapshot with ROLLBACK. Python 3.10's sqlite3
        # resets active cursors on that connection, so finish the scan first.
        checkpoints = store.db.execute(
            "SELECT seq_id, state FROM checkpoints WHERE run_id=? ORDER BY seq_id", (rid,)
        ).fetchall()
        assert len(checkpoints) == 2
        for seq, raw in checkpoints:
            assert digest_json(raw) == store.event(rid, seq)["payload"]["checkpoint_hash"]
            assert raw == encode(store.replay(rid, through=seq - 1))


def test_read_only_batches_do_not_publish_mutations_without_events():
    with EventStore() as store:
        with pytest.raises(MissingRun), store.edit("missing"):
            pytest.fail("invalid run must fail before yielding")
        rid = store.create(workflow())
        before = store.db.total_changes
        with store.edit(rid) as tx:
            tx.state["status"] = "completed"
        assert store.db.total_changes == before
        assert store.replay(rid)["status"] == "pending"


def test_guarded_transitions_and_lookups():
    with EventStore() as store:
        rid = store.create(workflow())
        with pytest.raises(MissingRun):
            store.get("absent")
        with pytest.raises(IntegrityError):
            store.event(rid, 999)
        with pytest.raises(ValueError, match="terminal"):
            store.fork(rid, ForkRequest(step="read"))
        with pytest.raises(ValueError, match="checkpoint"):
            store.checkpoint(rid, "act")
        with pytest.raises(IntegrityError, match="transition"):
            with store.edit(rid) as tx:
                tx.append("run.completed")
        with pytest.raises(IntegrityError, match="duplicate"):
            with store.edit(rid) as tx:
                tx.append("run.started")
                tx.append("step.started", "read")
                tx.append("llm.completed", "read", {"output": "ok"})
                tx.append("llm.completed", "read", {"output": "bad"})
        assert store.replay(rid)["status"] == "pending"


def test_spec_validation_and_fork_overrides():
    parent = workflow(injections=[Injection(step="read", fault="tool_crash")])
    fork = ForkRequest(step="read", tool_result="peak: 1", tier="auto").apply(parent)
    assert fork.injections == () and fork.steps[0].tool_result == "peak: 1"
    assert parent.steps[0].tool_result is None
    with pytest.raises(ValidationError):
        ForkRequest(step="act", tool_result="none").apply(parent)
    for patch in ({"deps": ["missing"]}, {"deps": ["act"]}, {"key": "act"}, {"unknown": 1}):
        raw = json.loads(parent.model_dump_json())
        raw["steps"][0].update(patch)
        with pytest.raises(ValidationError):
            RunSpec.model_validate(raw)
    with pytest.raises(ValidationError):
        workflow(system="X" * 500)


def test_fault_tape_is_keyed_by_logical_attempt():
    rates = FaultRates(rate_limit=0.3, timeout=0.2, worker_kill=1)
    tape = Injector(42, rates, (Injection(step="act", fault="bad_gateway"),))
    assert tape.at("act", "llm", 1) == "bad_gateway"
    assert tape.at("read", "commit", 1) == "worker_kill"
    forward = [tape.at("read", "llm", n) for n in range(100)]
    reverse = [Injector(42, rates).at("read", "llm", n) for n in reversed(range(100))]
    assert set(forward) == {"rate_limit", "timeout", None}
    assert reverse[::-1] == forward
