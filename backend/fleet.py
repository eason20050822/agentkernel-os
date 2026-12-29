"""Incremental, read-only telemetry shared by the FastAPI server and static recorder."""

from __future__ import annotations

from collections import Counter, deque

from .kernel.durable import Runtime
from .kernel.journal import Doc
from .kernel.store import now_ms

MEMORY_FIELDS = (
    "budget",
    "l1_pages",
    "l1_tokens",
    "l2_pages",
    "l2_tokens",
    "l2_original_tokens",
    "l3_pages",
    "evictions",
    "swap_ins",
    "swap_outs",
    "hits",
    "misses",
    "faults",
)
ACTIVITY = {
    "run.created",
    "run.completed",
    "run.failed",
    "run.crashed",
    "run.recovered",
    "run.cancelled",
    "tool.failed",
    "llm.failed",
    "llm.completed",
    "cache.hit",
    "memory.swap_in",
    "step.completed",
}


class Fleet:
    """Fold journal deltas; a snapshot never calls a model or changes a page."""

    def __init__(self) -> None:
        self.cursor = 0
        self.usage: Counter[str] = Counter()
        self.memory: dict[str, Counter[str]] = {}
        self.totals: Counter[str] = Counter()
        self.log: deque[Doc] = deque(maxlen=60)
        self.window: deque[tuple[int, int, int]] = deque()

    def observe(self, event: Doc) -> None:
        rid, when, data = event["run_id"], event["at_ms"], event["payload"]
        kind, self.cursor = event["kind"], event["seq_id"]
        for key in ("input_tokens", "output_tokens", "cost_nano", "baseline_nano", "saved_tokens"):
            self.usage[key] += event[key]
        self.usage[kind] += 1
        if kind == "run.created":
            self.usage["planned_steps"] += data.get("step_count", 0)
        if kind == "llm.completed":
            self.usage[data["tier"]] += 1
        elif kind == "run.recovered":
            self.usage["replay_tokens"] += data["replay_tokens"]
        if "memory" in data:
            before = self.memory.get(rid, {})
            current = Counter({k: data["memory"][k] for k in MEMORY_FIELDS})
            self.totals.subtract(before)
            self.totals.update(current)
            self.memory[rid] = current
        billed = event["input_tokens"] + event["output_tokens"]
        if billed or kind == "step.completed":
            self.window.append((when, billed, int(kind == "step.completed")))
        if kind in ACTIVITY:
            self.log.append(
                {
                    "at_ms": when,
                    "seq_id": self.cursor,
                    "run_id": rid,
                    "kind": kind,
                    "step": event["step"],
                    "tier": data.get("tier"),
                    "reason": data.get("reason") if kind.endswith(("failed", "crashed")) else None,
                    "duration_ms": event["duration_ms"],
                    "tokens": billed,
                }
            )

    def sample(self, runtime: Runtime) -> Doc:
        while events := runtime.store.events(after=self.cursor, limit=512):
            for event in events:
                self.observe(event)
            if len(events) < 512:
                break
        gauge = runtime.scheduler.snapshot()
        stamp = now_ms()
        while self.window and self.window[0][0] <= stamp - 1000:
            self.window.popleft()
        usage = self.usage
        return {
            "at_ms": stamp,
            "seq": self.cursor,
            "running": gauge["running"],
            "parked": gauge["parked"],
            "ready": gauge["ready"],
            "active_runs": gauge["active_runs"],
            "bucket": round(gauge["tokens"], 3),
            "tokens_per_s": sum(tokens for _, tokens, _ in self.window),
            "steps_per_s": sum(steps for _, _, steps in self.window),
            "submitted": usage["run.created"],
            "planned_steps": usage["planned_steps"],
            "completed": usage["run.completed"],
            "failed": usage["run.failed"],
            "steps": usage["step.completed"],
            "retries": usage["retry.scheduled"],
            "recoveries": usage["run.recovered"],
            "llm_calls": usage["llm.started"],
            "cache_hits": usage["cache.hit"],
            "fast": usage["fast"],
            "strong": usage["strong"],
            "billable_tokens": usage["input_tokens"] + usage["output_tokens"],
            "saved_tokens": usage["saved_tokens"],
            "replay_tokens": usage["replay_tokens"],
            "cost_nano": usage["cost_nano"],
            "baseline_nano": usage["baseline_nano"],
            "memory": {key: self.totals[key] for key in MEMORY_FIELDS},
        }
