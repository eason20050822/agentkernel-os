import copy
from collections import Counter

import pytest

from backend.chaos.ledger_audit import verify_ledger
from backend.chaos.outbox_bench import (
    COHORTS,
    FIRST_SEED,
    QUERY_ONLY,
    REPEATS,
    cases,
    run_arm,
    schedule,
    seeds,
)
from backend.chaos.outbox_metrics import measure, p95
from backend.chaos.windows import AFTER, ARMS, BEFORE, CLEAN, NO_SEND, ZOMBIE
from scripts.outbox_stats import aggregate, batch_origin_ms, influence, percentile_ci
from scripts.verify_v2_reference import signature


def test_each_arm_order_at_each_cohort_position_twice():
    assert sorted(seeds()) == list(range(FIRST_SEED, FIRST_SEED + REPEATS))
    assert len(set(COHORTS)) == 6 and REPEATS == 72
    for cohort in COHORTS:
        counts = Counter(
            (i, arms)
            for seed in seeds()
            for i, (c, arms) in enumerate(schedule(seed))
            if c == cohort
        )
        assert len(counts) == 36 and set(counts.values()) == {2}
    assert p95(list(range(1, 101))) == 95 and p95([]) is None


def test_latency_replication_is_disjoint_and_balanced():
    from scripts.benchmark_outbox import primary_plan
    from scripts.replicate_outbox import GROUPS, plan

    original, check = primary_plan(), plan()
    start = FIRST_SEED + REPEATS
    assert sorted(check.rounds) == list(range(start, start + REPEATS))
    assert check.filename != original.filename and not original.rounds.keys() & check.rounds.keys()
    assert check.design == {**original.design, "first_seed": start, "cohorts": list(GROUPS)}
    for group in GROUPS:
        counts = Counter(
            (i, arms)
            for rows in check.rounds.values()
            for i, (name, arms) in enumerate(rows)
            if name == group
        )
        assert len(counts) == 18 and set(counts.values()) == {4}


@pytest.mark.parametrize("cohort", COHORTS)
async def test_matched_experiment_measures_real_ledger_not_success_flags(cohort):
    size = 16
    seed = FIRST_SEED + 2
    workload = cases(seed, cohort, size)
    arms = [await run_arm(seed, cohort, arm, size=size) for arm in ARMS]
    standard, v2, v3 = [measure(a, size=size) for a in arms]
    assert v3["duplicates"] == v3["overwrites"] == 0
    assert standard["duplicates"] == v2["duplicates"]
    assert all(row["orders"] == size for row in (standard, v2, v3))
    if cohort in (CLEAN, BEFORE):
        assert all(
            row["debits"] == row["completed"] == size and not row["held"]
            for row in (standard, v2, v3)
        )
    elif cohort == ZOMBIE:
        assert v2["overwrites"] == v2["old_local_receipts"] == size // 2
        assert v3["absent_fenced"] == v3["local_rejections"] == v3["remote_rejections"] == size // 2
        assert standard["downstream"] == size * 2 and v3["downstream"] == size
    elif cohort in (AFTER, QUERY_ONLY):
        counts = Counter(c.policy for c in workload)
        assert v2["duplicates"] == size - counts["idempotent"]
        assert v3["held"] == v3["risk_held"] == counts["non_idempotent"]
        assert v3["reconciled"] == v3["queryable_paid"] == counts["queryable"]
        assert v3["executions"] == size + counts["idempotent"]
        assert v3["lookups"] == counts["queryable"]
        assert v3["common"] == v2["common"] == v3["completed"]
    elif cohort == NO_SEND:
        assert v3["held_without_debit"] == v3["held"] == size
        assert v3["debits"] == v3["executions"] == v3["completed"] == 0
        assert v3["p95_us"] is None and v3["decision_p95_us"] > 0
    summary = aggregate(
        {cohort: dict(zip(ARMS, [[standard], [v2], [v3]], strict=True))},
        {"rounds": 1, "bootstrap_seed": 1, "bootstrap_resamples": 100},
    )
    pair = summary[cohort]["paired"]["v2"]
    assert pair["duplicates"]["delta"] == pytest.approx(-100 * v2["duplicates"] / size)
    assert pair["duplicates"]["delta"] == pair["duplicates"]["high"]
    if cohort == NO_SEND:
        assert pair["p95_change_pct"] is None
    else:
        relative = 100 * (v3["p95_us"] / v2["p95_us"] - 1)
        assert pair["p95_change_pct"]["delta"] == round(relative, 4)


async def test_rejects_mutated_evidence_even_if_counts_are_unchanged():
    original = await run_arm(FIRST_SEED, QUERY_ONLY, "v3", size=6)
    measure(original, size=6)
    for mutate in (
        lambda r: r["trials"][2].update(index=4),
        lambda r: r["trials"][1].update(elapsed_us=-1),
        lambda r: r["trials"][1]["marks"].reverse(),
        lambda r: r["trials"][0]["local"]["outbox"][0].update(fencing_token=0),
        lambda r: r["ledger"]["debits"][3].update(cents=1),
        lambda r: r["ledger"]["orders"][1].update(debited=0),
        lambda r: r["ledger"]["operations"][0].update(token=99),
        lambda r: r["ledger"]["operations"][0].update(code=500),
        lambda r: r["ledger"]["operations"].reverse(),
        lambda r: r["trials"][4]["local"]["events"][-1].update(seq=0),
        lambda r: r.update(model_calls=0),
    ):
        record = copy.deepcopy(original)
        mutate(record)
        with pytest.raises(ValueError):
            measure(record, size=6)


async def test_release_check_ignores_cross_order_row_numbers_but_detects_the_wrong_receipt():
    batch = await run_arm(FIRST_SEED, ZOMBIE, "v2", size=2)
    orders = verify_ledger(batch["ledger"])
    for trial in batch["trials"]:
        order = orders[f"{trial['index']}:pay:tool"]
        events = trial["local"]["events"]
        expected = signature(order, events)
        receipt = next(e for e in events if e["kind"] == "tool.completed")
        for row in order["debits"]:
            row["id"] += 100
        order["order"]["latest"] += 100
        for op in order["operations"]:
            op["debit_id"] += 100
        receipt["receipt"] += 100
        assert signature(order, events) == expected
        receipt["receipt"] = order["order"]["latest"]
        assert signature(order, events) != expected


def test_queue_endpoint_ranks_per_order_finish_instead_of_adding_two_percentiles():
    rows = [{"admit_us": 3000 * i, "elapsed_us": 3000 * (20 - i) + 100} for i in range(20)]
    batch = {"seed": FIRST_SEED, "trials": rows, "window": CLEAN}
    assert batch_origin_ms(batch) == 60.1
    assert batch_origin_ms({**batch, "window": NO_SEND}) is None
    for row, case in zip(rows, cases(FIRST_SEED, AFTER, 20), strict=True):
        if case.policy == "non_idempotent":
            row["elapsed_us"] *= 1000
    assert batch_origin_ms({**batch, "window": AFTER}) == 60.1
    assert batch_origin_ms(batch) > 60.1


def test_bootstrap_is_on_paired_contrasts_with_sign_and_units_preserved():
    draws = [[0, 0], [0, 1], [1, 0], [1, 1]]
    assert percentile_ci([-2, 1], draws) == {"delta": -0.5, "low": -2, "high": 1}
    assert percentile_ci([0, 0], draws) == {"delta": 0, "low": 0, "high": 0}
    assert percentile_ci([], draws) is None


def test_tail_diagnostic_locates_a_large_negative_gap_without_removing_it():
    pairs = {1: (1, 2), 2: (4, 6), 3: (15, 3)}
    result = influence(pairs)
    assert result["paired_mean_ms"] == -3 and result["paired_median_ms"] == 1
    assert result["slower_rounds"] == 2 and result["total_rounds"] == len(pairs)
    assert result["max_abs_gap_seed"] == 3 and result["mean_without_peak_ms"] == 1.5


def test_round_drilldown_never_pairs_by_speed():
    from scripts.outbox_stats import round_series

    def observation(t, held):
        return {"common": 3, "p95_us": t, "duplicates": 5 - held, "held": held}

    rows = {
        "standard": [observation(20, 0), observation(8, 0)],
        "v2": [observation(10, 0), observation(60, 0)],
        "v3": [observation(90, 2), observation(32, 1)],
    }
    series = round_series(rows, [22, 11], "p95_us")
    assert series["seeds"] == [11, 22]
    assert series["standard"]["time_us"] == [8, 20]
    assert series["v2"]["time_us"] == [60, 10]
    assert series["v3"]["time_us"] == [32, 90]
    assert series["v3"]["held"] == [1, 2]
    with pytest.raises(ValueError, match="duplicate round"):
        round_series(rows, [11, 11], "p95_us")


async def test_offline_rebuild_from_small_raw_archive(monkeypatch, tmp_path):
    from scripts import benchmark_outbox as bench

    async def miniature(seed, cohort, arm):
        return await run_arm(seed, cohort, arm, size=5)

    monkeypatch.setattr(bench, "run_arm", miniature)
    monkeypatch.setattr(bench, "measure", lambda row: measure(row, size=5))
    monkeypatch.setattr(bench, "TASKS", 5)
    monkeypatch.setattr(bench, "REPEATS", 1)
    monkeypatch.setattr(bench, "seeds", lambda: [FIRST_SEED])
    monkeypatch.setattr(bench, "DESIGN", {**bench.DESIGN, "rounds": 1, "tasks": 5})
    folder = tmp_path / "scratch"
    raw = await bench.collect(folder)
    with pytest.raises(FileExistsError):
        await bench.collect(folder)
    summary, report = folder / "metrics.json", folder / "report.md"
    original = bench.publish_or_check(raw, summary, report, write=True)
    assert original["tasks_total"] == 5 * 3 * 6
    for window, cohort in original["cohorts"].items():
        columns = cohort["rounds"]
        assert columns["seeds"] == [FIRST_SEED]
        for arm in ARMS:
            metrics = cohort["arms"][arm]
            key = "decision_p95_ms" if window == NO_SEND else "p95_ms"
            assert columns[arm]["time_us"][0] / 1000 == metrics[key]
            assert columns[arm]["duplicates"] == [metrics["duplicates"]]
            assert columns[arm]["held"] == [metrics["held"]]
    assert bench.publish_or_check(raw, summary, report, write=False) == original
    report.write_text("stale", encoding="utf8")
    with pytest.raises(ValueError, match="report drift"):
        bench.publish_or_check(raw, summary, report, write=False)
    summary.write_text("{}", encoding="utf8")
    with pytest.raises(ValueError, match="metrics drift"):
        bench.publish_or_check(raw, summary, report, write=False)
    from scripts.replicate_outbox import plan

    with pytest.raises(ValueError, match="study design"):
        bench.reconstruct(raw, plan())
