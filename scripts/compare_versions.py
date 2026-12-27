"""Compare local, trusted Git revisions on an identical fault tape.

Each arm gets a fresh Python process, cache and database. Extracting committed
backend sources avoids rewriting the user's checkout or measuring uncommitted
edits. The A/B order reverses on every pair to reduce warm-up and drift bias.
"""

from __future__ import annotations

import argparse
import json
import platform
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from statistics import median
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {
    "standard": {},
    "compute": {"min_ms": 0, "max_ms": 0, "tool_ms": 0},
    "network": {"min_ms": 120, "max_ms": 420, "tool_ms": 12},
    "burst": {"concurrency": 96},
}

# The same driver executes both commits. Compute a digest of the actual DAGs
# so that matching CLI flags cannot hide a workload change between revisions.
_DRIVER = """
import asyncio, hashlib, json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from backend.chaos.experiment import run_experiment, workload
from backend.chaos.metrics import BenchConfig

config = BenchConfig.model_validate_json(sys.argv[1])
work = [x.model_dump(mode="json") for x in workload(config)]
inputs = json.dumps(work, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
report = asyncio.run(run_experiment(config))
report["workload_sha256"] = hashlib.sha256(inputs.encode()).hexdigest()
Path(sys.argv[2]).write_text(json.dumps(report, ensure_ascii=False, allow_nan=False),
                            encoding="utf-8", newline="\\n")
"""


def _git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def extract(ref: str, dest: Path) -> str:
    revision = _git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    zipped = _git("archive", "--format=zip", revision, "--", "backend")
    with ZipFile(BytesIO(zipped)) as archive:
        for entry in archive.infolist():
            if entry.filename.endswith((".py", ".sql")):
                archive.extract(entry, dest)
    return revision


def measure(source: Path, config: dict, path: Path) -> dict:
    subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", _DRIVER, json.dumps(config), str(path)],
        cwd=source,
        check=True,
        timeout=600,
    )
    buf = path.read_bytes()
    report = json.loads(buf)
    audit = report["audit"]
    kernel = next(row for row in report["runners"] if row["key"] == "kernel")
    if (
        audit["sqlite_check"] != "ok"
        or audit["verified_runs"] != config["tasks"]
        or kernel["duplicate_llm"]
        or kernel["duplicate_tools"]
    ):
        raise ValueError(f"recovery invariant failed in {path.name}")
    return {
        "file": path.name,
        "sha256": sha256(buf).hexdigest(),
        "config": report["config"],
        "workload_sha256": report["workload_sha256"],
        "generated_at": report["generated_at"],
        "audit": audit,
        "runners": report["runners"],
        "vmm": report["vmm"],
    }


def observations(report: dict) -> dict:
    row = next(r for r in report["runners"] if r["key"] == "kernel")
    values = {
        key: row[key]
        for key in (
            "survival",
            "throughput",
            "cost_usd",
            "cost_per_success_usd",
            "cost_saving",
            "cache_hit_rate",
            "replay_saving",
            "tokens",
            "llm_calls",
            "tool_calls",
            "wall_ms",
        )
    }
    values.update(row["latency_ms"])
    for r in report["vmm"]:
        for key in ("p50_ms", "p95_ms", "recall_rate", "l1_residency_rate", "retention_rate"):
            values[r["policy"] + "_" + key] = r[key]
    return values


def summarize(pairs: list[dict]) -> dict:
    readings = [(observations(p["baseline"]), observations(p["candidate"])) for p in pairs]
    summary = {}
    for key in readings[0][0]:
        measured = [
            (a[key], b[key]) for a, b in readings if a[key] is not None and b[key] is not None
        ]
        deltas = [(b / a - 1) * 100 for a, b in measured if a]
        summary[key] = {
            "paired_n": len(measured),
            "baseline": median(a for a, _ in measured) if measured else None,
            "candidate": median(b for _, b in measured) if measured else None,
            "median_delta": median(b - a for a, b in measured) if measured else None,
            "relative_n": len(deltas),
            "median_delta_pct": median(deltas) if deltas else None,
            "range_pct": [min(deltas), max(deltas)] if deltas else None,
            "lower": sum(b < a for a, b in measured),
            "higher": sum(b > a for a, b in measured),
        }
    return summary


def compare(args: argparse.Namespace) -> dict:
    directory = args.output_dir.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    pairs = []
    with tempfile.TemporaryDirectory(prefix="ak-paired-") as folder:
        source = {side: Path(folder) / side for side in ("baseline", "candidate")}
        revisions = {s: extract(getattr(args, s), p) for s, p in source.items()}
        manifest = {
            "revisions": revisions,
            "profile": args.profile,
            "pairs_planned": args.pairs,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.system() + " " + platform.machine(),
            "pairs": pairs,
        }
        for i in range(args.pairs):
            seed = args.seed + 1009 * i
            config = {"tasks": args.tasks, "seed": seed, **PROFILES[args.profile]}
            order = list(source) if i % 2 == 0 else list(reversed(source))
            pair: dict = {"seed": seed, "order": order}
            for side in order:
                row = measure(source[side], config, directory / f"{i + 1:02}-{side}.json")
                pair[side] = row
                obs = observations(row)
                print(
                    f"{i + 1}/{args.pairs}  seed={seed}  {side}  "
                    f"P95={obs['success_p95']}ms  USD={obs['cost_usd']}  "
                    f"survival={obs['survival']}",
                    flush=True,
                )
            for field in ("config", "workload_sha256"):
                if pair["baseline"][field] != pair["candidate"][field]:
                    raise ValueError(f"pair {i + 1} has different inputs ({field})")
            pairs.append(pair)
            manifest["summary"] = summarize(pairs)
            stage = directory / "paired.tmp"
            stage.write_text(
                json.dumps(manifest, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            stage.replace(directory / "paired.json")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="v1.0.0")
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--profile", choices=PROFILES, default="standard")
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261228)
    parser.add_argument("--output-dir", type=Path, required=True, help="new output directory")
    args = parser.parse_args()
    if not 1 <= args.pairs <= 50 or not 1 <= args.tasks <= 256:
        parser.error("choose 1–50 pairs and 1–256 tasks")
    if not 0 <= args.seed <= 2147480000 - (args.pairs - 1) * 1009:
        parser.error("seed outside supported range")
    if args.output_dir.exists():
        parser.error("use a fresh output directory")
    compare(args)
    print(args.output_dir / "paired.json")


if __name__ == "__main__":
    main()
