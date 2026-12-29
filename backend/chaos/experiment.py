"""Paired fault experiments, always local and independent of the user's .env."""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from ..kernel.durable import Runtime
from ..kernel.effects import RetryPolicy, elapsed
from ..kernel.journal import Doc
from ..kernel.router import Router
from ..kernel.scheduler import Scheduler
from ..kernel.store import EventStore
from ..kernel.tools import Tools
from ..models import RunSpec
from ..providers.simulator import Simulator
from ..workflows import SCENARIOS, scenario
from .metrics import RUNNERS, BenchConfig, Trial, summarize

Progress = Callable[[str, int, int], None]


def workload(config: BenchConfig) -> list[RunSpec]:
    """Three incident families × two sites, repeated with three phrasings.

    The cache warms on purpose. Site information is part of the exact context,
    while a politeness prefix may be accepted by the shingle matcher.
    """
    specs = []
    names = tuple(SCENARIOS)
    for i in range(config.tasks):
        site = "华东" if (i // len(names)) % 2 == 0 else "华南"
        spec = scenario(
            names[i % len(names)], seed=config.seed + i, budget=config.budget, inject_demo=False
        )
        # Roll out each template for a third of the queue. Interleaving all
        # variants in the first wave would seed each variant as an exact hit
        # before the experiment could observe any approximate lookup.
        variant = 3 * i // config.tasks
        steps = []
        for step in spec.steps:
            instruction = (step.prompt, "请" + step.prompt, step.prompt + "。")[variant]
            steps.append(step.model_copy(update={"prompt": instruction}))
        specs.append(
            RunSpec.model_validate(
                {
                    **spec.model_dump(),
                    "steps": steps,
                    "rates": config.rates,
                    "system": f"{spec.system}当前机房为{site}。",
                }
            )
        )
    return specs


def trial_from_log(index: int, state: Doc, events: list[Doc], latency_ms: float) -> Trial:
    row = Trial(
        index=index,
        completed=state["status"] == "completed",
        latency_ms=round(latency_ms, 3),
        input_tokens=state["input_tokens"],
        output_tokens=state["output_tokens"],
        cost_nano=state["cost_nano"],
        baseline_nano=state["baseline_nano"],
        cache_saved_tokens=state["saved_tokens"],
        recoveries=state["recoveries"],
    )
    counts = Counter(e["kind"] for e in events)
    row.cache_hits, row.cache_lookups = counts["cache.hit"], counts["llm.started"]
    row.llm_calls = row.cache_lookups - row.cache_hits
    row.tool_calls = counts["tool.started"]
    for phase in ("tool", "llm"):
        successful = [e["step"] for e in events if e["kind"] == f"{phase}.completed"]
        duplicates = len(successful) - len(set(successful))
        if phase == "tool":
            row.duplicate_tools = duplicates
        else:
            row.duplicate_llm = duplicates
    for event in events:
        data, kind = event["payload"], event["kind"]
        if kind in ("tool.failed", "llm.failed", "worker.killed"):
            row.fault(data["reason"])
        if kind == "run.recovered":
            row.replay_tokens += data["replay_tokens"]
        if "memory" in data:
            memory = data["memory"]
            row.page_hits = memory["hits"]
            row.page_requests = row.page_hits + memory["faults"] + memory["misses"]
    return row


def benchmark_runtime(
    store: EventStore, config: BenchConfig, *, max_parked: int | None = None
) -> Runtime:
    return Runtime(
        store,
        provider=Simulator(config.min_ms, config.max_ms, config.seed),
        scheduler=Scheduler(
            config.concurrency, rate=100_000, burst=config.concurrency, max_parked=max_parked
        ),
        router=Router(cooldown=0.02),
        tools=Tools(config.tool_ms),
        retry=RetryPolicy(
            attempts=config.attempts, recoveries=config.recoveries, base_ms=config.backoff_ms
        ),
    )


async def run_kernel(
    config: BenchConfig,
    specs: list[RunSpec],
    store: EventStore,
    progress: Progress | None = None,
    *,
    max_parked: int | None = None,
) -> tuple[list[Trial], float, Doc]:
    runtime = benchmark_runtime(store, config, max_parked=max_parked)
    finished = 0
    start = time.perf_counter()

    async def job(i: int, spec: RunSpec) -> tuple[str, float]:
        nonlocal finished
        run_id = await runtime.run(spec, run_id=f"job-{i:04}")
        duration = elapsed(start)
        finished += 1
        if progress:
            progress("kernel", finished, len(specs))
        return run_id, duration

    timings = await asyncio.gather(*(job(i, doc) for i, doc in enumerate(specs)))
    wall = elapsed(start)
    # Verify every journal, after the measured interval. Keep costs for failed jobs too.
    rows = []
    for index, (run_id, duration) in enumerate(timings):
        rows.append(trial_from_log(index, store.replay(run_id), store.events(run_id), duration))
    scheduler = runtime.scheduler.snapshot()
    audit = {
        "verified_runs": len(rows),
        "event_count": store.db.execute("SELECT count(*) FROM events").fetchone()[0],
        "archive_rows": store.db.execute("SELECT count(*) FROM vmm_archive").fetchone()[0],
        "sqlite_check": store.db.execute("PRAGMA quick_check").fetchone()[0],
        "peak_running": scheduler["peak_running"],
        "max_parked": scheduler["max_parked"],
        "peak_parked": scheduler["peak_parked"],
        "slot_yields": scheduler["slot_yields"],
        "cache": runtime.cache.snapshot(),
        "provider_calls": runtime.provider.calls,
        "tool_calls": runtime.tools.calls,
    }
    if audit["provider_calls"] != sum(r.llm_calls for r in rows):
        raise RuntimeError("model counters disagree with the journal")
    if audit["tool_calls"] != sum(r.tool_calls for r in rows):
        raise RuntimeError("tool counters disagree with the journal")
    return rows, wall, audit


async def run_experiment(
    config: BenchConfig,
    *,
    progress: Progress | None = None,
    database: Path | None = None,
) -> Doc:
    """Run sequential treatments; never reuse caches or state across arms."""
    from .baselines import run_baseline
    from .memory_bench import run_memory_bench

    specs = workload(config)
    report: Doc = {
        "schema": 1,
        "version": "v2",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": config.model_dump(mode="json"),
        "steps": len(specs[0].steps),
        "runners": [],
        "trials": {},
    }
    with tempfile.TemporaryDirectory(prefix="agentkernel-") as temp:
        for key in RUNNERS:
            if progress:
                progress(key, 0, len(specs))
            if key == "kernel":
                db_path = database or Path(temp) / "experiment.db"
                if db_path.exists():
                    raise FileExistsError("choose an unused benchmark database")
                with EventStore(db_path) as store:
                    rows, wall, audit = await run_kernel(config, specs, store, progress)
                report["audit"] = audit
            else:
                start = time.perf_counter()
                rows = await run_baseline(config, specs, retries=key == "retry")
                wall = elapsed(start)
            report["runners"].append(summarize(key, rows, wall))
            report["trials"][key] = [asdict(row) for row in rows]
            if progress:
                progress(key, len(specs), len(specs))
    if progress:
        progress("memory", 0, 1)
    report["vmm"] = run_memory_bench(seed=config.seed)
    if progress:
        progress("memory", 1, 1)
    return report


def without_trials(report: Doc) -> Doc:
    """Small public summary suitable for the Pages bundle and local console."""
    return {k: v for k, v in report.items() if k != "trials"}
