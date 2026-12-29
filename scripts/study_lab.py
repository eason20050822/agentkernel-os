"""Five offline break/fix exercises. Run from the repository root, e.g.

    python -m scripts.study_lab 1 --broken
    python -m scripts.study_lab 1

Only scratch stores are used. There is no database path, API key or output setting.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.chaos.metrics import BenchConfig
from backend.kernel.cache import SemanticCache
from backend.kernel.durable import Runtime, WorkerKilled
from backend.kernel.effects import RetryPolicy
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.kernel.vmm import VMM
from backend.models import ForkRequest, Injection, RunSpec, Step
from backend.providers.simulator import Simulator
from backend.workflows import scenario

from .chaos_grid import measure


async def receipts(broken: bool) -> dict:
    """Probe the SQL constraint inside a rollback, then reopen the original journal."""
    step = Step(
        key="read", agent="observer", label="Read", prompt="Read", tool="read", evidence="42"
    )
    spec = RunSpec(
        title="WAL", steps=(step,), injections=(Injection(step="read", fault="worker_kill"),)
    )
    with TemporaryDirectory(prefix="ak-receipt-") as folder:
        path = Path(folder) / "lab.db"
        first = Simulator(0, 0)
        with EventStore(path, full_sync=True) as store:
            try:
                await Runtime(store, first, tools=Tools(0)).run(spec, run_id="A", recover=False)
            except WorkerKilled:
                pass
            before = store.get("A")["status"]
            # Bypass the application projection ONLY to challenge SQLite's own guard.
            # This private database contains one step. Never commit the test insert.
            db = store.db
            db.execute("BEGIN")
            try:
                if broken:
                    db.execute("DROP INDEX single_receipt")
                try:
                    db.execute(
                        """INSERT INTO events
                        SELECT NULL, run_id, kind, step, at_ms, duration_ms, input_tokens,
                               output_tokens, cost_nano, baseline_nano, saved_tokens,
                               payload, state_hash, prev_hash, event_hash
                        FROM events WHERE kind='llm.completed'"""
                    )
                except sqlite3.IntegrityError as exc:
                    if "UNIQUE constraint failed" not in str(exc):
                        raise
                count = db.execute(
                    "SELECT count(*) FROM events WHERE kind='llm.completed'"
                ).fetchone()[0]
            finally:
                db.rollback()
        fresh = Simulator(0, 0)
        with EventStore(path, full_sync=True) as store:
            await Runtime(store, fresh, tools=Tools(0)).recover_pending()
            return {
                "journal": store.db.execute("PRAGMA journal_mode").fetchone()[0],
                "before_reopen": before,
                "receipt_rows_in_probe": count,
                "receipts_after_rollback": sum(
                    e["kind"] == "llm.completed" for e in store.events("A")
                ),
                "model_calls_before": first.calls,
                "model_calls_on_resume": fresh.calls,
                "after_reopen": store.replay("A")["status"],
            }


async def slots(broken: bool) -> dict:
    """Change one scheduling parameter, keeping the release holdout workload fixed."""
    config = BenchConfig(seed=20270117, min_ms=120, max_ms=420, tool_ms=12)
    cap = 0 if broken else 4 * config.concurrency
    data = await measure(config, cap)
    row = data["runners"][0]
    return {
        "max_parked": cap,
        "completed": row["completed"],
        "success_p95_ms": row["latency_ms"]["success_p95"],
        "slot_yields": data["audit"]["slot_yields"],
        "peak_running": data["audit"]["peak_running"],
        "model_calls": row["llm_calls"],
        "duplicate_llm": row["duplicate_llm"],
        "cost_usd": row["cost_usd"],
    }


async def stale(broken: bool) -> dict:
    """Replace a published answer before its waiter regains a slot."""
    cache = SemanticCache()
    key = {"scope": "lab", "version": "v1"}
    waiting = asyncio.Event()
    published = None

    async def regain_slot(pending):
        nonlocal published
        entry = await asyncio.shield(pending)
        published = entry.value
        cache.put("latency", "42 ms", **key)
        return entry

    async def follow():
        async with cache.reserve(
            "latency", on_wait=waiting.set, wait_shared=regain_slot, **key
        ) as reservation:
            # Illustrate an unsafe consumer without disabling the kernel's actual check.
            return published if broken else reservation.hit.value

    async with cache.reserve("latency", **key) as owner:
        follower = asyncio.create_task(follow())
        await asyncio.wait_for(waiting.wait(), 3)
        owner.publish("90 ms")
    used = await asyncio.wait_for(follower, 3)
    current = cache.lookup("latency", **key).value
    return {"published": published, "current": current, "used": used, "stale": used != current}


async def window(broken: bool) -> dict:
    """Compare whole-page context alone with a one-request evidence excerpt."""
    memory = VMM(38)
    memory.put("system", "只用已有证据")
    memory.put("source", "巡检正常。" * 30 + "橙子租户的冷却时间为 237 秒。" + "报告结束。" * 30)
    query = "橙子租户 冷却时间"
    (match,) = memory.recall(query)
    view = memory.window(query, None if broken else match)
    return {
        "recalled": match.key,
        "resident": "237 秒" in memory.context(),
        "excerpt_tokens": view.excerpt_tokens,
        "visible": "237 秒" in view.text,
        "window": view.text,
    }


async def fork(broken: bool) -> dict:
    """A failed parent has checkpoints only for steps that actually started."""
    failure = Injection(step="mitigation", fault="tool_crash")
    spec = scenario(inject_demo=False).model_copy(update={"injections": (failure,)})
    with EventStore() as store:
        runtime = Runtime(store, Simulator(0, 0), tools=Tools(0), retry=RetryPolicy(attempts=1))
        parent = await runtime.run(spec)
        original = store.get(parent)
        step = "report" if broken else "mitigation"
        request = ForkRequest(step=step, tool_result="尚未取得审批，暂缓回滚")
        try:
            child = await runtime.fork(parent, request)
        except ValueError as exc:
            if not broken or str(exc) != "no input checkpoint for report":
                raise
            result = {"error": str(exc)}
        else:
            events = store.events(child)
            result = {
                "child": store.replay(child)["status"],
                "inherited": sum(e["kind"] == "step.inherited" for e in events),
                "rerun": [e["step"] for e in events if e["kind"] == "step.started"],
            }
        return {
            "parent": original["status"],
            "checkpoint": step,
            "parent_unchanged": store.get(parent) == original,
            **result,
        }


LABS = {1: receipts, 2: slots, 3: stale, 4: window, 5: fork}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "lab", type=int, choices=LABS, help="1 WAL, 2 slots, 3 cache, 4 VMM, 5 fork"
    )
    parser.add_argument("--broken", action="store_true", help="exercise the failure path")
    args = parser.parse_args()
    result = asyncio.run(LABS[args.lab](args.broken))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
