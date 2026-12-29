"""Run or independently verify the bounded A43 fault and slot grids.

The fault sweep measures all three runners. The latency ablation changes
only the scheduler's waiting cap and measures just the durable runner.
Each arm gets a new runtime, cache, and SQLite journal. No .env is read.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sqlite3
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from statistics import median
from zipfile import ZIP_DEFLATED, ZipFile

from backend.chaos.experiment import run_experiment, run_kernel, workload
from backend.chaos.metrics import BenchConfig, summarize
from backend.kernel.journal import digest, encode
from backend.kernel.store import EventStore
from backend.models import FaultRates

from .verify_benchmark import _audit, _runner, parse_report, verify_trials

FAULTS = {
    "clean": (0, 0, 0, 0, 0),
    "ui_high": (0.18, 0.12, 0.10, 0.15, 0.12),
    "extreme": (0.40, 0.30, 0.20, 0.50, 0.40),
    "always_kill": (0, 0, 0, 0, 1),
    "blocked": (1, 0, 0, 0, 0),
}
NAMES = ("rate_limit", "timeout", "malformed_json", "tool_crash", "worker_kill")
KEYS = (
    "completed",
    "llm_calls",
    "cost_usd",
    "tokens",
    "throughput",
    "recoveries",
    "duplicate_llm",
    "duplicate_tools",
    "cache_hit_rate",
    "cost_per_success_usd",
)


def plan(options: dict):
    """Balance the order of all four caps, or reverse A/B on successive pairs."""
    profile, width = options["profile"], options["concurrency"]
    if profile not in {"slots", "holdout", "faults"}:
        raise ValueError("unknown profile")
    if not (1 <= options["tasks"] <= 256 and 1 <= options["repeats"] <= 10):
        raise ValueError("use 1–256 tasks and 1–10 repeats")
    for i in range(options["repeats"]):
        seed = options["seed"] + 1009 * i
        base = dict(tasks=options["tasks"], seed=seed, concurrency=width)
        if profile == "faults":
            for name, values in FAULTS.items():
                rates = FaultRates(**dict(zip(NAMES, values, strict=True)))
                yield f"{i + 1:02}-{name}", name, BenchConfig(**base, rates=rates), None
        else:
            config = BenchConfig(**base, min_ms=120, max_ms=420, tool_ms=12)
            if profile == "slots":
                caps = [(0, 1, 2, 4)[(i + j) % 4] * width for j in (0, 1, 3, 2)]
            else:
                caps = [0, options["cap"]]
                if i % 2:
                    caps.reverse()
            for cap in caps:
                yield f"{i + 1:02}-cap-{cap}", str(cap), config, cap


def validate(data: dict, config: BenchConfig, cap: int | None) -> None:
    if data["config"] != config.model_dump(mode="json"):
        raise ValueError("experiment configuration drifted")
    if cap is None:
        verify_trials(data)
    else:
        if data["audit"]["max_parked"] != cap or len(data["runners"]) != 1:
            raise ValueError("unexpected waiting cap or runner")
        _runner(data["runners"][0], data["trials"]["kernel"], data["config"])
        _audit(data, data["runners"][0])
    result = data["runners"][-1]
    if result["key"] != "kernel" or result["duplicate_llm"] or result["duplicate_tools"]:
        raise ValueError("kernel replayed a committed receipt")


async def measure(config: BenchConfig, cap: int | None) -> dict:
    specs = workload(config)
    if cap is None:
        data = await run_experiment(config)
    else:
        with tempfile.TemporaryDirectory(prefix="ak-slots-") as directory:
            with EventStore(Path(directory) / "kernel.db") as db:
                rows, wall, audit = await run_kernel(config, specs, db, max_parked=cap)
        data = {
            "config": config.model_dump(mode="json"),
            "steps": len(specs[0].steps),
            "trials": {"kernel": [asdict(r) for r in rows]},
            "runners": [summarize("kernel", rows, wall)],
            "audit": audit,
        }
    data["workload_sha256"] = digest([s.model_dump(mode="json") for s in specs])
    validate(data, config, cap)
    return data


def compact(data: dict, name: str, raw: bytes) -> dict:
    rows = {}
    for row in data["runners"]:
        rows[row["key"]] = {**{k: row[k] for k in KEYS}, **row["latency_ms"]}
    audit = data["audit"]
    return {
        "name": name,
        "seed": data["config"]["seed"],
        "sha256": sha256(raw).hexdigest(),
        "runners": rows,
        "peak_running": audit["peak_running"],
        "peak_parked": audit["peak_parked"],
        "slot_yields": audit["slot_yields"],
        "coalesced_hits": audit["cache"]["coalesced_hits"],
        "verified_runs": audit["verified_runs"],
        "events": audit["event_count"],
    }


def contrasts(items: list[dict]) -> dict:
    """Compute paired relative deltas, never a ratio of two group medians."""
    seeds = {x["seed"]: x["runners"]["kernel"] for x in items if x["name"] == "0"}
    result = {}
    for name in sorted({x["name"] for x in items}, key=int):
        group = [x for x in items if x["name"] == name]
        stats = {}
        for key in ("success_p95", "llm_calls", "cost_per_success_usd", "throughput"):
            pairs = [(seeds[x["seed"]][key], x["runners"]["kernel"][key]) for x in group]
            ratios = [(b / a - 1) * 100 for a, b in pairs if a and b is not None]
            values = [b for _, b in pairs if b is not None]
            stats[key] = {
                "median": median(values) if values else None,
                "paired_n": len(ratios),
                "delta_pct": median(ratios) if ratios else None,
                "range_pct": [min(ratios), max(ratios)] if ratios else None,
                "lower": sum(r < 0 for r in ratios),
            }
        stats["completed"] = sum(x["runners"]["kernel"]["completed"] for x in group)
        result[name] = stats
    return result


def report(path: Path) -> dict:
    with ZipFile(path / "trials.zip") as archive:
        if len(archive.infolist()) > 51 or any(i.file_size > 1000000 for i in archive.infolist()):
            raise ValueError("unexpected archive size")
        meta = parse_report(archive.read("plan.json"), name="plan.json")
        options = meta["options"]
        expected = list(plan(options))
        if archive.namelist() != ["plan.json", *(f"{key}.json" for key, *_ in expected)]:
            raise ValueError("missing or reordered evidence")
        items = []
        for key, name, config, cap in expected:
            raw = archive.read(f"{key}.json")
            data = parse_report(raw, name=key)
            validate(data, config, cap)
            if data["workload_sha256"] != digest(
                [s.model_dump(mode="json") for s in workload(config)]
            ):
                raise ValueError("DAG differs from the declared seed and profile")
            items.append(compact(data, name, raw))
    return {
        **meta,
        "arms": items,
        "comparison": contrasts(items) if options["profile"] != "faults" else {},
    }


def verify(path: Path) -> dict:
    expected = report(path)
    actual = parse_report((path / "summary.json").read_bytes(), name="summary.json")
    if actual != expected:
        raise ValueError("summary does not agree with trial evidence")
    return expected


async def run(path: Path, options: dict) -> dict:
    conditions = list(plan(options))
    await asyncio.to_thread(path.mkdir, parents=True, exist_ok=False)
    meta = {
        "options": options,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "system": platform.system(),
    }
    with ZipFile(path / "trials.zip", "x", compression=ZIP_DEFLATED) as archive:
        archive.writestr("plan.json", encode(meta))
        for key, _, config, cap in conditions:
            data = await measure(config, cap)
            archive.writestr(key + ".json", encode(data))
            k = data["runners"][-1]
            print(
                key,
                config.seed,
                "completed",
                k["completed"],
                "P95",
                k["latency_ms"]["success_p95"],
                "calls",
                k["llm_calls"],
                "USD",
                k["cost_usd"],
                flush=True,
            )
    summary = report(path)
    (path / "summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    dest = parser.add_mutually_exclusive_group(required=True)
    dest.add_argument("--output-dir", type=Path)
    dest.add_argument("--verify", type=Path)
    parser.add_argument("--profile", choices=("faults", "slots", "holdout"), default="faults")
    parser.add_argument("--seed", type=int, default=20261228)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=24)
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--cap", type=int, default=96, help="positive cap for the held-out A/B")
    args = parser.parse_args()
    try:
        if args.verify:
            data = verify(args.verify)
        else:
            if not 1 <= args.cap <= 4096:
                parser.error("--cap must be between 1 and 4096")
            options = {k: v for k, v in vars(args).items() if k not in ("verify", "output_dir")}
            data = asyncio.run(run(args.output_dir, options))
        print("Verified", len(data["arms"]), "arms.")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
