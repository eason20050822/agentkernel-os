"""Routing policy, pairing and split contracts independent of any router version."""

import json
import sys
from collections import Counter
from math import log2
from unicodedata import normalize

import pytest

from backend.chaos import route_bench as bench
from backend.kernel.router import Router
from backend.kernel.tokens import count_tokens
from backend.workflows import SCENARIOS, scenario


def _canonical(text):
    return "".join(c for c in normalize("NFKC", text).casefold() if c.isalnum())


def _entropy(text):
    fractions = (n / len(text) for n in Counter(text).values())
    return sum(-p * log2(p) for p in fractions)


def test_independent_prompts_and_no_workflow_copies():
    probes = bench.CALIBRATION + bench.HOLDOUT
    assert len({p.id for p in probes}) == len(probes)
    prompts = {_canonical(p.prompt) for p in probes}
    assert len(prompts) == len(probes)
    workflows = {_canonical(s.prompt) for name in SCENARIOS for s in scenario(name).steps}
    assert prompts.isdisjoint(workflows)


@pytest.mark.parametrize(
    "probes", [bench.CALIBRATION, bench.HOLDOUT], ids=["calibration", "holdout"]
)
def test_each_split_has_both_languages_and_difficult_cases(probes):
    assert len(probes) >= 30
    policy = {
        "fast": {"extract", "transcribe", "restate"},
        "strong": {"multi_hop", "counterfactual", "change", "plan"},
    }
    for p in probes:
        assert p.id and p.prompt.strip() == p.prompt and 0 < len(p.prompt) <= 4096
        assert p.depth >= 0 and p.tools in (0, 1)
        chinese = any("\u4e00" <= c <= "\u9fff" for c in p.prompt)
        assert p.language == ("zh" if chinese else "en")
        assert p.category in policy[p.expected]
    for tier, categories in policy.items():
        group = [p for p in probes if p.expected == tier]
        assert {p.category for p in group} == categories
        assert {p.tools for p in group} == {0, 1}
        assert len({p.depth for p in group}) >= 4
        for language in ("zh", "en"):
            subset = [p for p in group if p.language == language]
            assert len(subset) >= 7
            assert any(p.depth == 0 and len(p.prompt) < 100 for p in subset)
            assert any(p.depth >= 3 and len(p.prompt) < 100 for p in subset)
        entropy = [_entropy(p.prompt) for p in group if len(p.prompt) >= 2048]
        assert min(entropy) < 2 and max(entropy) > 6
    assert any(p.depth == 0 and p.category == "change" for p in probes)


def test_paired_costs_confusion_matrix_and_decision_lifecycle(monkeypatch):
    probes = (
        bench.Probe("a", "en", "strong", "plan", 0, 0, "Plan A"),
        bench.Probe("b", "zh", "strong", "change", 1, 1, "批准新方案吗？"),
        bench.Probe("c", "en", "strong", "plan", 3, 0, "Plan C with constraints"),
        bench.Probe("d", "zh", "fast", "extract", 4, 1, "读出编号"),
        bench.Probe("e", "en", "fast", "extract", 0, 1, "Read the last digit. " + "0" * 900),
    )
    tiers = ["strong", "fast", "strong", "strong", "fast"]
    calls, decisions, released = [], [], []

    class ControlledRouter(Router):
        def __init__(self, *, threshold):
            assert threshold == 0.65
            super().__init__(threshold=threshold, prices={"fast": (2, 3), "strong": (7, 9)})

        def choose(self, prompt, *, depth, tools):
            tier = tiers[len(calls)]
            calls.append((prompt, depth, tools))
            decision = super().choose(prompt, depth=depth, tools=tools, override=tier)
            decisions.append(decision)
            return decision

        def release(self, decision):
            released.append(decision)
            super().release(decision)

    monkeypatch.setattr(bench, "Router", ControlledRouter)
    row = bench.score(probes, 0.65)
    assert calls == [(p.prompt, p.depth, p.tools) for p in probes]
    assert len(released) == len(probes)
    assert all(d is r for d, r in zip(decisions, released, strict=True))
    assert (row["tp"], row["fn"], row["tn"], row["fp"]) == (2, 1, 1, 1)
    assert row["fn_ids"] == ["b"] and row["fp_ids"] == ["d"]
    assert row["strong_recall"] == 2 / 3 and row["under_routing_rate"] == 1 / 3
    assert row["fast_recall"] == row["over_routing_rate"] == 1 / 2
    assert row["policy_accuracy"] == 3 / 5
    assert row["by_category"]["extract"] == {"tp": 0, "fn": 0, "tn": 1, "fp": 1}
    assert row["by_language"]["zh"] == {"tp": 0, "fn": 1, "tn": 0, "fp": 1}
    inputs = [count_tokens(p.prompt) for p in probes]
    outputs = 128 * len(probes)
    assert (row["input_tokens"], row["output_tokens"]) == (sum(inputs), outputs)
    baseline = (7 * sum(inputs) + 9 * outputs) / 1_000_000
    saved = (5 * (inputs[1] + inputs[4]) + 6 * 128 * 2) / 1_000_000
    assert row["cost_usd"] == pytest.approx(baseline - saved)
    assert row["all_strong_cost_usd"] == pytest.approx(baseline)
    assert row["savings_rate"] == pytest.approx(saved / baseline)


@pytest.mark.parametrize("threshold", [None, 0.0, 0.45, 1.0])
def test_replay_matches_installed_router_without_overrides(threshold):
    router = Router() if threshold is None else Router(threshold=threshold)
    fn, fp, costs = [], [], []
    for probe in bench.CALIBRATION:
        decision = router.choose(probe.prompt, depth=probe.depth, tools=probe.tools)
        try:
            if decision.tier != probe.expected:
                (fn if probe.expected == "strong" else fp).append(probe.id)
            costs.append(router.cost(decision.tier, count_tokens(probe.prompt), 128))
        finally:
            router.release(decision)
    row = bench.score(bench.CALIBRATION, threshold)
    assert (row["fn_ids"], row["fp_ids"]) == (fn, fp)
    assert row["cost_usd"] == pytest.approx(sum(costs))


def test_release_even_if_pricing_fails(monkeypatch):
    released = []

    class BrokenPricing(Router):
        def cost(self, tier, input_tokens, output_tokens):
            raise RuntimeError("pricing unavailable")

        def release(self, decision):
            released.append(decision)
            super().release(decision)

    monkeypatch.setattr(bench, "Router", BrokenPricing)
    with pytest.raises(RuntimeError, match="pricing unavailable"):
        bench.score(bench.CALIBRATION)
    assert len(released) == 1


def test_undefined_rates_are_json_null():
    row = bench.score(())
    for key in (
        "strong_recall",
        "under_routing_rate",
        "fast_recall",
        "over_routing_rate",
        "policy_accuracy",
        "savings_rate",
    ):
        assert row[key] is None
    assert bench.select_threshold([row]) is None
    json.dumps(row, allow_nan=False)


def test_selection_obeys_recall_gate_then_correct_fast_then_recall_then_lower_threshold():
    rows = [
        {"threshold": 0.90, "strong_recall": 0.949, "tn": 20},
        {"threshold": 0.85, "strong_recall": None, "tn": 19},
        {"threshold": 0.70, "strong_recall": 0.95, "tn": 18},
        {"threshold": 0.55, "strong_recall": 1.0, "tn": 18},
        {"threshold": 0.50, "strong_recall": 1.0, "tn": 18},
        {"threshold": 0.40, "strong_recall": 1.0, "tn": 17},
    ]
    assert bench.select_threshold(rows[:2]) is None
    assert bench.select_threshold(rows[:3]) == 0.70
    assert bench.select_threshold(rows[:4]) == 0.55
    assert bench.select_threshold(rows) == bench.select_threshold(rows[::-1]) == 0.50


@pytest.mark.parametrize("eligible", [True, False])
def test_holdout_cannot_influence_selection_and_is_never_swept(monkeypatch, eligible):
    seen = []

    def score(probes, threshold=None):
        if probes is bench.HOLDOUT:
            seen.append(threshold)
            return {"threshold": threshold, "strong_recall": 0.0, "tn": 0}
        assert probes is bench.CALIBRATION
        return {
            "threshold": threshold,
            "strong_recall": 1.0 if eligible else 0.8,
            "tn": int(threshold == 0.0),
        }

    monkeypatch.setattr(bench, "score", score)
    partial = bench.run_route_bench(calibration_only=True)
    assert "holdout" not in partial and not seen
    full = bench.run_route_bench()
    holdout = full.pop("holdout")
    assert partial == full
    if eligible:
        assert seen == [None, 0.0]
        assert holdout["selected"]["threshold"] == full["selected_threshold"] == 0.0
    else:
        assert seen == [None]
        assert holdout["selected"] is full["selected_threshold"] is None


@pytest.mark.parametrize("calibration_only", [True, False])
def test_cli_replays_real_router_and_accounts_for_all_probes(monkeypatch, capsys, calibration_only):
    args = ["route_bench", "--calibration-only"] if calibration_only else ["route_bench"]
    monkeypatch.setattr(sys, "argv", args)
    bench.main()
    report = json.loads(capsys.readouterr().out)
    assert report == bench.run_route_bench(calibration_only=calibration_only)
    assert report["selected_threshold"] == bench.select_threshold(report["calibration"])
    assert [row["threshold"] for row in report["calibration"]] == [i / 20 for i in range(21)]
    assert report["calibration_default"]["threshold"] is None
    assert ("holdout" in report) != calibration_only
    splits = [(bench.CALIBRATION, [report["calibration_default"], *report["calibration"]])]
    if not calibration_only:
        splits.append((bench.HOLDOUT, [r for r in report["holdout"].values() if r is not None]))
    for probes, rows in splits:
        strong = {p.id for p in probes if p.expected == "strong"}
        fast = {p.id for p in probes if p.expected == "fast"}
        assert len({r["all_strong_cost_usd"] for r in rows}) == 1
        for row in rows:
            assert row["probes"] == len(probes)
            assert row["tp"] + row["fn"] == len(strong)
            assert row["tn"] + row["fp"] == len(fast)
            assert set(row["fn_ids"]) <= strong and set(row["fp_ids"]) <= fast
            assert len(set(row["fn_ids"])) == row["fn"]
            assert len(set(row["fp_ids"])) == row["fp"]
            for field in ("tp", "fn", "tn", "fp"):
                for group in ("by_category", "by_language"):
                    assert sum(c[field] for c in row[group].values()) == row[field]
