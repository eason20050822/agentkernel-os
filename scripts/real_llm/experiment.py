"""Collect OS, SQLite and HTTP observations outside the disposable worker."""

from __future__ import annotations

import json
import os
import platform
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.kernel.store import EventStore

from .service import HIDDEN, Counter, counting_proxy, engine, sha, stop_owned
from .worker import FORK_PROMPT, STEPS, batch, incident

ROOT = Path(__file__).resolve().parents[2]
STAGES = ("kill", "resume", "fresh", "hold", "lend", "fork")


def observe(db: Path) -> dict:
    """Only committed events are visible here. Close the reader before killing the writer."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as reader:
        head = reader.execute(
            "SELECT seq_id, step, kind, event_hash FROM events ORDER BY seq_id DESC LIMIT 1"
        ).fetchone()
        receipts = reader.execute(
            "SELECT step, seq_id, event_hash FROM events WHERE kind='llm.completed' ORDER BY seq_id"
        ).fetchall()
        return {
            "mode": reader.execute("PRAGMA journal_mode").fetchone()[0],
            "head": dict(zip(("seq", "step", "kind", "hash"), head, strict=True)),
            "receipts": [
                {"step": step, "seq": seq, "hash": digest} for step, seq, digest in receipts
            ],
        }


def kill_writer(child: subprocess.Popen, db: Path, marker: dict, counter: Counter) -> dict:
    visible = observe(db)
    receipts = visible["receipts"]
    if (
        child.pid != marker["pid"]
        or not marker["transaction"]
        or marker["staged_step"] != STEPS[3]
        or marker["staged_kind"] != "llm.started"
        or [e["step"] for e in receipts] != STEPS[:3]
        or visible["head"]["step"] != STEPS[3]
        or visible["head"]["kind"] != "tool.completed"
        or [r["key"] for r in counter.requests] != [f"case:{s}:llm" for s in STEPS[:3]]
        or child.poll() is not None
    ):
        raise RuntimeError("wrong WAL boundary, HTTP count or worker identity")
    start = counter.now()
    # Popen owns the handle. No PID supplied by a file or an external process is ever killed.
    child.kill()
    code = child.wait(timeout=15)
    if code != (1 if os.name == "nt" else -signal.SIGKILL):
        raise RuntimeError(f"worker did not die by OS kill: {code}")
    return {
        **visible,
        "method": "TerminateProcess" if os.name == "nt" else "SIGKILL",
        "kill_us": start,
        "http_requests": len(counter.requests),
        "wal_bytes_after_kill": Path(str(db) + "-wal").stat().st_size,
    }


def run_worker(stage: str, db: Path, port: int, counter: Counter) -> dict:
    counter.stage = stage
    notice = db.parent / f"{stage}.json"
    python = sys.executable
    env = dict(os.environ, PYTHONPATH=str(ROOT), AK_DRILL_TOKEN=counter.token)
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # The Windows venv redirector spawns a grandchild. Own the actual SQLite writer.
        python = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    args = [
        python,
        "-X",
        "utf8",
        "-m",
        "scripts.real_llm.worker",
        stage,
        str(db),
        str(notice),
        str(port),
    ]
    start = counter.now()
    child = subprocess.Popen(args, cwd=ROOT, env=env, creationflags=HIDDEN)
    observation = {}
    try:
        if stage == "kill":
            deadline = time.monotonic() + 600
            while not notice.exists():
                if child.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("writer failed to reach the pre-dispatch barrier")
                time.sleep(0.01)
            marker = json.loads(notice.read_text(encoding="utf-8"))
            observation = kill_writer(child, db, marker, counter)
        else:
            if child.wait(timeout=1200):
                raise RuntimeError(f"{stage} worker failed: {child.returncode}")
            marker = json.loads(notice.read_text(encoding="utf-8"))
        end = counter.now()
        if marker["pid"] != child.pid:
            raise RuntimeError("worker PID mismatch")
        print(
            f"{stage}: pid={child.pid} exit={child.returncode} wall={(end - start) / 1e6:.3f}s "
            f"HTTP={sum(r['stage'] == stage for r in counter.requests)}",
            flush=True,
        )
        return {**marker, **observation, "exit": child.returncode, "start_us": start, "end_us": end}
    finally:
        stop_owned(child)


def summarize_event(event: dict) -> dict:
    payload = event["payload"]
    row = {"seq": event["seq_id"], "kind": event["kind"], "step": event["step"]}
    if event["kind"] in ("llm.completed", "step.inherited", "tool.completed", "step.completed"):
        row.update(hash=event["event_hash"], output_sha256=sha(payload["output"].encode()))
    if event["kind"] == "llm.completed":
        row.update(
            key=payload["effect_key"],
            model=payload["model"],
            cached=payload["cached"],
            coalesced=payload["coalesced"],
            prompt_tokens=event["input_tokens"],
            completion_tokens=event["output_tokens"],
        )
    if event["kind"] in ("run.recovered", "step.resumed"):
        row.update(payload)
    if event["kind"] == "step.inherited":
        row.update(source_seq=payload["source_seq"], inherited_from=payload["inherited_from"])
    return row


def inspect_run(store: EventStore, rid: str) -> dict:
    run = store.get(rid)
    if run["state"] != store.replay(rid) or run["status"] != "completed":
        raise ValueError(f"replay or completion failed: {rid}")
    return {
        "head_hash": run["head_hash"],
        "parent_id": run["parent_id"],
        "fork_step": run["fork_step"],
        "fork_seq": run["fork_seq"],
        "events": [summarize_event(e) for e in store.events(rid)],
    }


def collect(model: Path, server: Path, device: str | None) -> dict:
    record = {
        "schema": 1,
        "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": {
            "os": platform.system(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "steps": [s.model_dump(mode="json") for s in incident().steps],
        "fork_prompt": FORK_PROMPT,
        "workers": {},
    }
    with TemporaryDirectory(prefix="ak-qwen-") as folder:
        root = Path(folder).resolve()
        db = root / "experiment.db"
        with engine(root, model, server, device) as (client, metadata):
            record["engine"] = metadata
            counter = Counter(client)
            with counting_proxy(counter) as port:
                for stage in STAGES:
                    record["workers"][stage] = run_worker(stage, db, port, counter)
                    if stage == "resume":
                        with EventStore(db, full_sync=True) as store:
                            before_fork = store.get("case")
                record["proxy"] = counter.requests
        with EventStore(db, full_sync=True) as store:
            if store.get("case") != before_fork:
                raise ValueError("parent changed after fork")
            expected = ["case", "fresh", "branch", *batch("hold"), *batch("lend")]
            if {row["run_id"] for row in store.recent()} != set(expected):
                raise ValueError("unexpected run roster")
            record["runs"] = {rid: inspect_run(store, rid) for rid in expected}
            record["integrity"] = {
                "parent_before_fork": before_fork["head_hash"],
                "sqlite": store.db.execute("PRAGMA integrity_check").fetchone()[0],
                "foreign_key_errors": len(store.db.execute("PRAGMA foreign_key_check").fetchall()),
                "replays": len(expected),
            }
    return record
