"""Reproduce the 100-order gateway continuity counterexample without a GPU.

The primary and replica are distinct SQLite WAL files. The kernel starts from
identical bytes in all branches. Keep the order-level facts, excluding clocks
and global row numbers whose interleavings differ across runs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from backend.chaos.ledger import Ledger, Order
from backend.chaos.ledger_audit import require
from backend.chaos.outbox_bench import FIRST_SEED, cases, workflow
from backend.chaos.windows import AFTER, Case, Gateway, Window
from backend.kernel.durable import Runtime, WorkerKilled
from backend.kernel.intent_log import AMBIGUOUS
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator

ARCHIVE = Path(__file__).resolve().parents[1] / "backend/chaos/outbox_failover.json"
BRANCHES = ("caught_up", "stale", "new_identity")
CUT = 50


def backup(connection: sqlite3.Connection, path: Path) -> None:
    # Include committed WAL content. Never copy a live database's main file alone.
    with closing(sqlite3.connect(path)) as target:
        connection.backup(target)


async def snapshots(root: Path, cohort: list[Case]) -> dict[str, int]:
    with Ledger(root / "bank.db") as bank, EventStore(root / "runs.db") as local:
        bank.provision(Order(c.key, c.policy, c.cents, True) for c in cohort)
        primary = Gateway(bank, {c.key: Window(c) for c in cohort}, 1)
        runtime = Runtime(local, Simulator(0, 0), side_effects=primary)
        for start, stop, names in ((0, CUT, BRANCHES[1:]), (CUT, len(cohort), BRANCHES[:1])):
            results = await asyncio.gather(
                *(
                    runtime.run(workflow(c, "v3"), run_id=c.run_id, recover=False)
                    for c in cohort[start:stop]
                ),
                return_exceptions=True,
            )
            require(all(isinstance(r, WorkerKilled) for r in results), "wrong interruption")
            require(len(bank.snapshot()["debits"]) == stop, "unexpected charge count at backup")
            for name in names:
                backup(bank.db, root / f"{name}-bank.db")
        originals = {r["key"]: r["cents"] for r in bank.snapshot()["debits"]}
        require(originals == {c.key: c.cents for c in cohort}, "wrong original order")
        require(not any(e["kind"] == "tool.completed" for e in local.events()), "early receipt")
        require(runtime.provider.calls == 0, "downstream inference before payment")
        for name in BRANCHES:
            backup(local.db, root / f"{name}-runs.db")
        return originals


async def recover(root: Path, name: str, cohort: list[Case]) -> dict:
    with (
        Ledger(root / f"{name}-bank.db") as bank,
        EventStore(root / f"{name}-runs.db") as local,
    ):
        prior = bank.snapshot()
        present = {d["key"] for d in prior["debits"]}
        expected = cohort if name == "caught_up" else cohort[:CUT]
        require(present == {c.key for c in expected}, "unexpected backup position")
        receiver = Gateway(bank, {c.key: Window(c) for c in cohort}, 2)
        if name == "new_identity":
            # Operator declares the discontinuity. No automatic detection.
            receiver.destination += "-reseeded"
        runtime = Runtime(local, Simulator(0, 0), side_effects=receiver)
        ids = await runtime.recover_pending()
        require(set(ids) == {c.run_id for c in cohort}, "incomplete takeover")
        after = bank.snapshot()
        for table in ("debits", "operations"):
            require(after[table][: len(prior[table])] == prior[table], "copied history changed")
        # Do not count copied history as additional postings.
        operations = after["operations"][len(prior["operations"]) :]
        extra = after["debits"][len(prior["debits"]) :]
        log = defaultdict(list)
        cents = Counter()
        for op in operations:
            require(op["generation"] == 2, "wrong operation origin")
            log[op["key"]].append(op["outcome"])
        for d in extra:
            require(d["generation"] == 2, "wrong posting origin")
            cents[d["key"]] += d["cents"]
        rows = []
        for c in cohort:
            status = local.replay(c.run_id)["status"]
            held = status == AMBIGUOUS
            require(held or status == "completed", "unexpected recovery outcome")
            receipts = [e for e in local.events(c.run_id) if e["kind"] == "tool.completed"]
            require(len(receipts) == int(not held), "incorrect number of receipts")
            rows.append([c.key, c.key in present, log[c.key], cents[c.key], status])
        require(not await runtime.recover_pending(), "claimed a settled order")
        require(bank.snapshot() == after, "late gateway change")
        return {
            "available": len(present),
            "destination": receiver.destination,
            "operations": len(operations),
            "duplicates": len(extra),
            "extra_cents": sum(cents.values()),
            "completed": sum(row[-1] == "completed" for row in rows),
            "held": len(local.review_queue()),
            "rows": rows,
        }


async def reproduce(root: Path) -> dict:
    cohort = cases(FIRST_SEED, AFTER)
    original = await snapshots(root, cohort)
    return {
        "seed": FIRST_SEED,
        "window": AFTER,
        "arm": "v3",
        "source": "simulator / SQLite WAL / controlled response loss",
        "orders": {c.key: {"policy": c.policy, "debited_cents": original[c.key]} for c in cohort},
        "columns": ["key", "already_present", "recovery_outcomes", "extra_cents", "local_status"],
        "branches": {name: await recover(root, name, cohort) for name in BRANCHES},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="repeat and compare (default)")
    mode.add_argument("--collect", type=Path, metavar="NEW_FILE")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ak-replica-") as folder:
        report = asyncio.run(reproduce(Path(folder)))
    for name, branch in report["branches"].items():
        print(name, {k: v for k, v in branch.items() if k != "rows"})
    raw = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    if args.collect:
        args.collect.parent.mkdir(parents=True, exist_ok=True)
        with args.collect.open("x", encoding="utf8", newline="\n") as target:
            target.write(raw)
    else:
        require(ARCHIVE.read_text(encoding="utf8") == raw, "gateway continuity results changed")
        print("Verified all three 100-order recovery branches.")


if __name__ == "__main__":
    main()
