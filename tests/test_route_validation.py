"""Check the frozen external routing experiment independently of any target score."""

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from backend.chaos import route_validation as validation
from backend.kernel.tokens import count_tokens


def test_frozen_bilingual_corpus():
    cases = validation.CASES
    assert validation.corpus_sha256() == (
        "b303ec831b3ab8f80f9ead370ffb2c98c70fd2c422a43c3041d7816c507264f5"
    )
    assert len(cases) == len({c.id for c in cases}) == len({c.prompt for c in cases}) == 80
    assert all(
        0 < len(c.prompt) <= 4096
        and isinstance(c.depth, int)
        and c.depth >= 0
        and c.tools in (0, 1)
        for c in cases
    )
    assert Counter((c.category, c.language) for c in cases) == {
        (name, lang): 4 for name in {c.category for c in cases} for lang in ("zh", "en")
    }
    assert Counter((c.gold, c.depth >= 4) for c in cases) == {
        ("strong", False): 30,
        ("fast", True): 30,
        ("strong", True): 10,
        ("fast", False): 10,
    }


class ScriptedRouter:
    def __init__(self, overrides):
        self.overrides = overrides
        self.current = None
        self.index = 0

    def choose(self, prompt, *, depth, tools):
        assert self.current is None
        case = validation.CASES[self.index]
        assert (prompt, depth, tools) == (case.prompt, case.depth, case.tools)
        self.current = SimpleNamespace(tier=self.overrides.get(case.id, case.gold))
        return self.current

    def release(self, decision):
        assert self.current is decision
        self.current = None
        self.index += 1

    @staticmethod
    def cost(tier, input_tokens, output_tokens):
        assert output_tokens == 128
        return input_tokens + output_tokens * (2 if tier == "strong" else 1)

    @staticmethod
    def baseline_cost(input_tokens, output_tokens):
        assert output_tokens == 128
        return input_tokens + 3 * output_tokens


def test_confusion_cost_and_release_with_known_mistakes():
    router = ScriptedRouter({"copy-01": "strong", "decide-01": "fast", "plan-08": "fast"})
    report = validation.evaluate(router)
    assert router.index == 80 and router.current is None
    assert report["positive_class"] == "strong"
    assert report["confusion_matrix"] == {"tp": 38, "fn": 2, "tn": 39, "fp": 1}
    assert report["accuracy"] == 77 / 80
    assert report["strong_recall"] == 38 / 40
    assert report["by_category"]["copy"]["strong_recall"] is None
    assert report["by_category"]["plan"]["strong_recall"] == 7 / 8
    assert report["misclassified_ids"] == ["copy-01", "decide-01", "plan-08"]
    assert [r["id"] for r in report["errors"]] == report["misclassified_ids"]
    assert [r["routed_cost"] - r["gold_cost"] for r in report["errors"]] == [128, -128, -128]

    inputs = sum(count_tokens(c.prompt) for c in validation.CASES)
    cost = report["simulated_cost"]
    assert cost["input_tokens"] == inputs
    assert cost["output_tokens"] == 80 * 128
    assert cost["routed"] == inputs + (80 + 39) * 128
    assert cost["gold"] == inputs + (80 + 40) * 128
    assert cost["baseline"] == inputs + 80 * 3 * 128
    assert cost["savings_rate"] == (cost["baseline"] - cost["routed"]) / cost["baseline"]
    assert cost["fp_delta_vs_gold"] == 128
    assert cost["fn_delta_vs_gold"] == -256


def test_bad_tier_is_released_before_failure():
    router = ScriptedRouter({"copy-01": "unknown"})
    with pytest.raises(ValueError, match="copy-01"):
        validation.evaluate(router)
    assert router.current is None and router.index == 1


def test_real_router_yields_consistent_json_and_complete_breakdowns():
    report = json.loads(json.dumps(validation.evaluate(), allow_nan=False))
    matrix = report["confusion_matrix"]
    assert sum(matrix.values()) == report["samples"] == 80
    assert matrix["fp"] + matrix["fn"] == len(report["errors"])
    assert [r["id"] for r in report["errors"]] == report["misclassified_ids"]
    for field in ("by_category", "by_language", "by_depth", "by_tools"):
        groups = report[field].values()
        for cell, count in matrix.items():
            assert sum(group["confusion_matrix"][cell] for group in groups) == count
