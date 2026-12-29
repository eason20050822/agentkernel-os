"""The A43 sweeps keep failed arms, pair seeds, and never reuse a journal."""

import json
from zipfile import ZipFile

import pytest

from scripts import chaos_grid as grid


def options(profile, repeats=1):
    return dict(profile=profile, concurrency=24, seed=123, repeats=repeats, tasks=2, cap=96)


def test_counterbalanced_arms_share_task_seeds():
    rows = list(grid.plan(options("slots", 4)))
    for position in range(4):
        assert {row[-1] for row in rows[position::4]} == {0, 24, 48, 96}
        block = rows[4 * position : 4 * position + 4]
        assert {config.seed for _, _, config, _ in block} == {123 + 1009 * position}
        assert all(c.min_ms == 120 and c.max_ms == 420 for _, _, c, _ in block)
    held = list(grid.plan(options("holdout", 2)))
    assert [item[-1] for item in held] == [0, 96, 96, 0]
    with pytest.raises(ValueError):
        list(grid.plan(options("slots", 11)))


def test_fault_grid_includes_reproducible_blocked_and_post_receipt_failures():
    rows = list(grid.plan(options("faults", 2)))
    assert [x[2].seed for x in rows] == [123] * 5 + [1132] * 5
    assert rows[1][2].rates.tool_crash == 0.15
    assert rows[3][2].rates.worker_kill == 1
    assert rows[4][2].rates.rate_limit == 1
    assert all(row[3] is None for row in rows)


async def test_archive_is_recomputed_and_summary_tampering_rejected(tmp_path, monkeypatch):
    directory = tmp_path / "new-grid"
    # No real credentials are consumed even if they exist in the shell.
    monkeypatch.setenv("AK_PROVIDER", "openai")
    monkeypatch.setenv("AK_FAST_API_KEY", "not-a-real-credential")
    expected = await grid.run(directory, options("holdout"))
    assert grid.verify(directory) == expected
    assert expected["comparison"]["96"]["completed"] == 2
    assert all(a["verified_runs"] == 2 for a in expected["arms"])
    with pytest.raises(FileExistsError):
        await grid.run(directory, options("holdout"))
    summary = directory / "summary.json"
    expected["arms"][0]["events"] -= 1
    summary.write_text(json.dumps(expected), encoding="utf-8")
    with pytest.raises(ValueError, match="summary"):
        grid.verify(directory)
    with ZipFile(directory / "trials.zip", "a") as archive:
        archive.writestr("extra.json", "{}")
    with pytest.raises(ValueError, match="evidence"):
        grid.verify(directory)
