"""Run the local paired benchmark with python -m backend.chaos.run_stress_bench."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from ..kernel.journal import Doc
from .experiment import run_experiment, without_trials
from .metrics import DEFAULT_RATES, RUNNERS, BenchConfig
from .report import render_report

ROOT = Path(__file__).resolve().parents[2]


def output_paths(directory: Path | None = None) -> tuple[Path, Path, Path]:
    defaults = (
        ROOT / "backend/chaos/results.json",
        ROOT / "frontend/src/data/benchmark.json",
        ROOT / "docs/CHAOS_BENCHMARK_REPORT.md",
    )
    if directory is None:
        return defaults
    return tuple(directory / path.name for path in defaults)


def write_results(report: Doc, directory: Path | None = None) -> tuple[Path, Path, Path]:
    """Stage all three documents, then replace each atomically on its own filesystem."""
    paths = output_paths(directory)
    markdown = paths[2]
    previous = markdown.read_text(encoding="utf-8") if markdown.exists() else ""
    documents = (
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        json.dumps(without_trials(report), ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        render_report(report, previous=previous),
    )
    with ExitStack() as cleanup:
        staged = []
        for path, contents in zip(paths, documents, strict=True):
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=path.parent,
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                cleanup.callback(temporary.unlink, missing_ok=True)
                handle.write(contents)
            staged.append((temporary, path))
        # In particular, Windows requires closing the handle before replacement.
        for temporary, path in staged:
            temporary.replace(path)
    return paths


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.chaos.run_stress_bench",
        description="Run all three DAG runners and the VMM benchmark locally without API keys.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    defaults = BenchConfig()
    for key, help_text in {
        "tasks": "DAGs per runner",
        "concurrency": "maximum concurrent nodes per runner",
        "seed": "first workload seed",
        "min_ms": "minimum simulated model delay in ms",
        "max_ms": "maximum simulated model delay in ms",
        "tool_ms": "simulated tool delay in ms",
        "attempts": "attempts per operation, including the first",
        "recoveries": "maximum worker recoveries per DAG",
        "backoff_ms": "initial exponential backoff in ms",
        "budget": "kernel context budget in tokens (independent of the VMM benchmark)",
    }.items():
        parser.add_argument(
            "--" + key.replace("_", "-"), type=int, default=getattr(defaults, key), help=help_text
        )
    faults = parser.add_argument_group("fault probabilities per eligible attempt")
    for key, default in defaults.rates.model_dump().items():
        faults.add_argument(
            "--" + key.replace("_", "-"), type=float, default=default, help="probability in [0, 1]"
        )
    parser.add_argument(
        "--output-dir", type=Path, help="put all three files together in this directory"
    )
    parser.add_argument(
        "--database",
        type=Path,
        help="retain the SQLite journal in a new file, relative to --output-dir when set",
    )
    parser.add_argument("--quiet", action="store_true", help="suppress progress and results")
    return parser


def _database_path(database: Path | None, directory: Path | None) -> Path | None:
    if database is None:
        return None
    if directory is not None:
        database = (directory / database).resolve()
        if directory.resolve() not in database.parents:
            raise ValueError("--database must be inside --output-dir")
    location = database.resolve()
    if any(location.is_relative_to(path.resolve()) for path in output_paths(directory)):
        raise ValueError("--database conflicts with a benchmark output")
    if database.exists():
        raise FileExistsError(f"--database already exists: {database}")
    return database


def _progress(key: str, completed: int, _total: int) -> None:
    if completed == 0:
        print(f"Running {RUNNERS.get(key, 'VMM')} ...", file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    options = vars(args).copy()
    directory = options.pop("output_dir")
    database = options.pop("database")
    quiet = options.pop("quiet")
    options["rates"] = {key: options.pop(key) for key in DEFAULT_RATES.model_dump()}
    try:
        config = BenchConfig.model_validate(options)
        database = _database_path(database, directory)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    try:
        report = asyncio.run(
            run_experiment(config, progress=None if quiet else _progress, database=database)
        )
        paths = write_results(report, directory)
    except (OSError, sqlite3.Error, ValidationError) as exc:
        parser.exit(1, f"Benchmark failed: {exc}\n")
    if not quiet:
        for row in report["runners"]:
            print(f"{row['label']}: {row['completed']}/{row['tasks']} completed")
        for path in paths:
            print(path)
        if database is not None:
            print(database)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
