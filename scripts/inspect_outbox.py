"""Inspect one matched order or report slow-round sensitivity without dropping any data.

Run scripts.benchmark_outbox --check to validate the entire archive and report.
This additional diagnostic does not change the prespecified estimates or intervals.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import lzma

from backend.chaos.ledger_audit import require
from backend.chaos.outbox_bench import ARMS, COHORTS, FIRST_SEED, TASKS, cases, seeds
from backend.chaos.outbox_metrics import measure
from backend.chaos.windows import AFTER, NO_SEND
from scripts.benchmark_outbox import RAW, SUMMARY
from scripts.outbox_stats import influence


def inspect(seed: int, index: int, window: str, *, tails: bool):
    data = json.loads(SUMMARY.read_text(encoding="utf8"))
    require(hashlib.sha256(RAW.read_bytes()).hexdigest() == data["raw_sha256"], "archive drift")
    values = {key: {"v2": {}, "v3": {}} for key in COHORTS}
    selected = {}
    with lzma.open(RAW, "rt", encoding="utf8") as archive:
        for line in archive:
            row = json.loads(line)
            if "arm" not in row:
                continue
            group, arm = row["window"], row["arm"]
            if tails and arm in ("v2", "v3"):
                field = "decision_p95_us" if group == NO_SEND else "p95_us"
                values[group][arm][row["seed"]] = measure(row)[field] / 1000
            elif not tails and row["seed"] == seed and group == window:
                measure(row)
                key = cases(seed, group)[index].key
                selected[arm] = {
                    "trial": row["trials"][index],
                    **{
                        name: [r for r in rows if r["key"] == key]
                        for name, rows in row["ledger"].items()
                    },
                }
                if set(selected) == set(ARMS):
                    return selected
    require(tails, "order not found")
    result = {}
    for key, pair in values.items():
        require(pair["v2"].keys() == pair["v3"].keys() == set(seeds()), "missing pair")
        rows = {s: (v2, pair["v3"][s]) for s, v2 in pair["v2"].items()}
        metric = "decision_p95_ms" if key == NO_SEND else "p95_ms"
        result[key] = {"metric": metric, **influence(rows)}
        require(
            result[key] == {"metric": metric, **data["cohorts"][key]["sensitivity"]},
            "sensitivity diagnostics drift",
        )
        require(
            result[key]["paired_mean_ms"] == data["cohorts"][key]["paired"]["v2"][metric]["delta"],
            "paired mean drift",
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--window", choices=COHORTS, default=AFTER)
    parser.add_argument("--seed", type=int, default=FIRST_SEED)
    parser.add_argument("--order", type=int, default=0)
    parser.add_argument("--tails", action="store_true", help="inspect all paired P95 differences")
    args = parser.parse_args()
    if not 0 <= args.order < TASKS or args.seed not in seeds():
        parser.error("use a published seed and zero-based order index")
    print(
        json.dumps(
            inspect(args.seed, args.order, args.window, tails=args.tails),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
