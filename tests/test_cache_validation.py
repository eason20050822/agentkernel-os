"""Contracts for the frozen validation set and scorer, independent of matcher behavior."""

from collections import Counter
from unittest.mock import Mock, call, patch

from backend.chaos import cache_validation as validation


def test_frozen_bilingual_sample():
    probes = validation.PROBES
    assert validation.corpus_sha256() == (
        "3b953889032a067f98a77858f42efe6dcad72a690c2dbec44f6c655cbaeff026"
    )
    assert len({probe.id for probe in probes}) == len(probes)
    assert len({probe.source for probe in probes}) == len(probes)
    assert Counter((probe.language, probe.reusable) for probe in probes) == {
        (language, label): 32 for language in ("en", "zh") for label in (False, True)
    }


def test_partition_probes_change_one_key_only():
    for probe in validation.PROBES:
        assert (probe.source_scope != probe.query_scope) == (probe.family == "scope")
        assert (probe.source_version != probe.query_version) == (probe.family == "version")
        if probe.family in {"scope", "version"}:
            assert probe.source == probe.query
            assert not probe.reusable


def test_single_entry_protocol_and_breakdowns():
    caches = [Mock() for _ in validation.PROBES]
    for cache in caches:
        cache.lookup.return_value = None
    with patch.object(validation, "SemanticCache", side_effect=caches) as factory:
        result = validation.run_validation()
    assert factory.call_args_list == [call()] * len(caches)
    for probe, cache in zip(validation.PROBES, caches, strict=True):
        assert cache.method_calls == [
            call.put(
                probe.source, probe.id, scope=probe.source_scope, version=probe.source_version
            ),
            call.lookup(probe.query, scope=probe.query_scope, version=probe.query_version),
        ]
    for section in ("by_language", "by_family"):
        for field in ("total", "positive", "negative", "fn", "tn"):
            assert (
                sum(group[field] for group in result[section].values()) == result["overall"][field]
            )
    assert result["overall"]["fn"] == result["overall"]["positive"]
    assert result["overall"]["tn"] == result["overall"]["negative"]


def test_synthetic_confusion_matrix_and_empty_denominators():
    observations = [
        (validation.Probe(str(i), "en", "synthetic", "a", "b", label), hit)
        for i, (label, hit) in enumerate(
            [(True, True), (True, False), (False, True), (False, False), (False, False)]
        )
    ]
    assert validation.summarize(observations) == {
        "total": 5,
        "positive": 2,
        "negative": 3,
        "tp": 1,
        "fn": 1,
        "fp": 1,
        "tn": 2,
        "accuracy": 3 / 5,
        "recall": 1 / 2,
        "false_hit_rate": 1 / 3,
        "false_positive_ids": ["2"],
        "false_negative_ids": ["1"],
    }
    assert validation.summarize([])["accuracy"] is None
    assert validation.summarize(observations[:2])["false_hit_rate"] is None
    assert validation.summarize(observations[2:])["recall"] is None
