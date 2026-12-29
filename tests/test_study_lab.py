"""The exercises use real runtime boundaries, never a learner's live database."""

from scripts import study_lab


async def test_sql_probe_is_rolled_back_before_the_worker_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv("AK_PROVIDER", "openai")
    monkeypatch.setenv("AK_DB", str(tmp_path / "user.db"))
    for broken, rows in [(True, 2), (False, 1)]:
        result = await study_lab.receipts(broken)
        assert result == {
            "journal": "wal",
            "before_reopen": "crashed",
            "receipt_rows_in_probe": rows,
            "receipts_after_rollback": 1,
            "model_calls_before": 1,
            "model_calls_on_resume": 0,
            "after_reopen": "completed",
        }
    assert not (tmp_path / "user.db").exists()


async def test_slot_lab_only_changes_the_wait_cap(monkeypatch):
    original = study_lab.measure
    configs = []

    async def shortened(config, cap):
        configs.append(config)
        return await original(config.model_copy(update={"tasks": 2, "min_ms": 0, "max_ms": 0}), cap)

    monkeypatch.setattr(study_lab, "measure", shortened)
    before, after = await study_lab.slots(True), await study_lab.slots(False)
    assert configs[0] == configs[1] and configs[0].tasks == 100
    assert before["max_parked"] == 0 and after["max_parked"] == 96
    assert before["completed"] == after["completed"] == 2
    assert before["duplicate_llm"] == after["duplicate_llm"] == 0


async def test_stale_consumer_uses_the_value_from_before_replacement():
    bad, good = await study_lab.stale(True), await study_lab.stale(False)
    assert bad["used"] == bad["published"] == "90 ms" and bad["stale"]
    assert good["used"] == good["current"] == "42 ms" and not good["stale"]


async def test_window_makes_evidence_visible_without_residency():
    bad, good = await study_lab.window(True), await study_lab.window(False)
    assert bad["recalled"] == good["recalled"] == "source"
    assert not bad["resident"] and not good["resident"]
    assert not bad["visible"] and good["visible"]
    assert bad["excerpt_tokens"] == 0 < good["excerpt_tokens"]


async def test_only_an_existing_input_checkpoint_can_repair_a_failed_parent():
    bad, good = await study_lab.fork(True), await study_lab.fork(False)
    assert bad["error"] == "no input checkpoint for report"
    assert bad["parent"] == good["parent"] == "failed"
    assert bad["parent_unchanged"] and good["parent_unchanged"]
    assert good["child"] == "completed" and good["inherited"] == 9
    assert good["rerun"] == ["mitigation", "watch", "report"]
