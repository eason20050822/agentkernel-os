"""Calibrate soft retention independently of retrieval and validate on fresh seeds.

Both arms use the same full-page index. This isolates eviction from the v1 to v2
search change. In-memory runs make the grid cheap, while the end-to-end benchmark
uses the production SQLite pager. No timing from this script is a latency claim.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict
from itertools import product

from ..kernel.vmm import VMM, RetentionWeights
from .memory_bench import _workload

# Scaling all three original coefficients by 1 / 0.7 preserves their ordering.
CONTROL = RetentionWeights(2 / 7, 1 / 7, 0, 0)
GRID = tuple(
    RetentionWeights(*values)
    for values in product((0.08, 0.25, 0.42), (0.05, 0.18, 0.40), (0, 0.12, 0.28), (0, 0.15, 0.35))
)
BUDGETS = (128, 256, 384)
TRAIN = tuple(range(23051, 23063))
HOLDOUT = tuple(range(911311, 911335))


def evaluate(weights: RetentionWeights, seeds: Iterable[int], budgets: Iterable[int]) -> dict:
    probes = resident = critical = hot_critical = correct = evictions = 0
    for seed in seeds:
        facts, trace = _workload(seed, 50)
        for budget in budgets:
            vm = VMM(budget, "importance")
            vm.retention = weights
            for fact in facts:
                vm.put(fact.key, fact.text, importance=fact.importance)
            for step, probe in enumerate(trace):
                vm.put(f"noise-{step}", probe.noise, importance=probe.weight)
                target = probe.target
                is_hot = target.answer in vm.context()
                probes += 1
                resident += is_hot
                critical += target.importance >= 0.8
                hot_critical += is_hot and target.importance >= 0.8
                pages = vm.recall(target.query)
                correct += bool(
                    pages and pages[0].key == target.key and target.answer in pages[0].text
                )
            evictions += vm.stats()["evictions"]
    return {
        "weights": asdict(weights),
        "probes": probes,
        "resident": resident,
        "critical": critical,
        "hot_critical": hot_critical,
        "correct": correct,
        "evictions": evictions,
    }


def select(reference: dict, candidates: list[dict]) -> dict:
    """Accept no loss of correct retrieval or high-priority residency."""
    eligible = (
        row
        for row in [reference, *candidates]
        if row["correct"] >= reference["correct"]
        and row["hot_critical"] >= reference["hot_critical"]
    )
    return max(eligible, key=lambda row: (row["resident"], -row["evictions"]))


def run() -> dict:
    base = evaluate(CONTROL, TRAIN, BUDGETS)
    grid = [evaluate(w, TRAIN, BUDGETS) for w in GRID]
    selected = select(base, grid)
    weights = RetentionWeights(**selected["weights"])
    validation = [
        {
            "budget": b,
            "control": evaluate(CONTROL, HOLDOUT, [b]),
            "candidate": evaluate(weights, HOLDOUT, [b]),
        }
        for b in BUDGETS
    ]
    return {
        "training_seeds": TRAIN,
        "test_seeds": HOLDOUT,
        "steps": 50,
        "budgets": BUDGETS,
        "calibration": {"controls": base, "grid_size": len(grid), "selected": selected},
        "holdout": validation,
        "grid": grid,
    }


if __name__ == "__main__":
    print(json.dumps(run(), allow_nan=False, indent=2))
