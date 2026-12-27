"""Paired experiment contracts, counters and aggregate definitions."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

from pydantic import Field, model_validator

from ..models import Contract, FaultRates

RUNNERS = {"naive": "Naive-Runner", "retry": "Standard-Retry", "kernel": "AgentKernel-OS"}
DEFAULT_RATES = FaultRates(
    rate_limit=0.05, timeout=0.03, malformed_json=0.02, tool_crash=0.04, worker_kill=0.025
)


class BenchConfig(Contract):
    tasks: int = Field(default=100, ge=1, le=1000)
    concurrency: int = Field(default=24, ge=1, le=256)
    seed: int = Field(default=20261228, ge=0, le=2147480000)
    rates: FaultRates = DEFAULT_RATES
    min_ms: int = Field(default=20, ge=0, le=2000)
    max_ms: int = Field(default=50, ge=0, le=2000)
    tool_ms: int = Field(default=3, ge=0, le=100)
    attempts: int = Field(default=4, ge=1, le=10)
    recoveries: int = Field(default=4, ge=0, le=10)
    backoff_ms: int = Field(default=4, ge=0, le=500)
    budget: int = Field(default=256, ge=64, le=8192)

    @model_validator(mode="after")
    def delay_order(self) -> BenchConfig:
        if self.min_ms > self.max_ms:
            raise ValueError("min_ms must not exceed max_ms")
        return self


@dataclass
class Trial:
    """One runner and one job, including failed and restarted attempts."""

    index: int
    completed: bool = False
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_nano: int = 0
    baseline_nano: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    duplicate_llm: int = 0
    duplicate_tools: int = 0
    cache_hits: int = 0
    cache_lookups: int = 0
    cache_saved_tokens: int = 0
    recoveries: int = 0
    replay_tokens: int = 0
    page_hits: int = 0
    page_requests: int = 0
    faults: dict[str, int] = field(default_factory=dict)

    def fault(self, kind: str) -> None:
        self.faults[kind] = self.faults.get(kind, 0) + 1


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile. No observation is different from a zero duration."""
    if not values:
        return None
    return round(sorted(values)[max(0, math.ceil(p * len(values)) - 1)], 3)


def ratio(top: int | float, bottom: int | float) -> float | None:
    return round(top / bottom, 6) if bottom else None


def summarize(key: str, rows: list[Trial], wall_ms: float) -> dict:
    def total(name: str) -> int:
        return sum(getattr(row, name) for row in rows)

    faults: Counter[str] = Counter()
    for row in rows:
        faults.update(row.faults)
    latencies = [row.latency_ms for row in rows]
    succeeded = [row.latency_ms for row in rows if row.completed]
    tokens = total("input_tokens") + total("output_tokens")
    cost, baseline = total("cost_nano"), total("baseline_nano")
    replay = total("replay_tokens")
    return {
        "key": key,
        "label": RUNNERS[key],
        "tasks": len(rows),
        "completed": len(succeeded),
        "survival": ratio(len(succeeded), len(rows)),
        "latency_ms": {
            "p50": percentile(latencies, 0.50),
            "p95": percentile(latencies, 0.95),
            "success_p50": percentile(succeeded, 0.50),
            "success_p95": percentile(succeeded, 0.95),
        },
        "wall_ms": round(wall_ms, 3),
        "throughput": ratio(len(succeeded) * 1000, wall_ms),
        "tokens": tokens,
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "cost_usd": cost / 1e9,
        "baseline_usd": baseline / 1e9,
        "cost_per_success_usd": round(cost / 1e9 / len(succeeded), 9) if succeeded else None,
        "cost_saving": ratio(baseline - cost, baseline),
        "llm_calls": total("llm_calls"),
        "tool_calls": total("tool_calls"),
        "duplicate_llm": total("duplicate_llm"),
        "duplicate_tools": total("duplicate_tools"),
        "cache_hits": total("cache_hits"),
        "cache_lookups": total("cache_lookups"),
        "cache_hit_rate": ratio(total("cache_hits"), total("cache_lookups")),
        "cache_saved_tokens": total("cache_saved_tokens"),
        "recoveries": total("recoveries"),
        "replay_tokens": replay,
        "replay_saving": ratio(replay, tokens + replay) if key == "kernel" else None,
        "page_hits": total("page_hits"),
        "page_requests": total("page_requests"),
        "page_hit_rate": ratio(total("page_hits"), total("page_requests")),
        "faults": dict(sorted(faults.items())),
    }
