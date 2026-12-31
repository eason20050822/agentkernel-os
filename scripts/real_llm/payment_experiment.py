"""Study v3. Observe both WALs, terminate only the owned writer, then start afresh."""

from __future__ import annotations

import json
import os
import platform
import re
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.chaos.ledger import Ledger, Order, read_ledger
from backend.chaos.ledger_audit import require, verify_ledger
from backend.chaos.windows import AFTER
from backend.kernel.intent_log import PREPARED
from backend.kernel.store import EventStore

from .experiment import ROOT
from .payment_proxy import PaymentProxy
from .payment_worker import CENTS, KEYS, ORDER_KEY, PAIR_ORDER, RUN_ID, workflow
from .service import HIDDEN, Counter, counting_proxy, engine, stop_owned


def observed_run(db: Path) -> dict:
    """Independent read-only snapshot. Reading in WAL mode cannot see uncommitted data."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)) as reader:
        reader.row_factory = sqlite3.Row
        reader.execute("BEGIN")
        row = reader.execute("SELECT run_id,status,head_seq,head_hash FROM runs").fetchone()
        events = reader.execute(
            "SELECT seq_id,kind,step,event_hash FROM events ORDER BY seq_id"
        ).fetchall()
        return {
            **dict(row),
            "mode": reader.execute("PRAGMA journal_mode").fetchone()[0],
            "last_event": dict(events[-1]),
            "llm_receipts": [dict(e) for e in events if e["kind"] == "llm.completed"],
            "tool_receipts": [dict(e) for e in events if e["kind"] == "tool.completed"],
            "completed": [e["step"] for e in events if e["kind"] == "step.completed"],
            "outbox": [dict(o) for o in reader.execute("SELECT * FROM side_effect_outbox")],
        }


def observed_ledger(db: Path) -> dict:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)) as reader:
        require(reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal", "gateway WAL mode")
        data = read_ledger(reader)
    verify_ledger(data)
    return data


def cut(
    child: subprocess.Popen, root: Path, proxy: PaymentProxy, counter: Counter, arm: str
) -> dict:
    deadline = time.monotonic() + 600
    while not proxy.committed.wait(0.05):
        if child.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError("writer stopped before the gateway committed")
    marker = json.loads((root / "kill.json").read_text(encoding="utf8"))
    require(marker["pid"] == child.pid, "writer PID mismatch")
    db = root / "local.db"
    upstream = observed_ledger(root / "gateway.db")
    visible = observed_run(db)
    observed_us = counter.now()
    claims = visible["outbox"]
    require(
        len(upstream["debits"]) == len(upstream["operations"]) == len(proxy.requests) == 1
        and upstream["orders"][0]["debited"] == CENTS
        and visible["mode"] == "wal"
        and visible["status"] == "running"
        and visible["last_event"]["kind"] == "tool.started"
        and visible["last_event"]["step"] == "pay"
        and visible["completed"] == KEYS[:3]
        and [r["step"] for r in visible["llm_receipts"]] == KEYS[:3]
        and not visible["tool_receipts"]
        and len(claims) == int(arm == "v3")
        and (not claims or claims[0]["phase"] == PREPARED)
        and [r["key"] for r in counter.requests if r["stage"] == counter.stage]
        == [f"{RUN_ID}:{name}:llm" for name in KEYS[:3]]
        and not proxy.dropped.is_set()
        and child.poll() is None,
        "refusing kill outside the committed gateway / missing local receipt window",
    )
    # The Popen handle, not a PID from the file system, selects the process.
    # On Windows Popen.kill() invokes TerminateProcess. On POSIX this is SIGKILL.
    kill_us = counter.now()
    child.kill()
    code = child.wait(timeout=15)
    dead_us = counter.now()
    require(code == (1 if os.name == "nt" else -signal.SIGKILL), "unexpected kill exit")
    wal_bytes = db.with_name(db.name + "-wal").stat().st_size
    proxy.discard.set()
    require(proxy.dropped.wait(timeout=10), "response was not discarded")
    after = observed_run(db)
    require(visible == after, "WAL changed across the cut")
    require(observed_ledger(root / "gateway.db") == upstream, "ledger changed before restart")
    return {
        **marker,
        "window": AFTER,
        "method": "TerminateProcess" if os.name == "nt" else "SIGKILL",
        "observed_us": observed_us,
        "kill_us": kill_us,
        "dead_us": dead_us,
        "wal_bytes_after_kill": wal_bytes,
        "local_before": visible,
        "local_after": after,
        "ledger_before": upstream,
    }


def launch(
    phase: str,
    root: Path,
    policy: str,
    arm: str,
    ports: tuple[int, int],
    counter: Counter,
    gate: PaymentProxy,
) -> dict:
    counter.stage = f"{policy}/{arm}/{phase}"
    python = sys.executable
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AK_", "OPENAI_"))}
    env.update(
        PYTHONPATH=str(ROOT),
        AK_STUDY_MODEL=counter.token,
        AK_STUDY_GATE=gate.credentials[1 if phase == "kill" else 2],
    )
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # Avoid the Windows virtualenv redirector process. The handle must identify SQLite's writer.
        python = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    argv = [
        python,
        "-X",
        "utf8",
        "-m",
        "scripts.real_llm.payment_worker",
        phase,
        policy,
        arm,
        str(root),
        str(ports[0]),
        str(ports[1]),
    ]
    start = counter.now()
    child = subprocess.Popen(argv, env=env, cwd=ROOT, creationflags=HIDDEN)
    try:
        if phase == "kill":
            marker = cut(child, root, gate, counter, arm)
        else:
            require(child.wait(timeout=600) == 0, "recovery writer failed")
            marker = json.loads((root / "resume.json").read_text(encoding="utf8"))
        end = counter.now()
        require(marker["pid"] == child.pid, "worker PID drift")
        print(
            f"{counter.stage} pid={child.pid} exit={child.returncode} "
            f"{(end - start) / 1e6:.3f}s Qwen={sum(r['stage'] == counter.stage for r in counter.requests)} "
            f"gateway_total={len(gate.requests)}",
            flush=True,
        )
        return {**marker, "start_us": start, "end_us": end, "exit": child.returncode}
    finally:
        stop_owned(child)


def integrity(db: sqlite3.Connection) -> dict:
    return {
        "sqlite": db.execute("PRAGMA integrity_check").fetchone()[0],
        "foreign_key_errors": len(db.execute("PRAGMA foreign_key_check").fetchall()),
        "journal_mode": db.execute("PRAGMA journal_mode").fetchone()[0],
        "synchronous": db.execute("PRAGMA synchronous").fetchone()[0],
    }


def capture_case(root: Path, policy: str, arm: str, port: int, counter: Counter) -> dict:
    root.mkdir(exist_ok=False)
    proxy = PaymentProxy(counter.now)
    with Ledger(root / "gateway.db") as ledger:
        ledger.provision([Order(ORDER_KEY, policy, CENTS, arm == "v3")])
        with proxy.serve(ledger) as payment_port:
            workers = {
                phase: launch(phase, root, policy, arm, (port, payment_port), counter, proxy)
                for phase in ("kill", "resume")
            }
        gateway_checks = integrity(ledger.db)
    return {
        "policy": policy,
        "arm": arm,
        "workers": workers,
        "payment_proxy": proxy.requests,
        "gateway_checks": gateway_checks,
    }


def export_case(root: Path, case: dict) -> dict:
    with EventStore(root / "local.db", full_sync=True) as store:
        state = store.replay(RUN_ID)
        run = store.get(RUN_ID)
        require(len(store.recent()) == 1 and state == run["state"], "unexpected journal")
        require(
            run["spec"] == workflow(case["policy"], case["arm"]).model_dump(mode="json"),
            "unexpected workflow",
        )
        return {
            **case,
            "ledger": observed_ledger(root / "gateway.db"),
            "local": {
                "checks": integrity(store.db),
                "head_hash": run["head_hash"],
                "status": state["status"],
                "outbox": store.outbox(RUN_ID),
                "review_queue": store.review_queue(),
                "events": store.events(RUN_ID, limit=-1),
            },
        }


def collect(model: Path, server: Path, device: str) -> dict:
    data = {
        "schema": 3,
        "host": {
            "os": platform.system(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "steps": KEYS,
        "amount_cents": CENTS,
    }
    with TemporaryDirectory(prefix="ak-outbox-study-") as folder:
        root = Path(folder).resolve()
        with engine(root, model, server, device) as (client, metadata):
            data["started_utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            counter = Counter(client, capture_wire=True)
            with counting_proxy(counter) as port:
                cases = [
                    capture_case(root / f"{policy}-{arm}", policy, arm, port, counter)
                    for policy, arm in PAIR_ORDER
                ]
        # Stop the private server and release the shared lease BEFORE offline export.
        data["finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        log = (root / "llama.log").read_text(encoding="utf8", errors="replace")
        matched = re.search(r"offloaded\s+(\d+)/(\d+) layers to GPU", log)
        data["engine"] = {
            **metadata,
            "offload": matched.group(0) if matched else None,
        }
        data["model_proxy"] = counter.requests
        data["cases"] = [export_case(root / f"{c['policy']}-{c['arm']}", c) for c in cases]
    return data
