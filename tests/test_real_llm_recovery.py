"""CI verifies a captured 7B run. No inference, network or substitute model in these tests."""

import json
from pathlib import Path

import pytest

from scripts.real_llm.evidence import analyze, events
from scripts.real_llm.service import engine
from scripts.real_llm.worker import STEPS
from scripts.run_real_llm_recovery import ARCHIVE, REPORT, locate, verify


@pytest.fixture
def record():
    return json.loads(ARCHIVE.read_text(encoding="utf-8"))


def test_published_report_is_reproducible_and_runs_are_isolated():
    data = verify()
    metrics = data["summary"]
    assert metrics["recovery"]["duplicate_prefix_requests"] == 0
    assert metrics["recovery"]["prefix_http_s"] > 0
    assert metrics["hold"]["independent_finished_first"] == 0
    assert metrics["lend"]["independent_finished_first"] == 2
    assert metrics["lend"]["shared_http"] == 1 and metrics["lend"]["coalesced"] == 7
    assert metrics["fork"]["inherited"] == STEPS[:3]
    assert metrics["fork"]["rerun"] == STEPS[3:]
    assert all("Authorization" not in row for row in data["proxy"])
    assert not ({"token", "api_key", "port", "keyfile"} & data["engine"].keys())


def test_published_timing_and_token_claims_match_archive(record):
    summary = record["summary"]
    recovery = summary["recovery"]
    times = [
        recovery[k]
        for k in (
            "restart_saved_s",
            "fresh_wall_s",
            "resume_wall_s",
            "prefix_http_s",
            "prefix_engine_s",
        )
    ]
    times.extend(row["end_s"] for row in summary["lend"]["timeline"])
    for path in (REPORT.parents[1] / "README.md", REPORT.with_name("INTERVIEW_PLAYBOOK.md")):
        text = path.read_text(encoding="utf8")
        start, end = (
            ("## 本机 Qwen", "## 把已有") if path.name == "README.md" else ("### Q32", "### Q33")
        )
        section = text.split(start, 1)[1].split(end, 1)[0]
        assert all(f"{time:.2f}" in section for time in times)
        assert all(str(recovery[k]) in section for k in ("prompt_tokens", "completion_tokens"))
        assert record["workers"]["kill"]["method"] in section


@pytest.mark.parametrize(
    "failure",
    [
        "repeat",
        "wrong_key",
        "missed_kill",
        "uncommitted",
        "wrong_worker",
        "changed_receipt",
        "changed_step",
        "overlap_in_chain",
        "usage",
        "warm_prompt",
        "swapped_context",
        "wrong_body",
        "tampered_output",
        "not_qwen",
        "wrong_parallelism",
        "extra_inference",
        "changed_prompt",
        "slot",
        "busy",
        "fork_source",
        "parent_mutation",
        "no_overlap",
    ],
)
def test_audit_rejects_inconsistent_evidence(record, failure):
    workers, calls, runs = record["workers"], record["proxy"], record["runs"]
    if failure == "repeat":
        calls.append(calls[0].copy())
    elif failure == "wrong_key":
        calls[3]["key"] = calls[0]["key"]
    elif failure == "missed_kill":
        workers["kill"]["exit"] = 0
    elif failure == "uncommitted":
        workers["kill"]["staged_seq"] += 1
    elif failure == "wrong_worker":
        workers["resume"]["pid"] = workers["kill"]["pid"]
    elif failure == "changed_receipt":
        workers["kill"]["receipts"][0]["hash"] = "0" * 64
    elif failure == "changed_step":
        events(runs["case"], "step.completed")[0]["output_sha256"] = "f" * 64
    elif failure == "overlap_in_chain":
        calls[0]["end_us"] = calls[1]["start_us"] + 1
    elif failure == "usage":
        calls[2]["prompt_tokens"] += 1
    elif failure == "warm_prompt":
        calls[1]["timings"]["cache_n"] = 1
    elif failure == "swapped_context":
        calls[4]["context_sha256"] = calls[3]["context_sha256"]
    elif failure == "wrong_body":
        calls[0]["request_sha256"] = calls[1]["request_sha256"]
    elif failure == "tampered_output":
        calls[0]["output"] += "!"
    elif failure == "not_qwen":
        record["engine"]["sha256"] = "0" * 64
    elif failure == "wrong_parallelism":
        flags = record["engine"]["flags"]
        flags[flags.index("--parallel") + 1] = "1"
    elif failure == "extra_inference":
        events(runs["lend-1"], "llm.completed")[0]["cached"] = False
    elif failure == "changed_prompt":
        next(r for r in calls if r["stage"] == "fork")["user"] = "different"
    elif failure == "slot":
        workers["lend"]["scheduler"]["slot_yields"] = 0
    elif failure == "busy":
        workers["lend"]["scheduler"]["running"] = 1
    elif failure == "fork_source":
        events(runs["branch"], "step.inherited")[1]["source_seq"] += 1
    elif failure == "parent_mutation":
        runs["case"]["head_hash"] = "a" * 64
    elif failure == "no_overlap":
        leader = next(r for r in calls if r["key"] == "lend-0:answer:llm")
        next(r for r in calls if r["key"] == "lend-9:answer:llm")["end_us"] = leader["end_us"]
    with pytest.raises(ValueError):
        analyze(record)


def test_recovery_matches_committed_ids_even_if_projection_is_alphabetical(record):
    parent = record["runs"]["case"]
    (recovered,) = events(parent, "run.recovered")
    recovered["completed"] = sorted(recovered["completed"])
    assert analyze(record) == record["summary"]
    recovered["completed"][0] = recovered["completed"][1]
    with pytest.raises(ValueError, match="resume point"):
        analyze(record)


def test_archive_and_markdown_cannot_drift(tmp_path, record):
    archive = tmp_path / ARCHIVE.name
    report = tmp_path / REPORT.name
    record["summary"]["recovery"]["prefix_http_s"] += 100
    archive.write_text(json.dumps(record), encoding="utf8")
    report.write_text("out of date", encoding="utf8")
    with pytest.raises(ValueError, match="measurements"):
        verify(archive, REPORT)
    with pytest.raises(ValueError, match="Markdown"):
        verify(ARCHIVE, report)


def test_wrong_model_never_starts_server(tmp_path, monkeypatch):
    invalid = tmp_path / "wrong.gguf"
    invalid.write_bytes(b"GGUF")
    monkeypatch.setenv("AK_QWEN_GGUF", str(invalid))
    assert locate(None, "AK_QWEN_GGUF", Path("missing")) == invalid
    with (
        pytest.raises(ValueError, match="SHA-256"),
        engine(tmp_path, invalid, tmp_path / "none", None),
    ):
        pytest.fail("unverified engine started")
    assert not (tmp_path / "engine.key").exists()
