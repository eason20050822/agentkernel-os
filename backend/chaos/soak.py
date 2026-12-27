"""Offline, disk-bounded soak of multi-agent DAGs across SQLite reopens.

Run with python -m backend.chaos.soak --output soak.json. A round repeats the
batch schedule with new seeds on the same private journal. Workers stop after
committing a receipt. Reopening is orderly and does not simulate power loss.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import shutil
import sqlite3
import tempfile
import time
import tracemalloc
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from pydantic import Field

from ..kernel.durable import Runtime, WorkerKilled
from ..kernel.effects import RetryPolicy, elapsed
from ..kernel.journal import Doc, IntegrityError, digest
from ..kernel.router import Router
from ..kernel.scheduler import Scheduler
from ..kernel.store import EventStore
from ..kernel.tokens import count_tokens
from ..kernel.tools import Tools
from ..models import Contract, FaultRates, Injection, RunSpec, Step
from ..providers.simulator import Simulator
from .experiment import trial_from_log
from .metrics import DEFAULT_RATES, Trial, summarize

_MIB = 1024**2


class SoakConfig(Contract):
    rounds: int = Field(default=1, ge=1, le=1000, description="passes over the batch schedule")
    batches: int = Field(default=2, ge=1, le=1000, description="batches per round")
    width: int = Field(default=3, ge=1, le=256, description="concurrent DAGs in each batch")
    steps: int = Field(default=12, ge=4, le=128, description="nodes per DAG (4 to 128)")
    concurrency: int = Field(default=8, ge=1, le=256, description="shared node slots")
    seed: int = Field(default=20261228, ge=0, le=2147483647, description="initial fault seed")
    delay_ms: int = Field(default=0, ge=0, le=5000, description="model delay in ms")
    tool_ms: int = Field(default=0, ge=0, le=5000, description="tool delay in ms")
    budget: int = Field(default=192, ge=64, le=1024, description="memory window in tokens")
    attempts: int = Field(default=6, ge=1, le=32, description="attempts per effect")
    recoveries: int = Field(default=12, ge=0, le=32, description="worker recovery limit per DAG")
    max_disk_mb: int = Field(
        default=512, ge=1, le=65536, description="SQLite + WAL + SHM cap in MiB"
    )
    trace_memory: bool = Field(default=False, description="trace Python allocations (slower)")
    rates: FaultRates = DEFAULT_RATES


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise IntegrityError(message)


def _steps(length: int) -> tuple[Step, ...]:
    """Repeat a chain of diamonds. A short tail stays connected to the last node."""
    nodes: list[Step] = []
    for i in range(length):
        role = i % 5
        agent = ("planner", "metrics", "change", "triage", "critic")[role]
        deps = (nodes[-1].key,) if nodes else ()
        if role == 2 and i + 1 < length:
            deps = (nodes[-2].key,)
        elif role == 3:
            deps = (nodes[-2].key, nodes[-1].key)
        nodes.append(
            Step(
                key=f"s{i:03}",
                label=f"{agent} {i}",
                agent=agent,
                prompt=f"核对第 {i} 次采样的连接池占用与发布记录",
                evidence=f"演练采样 {i}，连接池占用 {60 + i % 40}%",
                tool=("read", "read", "read", "aggregate", "verify")[role],
                deps=deps,
                priority=role,
                recall="s000 连接池" if role in (3, 4) else "",
            )
        )
    return tuple(nodes)


def _workload(config: SoakConfig, batch: int, steps: tuple[Step, ...]) -> dict[str, RunSpec]:
    # Rotate the explicit post-receipt kill across jobs and fan-in checkpoints.
    joins = [node.key for node in steps if len(node.deps) == 2]
    kill = Injection(step=joins[batch % len(joins)], fault="worker_kill")
    specs = {}
    for slot in range(config.width):
        index = batch * config.width + slot
        run_id = f"soak-{index:06}"
        specs[run_id] = RunSpec(
            title=run_id,
            steps=steps,
            budget=config.budget,
            seed=(config.seed + index) % (2**31),
            rates=config.rates,
            injections=(kill,) if slot == batch % config.width else (),
            cache_scope=run_id,
        )
    return specs


def _disk(path: Path, limit: int) -> Doc:
    sizes = {}
    for key, suffix in (("db_bytes", ""), ("wal_bytes", "-wal"), ("shm_bytes", "-shm")):
        file = path.with_name(path.name + suffix)
        sizes[key] = file.stat().st_size if file.exists() else 0
    sizes["total_bytes"] = sum(sizes.values())
    if sizes["total_bytes"] > limit:
        raise OSError(f"temporary SQLite footprint exceeded {limit} bytes")
    return sizes


def _bound_store(store: EventStore, limit: int) -> None:
    """Constrain growth during a batch, including before the first checkpoint."""
    db = store.db
    db.execute("PRAGMA temp_store=MEMORY")
    _check(db.execute("PRAGMA journal_mode").fetchone()[0] == "wal", "WAL unavailable")
    page = db.execute("PRAGMA page_size").fetchone()[0]
    # Single writer and no concurrent readers. Allow one final bounded step
    # transaction beyond the auto-checkpoint threshold, plus WAL index space.
    checkpoint = min(256, max(1, limit // (16 * page)))
    reserve = (checkpoint + 128) * (page + 24) + 65536
    max_pages = (limit - reserve) // page
    if max_pages < db.execute("PRAGMA page_count").fetchone()[0]:
        raise OSError("insufficient SQLite disk budget")
    db.execute(f"PRAGMA wal_autocheckpoint={checkpoint}")
    actual = db.execute(f"PRAGMA max_page_count={max_pages}").fetchone()[0]
    if actual > max_pages:
        raise OSError("cannot enforce SQLite page limit")


async def _phase(
    config: SoakConfig,
    path: Path,
    limit: int,
    specs: dict[str, RunSpec],
    records: dict[str, Doc],
    start: float,
    *,
    resume: bool,
) -> Doc:
    with EventStore(path) as store:
        _bound_store(store, limit)
        if resume:
            pending = {rid for rid in specs if records[rid]["status"] == "crashed"}
            _check(set(store.pending()) == pending, "pending runs changed on reopen")
            for rid in specs:
                _check(store.get(rid)["head_hash"] == records[rid]["head_hash"], f"lost {rid}")
            ids = [rid for rid in specs if rid in pending]
        else:
            ids = list(specs)
        provider = Simulator(config.delay_ms, config.delay_ms, config.seed)
        runtime = Runtime(
            store,
            provider,
            scheduler=Scheduler(config.concurrency, rate=100_000, burst=config.concurrency),
            router=Router(cooldown=0.02),
            tools=Tools(config.tool_ms),
            retry=RetryPolicy(config.attempts, config.recoveries, base_ms=0),
        )

        async def job(rid: str) -> None:
            if not resume:
                store.create(specs[rid], run_id=rid)
            try:
                result = await runtime.execute(rid, recover=resume)
            except WorkerKilled:
                result = store.get(rid)
                _check(not resume and result["status"] == "crashed", f"unrecorded crash {rid}")
            records[rid] = {
                "run_id": rid,
                "seed": specs[rid].seed,
                "forced_step": next((x.step for x in specs[rid].injections), None),
                "resumed_after_reopen": resume and result["state"]["recoveries"] > 0,
                "latency_ms": round(elapsed(start), 3),
                "head_hash": result["head_hash"],
                "status": result["status"],
            }

        tasks = [asyncio.create_task(job(rid)) for rid in ids]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            await provider.aclose()
        scheduler = runtime.scheduler.snapshot()
        _check(not any(scheduler[k] for k in ("active_runs", "ready", "running")), "slots leaked")
        _check(scheduler["peak_running"] <= config.concurrency, "concurrency limit exceeded")
        _check(
            scheduler["started"] == sum(scheduler[k] for k in ("completed", "failed", "cancelled")),
            "dispatched nodes unaccounted for",
        )
        if resume:
            _check(not store.pending(), "recovery left pending runs")
        before = _disk(path, limit)
        busy, frames, copied = store.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        _check(busy == 0 and copied == frames, "incomplete WAL checkpoint")
        after = _disk(path, limit)
    return {
        "phase": "resume" if resume else "submit",
        "runs": len(ids),
        "scheduler": scheduler,
        "provider_calls": provider.calls,
        "tool_calls": runtime.tools.calls,
        "wal": {"busy": busy, "frames": frames, "checkpointed": copied},
        "before_checkpoint": before,
        "after_checkpoint": after,
        "after_close": _disk(path, limit),
    }


def _verify_run(store: EventStore, spec: RunSpec, row: Doc, counts: Counter[str]) -> Trial:
    rid = row["run_id"]
    state = store.replay(rid)
    # LIMIT -1 avoids the public event reader's default 10,000-event page.
    events = store.events(rid, limit=-1)
    _check(state["spec_hash"] == digest(spec.model_dump(mode="json")), f"wrong workload {rid}")
    _check(state["status"] == row["status"] in ("completed", "failed"), f"unfinished {rid}")
    _check(events[-1]["event_hash"] == row["head_hash"], f"changed terminal head {rid}")
    counts.update(e["kind"] for e in events)
    nodes = {s.key: s for s in spec.steps}
    outputs: dict[str, str] = {}
    receipts: dict[str, str] = {}
    window = resident = forced = 0
    for event in events:
        kind, key, data = event["kind"], event["step"], event["payload"]
        if "memory" in data:
            resident = max(resident, data["memory"]["l1_tokens"])
        if kind == "step.started":
            _check(key in nodes and all(d in outputs for d in nodes[key].deps), f"DAG order {rid}")
            window = max(window, count_tokens(data["context"]))
        elif kind in ("tool.completed", "llm.completed"):
            effect = data["effect_key"]
            _check(effect == f"{rid}:{key}:{kind.split('.')[0]}", f"wrong effect {effect}")
            _check(effect not in receipts, f"duplicate committed effect {effect}")
            receipts[effect] = data["output"]
        elif kind == "step.completed":
            _check(key in nodes and key not in outputs, f"unexpected completion {rid}/{key}")
            for phase, field in (("tool", "tool_result"), ("llm", "output")):
                _check(
                    receipts.get(f"{rid}:{key}:{phase}") == data[field],
                    f"missing or mismatched {phase} receipt {rid}/{key}",
                )
            outputs[key] = f"[{key}] {data['output']}"
        elif kind == "worker.killed" and key == row["forced_step"] and data["attempt"] == 1:
            forced += 1
    _check(max(window, resident) <= spec.budget, f"memory budget exceeded {rid}")
    if state["status"] == "completed":
        _check(outputs.keys() == nodes.keys(), f"missing steps {rid}")
        _check(forced == len(spec.injections), f"missed scheduled crash {rid}")
    # replay() checks image hashes. Also verify the actual cold pages they refer to.
    image = store.read_image(state["memory"])
    archive = {}
    for revision, page, body, tokens in store.db.execute(
        "SELECT revision, page_key, body, tokens FROM vmm_archive WHERE namespace=?", (rid,)
    ):
        _check(page.startswith("step.") and outputs.get(page[5:]) == body, f"wrong archive {rid}")
        _check(page not in archive and tokens == count_tokens(body), f"bad archive page {rid}")
        archive[page] = revision
    _check(archive == image["archive"] and len(archive) == len(outputs), f"lost archive {rid}")
    trial = trial_from_log(row["index"], state, events, row["latency_ms"])
    row.update(
        asdict(trial),
        event_count=len(events),
        memory_images=sum("memory_hash" in e["payload"] for e in events),
        completed_steps=len(outputs),
        committed_effects=len(receipts),
        max_window_tokens=window,
        max_resident_tokens=resident,
        forced_kills=forced,
        failure=None if trial.completed else events[-1]["payload"]["reason"],
    )
    return trial


def _audit(
    config: SoakConfig,
    store: EventStore,
    records: dict[str, Doc],
    batches: list[Doc],
    wall_ms: float,
) -> tuple[Doc, Doc]:
    db = store.db
    check = db.execute("PRAGMA integrity_check").fetchone()[0]
    _check(
        check == "ok" and db.execute("PRAGMA foreign_key_check").fetchone() is None, "SQLite errors"
    )
    _check({r[0] for r in db.execute("SELECT run_id FROM runs")} == records.keys(), "lost runs")
    _check(not store.pending(), "pending runs after final reopen")
    counts: Counter[str] = Counter()
    trials = []
    nodes = _steps(config.steps)
    for batch in range(config.rounds * config.batches):
        for rid, spec in _workload(config, batch, nodes).items():
            row = records[rid]
            row["index"] = len(trials)
            trials.append(_verify_run(store, spec, row, counts))
    total, first, last = db.execute(
        "SELECT COUNT(*), MIN(seq_id), MAX(seq_id) FROM events"
    ).fetchone()
    _check(first == 1 and total == last == sum(counts.values()), "event count or sequence mismatch")
    archives = db.execute("SELECT COUNT(*) FROM vmm_archive").fetchone()[0]
    _check(archives == counts["step.completed"], "unmatched archive pages")
    checkpoints = db.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
    _check(checkpoints == counts["step.started"], "unmatched input checkpoints")
    images = db.execute("SELECT COUNT(*) FROM memory_images").fetchone()[0]
    _check(images == sum(r["memory_images"] for r in records.values()), "unmatched memory images")
    phases = [phase for batch in batches for phase in batch["phases"]]
    summary = summarize("kernel", trials, wall_ms)
    provider_calls = sum(p["provider_calls"] for p in phases)
    tool_calls = sum(p["tool_calls"] for p in phases)
    _check(provider_calls == summary["llm_calls"], "provider calls disagree with journal")
    _check(tool_calls == summary["tool_calls"], "tool calls disagree with journal")
    _check(summary["recoveries"] == counts["run.recovered"], "recovery count mismatch")
    failed = Counter(r["failure"] for r in records.values() if r["failure"] is not None)
    forced = sum(r["forced_kills"] for r in records.values())
    summary.update(
        failed=sum(failed.values()),
        failures_by_reason=dict(failed),
        completed_steps=counts["step.completed"],
        committed_effects=counts["tool.completed"] + counts["llm.completed"],
        forced_kills=forced,
        random_kills=counts["worker.killed"] - forced,
        retries=counts["retry.scheduled"],
    )
    audit = {
        "verified_runs": len(trials),
        "sqlite_check": check,
        "event_count": total,
        "event_kinds": dict(sorted(counts.items())),
        "archive_rows": archives,
        "checkpoint_rows": checkpoints,
        "memory_images": images,
        "provider_calls": provider_calls,
        "tool_calls": tool_calls,
        "pending_runs": len(store.pending()),
        "reopens": len(phases),  # first open excluded, final verification reopen included
        "pending_on_reopen": sum(p["runs"] for p in phases if p["phase"] == "resume"),
        "resumed_after_reopen": sum(r["resumed_after_reopen"] for r in records.values()),
        "duplicate_effects": summary["duplicate_tools"] + summary["duplicate_llm"],
        "peak_running": max(p["scheduler"]["peak_running"] for p in phases),
        "max_window_tokens": max(r["max_window_tokens"] for r in records.values()),
        "max_resident_tokens": max(r["max_resident_tokens"] for r in records.values()),
        "peak_disk_bytes": max(
            p[key]["total_bytes"]
            for p in phases
            for key in ("before_checkpoint", "after_checkpoint", "after_close")
        ),
    }
    return summary, audit


async def run_soak(config: SoakConfig) -> Doc:
    """Measure through the last batch close. Final audit and JSON generation are separate."""
    tracing = config.trace_memory and not tracemalloc.is_tracing()
    if tracing:
        tracemalloc.start()
    try:
        with tempfile.TemporaryDirectory(prefix="kernel-soak-") as temp:
            path = Path(temp) / "soak.db"
            limit = min(config.max_disk_mb * _MIB, shutil.disk_usage(temp).free - 32 * _MIB)
            if limit < _MIB:
                raise OSError("insufficient free temporary disk space")
            batches: list[Doc] = []
            records: dict[str, Doc] = {}
            steps = _steps(config.steps)
            cpu_start = time.process_time()
            start = time.perf_counter()
            for index in range(config.rounds * config.batches):
                specs = _workload(config, index, steps)
                submitted = time.perf_counter()
                phases = [
                    await _phase(config, path, limit, specs, records, submitted, resume=resume)
                    for resume in (False, True)
                ]
                batches.append(
                    {
                        "round": 1 + index // config.batches,
                        "batch": 1 + index % config.batches,
                        "run_ids": list(specs),
                        "wall_ms": round(elapsed(submitted), 3),
                        "completed": sum(records[rid]["status"] == "completed" for rid in specs),
                        "phases": phases,
                    }
                )
            wall_ms = elapsed(start)
            cpu_ms = (time.process_time() - cpu_start) * 1000
            verify_start = time.perf_counter()
            with EventStore(path) as store:
                _bound_store(store, limit)
                summary, audit = _audit(config, store, records, batches, wall_ms)
            audit.update(
                verification_ms=round(elapsed(verify_start), 3),
                disk_limit_bytes=limit,
                final_disk=_disk(path, limit),
            )
            peak_bytes = tracemalloc.get_traced_memory()[1] if tracing else None
    finally:
        if tracing:
            tracemalloc.stop()
    return {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "environment": {
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "provider": Simulator.version,
        },
        "config": config.model_dump(mode="json"),
        "measurement": {
            "latency_ms": "batch submission to terminal state, including waits and reopen",
            "throughput": "completed DAGs per wall second including reopens, excluding final audit",
            "disk": "sampled main database, WAL and SHM file sizes in bytes",
            "worker_kill": "first simulated loss per DAG pauses until reopen, later losses recover in process",
            "retries": "scheduled retries, including any cancelled before dispatch",
            "process_cpu_ms": round(cpu_ms, 3),
            "peak_traced_python_bytes_including_audit": peak_bytes,
        },
        "summary": summary,
        "audit": audit,
        "batches": batches,
        "trials": sorted(records.values(), key=lambda row: row["index"]),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend.chaos.soak",
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    for name, field in SoakConfig.model_fields.items():
        if name == "rates":
            continue
        options = {"action": "store_true"} if name == "trace_memory" else {"type": int}
        parser.add_argument(
            "--" + name.replace("_", "-"), default=field.default, help=field.description, **options
        )
    for name, value in DEFAULT_RATES.model_dump().items():
        parser.add_argument(
            "--" + name.replace("_", "-"), default=value, type=float, help="per-attempt probability"
        )
    parser.add_argument("--output", type=Path, help="new .json file, otherwise print to stdout")
    options = vars(parser.parse_args(argv))
    output = options.pop("output")
    options["rates"] = {name: options.pop(name) for name in DEFAULT_RATES.model_dump()}
    if output and (output.suffix.lower() != ".json" or output.exists() or output.is_symlink()):
        parser.error("--output must name a new .json file")
    try:
        config = SoakConfig.model_validate(options)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        report = asyncio.run(run_soak(config))
        contents = json.dumps(report, allow_nan=False, indent=2)
        if output:
            output.parent.mkdir(exist_ok=True, parents=True)
            with output.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(contents + "\n")
        else:
            print(contents)
    except (OSError, sqlite3.Error, IntegrityError, ValueError) as exc:
        parser.exit(1, f"Soak failed (disk limit {config.max_disk_mb} MiB): {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
