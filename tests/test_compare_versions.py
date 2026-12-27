"""Comparison invariants without requiring a full Git history on CI."""

from __future__ import annotations

import json
from argparse import Namespace
from io import BytesIO
from zipfile import ZipFile

import pytest

from scripts import compare_policies as policies
from scripts import compare_versions as versions


def test_git_export_only_includes_backend_sources(monkeypatch, tmp_path):
    archive = BytesIO()
    with ZipFile(archive, "w") as stream:
        stream.writestr("backend/__init__.py", "")
        stream.writestr("backend/kernel/schema.sql", "-- fixture")
        stream.writestr("backend/chaos/results.json", "{}")

    def read(*args):
        if args[0] == "rev-parse":
            assert args[-2:] == ("--end-of-options", "v1.0.0^{commit}")
            return b"deadbeef\n"
        assert args == ("archive", "--format=zip", "deadbeef", "--", "backend")
        return archive.getvalue()

    monkeypatch.setattr(versions, "_git", read)
    assert versions.extract("v1.0.0", tmp_path) == "deadbeef"
    assert (tmp_path / "backend/__init__.py").is_file()
    assert (tmp_path / "backend/kernel/schema.sql").is_file()
    assert not (tmp_path / "backend/chaos/results.json").exists()


def test_summarize_uses_paired_deltas_not_ratio_of_medians(monkeypatch):
    monkeypatch.setattr(versions, "observations", lambda x: x)
    pairs = [
        {
            "baseline": {"p95": a, "cost": 0, "none": None},
            "candidate": {"p95": b, "cost": 0, "none": 1},
        }
        for a, b in [(1, 10), (100, 40), (90, 45)]
    ]
    result = versions.summarize(pairs)
    assert result["p95"]["baseline"] == 90 and result["p95"]["candidate"] == 40
    assert result["p95"]["median_delta_pct"] == -50
    assert result["p95"]["lower"] == 2 and result["p95"]["higher"] == 1
    assert result["cost"]["relative_n"] == 0 and result["cost"]["median_delta_pct"] is None
    assert result["none"]["paired_n"] == 0 and result["none"]["median_delta"] is None


@pytest.mark.parametrize("different", [False, True])
def test_order_alternates_and_workload_mismatch_rejects_the_pair(monkeypatch, tmp_path, different):
    order = []

    def measure(source, config, path):
        order.append((source.name, config["seed"]))
        return {
            "config": config,
            "workload_sha256": source.name if different else "same",
            "cost_usd": 0.5,
            "survival": 1,
            "success_p95": 100,
        }

    monkeypatch.setattr(versions, "measure", measure)
    monkeypatch.setattr(versions, "extract", lambda ref, dst: ref)
    monkeypatch.setattr(
        versions,
        "observations",
        lambda x: {
            "cost_usd": x["cost_usd"],
            "survival": x["survival"],
            "success_p95": x["success_p95"],
        },
    )
    args = Namespace(
        baseline="old",
        candidate="new",
        tasks=2,
        pairs=2,
        profile="standard",
        seed=51,
        output_dir=tmp_path / "results",
    )
    if different:
        with pytest.raises(ValueError, match="different inputs"):
            versions.compare(args)
        assert not (args.output_dir / "paired.json").exists()
    else:
        data = versions.compare(args)
        assert order == [
            ("baseline", 51),
            ("candidate", 51),
            ("candidate", 1060),
            ("baseline", 1060),
        ]
        assert data["pairs_planned"] == len(data["pairs"]) == 2
        assert json.loads((args.output_dir / "paired.json").read_text(encoding="utf-8")) == data


@pytest.mark.parametrize("option", [("--pairs", "0"), ("--tasks", "999"), ("--seed", "-1")])
def test_rejects_invalid_comparisons(monkeypatch, tmp_path, option):
    path = tmp_path / "run"
    monkeypatch.setattr("sys.argv", ["compare", "--output-dir", str(path), *option])
    with pytest.raises(SystemExit) as e:
        versions.main()
    assert e.value.code == 2 and not path.exists()


def test_policy_report_separates_defaults_from_threshold_sweep():
    row = dict(tp=2, tn=4, fp=1, fn=3, threshold=0.9)
    other = dict(row, threshold=1, fp=0, tn=5)
    result = policies._compact(
        "cache",
        {"calibration": [row, other], "holdout": [other, row], "selected_threshold": 1},
        0.9,
    )
    assert result["calibration_default"] == result["first_holdout_default"] == row
    assert result["calibration_choice"] == 1
    result = policies._compact(
        "route",
        {
            "calibration": [row],
            "calibration_default": row,
            "holdout": {"default": row, "selected": other},
            "selected_threshold": 1,
        },
        0.9,
    )
    assert result["first_holdout_default"] == row
