"""Paired, seeded context-memory benchmark using the production SQLite pager.

A trial starts with incident notes. Every step adds one unrelated observation
(sometimes about the same service), then asks for one original setting. In
each ten-step block two services are hot. Every fourth request can reach back
to any note, including a report longer than the default context.

The gold is the original note ID and a unique setting value. Neither is part
of the BM25 query. A service-only match can incur a native L1 hit or fault
without answering the question. A correct full page can also exceed the
budget and never enter the working context.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from random import Random
from time import perf_counter_ns

from ..kernel.vmm import VMM
from .metrics import percentile

_POLICIES = ("fifo", "lru", "importance")
# Service, setting, unit, source priority and location of the setting.
_NOTES = (
    ("订单清算", "对账间隔", "秒", 0.94, "lead"),
    ("搜索索引", "合并阈值", "条", 0.76, "lead"),
    ("推理队列", "批次规模", "项", 0.68, "lead"),
    ("支付网关", "连接配额", "个", 0.98, "middle"),
    ("库存同步", "回溯范围", "分钟", 0.82, "middle"),
    ("日志采集", "分片容量", "兆字节", 0.71, "middle"),
    ("音频转码", "采样频率", "赫兹", 0.88, "report"),
)
_OBSERVATIONS = (
    "当班工程师已核对发布记录，灰度实例和稳定实例的版本一致。",
    "监控显示最近一小时请求量平稳，各可用区的负载接近。",
    "巡检期间未收到新的告警，值班人员已将记录归档。",
    "测试环境完成重放，抽查的请求均在预期时间内返回。",
    "故障前后的依赖拓扑一致，暂未发现下游服务发生变化。",
)
_GROUPS = ("lead", "middle_clean", "middle_contested", "report")
_STATS = (
    "hits",
    "faults",
    "misses",
    "evictions",
    "swap_ins",
    "swap_outs",
    "l2_tokens",
    "l2_original_tokens",
)
_MEASURES = ("probes", "resident", "recalled", "cold_recalled", "retained", "visible")


@dataclass(frozen=True)
class _Fact:
    key: str
    text: str
    importance: float
    query: str
    answer: str
    location: str


@dataclass(frozen=True)
class _Probe:
    noise: str
    weight: float
    target: _Fact
    group: str


def _workload(seed: int, steps: int) -> tuple[list[_Fact], list[_Probe]]:
    rng = Random(seed)
    facts = []
    values = rng.sample(range(100, 1000), len(_NOTES))
    for index, (service, setting, unit, priority, location) in enumerate(_NOTES):
        answer = f"{values[index]}{unit}"
        sentence = f"{service}的{setting}为{answer}。"
        notes = rng.sample(_OBSERVATIONS, len(_OBSERVATIONS))
        if location == "lead":
            body = sentence + notes[0]
        else:
            # Omit both the query terms and value from lead/tail summaries.
            padding = 6 if location == "report" else 1
            body = "".join(notes[:2]) * padding + sentence + "".join(notes[2:4]) * padding
        facts.append(
            _Fact(f"note-{index}", body, priority, f"{service} {setting}", answer, location)
        )

    rng.shuffle(facts)
    regular = [f for f in facts if f.location != "report"]
    # Rotate the clean middle control so it is not tied to one page priority.
    control = rng.choice([f for f in regular if f.location == "middle"])
    subjects = [f.query.split()[0] for f in regular if f != control]
    seen = set()
    trace = []
    for step in range(steps):
        if step % 10 == 0:
            hot = rng.sample(regular, 2)
        target = rng.choice(facts if step % 4 == 3 else hot)
        subject = rng.choice(subjects)
        seen.add(subject)
        noise = f"{subject}巡检记录 {step}。{rng.choice(_OBSERVATIONS)}"
        group = target.location
        if group == "middle":
            group = "middle_contested" if target.query.split()[0] in seen else "middle_clean"
        trace.append(_Probe(noise, rng.uniform(0.1, 0.6), target, group))
    return facts, trace


def _replay(
    vm: VMM, facts: list[_Fact], trace: list[_Probe], counts: Counter[str], durations: list[float]
) -> None:
    for fact in facts:
        vm.put(fact.key, fact.text, importance=fact.importance)
    for step, probe in enumerate(trace):
        vm.put(f"noise-{step}", probe.noise, importance=probe.weight)
        target = probe.target
        resident = target.answer in vm.context()
        start = perf_counter_ns()
        pages = vm.recall(target.query, k=1)
        durations.append((perf_counter_ns() - start) / 1e6)
        recalled = bool(pages and pages[0].key == target.key and target.answer in pages[0].text)
        retained = target.answer in vm.context()
        window = vm.window(target.query, pages[0] if pages else None)
        visible = target.answer in window.text
        for prefix in ("", probe.group + "_"):
            counts[prefix + "probes"] += 1
            counts[prefix + "resident"] += resident
            counts[prefix + "recalled"] += recalled
            counts[prefix + "cold_recalled"] += recalled and not resident
            counts[prefix + "retained"] += retained
            counts[prefix + "visible"] += visible

    stats = vm.stats()
    for name in _STATS:
        counts[name] += stats[name]


def run_memory_bench(
    *, seed: int = 20261228, steps: int = 50, trials: int = 10, budget: int = 256
) -> list[dict]:
    """Return one row per policy. Only the measured nearest-rank latencies vary.

    All rates are pooled over requests. Residency and retention check the gold
    value in context immediately before and after recall, respectively. Hit
    rate counts native VMM hits, including irrelevant results. For each group,
    cold_recalled counts correct top-1 results among probes - resident requests.
    A middle setting is contested once a same-service observation exists.
    Compression divides total final L2 original tokens by total summary tokens.
    """
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    for name, value in (("steps", steps), ("trials", trials), ("budget", budget)):
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")

    groups = [f"{group}_{name}" for group in _GROUPS for name in _MEASURES]
    fields = (*_MEASURES, *_STATS, *groups)
    totals = {policy: Counter(dict.fromkeys(fields, 0)) for policy in _POLICIES}
    latencies = {policy: [] for policy in _POLICIES}
    for trial in range(trials):
        facts, trace = _workload(seed + trial, steps)
        for policy in _POLICIES:
            with closing(sqlite3.connect(":memory:")) as connection:
                vm = VMM(budget, policy, connection=connection)
                _replay(vm, facts, trace, totals[policy], latencies[policy])

    rows = []
    for policy, counts in totals.items():
        probes = counts["probes"]
        original, compact = counts["l2_original_tokens"], counts["l2_tokens"]
        rows.append(
            {
                "policy": policy,
                "seed": seed,
                "steps": steps,
                "trials": trials,
                "budget": budget,
                "hit_rate": counts["hits"] / (counts["hits"] + counts["faults"] + counts["misses"]),
                "l1_residency_rate": counts["resident"] / probes,
                "recall_rate": counts["recalled"] / probes,
                "retention_rate": counts["retained"] / probes,
                "visible_rate": counts["visible"] / probes,
                "compression_ratio": original / compact if compact else 1.0,
                "compression_saving_rate": 1 - compact / original if original else 0.0,
                "p50_ms": percentile(latencies[policy], 0.50),
                "p95_ms": percentile(latencies[policy], 0.95),
                **counts,
            }
        )
    return rows
