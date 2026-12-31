"""Kill two successive 100-slot dispatchers, with a parent-owned SQLite ledger reader.

The two gates stop *all* returned calls in a batch before local commit. This is
a safety check with the simulator, never a latency benchmark or a model run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import lzma
import multiprocessing as mp
import os
import platform
import signal
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.chaos.ledger import Ledger, Order
from backend.chaos.ledger_audit import require, verify_ledger
from backend.chaos.outbox_bench import TASKS, cases, local_record, schedule, seeds, workflow
from backend.chaos.windows import AFTER, CLEAN, Gateway, UnfencedTools, Window
from backend.kernel.durable import Runtime
from backend.kernel.intent_log import AMBIGUOUS
from backend.kernel.journal import digest, encode
from backend.kernel.scheduler import Scheduler
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from scripts.batch_outbox_audit import check_batch, fingerprint
from scripts.benchmark_outbox import ROOT, sources, utc

RAW = ROOT / "docs/data/outbox-batch-kills.jsonl.xz"
TIMEOUT = 120


def dispatcher(root: Path, arm: str, seed: int, size: int, generation: int, pipe) -> None:
    plan = cases(seed, AFTER, size)
    wanted = sum(generation == 1 or arm == "v2" or c.policy != "non_idempotent" for c in plan)
    model = Simulator(0, 0, seed)
    parked = set()

    class Barrier(Window):
        async def call(self, *args):
            result = await super().call(*args)
            require(result.code == 200, "gateway did not acknowledge")
            if generation < 3:
                require(self.case.key not in parked, "more than one call before barrier")
                parked.add(self.case.key)
                if len(parked) == wanted:
                    pipe.send((os.getpid(), model.calls))
                await asyncio.Event().wait()
            return result

    # The process cut replaces the per-order exception. All inputs stay identical.
    gates = {c.key: Barrier(replace(c, window=CLEAN)) for c in plan}
    with Ledger(root / "bank.db") as bank, EventStore(root / "local.db", full_sync=True) as store:
        rt = Runtime(
            store,
            model,
            scheduler=Scheduler(concurrency=size, rate=100000, burst=size),
            tools=UnfencedTools(bank, gates, generation),
            side_effects=Gateway(bank, gates, generation) if arm == "v3" else None,
        )
        asyncio.run(asyncio.wait_for(rt.recover_pending(), timeout=TIMEOUT))
        require(generation == 3, "worker exited before response barrier")
        pipe.send((os.getpid(), model.calls))


def observe(store: EventStore, bank: Ledger, size: int, held: int, calls: int) -> dict:
    """Separate connections see committed rows only. The entire batch is parked."""
    ledger = bank.snapshot()
    verify_ledger(ledger)
    db = store.db
    heads = [
        tuple(r) for r in db.execute("SELECT run_id,status,head_seq FROM runs ORDER BY run_id")
    ]
    claims = [
        tuple(r)
        for r in db.execute(
            "SELECT run_id,phase,fencing_token FROM side_effect_outbox ORDER BY run_id"
        )
    ]
    require(
        len(heads) == size
        and sum(status == AMBIGUOUS for _, status, _ in heads) == held
        and sum(status == "running" for _, status, _ in heads) == size - held
        and len(ledger["operations"]) == calls
        and all(o["debited"] >= o["cents"] for o in ledger["orders"])
        and db.execute(
            "SELECT COUNT(*) FROM events WHERE kind IN ('tool.completed','step.completed','llm.started')"
        ).fetchone()[0]
        == 0,
        "refusing to kill outside the full-batch committed / unacknowledged window",
    )
    return {
        "last_seq": max(h[2] for h in heads),
        "bank_calls": calls,
        "held": held,
        "digest": fingerprint(heads, claims, ledger["debits"], ledger["operations"]),
    }


def batch(root: Path, seed: int, arm: str, size: int = TASKS) -> dict:
    require(arm in ("v2", "v3"), "unknown arm")
    ctx = mp.get_context("spawn")
    plan = cases(seed, AFTER, size)
    opaque = sum(c.policy == "non_idempotent" for c in plan) if arm == "v3" else 0
    require(opaque < size, "second gate needs an automatic path")
    with Ledger(root / "bank.db") as bank, EventStore(root / "local.db", full_sync=True) as db:
        bank.provision(Order(c.key, c.policy, c.cents, arm == "v3") for c in plan)
        for c in plan:
            db.create(workflow(c, arm), run_id=c.run_id)
        workers = []
        for gen in (1, 2, 3):
            reader, writer = ctx.Pipe(duplex=False)
            child = ctx.Process(target=dispatcher, args=(root, arm, seed, size, gen, writer))
            launched = time.perf_counter_ns()
            child.start()
            writer.close()
            try:
                require(reader.poll(TIMEOUT), "dispatcher did not reach the barrier")
                pid, calls = reader.recv()
                require(pid == child.pid, "unexpected worker identity")
                worker = {
                    "pid": pid,
                    "model_calls": calls,
                    "notice_us": (time.perf_counter_ns() - launched) // 1000,
                }
                if gen < 3:
                    held = opaque if gen == 2 else 0
                    cut = observe(db, bank, size, held, gen * size - held)
                    require(calls == 0 and child.is_alive(), "unexpected work past barrier")
                    worker["kill_us"] = (time.perf_counter_ns() - launched) // 1000
                    child.kill()
                    child.join(15)
                    # multiprocessing exposes a Windows TerminateProcess exit as -SIGTERM.
                    require(
                        child.exitcode == (-signal.SIGTERM if os.name == "nt" else -signal.SIGKILL),
                        "kill exit",
                    )
                    after = observe(db, bank, size, held, gen * size - held)
                    require(cut == after, "different committed rows after worker death")
                    worker.update(before=cut, after=after)
                else:
                    child.join(TIMEOUT)
                    require(child.exitcode == 0, "last recovery failed")
                workers.append(
                    {
                        **worker,
                        "exit": child.exitcode,
                        "joined_us": (time.perf_counter_ns() - launched) // 1000,
                    }
                )
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(15)
                child.close()
                reader.close()
        require(not db.pending() and len(db.review_queue()) == opaque, "outstanding state")
        for conn in (db.db, bank.db):
            require(
                conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "damaged database"
            )
            require(conn.execute("PRAGMA foreign_key_check").fetchone() is None, "foreign key")
        return {
            "seed": seed,
            "arm": arm,
            "workers": workers,
            "ledger": bank.snapshot(),
            "local": [local_record(db, c) for c in plan],
        }


def pairs():
    for s in seeds():
        for case, arms in schedule(s):
            if case == AFTER:
                for arm in arms:
                    if arm != "standard":
                        yield s, arm


def manifest() -> dict:
    return {
        "orders": TASKS,
        "rounds": len(seeds()),
        "simulator": True,
        "source_digest": digest(
            {
                **sources(),
                **{
                    name: digest((ROOT / name).read_text(encoding="utf8"))
                    for name in (
                        "scripts/batch_outbox.py",
                        "scripts/batch_outbox_audit.py",
                        "backend/chaos/ledger_audit.py",
                    )
                },
            }
        ),
    }


def collect(path: Path) -> None:
    require(not path.exists(), "choose a new file")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".partial")
    header = {**manifest(), "started_utc": utc(), "platform": platform.system()}
    with lzma.open(partial, "xt", encoding="utf8", newline="\n", preset=4) as output:
        output.write(encode(header) + "\n")
        for i, (seed, arm) in enumerate(pairs(), 1):
            start = time.monotonic()
            with TemporaryDirectory(prefix="ak-batch-") as folder:
                row = batch(Path(folder), seed, arm)
                output.write(encode(row) + "\n")
                counts = check_batch(row, TASKS, header["platform"])
            print(f"{i} {seed} {arm} {dict(counts)} {time.monotonic() - start:.2f}s", flush=True)
        require(manifest()["source_digest"] == header["source_digest"], "code changed mid-run")
        output.write(encode({"finished_utc": utc()}) + "\n")
    partial.rename(path)


def check(path: Path) -> dict:
    totals = {"v2": Counter(), "v3": Counter()}
    with lzma.open(path, "rb") as archive:

        def read():
            line = archive.readline(2_000_000)
            require(line.endswith(b"\n"), "missing or oversized batch")
            return json.loads(line)

        header = read()
        require(all(header.get(k) == v for k, v in manifest().items()), "batch header drift")
        for seed, arm in pairs():
            row = read()
            require((row["seed"], row["arm"]) == (seed, arm), "unpaired batch")
            totals[arm].update(check_batch(row, TASKS, header["platform"]))
        end = read()
        require(end["finished_utc"] > header["started_utc"] and not archive.read(1), "batch footer")
    return totals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect", type=Path, metavar="NEW_FILE")
    mode.add_argument("--check", nargs="?", const=RAW, type=Path, metavar="ARCHIVE")
    args = parser.parse_args()
    if args.collect:
        collect(args.collect)
    print(encode(check(args.collect or args.check or RAW)))
