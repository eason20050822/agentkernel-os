"""Process death after a committed receipt and before the next transaction commits."""

import os
import signal
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from backend.kernel.store import EventStore
from backend.models import RunSpec, Step

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "tests" / "helpers" / "crash_worker.py"
TIMEOUT = 20
STEPS = ["read", "check", "report"]
CALLS = [f"drill:{step}:{phase}" for step in STEPS for phase in ("tool", "llm")]


def _kill_at(path, command, env, barrier):
    with (
        subprocess.Popen([*command, barrier], stdout=subprocess.PIPE, text=True, env=env) as child,
        ThreadPoolExecutor(max_workers=1) as reader,
    ):
        try:
            ready = reader.submit(child.stdout.readline).result(timeout=TIMEOUT)
            assert ready.strip() == f"{child.pid} {barrier}"
            assert child.pid > 0 and child.pid != os.getpid()
            # Close the observer before the kill. Only the recovery worker will reopen the WAL.
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as observer:
                assert observer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                tail = observer.execute(
                    "SELECT step, kind, event_hash FROM events ORDER BY seq_id DESC LIMIT 1"
                ).fetchone()
                receipt = "tool.completed" if barrier == "llm.started" else "llm.completed"
                assert tail[:2] == ("check", receipt)
            assert child.poll() is None
        finally:
            # Only use the handle returned by our own Popen, never a PID from the worker.
            if child.poll() is None:
                child.kill()
            code = child.wait(timeout=TIMEOUT)
        assert code == (1 if os.name == "nt" else -signal.SIGKILL)
    assert path.with_suffix(".db-wal").stat().st_size > 32
    return tail[2]


def _workflow():
    return RunSpec(
        title="WAL recovery",
        steps=(
            Step(
                key="read",
                agent="metrics",
                label="读数",
                prompt="读数",
                tool="read",
                evidence="81%",
            ),
            Step(
                key="check",
                agent="critic",
                label="验证",
                prompt="验证",
                tool="verify",
                deps=("read",),
            ),
            Step(
                key="report",
                agent="commander",
                label="汇总",
                prompt="汇总",
                tool="aggregate",
                deps=("check",),
            ),
        ),
    )


@pytest.mark.stress
@pytest.mark.parametrize(
    "barriers",
    [("step.completed",), ("llm.started", "step.completed")],
    ids=["after-llm", "after-tool-then-llm"],
)
def test_recover_after_process_kill(tmp_path, barriers):
    path = tmp_path / "journal.db"
    calls = path.with_suffix(".calls")
    with EventStore(path, full_sync=True) as store:
        store.create(_workflow(), run_id="drill")

    env = dict(os.environ, PYTHONPATH=str(ROOT))
    python = sys.executable
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # Bypass Windows' venv redirector so Popen owns the actual SQLite writer.
        python = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    command = [python, "-B", "-X", "utf8", str(WORKER), str(path)]
    receipts = []
    for barrier in barriers:
        receipts.append(_kill_at(path, command, env, barrier))
        count = 3 if barrier == "llm.started" else 4
        assert calls.read_text(encoding="utf-8").splitlines() == CALLS[:count]

    subprocess.run(command, env=env, check=True, timeout=TIMEOUT)
    assert calls.read_text(encoding="utf-8").splitlines() == CALLS
    with EventStore(path) as store:
        assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert store.pending() == []
        state = store.replay("drill")
        assert state == store.get("drill")["state"]
        assert state["status"] == "completed" and state["recoveries"] == len(barriers)
        events = store.events("drill")
        recovered = [event for event in events if event["kind"] == "run.recovered"]
        assert [event["prev_hash"] for event in recovered] == receipts
        assert [event["payload"]["completed"] for event in recovered] == [["read"]] * len(barriers)
        resumed = [event["payload"] for event in events if event["kind"] == "step.resumed"]
        assert resumed == [
            {"reuse_tool": True, "reuse_llm": barrier == "step.completed"} for barrier in barriers
        ]
        for kind in (
            "tool.started",
            "tool.completed",
            "llm.started",
            "llm.completed",
            "commit.started",
            "step.completed",
        ):
            assert [event["step"] for event in events if event["kind"] == kind] == STEPS
        llms = [event for event in events if event["kind"] == "llm.completed"]
        for field in ("input_tokens", "output_tokens", "cost_nano"):
            assert state[field] == sum(event[field] for event in llms) > 0
        check = store.event("drill", state["steps"]["check"]["llm"])["payload"]["output"]
        report = store.event("drill", state["steps"]["report"]["completed"])["payload"]
        assert report["tool_result"] == f"[check] {check[:90]}"
