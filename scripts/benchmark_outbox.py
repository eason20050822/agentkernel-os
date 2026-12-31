"""Collect paired outbox cohorts or audit the published archive with --check.

By default this command only verifies. --collect writes to an isolated, new
directory. --publish DIR reads a finished archive and updates only v3 files.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import lzma
import platform
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from backend.chaos.ledger_audit import require
from backend.chaos.outbox_bench import (
    ARMS,
    COHORTS,
    FIRST_SEED,
    REPEATS,
    SLOTS,
    TASKS,
    run_arm,
    schedule,
    seeds,
)
from backend.chaos.outbox_metrics import measure
from backend.chaos.windows import NO_SEND, ZOMBIE, Arm
from backend.kernel.journal import encode

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "docs/data/outbox-v3.jsonl.xz"
SUMMARY = ROOT / "backend/chaos/outbox_results.json"
REPORT = ROOT / "docs/OUTBOX_BENCHMARK_REPORT.md"
DESIGN = {
    "schema": 1,
    "tasks": TASKS,
    "slots": SLOTS,
    "rounds": REPEATS,
    "first_seed": FIRST_SEED,
    "cohorts": list(COHORTS),
    "arms": list(ARMS),
    "wal": "FULL",
    "bootstrap_resamples": 10000,
    "bootstrap_seed": 1703,
}


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sources() -> dict:
    paths = [
        "backend/models.py",
        "backend/chaos/baselines.py",
        "backend/chaos/windows.py",
        "backend/chaos/ledger.py",
        "backend/chaos/outbox_bench.py",
        "backend/chaos/injector.py",
        "backend/providers/simulator.py",
        "backend/kernel/schema.sql",
        "backend/kernel/outbox.py",
        "backend/kernel/intent_log.py",
        "backend/kernel/side_effects.py",
        "backend/kernel/store.py",
        "backend/kernel/durable.py",
        "backend/kernel/journal.py",
        "backend/kernel/effects.py",
        "backend/kernel/scheduler.py",
        "backend/kernel/cache.py",
        "backend/kernel/router.py",
        "backend/kernel/vmm.py",
        "backend/kernel/tools.py",
        "backend/kernel/tokens.py",
    ]
    return {
        name: hashlib.sha256((ROOT / name).read_text(encoding="utf8").encode()).hexdigest()
        for name in paths
    }


@dataclass(frozen=True)
class StudyPlan:
    """Both collection and independent replay must follow the same fixed ordering."""

    filename: str
    design: dict
    rounds: dict[int, list[tuple[str, tuple[Arm, ...]]]]


def primary_plan() -> StudyPlan:
    return StudyPlan(RAW.name, DESIGN, {seed: schedule(seed) for seed in seeds()})


async def collect(folder: Path, plan: StudyPlan | None = None) -> Path:
    """Persist each completed cohort before checking it. Never discard a slow seed."""
    plan = plan or primary_plan()
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=False)
    partial = folder / (plan.filename + ".partial")
    header = {
        "design": plan.design,
        "started_utc": utc(),
        "host": {
            "os": platform.system(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "sources": sources(),
    }
    with lzma.open(partial, "wt", encoding="utf8", newline="\n", preset=4) as archive:
        archive.write(encode(header) + "\n")
        for number, (seed, groups) in enumerate(plan.rounds.items(), 1):
            for cohort, arms in groups:
                results = []
                for arm in arms:
                    record = await run_arm(seed, cohort, arm)
                    archive.write(encode(record) + "\n")
                    metrics = measure(record)
                    results.append(
                        f"{arm}={metrics['duplicates']}d/{metrics['held']}h/{metrics['decision_p95_us']}us"
                    )
                print(
                    f"{number}/{len(plan.rounds)} {seed} {cohort} {' '.join(results)}", flush=True
                )
        require(header["sources"] == sources(), "collection code changed mid-run")
        archive.write(encode({"finished_utc": utc()}) + "\n")
    raw = folder / plan.filename
    partial.replace(raw)
    return raw


def reconstruct(path: Path, plan: StudyPlan | None = None) -> dict:
    from scripts.outbox_stats import (
        aggregate,
        batch_origin_ms,
        influence,
        race_orders,
        round_series,
    )

    def read(stream):
        line = stream.readline(2_000_000)
        require(line.endswith(b"\n"), "truncated or oversized record")
        return json.loads(line)

    plan = plan or primary_plan()
    design, order = plan.design, list(plan.rounds)
    cohorts = design["cohorts"]
    measurements = {c: {a: [] for a in ARMS} for c in cohorts}
    batch_times = {c: {a: [] for a in ARMS} for c in cohorts}
    races: dict[int, dict] = {}
    with lzma.open(path, "rb") as archive:
        header = read(archive)
        require(header["design"] == design, "unexpected outbox study design")
        for seed, groups in plan.rounds.items():
            for cohort, arms in groups:
                for arm in arms:
                    row = read(archive)
                    require(
                        (row["seed"], row["window"], row["arm"]) == (seed, cohort, arm),
                        "missing, reordered or mismatched study pair",
                    )
                    measurements[cohort][arm].append(measure(row))
                    batch_times[cohort][arm].append(batch_origin_ms(row))
                    if cohort == ZOMBIE and arm in ("v2", "v3"):
                        races.setdefault(seed, {"seed": seed})[arm] = race_orders(row)
        footer = read(archive)
        require(not archive.read(1), "extra unpaired observations")
        require(
            datetime.fromisoformat(header["started_utc"])
            < datetime.fromisoformat(footer["finished_utc"]),
            "invalid collection interval",
        )
    result = aggregate(measurements, design, batch_times=batch_times)
    # Display the same two ordinal orders in every round. Never select by magnitude.
    if ZOMBIE in cohorts:
        result[ZOMBIE]["races"] = [races[s] for s in sorted(races)]
    # Retrospective diagnostic. No observations are removed from the primary estimates.
    for group, rows in measurements.items():
        metric = "decision_p95_us" if group == NO_SEND else "p95_us"
        result[group]["rounds"] = round_series(rows, order, metric)
        if len(order) > 1:
            result[group]["sensitivity"] = influence(
                {
                    seed: (a[metric] / 1000, b[metric] / 1000)
                    for seed, a, b in zip(order, rows["v2"], rows["v3"], strict=True)
                }
            )
    return {
        **header,
        **footer,
        "raw_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "tasks_total": design["tasks"] * len(ARMS) * len(cohorts) * len(order),
        "cohorts": result,
    }


def publish_or_check(raw: Path, summary: Path, report: Path, *, write: bool) -> dict:
    from scripts.outbox_report import render

    result = reconstruct(raw)
    require(result["sources"] == sources(), "collected source manifest differs from this checkout")
    content = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    markdown = render(result)
    if write:
        summary.write_text(content, encoding="utf8", newline="\n")
        report.write_text(markdown, encoding="utf8", newline="\n")
    require(summary.read_text(encoding="utf8") == content, "outbox metrics drift")
    require(report.read_text(encoding="utf8") == markdown, "outbox report drift")
    print(
        f"Verified {result['tasks_total']:,} trials across {REPEATS} paired rounds, "
        f"{len(COHORTS)} cohorts, {len(ARMS)} arms, all payments and 95% intervals."
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="verify the archive offline (default)")
    action.add_argument(
        "--collect", type=Path, metavar="NEW_DIR", help="collect the predeclared full design"
    )
    action.add_argument(
        "--publish", type=Path, metavar="DIR", help="publish an audited complete capture"
    )
    args = parser.parse_args()
    if args.collect:
        raw = asyncio.run(collect(args.collect))
        publish_or_check(raw, raw.with_name(SUMMARY.name), raw.with_name(REPORT.name), write=True)
    elif args.publish:
        raw = args.publish / RAW.name
        publish_or_check(raw, raw.with_name(SUMMARY.name), raw.with_name(REPORT.name), write=False)
        for src, dest in [
            (raw, RAW),
            (args.publish / SUMMARY.name, SUMMARY),
            (args.publish / REPORT.name, REPORT),
        ]:
            shutil.copyfile(src, dest)
    else:
        publish_or_check(RAW, SUMMARY, REPORT, write=False)


if __name__ == "__main__":
    main()
