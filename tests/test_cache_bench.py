"""Corpus and scoring contracts, independent of any particular cache's hit rate."""

import json
import sys
from collections import Counter
from difflib import SequenceMatcher
from types import SimpleNamespace
from unicodedata import normalize

import pytest

from backend.chaos import cache_bench as bench


def _canonical(text: str) -> str:
    return "".join(c for c in normalize("NFKC", text).casefold() if c.isalnum())


def test_splits_share_neither_ids_nor_prompts_even_across_roles():
    probes = bench.CALIBRATION + bench.HOLDOUT
    assert len({p.id for p in probes}) == len(probes)
    assert len({frozenset((p.stored, p.query)) for p in probes}) == len(probes)
    calibration = {_canonical(s) for p in bench.CALIBRATION for s in (p.stored, p.query)}
    holdout = {_canonical(s) for p in bench.HOLDOUT for s in (p.stored, p.query)}
    assert calibration.isdisjoint(holdout)


@pytest.mark.parametrize(
    "probes", [bench.CALIBRATION, bench.HOLDOUT], ids=["calibration", "holdout"]
)
def test_both_languages_and_labels_include_hard_cases(probes):
    assert len(probes) >= 40
    balance = Counter()
    for p in probes:
        assert p.id and p.stored.strip() and p.query.strip()
        chinese = any("\u4e00" <= c <= "\u9fff" for c in p.stored)
        balance[chinese, p.reusable] += 1
        assert (p.version != bench.VERSION) == (p.category == "version")
        assert (p.scope != bench.SCOPE) == (p.category == "scope")
        if p.category in ("scope", "version"):
            assert not p.reusable
        elif p.category == "repeat":
            assert p.stored == p.query and p.reusable
        else:
            assert p.stored != p.query
        if not p.reusable and p.category == "identifier":
            assert p.stored.casefold() == p.query.casefold()
    assert len(balance) == 4 and min(balance.values()) >= 8
    positive = {p.category for p in probes if p.reusable}
    assert {"filler", "format", "courtesy", "paraphrase", "negation", "identifier"} <= positive
    negative = {p.category for p in probes if not p.reusable}
    assert {"number", "unit", "identifier", "negation", "scope", "version"} <= negative
    hard = {
        p.category
        for p in probes
        if not p.reusable
        and len(p.stored) >= 35
        and SequenceMatcher(None, p.stored, p.query).ratio() >= 0.85
    }
    assert {"location", "state", "reversal", "action"} <= hard


def test_fresh_cache_per_lookup_and_known_confusion_matrix(monkeypatch):
    probes = (
        bench.Probe("a", "same", True, "first", "first"),
        bench.Probe("b", "same", True, "second", "second"),
        bench.Probe("c", "same", True, "third", "third"),
        bench.Probe("d", "same", True, "fourth", "fourth"),
        bench.Probe("e", "other", False, "a", "b"),
        bench.Probe("f", "other", False, "c", "d"),
        bench.Probe("g", "scope", False, "x", "x", scope="new"),
        bench.Probe("h", "version", False, "y", "y", version="new"),
    )
    instances = []

    class ScriptedCache:
        def __init__(self, *, threshold):
            assert threshold == 0.8
            self.probe = probes[len(instances)]
            instances.append(self)
            self.calls = []

        def put(self, text, value, *, scope, version):
            assert (text, value) == (self.probe.stored, self.probe.id)
            assert (scope, version) == (bench.SCOPE, bench.VERSION)
            self.calls.append("put")

        def lookup(self, text, *, scope, version):
            p = self.probe
            assert (text, scope, version) == (p.query, p.scope, p.version)
            self.calls.append("lookup")
            return SimpleNamespace(value=p.id) if p.id in {"a", "b", "e"} else None

    monkeypatch.setattr(bench, "SemanticCache", ScriptedCache)
    row = bench.score(probes, 0.8)
    assert len(instances) == len(probes)
    assert all(instance.calls == ["put", "lookup"] for instance in instances)
    assert (row["tp"], row["fp"], row["tn"], row["fn"]) == (2, 1, 3, 2)
    assert (row["recall"], row["precision"], row["fpr"]) == (0.5, 2 / 3, 0.25)
    assert row["fp_ids"] == ["e"]
    assert row["fn_ids"] == ["c", "d"]
    assert row["by_category"]["other"] == {"tp": 0, "fp": 1, "tn": 1, "fn": 0}


def test_wrong_payload_cannot_count_as_success(monkeypatch):
    probe = bench.Probe("payload", "repeat", True, "same prompt", "same prompt")
    monkeypatch.setattr(
        bench.SemanticCache, "lookup", lambda *args, **kwargs: SimpleNamespace(value="other")
    )
    with pytest.raises(RuntimeError, match=probe.id):
        bench.score((probe,), 1.0)


def test_no_hits_leaves_precision_undefined_even_with_known_negatives(monkeypatch):
    probes = (bench.Probe("negative", "action", False, "Allow", "Deny"),)
    monkeypatch.setattr(bench.SemanticCache, "lookup", lambda *args, **kwargs: None)
    row = bench.score(probes, 1.0)
    assert row["recall"] is row["precision"] is None
    assert row["fpr"] == 0 and row["tn"] == 1


def test_selection_requires_zero_fp_then_maximizes_tp_then_threshold():
    rows = [
        {"threshold": 0.70, "fp": 1, "tp": 9},
        {"threshold": 0.90, "fp": 0, "tp": 6},
        {"threshold": 0.95, "fp": 0, "tp": 6},
        {"threshold": 1.00, "fp": 0, "tp": 5},
    ]
    assert bench.select_threshold(rows[:1]) is None
    assert bench.select_threshold(rows) == bench.select_threshold(rows[::-1]) == 0.95


def test_calibration_only_never_scores_holdout_and_full_run_freezes_choice(monkeypatch):
    seen = []

    def score(probes, threshold):
        seen.append(probes)
        target = 0.9 if probes is bench.CALIBRATION else 1.0
        return {"threshold": threshold, "fp": 0, "tp": int(threshold == target)}

    monkeypatch.setattr(bench, "score", score)
    partial = bench.run_cache_bench(calibration_only=True)
    assert "holdout" not in partial
    assert seen == [bench.CALIBRATION] * len(bench.THRESHOLDS)
    full = bench.run_cache_bench()
    assert partial["selected_threshold"] == full["selected_threshold"] == 0.9
    assert bench.select_threshold(full["holdout"]) == 1.0


def test_cli_reproduces_every_probe_and_category_total(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["cache_bench"])
    bench.main()
    report = json.loads(capsys.readouterr().out)
    assert report == bench.run_cache_bench()
    assert report["selected_threshold"] == bench.select_threshold(report["calibration"])
    for split, probes in (("calibration", bench.CALIBRATION), ("holdout", bench.HOLDOUT)):
        positive = {p.id for p in probes if p.reusable}
        negative = {p.id for p in probes if not p.reusable}
        assert [r["threshold"] for r in report[split]] == list(bench.THRESHOLDS)
        for row in report[split]:
            assert row["probes"] == len(probes)
            assert row["tp"] + row["fn"] == len(positive)
            assert row["tn"] + row["fp"] == len(negative)
            assert set(row["fn_ids"]) <= positive and set(row["fp_ids"]) <= negative
            assert len(set(row["fp_ids"])) == row["fp"]
            assert len(set(row["fn_ids"])) == row["fn"]
            for metric in ("tp", "fp", "tn", "fn"):
                assert row[metric] == sum(c[metric] for c in row["by_category"].values())
