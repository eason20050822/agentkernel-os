"""Restore an older *local* database with a complete, unchanged sandbox receiver.

Four independent branches share the identical 100 original payments. No live
dispatcher or in-flight packet is allowed during the preflight comparison.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from collections import Counter
from pathlib import Path

from backend.chaos.ledger import Ledger, Order
from backend.chaos.ledger_audit import require, verify_ledger
from backend.chaos.outbox_bench import FIRST_SEED, cases, workflow
from backend.chaos.windows import AFTER, Case, Gateway, Window
from backend.kernel.durable import Runtime, WorkerKilled
from backend.kernel.intent_log import AMBIGUOUS, PREPARED
from backend.kernel.scheduler import Scheduler
from backend.kernel.store import EventStore
from backend.models import RunSpec, Step
from backend.providers.simulator import Simulator
from scripts.gateway_failover import backup

ARCHIVE = Path(__file__).resolve().parents[1] / "backend/chaos/outbox_restore.json"
BRANCHES = ("intact", "old", "advanced", "checked")


def missing_intents(store: EventStore, bank: dict, cohort: list[Case]) -> set[str]:
    """Compare this closed batch against a trusted *external* pre-disaster ledger.

    Refuse partial evidence. Success only establishes presence of these specific
    intents, not the absence of other writes or the freshness of a live replica.
    """
    records = verify_ledger(bank, generations=1)
    require(cohort and set(records) == {c.key for c in cohort}, "incomplete witness")
    missing = set()
    for c in cohort:
        item = records[c.key]
        require(
            len(item["operations"]) == len(item["debits"]) == 1
            and item["order"]["cents"] == c.cents
            and item["order"]["policy"] == c.policy
            and item["order"]["require_token"],
            "expected one original fenced charge per key",
        )
        op = item["operations"][0]
        store.replay(c.run_id)
        if not any(
            event["kind"] == PREPARED
            and event["seq_id"] == op["token"]
            and event["payload"]["idempotency_key"] == c.key
            and event["payload"]["request_hash"] == op["request_hash"]
            for event in store.events(c.run_id)
        ):
            missing.add(c.key)
    return missing


def dispatcher(local: EventStore, bank: Ledger, cohort: list[Case], generation: int) -> Runtime:
    n = len(cohort)
    return Runtime(
        local,
        Simulator(0, 0),
        scheduler=Scheduler(concurrency=n, rate=100_000, burst=n),
        side_effects=Gateway(bank, {c.key: Window(c) for c in cohort}, generation),
    )


async def snapshot(root: Path, cohort: list[Case]) -> None:
    with Ledger(root / "primary.db") as bank, EventStore(root / "source.db", full_sync=True) as db:
        bank.provision(Order(c.key, c.policy, c.cents, True) for c in cohort)
        for c in cohort:
            db.create(workflow(c, "v3"), run_id=c.run_id)
        for name in BRANCHES[1:]:
            backup(db.db, root / f"{name}.db")
        runtime = dispatcher(db, bank, cohort, 1)
        results = await asyncio.gather(
            *(runtime.execute(c.run_id, recover=False) for c in cohort), return_exceptions=True
        )
        require(all(isinstance(r, WorkerKilled) for r in results), "wrong interruption")
        require(not any(e["kind"] == "tool.completed" for e in db.events()), "early receipt")
        require(not missing_intents(db, bank.snapshot(), cohort), "first intent absent")
        backup(db.db, root / "intact.db")
        for name in BRANCHES:
            backup(bank.db, root / f"{name}-bank.db")


async def recover(root: Path, cohort: list[Case], name: str) -> dict:
    with (
        EventStore(root / f"{name}.db", full_sync=True) as db,
        Ledger(root / f"{name}-bank.db") as bank,
    ):
        original = bank.snapshot()
        start = db.events()[-1]["seq_id"]
        if name in {"advanced", "checked"}:
            # A normal read-only run consumes event IDs without editing the log.
            probe = Step(key="read", label="probe", agent="probe", prompt="read")
            await Runtime(db, Simulator(0, 0)).run(
                RunSpec(title="probe", steps=(probe,)), run_id="probe"
            )
            require(db.replay("probe")["status"] == "completed", "probe failed")
        delta = db.events()[-1]["seq_id"] - start
        gaps = missing_intents(db, original, cohort)
        blocked = name == "checked" and bool(gaps)
        if not blocked:
            ids = await dispatcher(db, bank, cohort, 2).recover_pending()
            require(set(ids) == {c.run_id for c in cohort}, "incomplete recovery")
        after = bank.snapshot()
        for table in ("debits", "operations"):
            require(
                after[table][: len(original[table])] == original[table], "original history changed"
            )
        first = {o["key"]: o for o in original["operations"]}
        ops = after["operations"][len(first) :]
        extra = after["debits"][len(first) :]
        sent = {op["key"]: op for op in ops}
        cents = {d["key"]: d["cents"] for d in extra}
        require(len(sent) == len(ops) and len(cents) == len(extra), "multiple recovery submissions")
        rows = []
        for c in cohort:
            op = sent.get(c.key)
            prev = first[c.key]
            relation = outcome = None
            if op:
                require(op["request_hash"] == prev["request_hash"], "changed command")
                difference = op["token"] - prev["token"]
                require(
                    difference > 0 if name == "intact" else difference == delta, "unexpected token"
                )
                relation = "higher" if difference > 0 else "equal"
                outcome = op["outcome"]
            # Order across keys and absolute recovery IDs are scheduler-dependent.
            status = db.replay(c.run_id)["status"]
            rows.append(
                [c.key, c.policy, c.key in gaps, relation, outcome, cents.get(c.key, 0), status]
            )
        counts = Counter(row[-1] for row in rows)
        return dict(
            restored_head=start,
            probe_events=delta,
            missing=len(gaps),
            operations=len(ops),
            duplicates=len(extra),
            extra_cents=sum(cents.values()),
            completed=counts["completed"],
            held=counts[AMBIGUOUS],
            blocked=counts["pending"],
            rows=rows,
        )


async def reproduce(root: Path) -> dict:
    cohort = cases(FIRST_SEED, AFTER)
    await snapshot(root, cohort)
    return {
        "seed": FIRST_SEED,
        "original_orders": len(cohort),
        "original_cents": sum(c.cents for c in cohort),
        "source": "v3 / simulator / SQLite backups / complete receiver / lost response",
        "columns": [
            "key",
            "policy",
            "missing_intent",
            "token_vs_original",
            "outcome",
            "extra_cents",
            "local_status",
        ],
        "branches": {name: await recover(root, cohort, name) for name in BRANCHES},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="rerun and compare (default)")
    mode.add_argument("--collect", type=Path, metavar="NEW_FILE")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ak-restore-") as folder:
        report = asyncio.run(reproduce(Path(folder)))
    for name, branch in report["branches"].items():
        print(name, {k: v for k, v in branch.items() if k != "rows"})
    raw = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    if args.collect:
        with args.collect.open("x", encoding="utf8", newline="\n") as target:
            target.write(raw)
    else:
        require(ARCHIVE.read_text(encoding="utf8") == raw, "local restore experiment changed")
        print("Verified all four 100-order local restore branches.")


if __name__ == "__main__":
    main()
