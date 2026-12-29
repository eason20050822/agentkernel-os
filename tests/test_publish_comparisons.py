"""The public A/B dataset must include the losing samples and the raw arms."""

from __future__ import annotations

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest

from scripts import publish_comparisons as publication

STANDARD = publication.ARCHIVES / "standard.zip"


def _mutated(transform) -> bytes:
    with ZipFile(STANDARD) as archive:
        rows = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(rows["paired.json"])
    transform(manifest, rows)
    rows["paired.json"] = json.dumps(manifest).encode()
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for name, data in rows.items():
            archive.writestr(name, data)
    return output.getvalue()


def test_standard_evidence_preserves_all_seeds_and_rebuilds_the_browser_series(tmp_path):
    raw = STANDARD.read_bytes()
    manifest = publication.validate_archive(raw)
    view = publication.compact(manifest, sha256(raw).hexdigest())
    with ZipFile(STANDARD) as archive:
        for name in publication.files(8):
            (tmp_path / name).write_bytes(archive.read(name))
    (tmp_path / "unrelated.env").write_text("not part of the benchmark")
    rebuilt = publication.pack(tmp_path)
    assert publication.validate_archive(rebuilt) == manifest
    assert len(view["pairs"]) == 8 and view["key"] == "standard"
    assert [p["first"] for p in view["pairs"]] == ["baseline", "candidate"] * 4
    assert sum(p["baseline"]["completed"] for p in view["pairs"]) == 799
    assert sum(p["candidate"]["completed"] for p in view["pairs"]) == 800
    assert view["summary"]["success_p95"]["higher"] == 1
    assert view["summary"]["cost_usd"]["lower"] == 8


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda m, raw: raw.pop("02-candidate.json"), "members"),
        (lambda m, raw: m["pairs"].pop(), "incomplete manifest"),
        (lambda m, raw: m.update(profile="burst"), "different experiment inputs"),
        (lambda m, raw: m["pairs"][0]["order"].reverse(), "incorrect A/B"),
        (lambda m, raw: m["pairs"][0].update(seed=0), "reordered seed"),
        (lambda m, raw: m["summary"]["tokens"].update(lower=999), "paired summary"),
        (lambda m, raw: raw.update({"01-candidate.json": b"{}"}), "digest mismatch"),
        (lambda m, raw: m["pairs"][0]["baseline"]["audit"].update(event_count=1), "audit"),
        (lambda m, raw: m["revisions"].update(candidate="other"), "unexpected source"),
    ],
)
def test_rejects_corrupt_pair_or_missing_evidence(change, message):
    with pytest.raises(ValueError, match=message):
        publication.validate_archive(_mutated(change))


def test_a_matching_digest_is_not_enough_to_hide_a_changed_individual_trial():
    def change(manifest, raw):
        name = "01-candidate.json"
        report = json.loads(raw[name])
        report["trials"]["kernel"][0]["input_tokens"] += 1
        raw[name] = json.dumps(report).encode()
        manifest["pairs"][0]["candidate"]["sha256"] = sha256(raw[name]).hexdigest()

    with pytest.raises(ValueError, match="input_tokens|nano|tokens"):
        publication.validate_archive(_mutated(change))


def test_release_and_all_grids_rebuild_the_displayed_cost_and_latency():
    result = publication.release_summary((publication.ARCHIVES / "release.zip").read_bytes())
    assert result == json.loads(publication.TUNING.read_bytes())
    assert result["standard"]["pairs"] == result["tuning"]["pairs"] == 4
    assert result["holdout"]["pairs"] == 6
    assert result["holdout"]["duplicate_llm"] == 0
    assert result["tuning"]["cost_usd"]["median_delta_pct"] < 0
    assert result["holdout"]["cost_usd"]["median_delta_pct"] > 0
    assert result["holdout"]["success_p95"]["median_delta_pct"] < 0
