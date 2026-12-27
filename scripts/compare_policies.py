"""Run exactly the same frozen probes against trusted, committed versions.

Initial candidates belong to two different calibration experiments, so each
gets its own immutable revision. The third set was written after refinement
and is never used to select a threshold.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .compare_versions import ROOT, extract

INITIAL = {
    "cache": "068fe593ba652478cd3fd209f7dfa3cc340850e2",
    "route": "db5c57c3528ea925c926275cefb7a43116eb674d",
}
FINAL = "da31feaecaf3f8aa7cd49fe11668d0134e28f0df"
_RUN = """
import inspect, json, sys
from importlib import import_module
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
module = sys.argv.pop()
namespace = vars(import_module(module))
cache = ".cache_" in module
if module.endswith("_bench"):
    cls = namespace["SemanticCache" if cache else "Router"]
    report = namespace["run_cache_bench" if cache else "run_route_bench"]()
    report["threshold"] = inspect.signature(cls).parameters["threshold"].default
else:
    report = namespace["run_validation" if cache else "evaluate"]()
print(json.dumps(report, allow_nan=False))
"""


def _run(root: Path, name: str) -> dict:
    dest = root / "backend" / "chaos" / (name + ".py")
    shutil.copyfile(ROOT / "backend" / "chaos" / dest.name, dest)
    stdout = subprocess.check_output(
        [sys.executable, "-I", "-X", "utf8", "-c", _RUN, "backend.chaos." + name],
        cwd=root,
        timeout=60,
    )
    return json.loads(stdout)


def _compact(domain: str, data: dict, threshold: float) -> dict:
    """Keep default-arm outcomes separate from counterfactual threshold sweeps."""
    if domain == "route":
        control, held = data["calibration_default"], data["holdout"]["default"]
    else:
        control = next(r for r in data["calibration"] if r["threshold"] == threshold)
        held = next(r for r in data["holdout"] if r["threshold"] == threshold)
    return {
        "default_threshold": threshold,
        "calibration_choice": data["selected_threshold"],
        "calibration_default": control,
        "first_holdout_default": held,
        "grid": [
            {k: row[k] for k in ("threshold", "tp", "tn", "fp", "fn")}
            for row in data["calibration"]
        ],
    }


def evaluate(domain: str, baseline: str, candidate: str) -> dict:
    result = {}
    with tempfile.TemporaryDirectory(prefix="ak-policy-") as temp:
        variants = {"v1": baseline, "initial": INITIAL[domain], "v2": candidate}
        for name, revision in variants.items():
            folder = Path(temp) / name
            sha = extract(revision, folder)
            data = _run(folder, domain + "_bench")
            record = {"revision": sha, **_compact(domain, data, data["threshold"])}
            if name != "initial":
                record["independent"] = _run(folder, domain + "_validation")
            result[name] = record
    if result["v1"]["independent"]["corpus_sha256"] != result["v2"]["independent"]["corpus_sha256"]:
        raise ValueError(f"{domain} validation corpus mismatch")
    result["selection"] = data["selection_rule"]
    result["limitations"] = data["limitations"]
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="v1.0.0")
    parser.add_argument("--candidate", default=FINAL)
    parser.add_argument("--output", type=Path, required=True, help="a new JSON file")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("use a new file")
    report = {
        "scope": (
            "Independent sets compare v1 and refined v2. The first holdout informed the "
            "refinement, so its v2 results describe regression coverage only."
        ),
        "cache": evaluate("cache", args.baseline, args.candidate),
        "route": evaluate("route", args.baseline, args.candidate),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(report, out, indent=2, ensure_ascii=False, allow_nan=False)
        out.write("\n")


if __name__ == "__main__":
    main()
