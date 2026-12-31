"""Paired round bootstrap. No assumptions of independence within a shared scheduler."""

from __future__ import annotations

import math
import random
from collections import Counter
from statistics import median

from backend.chaos.ledger_audit import require
from backend.chaos.outbox_bench import cases
from backend.chaos.outbox_metrics import common, p95
from backend.chaos.windows import ARMS

RATES = {
    "reconcile_pct": ("reconciled", "queryable_paid"),
    "risk_hold_pct": ("risk_held", "risky"),
    "hold_precision_pct": ("risk_held", "held"),
    "completion_pct": ("completed", "orders"),
}
LATENCIES = ("p95_us", "decision_p95_us", "wall_us")
COUNTS = ("duplicates", "overwrites", "held_without_debit", "old_local_receipts")


def race_orders(record: dict) -> dict:
    """For each pause point retain the lowest index, never select on outcome."""
    ledger = record["ledger"]
    result = {}
    for trial in record["trials"]:
        cut = trial["stall"]
        if cut in result:
            continue
        key = f"{trial['index']}:pay:tool"
        (order,) = (r for r in ledger["orders"] if r["key"] == key)
        (receipt,) = (e for e in trial["local"]["events"] if e["kind"] == "tool.completed")
        result[cut] = {
            "index": trial["index"],
            "cents": order["cents"],
            "debited": order["debited"],
            "latest": order["latest"],
            "accepted": receipt["receipt"],
            "attempt": receipt["attempt"],
            "worker1": trial["workers"][0],
            "operations": [
                {k: op[k] for k in ("generation", "token", "outcome", "debit_id", "code")}
                for op in ledger["operations"]
                if op["key"] == key
            ],
        }
    return result


def mean(values: list[int | float]) -> float:
    return math.fsum(values) / len(values)


def percentile_ci(values: list[float], samples: list[list[int]]) -> dict | None:
    """Percentile interval for a paired *mean* contrast; no per-order resampling."""
    if not values or any(v is None for v in values):
        return None
    if min(values) == max(values):
        point = round(values[0], 4)
        return {"delta": point, "low": point, "high": point}
    draws = sorted(math.fsum(values[i] for i in sample) / len(values) for sample in samples)
    return {
        "delta": round(mean(values), 4),
        "low": round(draws[math.ceil(0.025 * len(draws)) - 1], 4),
        "high": round(draws[math.ceil(0.975 * len(draws)) - 1], 4),
    }


def series(rows: list[dict]) -> dict[str, list]:
    columns = {
        key.replace("_us", "_ms"): [r[key] / 1000 if r[key] is not None else None for r in rows]
        for key in LATENCIES
    }
    for name, (num, denom) in RATES.items():
        columns[name] = [100 * r[num] / r[denom] if r[denom] else None for r in rows]
    for key in COUNTS:
        columns[key] = [100 * r[key] / r["orders"] for r in rows]
    return columns


def totals(rows: list[dict], columns: dict) -> dict:
    data = Counter()
    for r in rows:
        data.update({k: v for k, v in r.items() if k not in LATENCIES})
    sums = dict(data)
    for column, values in columns.items():
        if column.endswith("_ms"):
            sums[column] = round(mean(values), 4) if None not in values else None
    for name, (num, denom) in RATES.items():
        sums[name] = round(100 * data[num] / data[denom], 4) if data[denom] else None
    return sums


def round_series(rows: dict, seeds: list[int], metric: str) -> dict:
    """Columns for one 100-order replay at a time, in numeric seed order.

    P95s stay in integer microseconds. Never sort an arm by its own timing.
    The order used for the primary bootstrap remains the original tape order.
    """
    require(len(seeds) == len(set(seeds)), "duplicate round")
    order = sorted(range(len(seeds)), key=seeds.__getitem__)
    require(all(len(rows[arm]) == len(order) for arm in ARMS), "unpaired observations")
    return {
        "seeds": [seeds[i] for i in order],
        "metric": metric,
        "common": [rows["v3"][i]["common"] for i in order],
        **{
            arm: {
                "time_us": [rows[arm][i][metric] for i in order],
                "duplicates": [rows[arm][i]["duplicates"] for i in order],
                "held": [rows[arm][i]["held"] for i in order],
            }
            for arm in ARMS
        },
    }


def influence(rounds: dict[int, tuple[float, float]]) -> dict:
    """Choose the pair with the largest absolute P95 gap, then measure its leverage."""
    deltas = {seed: b - a for seed, (a, b) in rounds.items()}
    peak = max(deltas, key=lambda seed: abs(deltas[seed]))
    return {
        "paired_mean_ms": round(mean(list(deltas.values())), 4),
        "paired_median_ms": round(median(deltas.values()), 4),
        "slower_rounds": sum(value > 0 for value in deltas.values()),
        "total_rounds": len(rounds),
        "max_abs_gap_seed": peak,
        "peak_v2_ms": rounds[peak][0],
        "peak_v3_ms": rounds[peak][1],
        "mean_without_peak_ms": round(mean([v for k, v in deltas.items() if k != peak]), 4),
    }


def batch_origin_ms(record: dict) -> float | None:
    """Secondary endpoint. Add each order's own wait before ranking the finishes."""
    orders = record["trials"]
    plan = cases(record["seed"], record["window"], len(orders))
    finish = p95(
        [
            row["admit_us"] + row["elapsed_us"]
            for row, case in zip(orders, plan, strict=True)
            if common(case)
        ]
    )
    return finish / 1000 if finish is not None else None


def queue_comparison(arms: dict, samples: list[list[int]]) -> dict | None:
    """Same eligible orders, pairing and bootstrap draws as the in-service P95."""
    if any(None in arm for arm in arms.values()):
        return None
    return {
        "means": {name: round(mean(values), 4) for name, values in arms.items()},
        "paired": {
            ref: percentile_ci([b - a for a, b in zip(arms[ref], arms["v3"], strict=True)], samples)
            for ref in ("standard", "v2")
        },
    }


def aggregate(cohorts: dict, design: dict, *, batch_times: dict | None = None) -> dict:
    repeats = design["rounds"]
    rng = random.Random(design["bootstrap_seed"])
    samples = [
        [int(rng.random() * repeats) for _ in range(repeats)]
        for _ in range(design["bootstrap_resamples"])
    ]
    result = {}
    for name, arms in cohorts.items():
        require(
            set(arms) == set(ARMS) and all(len(rows) == repeats for rows in arms.values()),
            "missing paired rounds",
        )
        columns = {arm: series(rows) for arm, rows in arms.items()}
        paired = {}
        for arm in ("standard", "v2"):
            contrasts = {}
            for key, values in columns["v3"].items():
                pairs = list(zip(values, columns[arm][key], strict=True))
                if any(a is None or b is None for a, b in pairs) or (
                    key == "old_local_receipts" and arm == "standard"
                ):
                    contrasts[key] = None
                    continue
                contrasts[key] = percentile_ci([v3 - baseline for v3, baseline in pairs], samples)
            for key in ("p95_ms", "decision_p95_ms"):
                ratios = zip(columns["v3"][key], columns[arm][key], strict=True)
                contrasts[key.removesuffix("_ms") + "_change_pct"] = (
                    percentile_ci([100 * (v3 / base - 1) for v3, base in ratios], samples)
                    if contrasts[key] is not None
                    else None
                )
            paired[arm] = contrasts
        result[name] = {
            "arms": {a: totals(rows, columns[a]) for a, rows in arms.items()},
            "paired": paired,
        }
        if batch_times is not None:
            result[name]["batch_origin_ms"] = queue_comparison(batch_times[name], samples)
    return result
