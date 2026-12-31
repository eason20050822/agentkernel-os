"""Cross-check the unmarked v2 arm against the actual v2.0.0 Git release.

Optional, requires the pinned commit in local history. Does not switch checkout,
time the release, or edit published files. The release supplies its own schema,
scheduler, model, journal and Runtime. Only the gateway and crash gates are shared.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import lzma
import subprocess
import sys
import zipfile
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.chaos.ledger import Ledger, Order
from backend.chaos.ledger_audit import require, verify_ledger
from backend.chaos.outbox_bench import COHORTS, SLOTS, TASKS, cases, race, seeds, workflow
from backend.chaos.windows import CLEAN, ZOMBIE, UnfencedTools, Window
from backend.kernel.journal import encode
from backend.kernel.outbox import WorkerKilled
from backend.models import Step
from scripts.benchmark_outbox import RAW, ROOT, SUMMARY

RELEASE = "37da032efc39082418ea9c4c32251208f9926d65"


def load_release(root: Path):
    archive = subprocess.check_output(
        ["git", "--no-replace-objects", "archive", "--format=zip", RELEASE, "backend"], cwd=ROOT
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        for entry in source.infolist():
            target = (root / entry.filename).resolve()
            require(target.is_relative_to(root), "unexpected archive path")
            if target.suffix in (".py", ".sql"):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read(entry))
    # A private namespace preserves the release's own relative imports.
    sys.path.insert(0, str(root.parent))
    try:
        base = root.name + ".backend"
        durable = import_module(base + ".kernel.durable")
        simulator = import_module(base + ".providers.simulator")
        require(Path(durable.__file__).resolve().is_relative_to(root), "wrong release import")
    finally:
        sys.path.pop(0)

    class Wire(UnfencedTools):
        async def execute(self, step, inputs, **kwargs):
            try:
                return await super().execute(
                    Step.model_validate(step.model_dump()), inputs, **kwargs
                )
            except WorkerKilled as lost:
                raise durable.WorkerKilled(step.key) from lost

    class Original:
        def __init__(self, stack, db, seed, ledger, gates, generation):
            self.generation = generation
            self.store = stack.enter_context(durable.EventStore(db, full_sync=True))
            self.model = simulator.Simulator(0, 0, seed)
            self.runtime = durable.Runtime(
                self.store,
                self.model,
                scheduler=durable.Scheduler(concurrency=SLOTS, rate=100000, burst=SLOTS),
                router=durable.Router(),
                tools=Wire(ledger, gates, generation),
            )

        async def run(self, case, spec):
            try:
                if self.generation == 1:
                    original = durable.RunSpec.model_validate(spec.model_dump(mode="json"))
                    await self.runtime.run(original, run_id=case.run_id, recover=False)
                else:
                    await self.runtime.execute(case.run_id, recover=False)
            except durable.WorkerKilled:
                return "lost"
            except durable.IntegrityError as exc:
                if (
                    case.window != ZOMBIE
                    or str(exc) != "unexpected event during completed: tool.completed"
                ):
                    raise
                return "terminal_conflict"
            return self.store.get(case.run_id)["status"]

    return Original


def signature(book, events):
    """Normalize global row IDs by debit position within this order, never by result."""
    order = book["order"]
    rank = {row["id"]: i for i, row in enumerate(book["debits"], 1)}
    return {
        "order": {**order, "latest": rank[order["latest"]]},
        "payments": [
            (op["action"], op["generation"], op["outcome"], rank[op["debit_id"]])
            for op in book["operations"]
        ],
        "events": [
            (
                e["kind"],
                e.get("step"),
                e.get("attempt"),
                rank[e["receipt"]] if "receipt" in e else None,
            )
            for e in events
        ],
    }


def original_events(store, run_id):
    require(store.replay(run_id)["status"] == "completed", "release did not complete")
    for event in store.events(run_id):
        kind, payload = event["kind"], event["payload"]
        if kind == "tool.completed":
            yield {
                "kind": kind,
                "attempt": payload["attempt"],
                "receipt": json.loads(payload["output"])["receipt"],
            }
        elif kind == "step.completed":
            yield {"kind": kind, "step": event["step"]}
        elif kind in ("tool.started", "run.crashed", "run.recovered", "run.completed"):
            yield {"kind": kind}


async def compare(worker, row, digest):
    seed, window = row["seed"], row["window"]
    tape = cases(seed, window)
    gates = {c.key: Window(c) for c in tape}
    with TemporaryDirectory() as directory, ExitStack() as stack:
        db = Path(directory)
        ledger = stack.enter_context(Ledger(db / "bank.db"))
        ledger.provision(Order(c.key, c.policy, c.cents, False) for c in tape)
        a, b = [worker(stack, db / "old.db", seed, ledger, gates, i) for i in (1, 2)]
        limiter = asyncio.Semaphore(SLOTS)

        async def run(c):
            spec = workflow(c, "v2")
            async with limiter:
                if window == ZOMBIE:
                    return await race(gates[c.key], a, b, spec)
                outcomes = [await a.run(c, spec)]
                if window != CLEAN:
                    outcomes.append(await b.run(c, spec))
                return outcomes

        try:
            results = await asyncio.wait_for(asyncio.gather(*(run(c) for c in tape)), timeout=180)
        finally:
            await a.model.aclose()
            await b.model.aclose()
        actual = verify_ledger(ledger.snapshot())
        expected = verify_ledger(row["ledger"])
        require(a.model.calls + b.model.calls == row["model_calls"], "model calls differ")
        for c, trial, outcomes in zip(tape, row["trials"], results, strict=True):
            label = f"{seed}/{window}/{c.index}"
            require(trial["workers"] == outcomes and gates[c.key].marks == trial["marks"], label)
            observed = signature(actual[c.key], original_events(a.store, c.run_id))
            require(observed == signature(expected[c.key], trial["local"]["events"]), label)
            digest.update(encode([label, outcomes, gates[c.key].marks, observed]).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", choices=COHORTS)
    parser.add_argument("--seed", type=int)
    args = parser.parse_args()
    if args.seed is not None and args.seed not in seeds():
        parser.error("unknown seed")
    summary = json.loads(SUMMARY.read_text(encoding="utf8"))
    require(hashlib.sha256(RAW.read_bytes()).hexdigest() == summary["raw_sha256"], "archive drift")
    wanted = {
        (s, w)
        for s in seeds()
        for w in COHORTS
        if args.seed in (None, s) and args.window in (None, w)
    }
    batches = len(wanted)
    digest = hashlib.sha256()
    with TemporaryDirectory() as directory, lzma.open(RAW) as stream:
        worker = load_release(Path(directory).resolve() / "_ak_release_v2")
        for line in stream:
            row = json.loads(line)
            if row.get("arm") == "v2" and (row["seed"], row["window"]) in wanted:
                asyncio.run(compare(worker, row, digest))
                wanted.remove((row["seed"], row["window"]))
                if len(wanted) % 12 == 0:
                    print(f"{batches - len(wanted)}/{batches} batches matched", flush=True)
                if not wanted:
                    break
    require(not wanted, "missing reference batch")
    print(f"Git {RELEASE}: {batches * TASKS:,} orders match. SHA256 {digest.hexdigest()}")


if __name__ == "__main__":
    main()
