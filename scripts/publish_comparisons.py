"""Audit frozen A/B evidence and derive the compact browser comparison.

    python -m scripts.publish_comparisons --record .local/wave6-standard ...
    python -m scripts.publish_comparisons

Without --record this command is read-only. Every archive contains the complete
per-task reports (including failed trials), not just medians or winning seeds.
"""

from __future__ import annotations

import argparse
import json
import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from statistics import median
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from backend.chaos.metrics import BenchConfig

from . import chaos_grid
from .compare_versions import PROFILES, ROOT, observations, summarize
from .verify_benchmark import parse_report, verify_trials

ARCHIVES = ROOT / "docs/data/paired"
PUBLIC = ROOT / "frontend/src/data/comparison.json"
SIDES = ("baseline", "candidate")
METRICS = ("success_p95", "throughput", "cost_usd", "tokens", "cache_hit_rate", "llm_calls")
VERSIONS = {
    "baseline": "9f1c37701aba96b3a52f0a959e42e1e66680031e",
    "candidate": "da31feaecaf3f8aa7cd49fe11668d0134e28f0df",
}
RELEASE = {**VERSIONS, "candidate": "431f41eb76b51f6acf8a7aa8aad3028e5e6af200"}
TUNING = PUBLIC.with_name("tuning.json")
GRID = ARCHIVES.parent / "grid"


def require(value: bool, message: str) -> None:
    if not value:
        raise ValueError(message)


def files(n: int) -> list[str]:
    require(0 < n <= 50, "invalid pair count")
    return ["paired.json", *(f"{i:02}-{side}.json" for i in range(1, n + 1) for side in SIDES)]


def pack(directory: Path) -> bytes:
    """Pack only the named evidence, with no host paths, local time or permissions."""
    manifest = parse_report((directory / "paired.json").read_bytes(), name="paired.json")
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for name in files(manifest["pairs_planned"]):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (directory / name).read_bytes(), compress_type=ZIP_DEFLATED)
    return output.getvalue()


def validate_archive(content: bytes, *, versions: dict | None = None) -> dict:
    """Validate in memory. Do not extract or execute any files from the ZIP."""
    with ZipFile(BytesIO(content)) as archive:
        require(len(archive.infolist()) <= 101, "unexpected extra files")
        require(all(i.file_size <= 2_000_000 for i in archive.infolist()), "unexpected report size")
        data = parse_report(archive.read("paired.json"), name="paired.json")
        n = data["pairs_planned"]
        require(archive.namelist() == files(n), "archive members do not match plan")
        require(n == len(data["pairs"]), "incomplete manifest")
        require(data["revisions"] == (versions or VERSIONS), "unexpected source revision")
        profile = data["profile"]
        require(profile in PROFILES, "unknown profile")
        for i, pair in enumerate(data["pairs"]):
            seed = pair["seed"]
            require(seed == 20261228 + 1009 * i, "missing or reordered seed")
            expected_order = list(reversed(SIDES)) if i % 2 else list(SIDES)
            require(pair["order"] == expected_order, "incorrect A/B order")
            config = BenchConfig(seed=seed, **PROFILES[profile]).model_dump(mode="json")
            for side, version in zip(SIDES, ("v1", "v2"), strict=True):
                row = pair[side]
                name = f"{i + 1:02}-{side}.json"
                raw = archive.read(name)
                require(row["file"] == name, f"{name}: incorrect file name")
                require(sha256(raw).hexdigest() == row["sha256"], f"{name}: digest mismatch")
                report = parse_report(raw, name=name)
                require(report["config"] == config, f"{name}: different experiment inputs")
                require(report["version"] == version, f"{name}: version mismatch")
                verify_trials(report)
                for key in ("config", "workload_sha256", "generated_at", "audit", "runners", "vmm"):
                    require(report[key] == row[key], f"{name}: inconsistent {key}")
                digest = report["workload_sha256"]
                require(bool(re.fullmatch("[a-f0-9]{64}", digest)), f"{name}: invalid workload")
                require(digest == pair["baseline"]["workload_sha256"], f"{name}: different DAG")
        require(summarize(data["pairs"]) == data["summary"], "paired summary mismatch")
        return data


def compact(data: dict, checksum: str) -> dict:
    """The console uses the same pair-level changes and medians as the report."""
    pairs = []
    for row in data["pairs"]:
        sample = {"seed": row["seed"], "first": row["order"][0]}
        for side in SIDES:
            values = observations(row[side])
            kernel = row[side]["runners"][2]
            sample[side] = {key: values[key] for key in METRICS}
            sample[side]["completed"] = kernel["completed"]
        pairs.append(sample)
    config = data["pairs"][0]["baseline"]["config"]
    return {
        "key": data["profile"],
        "sha256": checksum,
        "config": {k: config[k] for k in ("tasks", "concurrency", "min_ms", "max_ms", "tool_ms")},
        "pairs": pairs,
        "summary": {k: data["summary"][k] for k in METRICS},
    }


def derive(archives: list[bytes]) -> dict:
    profiles = {}
    for archive in archives:
        manifest = validate_archive(archive)
        profile = manifest["profile"]
        require(profile not in profiles, f"repeated profile {profile}")
        profiles[profile] = compact(manifest, sha256(archive).hexdigest())
    require(set(profiles) == set(PROFILES), "provide one archive per profile")
    return {"revisions": VERSIONS, "profiles": [profiles[k] for k in PROFILES]}


def release_summary(content: bytes, grid: Path = GRID) -> dict:
    """Recompute the fixed comparisons shown beneath the interactive benchmark."""
    release = validate_archive(content, versions=RELEASE)
    require(release["profile"] == "standard" and len(release["pairs"]) == 4, "wrong release plan")
    grids = {}
    for name, kind, count, seed in (
        ("pilot", "slots", 4, 20261229),
        ("slots", "slots", 4, 20261229),
        ("faults", "faults", 1, 20261228),
        ("holdout", "holdout", 6, 20270117),
    ):
        experiment = chaos_grid.verify(grid / name)
        require(
            experiment["options"]
            == dict(profile=kind, repeats=count, tasks=100, seed=seed, cap=96, concurrency=24),
            f"unexpected grid plan: {name}",
        )
        grids[name] = experiment

    keys = ("success_p95", "cost_usd", "llm_calls")

    def compare(left: str, right: str) -> dict:
        def collect(name: str, cap: str) -> dict:
            return {
                arm["seed"]: arm["runners"]["kernel"]
                for arm in grids[name]["arms"]
                if arm["name"] == cap
            }

        before, after = collect(left, "0"), collect(right, "96")
        require(before.keys() == after.keys(), "unpaired latency samples")
        rows = [*before.values(), *after.values()]
        require(all(r["completed"] == 100 for r in rows), "missing successes")
        return {
            "pairs": len(before),
            "cap": 96,
            "duplicate_llm": sum(r["duplicate_llm"] for r in rows),
            **{
                key: {
                    "baseline": median(v[key] for v in before.values()),
                    "candidate": median(v[key] for v in after.values()),
                    "median_delta_pct": median(
                        (after[seed][key] / before[seed][key] - 1) * 100 for seed in before
                    ),
                }
                for key in keys
            },
        }

    return {
        "revisions": RELEASE,
        "standard": {
            "pairs": len(release["pairs"]),
            **{k: release["summary"][k] for k in keys},
        },
        "tuning": compare("pilot", "slots"),
        "holdout": compare("holdout", "holdout"),
    }


def record_release(path: Path) -> None:
    content = pack(path)
    summary = release_summary(content)
    (ARCHIVES / "release.zip").write_bytes(content)
    TUNING.write_text(
        json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n"
    )


def verify() -> dict:
    archives = [(ARCHIVES / f"{profile}.zip").read_bytes() for profile in PROFILES]
    result = derive(archives)
    for profile, content in zip(result["profiles"], archives, strict=True):
        require(
            profile["sha256"] == sha256(content).hexdigest(), "archive name does not match profile"
        )
    require(parse_report(PUBLIC.read_bytes(), name=PUBLIC.name) == result, "stale comparison.json")
    tuning = release_summary((ARCHIVES / "release.zip").read_bytes())
    require(parse_report(TUNING.read_bytes(), name=TUNING.name) == tuning, "stale tuning.json")
    return result


def publish(directories: list[Path]) -> None:
    archives = [pack(path) for path in directories]
    result = derive(archives)
    ARCHIVES.mkdir(parents=True, exist_ok=True)
    lookup = {sha256(buf).hexdigest(): buf for buf in archives}
    for profile in result["profiles"]:
        (ARCHIVES / (profile["key"] + ".zip")).write_bytes(lookup[profile["sha256"]])
    PUBLIC.write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--record", nargs="+", type=Path, help="four completed compare_versions folders"
    )
    parser.add_argument("--record-release", type=Path, help="completed release comparison folder")
    args = parser.parse_args()
    if args.record:
        publish(args.record)
    if args.record_release:
        record_release(args.record_release)
    result = verify()
    for row in result["profiles"]:
        n = len(row["pairs"])
        print(
            f"Verified {row['key']}: {n} pairs, {n * 2 * row['config']['tasks'] * 3:,} task records."
        )
    print("Verified release, slot tuning, fault sweep, independent holdout and browser figures.")


if __name__ == "__main__":
    main()
