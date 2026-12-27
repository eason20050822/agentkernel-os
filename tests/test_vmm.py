"""Executable contracts for the context pager and its checkpoint/archive boundary."""

import json
import sqlite3
from contextlib import closing
from random import Random

import pytest

from backend.kernel.tokens import count_tokens
from backend.kernel.vmm import VMM, Page


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def json_copy(data):
    return json.loads(json.dumps(data, allow_nan=False, sort_keys=True))


@pytest.mark.parametrize("policy", ["fifo", "lru", "importance"])
def test_pins_and_budget_are_atomic(policy):
    vm = VMM(5, policy)
    vm.put("other", "note", pinned=True)
    vm.put("system", "系统")
    vm.put("a", "go")
    vm.put("b", "ok")
    assert vm.context() == "系统\nnote\ngo\nok"
    assert vm.stats()["l1_tokens"] == vm.budget

    before = vm.dump()
    with pytest.raises(ValueError, match="pinned"):
        vm.put("system", "这一段超过预算")
    with pytest.raises(ValueError, match="pinned"):
        vm.put("fixed", "三个字", pinned=True)
    assert vm.dump() == before
    assert vm.put("other", "提示词").pinned
    assert vm.context() == "系统\n提示词"
    assert vm.stats()["pinned_pages"] == 2
    assert vm.stats()["l3_pages"] == 2
    assert vm.stats()["evictions"] == 2
    assert all(e["key"] not in {"system", "other"} for e in vm.drain_events())


@pytest.mark.parametrize("policy, victim", [("fifo", "a"), ("lru", "b"), ("importance", "b")])
def test_replacement_policy_is_switchable(policy, victim):
    vm = VMM(2)
    vm.put("a", "red", importance=1)
    vm.put("b", "tan", importance=0.2)
    assert vm.recall("RED")[0].key == "a"
    vm.policy = policy
    vm.put("c", "blue", importance=0.9)
    assert [e["key"] for e in vm.drain_events() if e["kind"] == "evict"] == [victim]
    assert vm.stats()["policy"] == policy


def test_importance_can_bypass_l1_but_explicit_recall_takes_priority():
    vm = VMM(1, "importance")
    vm.put("a", "rare", importance=1)
    vm.put("b", "bulk", importance=0)
    assert vm.context() == "rare"
    assert vm.stats()["evictions"] == 0
    assert vm.recall("bulk") == [Page("b", "bulk", 1, 0.0)]
    assert vm.context() == "bulk"
    assert vm.stats()["swap_ins"] == 1


def test_oversize_pages_return_whole_without_evicting_useful_context():
    vm = VMM(4, "fifo")
    vm.put("system", "规则")
    vm.put("working", "现在")
    text = "begin " + "short words " * 120 + "独特中段标记" + " padding" * 100 + " end"
    large = vm.put("big", text)
    stats = vm.stats()
    assert stats["l2_original_tokens"] == count_tokens(text)
    assert 0 < stats["l2_tokens"] < stats["l2_original_tokens"]
    assert stats["compression_ratio"] == large.tokens / stats["l2_tokens"]
    for term in ("BEGIN", "中段标记", "end"):
        assert vm.recall(term) == [large]
    assert vm.context() == "规则\n现在"
    stats = vm.stats()
    assert stats["faults"] == 3
    assert stats["evictions"] == stats["swap_ins"] == 0
    assert stats["swap_outs"] == 1


def test_bm25_term_frequency_length_normalization_and_chinese():
    vm = VMM(64)
    vm.put("long", "amber gray gray gray gray")
    vm.put("short", "amber")
    vm.put("repeated", "amber amber amber")
    vm.put("mixed", "GPU缓存虚拟内存")
    assert [p.key for p in vm.recall("ＡＭＢＥＲ", 5)] == ["repeated", "short", "long"]
    assert vm.recall("GPU缓存")[0].key == "mixed"
    assert vm.recall("虚拟内存")[0].key == "mixed"
    assert vm.recall("存")[0].key == "mixed"
    assert vm.recall("存在") == []  # No false positive from a shared single character.
    assert vm.recall("   ") == []
    before = vm.dump()
    assert vm.recall("amber", k=0) == []
    assert vm.dump() == before


def test_k_results_protect_the_highest_ranked_page_under_pressure():
    vm = VMM(2, "fifo")
    vm.put("hot", "红色")
    vm.put("cold", "红")
    vm.put("last", "蓝色")
    assert [p.key for p in vm.recall("红", k=8)] == ["cold", "hot"]
    assert vm.context() == "红"
    assert vm.stats()["l1_tokens"] == 1


def test_events_and_hit_rate_are_observed_not_estimated():
    vm = VMM(1, "fifo")
    vm.put("a", "red")
    vm.put("b", "tan")
    assert vm.recall("red") == [Page("a", "red", 1)]
    assert vm.recall("red")[0].text == "red"
    assert vm.recall("other") == []
    events = vm.drain_events()
    assert [(e["kind"], e["key"]) for e in events] == [
        ("evict", "a"),
        ("swap_out", "a"),
        ("fault", "a"),
        ("evict", "b"),
        ("swap_out", "b"),
        ("swap_in", "a"),
        ("hit", "a"),
        ("miss", ""),
    ]
    assert json_copy(events) == events
    assert vm.drain_events() == []
    stats = vm.stats()
    assert stats["evictions"] == stats["swap_outs"] == 2
    assert stats["faults"] == stats["swap_ins"] == stats["hits"] == stats["misses"] == 1
    assert stats["hit_rate"] == 1 / 3
    assert stats["l1_pages"] == stats["l2_pages"] == 1
    assert stats["l3_pages"] == 2


def test_sqlite_is_caller_owned_and_namespace_scoped(db):
    db.execute("BEGIN")
    first = VMM(4, connection=db, namespace="team's workspace")
    first.put("system", "秘密")
    first.put("memo", "火山")
    db.commit()

    second = VMM(4, connection=db, namespace="team's workspace")
    assert second.context() == ""
    assert second.recall("火山")[0].key == "memo"
    assert second.recall("秘密") == []
    assert VMM(connection=db, namespace="different").recall("火山") == []
    second.put("memo", "雨林")
    assert db.in_transaction
    db.rollback()
    third = VMM(connection=db, namespace="team's workspace")
    assert third.recall("雨林") == []
    assert third.recall("火山")[0].key == "memo"


@pytest.mark.parametrize("portable", [False, True])
def test_fork_excludes_rewritten_keys_and_future_pages(db, portable):
    original = VMM(2, connection=db, namespace="main")
    original.put("memo", "原始记录")
    original.put("recent", "当时")
    checkpoint = json_copy(original.dump(portable=portable))
    original.put("memo", "修改记录")
    original.put("future", "未来计划")
    fork = VMM.restore(checkpoint, connection=db, namespace="fork")
    assert fork.context() == "当时"
    assert fork.recall("原始")[0].text == "原始记录"
    assert fork.recall("修改") == fork.recall("未来") == []
    fork.put("memo", "分支专用")
    assert original.recall("分支") == []
    assert original.recall("未来")[0].key == "future"
    reopened = VMM(connection=db, namespace="fork")
    assert reopened.recall("分支")[0].key == "memo"
    assert reopened.recall("未来") == []


def test_compact_restore_is_read_only_and_checks_missing_revisions(db):
    vm = VMM(1, connection=db)
    vm.put("a", "stored outside this snapshot")
    checkpoint = json_copy(vm.dump(portable=False))
    assert "stored outside" not in json.dumps(checkpoint)
    vm.put("a", "a different value")
    vm.put("new", "later")
    changes = db.total_changes
    old = VMM.restore(checkpoint, connection=db)
    assert old.dump(portable=False) == checkpoint
    assert old.recall("outside")[0].key == "a"
    assert old.recall("different") == old.recall("later") == []
    assert db.total_changes == changes
    with pytest.raises(ValueError, match="SQLite"):
        VMM.restore(checkpoint)
    with pytest.raises(ValueError, match="revision"):
        VMM.restore({**checkpoint, "namespace": "wrong"}, connection=db)


def test_portable_checkpoint_is_detached_from_database_and_mutable_state(db):
    vm = VMM(2, "lru", connection=db)
    vm.put("a", "one")
    vm.put("b", "two")
    vm.put("c", "ten")
    vm.recall("two")
    snapshot = json_copy(vm.dump())
    clone = VMM.restore(snapshot)
    assert clone.dump() == snapshot
    assert clone.stats() == vm.stats()
    assert clone.context() == vm.context()
    assert clone.drain_events() == vm.drain_events()
    assert clone.recall("one") == vm.recall("one")
    assert clone.dump() == vm.dump()
    assert snapshot["events"] and snapshot["counts"]["faults"] == 0
    snapshot["frames"].clear()
    assert clone.context() == vm.context()


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_invalid_budgets(bad):
    with pytest.raises(ValueError):
        VMM(bad)


def test_bad_inputs_cannot_poison_resident_state():
    with pytest.raises(ValueError):
        VMM(policy="random")
    with pytest.raises(ValueError):
        VMM(namespace=" ")
    vm = VMM(2)
    vm.put("a", "green")
    before = vm.dump()
    for importance in (-1, 1.5, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            vm.put("a", "blue", importance=importance)
    with pytest.raises(ValueError):
        vm.put("", "bad key")
    with pytest.raises(ValueError):
        vm.put("bad", "bad flag", pinned=1)
    with pytest.raises(ValueError):
        vm.recall("q", 1.5)
    assert vm.dump() == before
    with pytest.raises(ValueError):
        VMM.restore({**before, "version": 99})
    with pytest.raises(ValueError):
        VMM.restore({**before, "budget": 1})
    corrupt = json_copy(before)
    corrupt["frames"][0]["page"]["tokens"] = 1
    with pytest.raises(ValueError):
        VMM.restore(corrupt)


@pytest.mark.parametrize("policy", ["fifo", "lru", "importance"])
def test_seeded_trace_stays_within_budget_and_replays_identically(db, policy):
    rng = Random(491)
    live = VMM(21, policy, connection=db)
    live.put("system", "固定原则")
    replay = VMM.restore(json_copy(live.dump()))
    for step in range(100):
        key = str(rng.randrange(15))
        if rng.random() < 0.6:
            text = f"trace{key} " + "猫 " * rng.randrange(35)
            weight = rng.random()
            live.put(key, text, importance=weight)
            replay.put(key, text, importance=weight)
        else:
            query, k = f"trace{key}", rng.randint(1, 4)
            assert live.recall(query, k) == replay.recall(query, k)
        assert live.context().startswith("固定原则")
        assert count_tokens(live.context()) == live.stats()["l1_tokens"] <= 21
        assert live.context() == replay.context()
        assert live.stats() == replay.stats()
        assert live.drain_events() == replay.drain_events()
        if step % 8 == 0:
            live = VMM.restore(json_copy(live.dump(portable=False)), connection=db)
            replay = VMM.restore(json_copy(replay.dump()))
            assert live.dump() == replay.dump()


def test_reading_portable_history_does_not_republish_old_versions(db):
    vm = VMM(1, connection=db)
    vm.put("a", "earlier")
    snapshot = vm.dump()
    vm.put("a", "latest")
    changes = db.total_changes
    for _ in range(3):
        past = VMM.restore(snapshot, connection=db)
        assert past.recall("earlier")[0].text == "earlier"
    assert db.total_changes == changes
    fresh = VMM(connection=db)
    assert fresh.recall("earlier") == []
    assert fresh.recall("latest")[0].text == "latest"


def test_sqlite_revisions_are_append_only_and_part_of_callers_transaction(db):
    db.execute("BEGIN")
    vm = VMM(connection=db)
    vm.put("a", "first")
    assert db.in_transaction
    db.commit()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE vmm_archive SET body='rewrite'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("DELETE FROM vmm_archive")
    db.rollback()
    vm.put("a", "second")
    assert vm.recall("second")[0].key == "a"
    db.rollback()
    assert VMM(connection=db).recall("first")[0].key == "a"


def test_corrupt_snapshots_fail_before_copying_to_a_new_namespace(db):
    vm = VMM(connection=db)
    vm.put("system", "fixed")
    vm.put("a", "ordinary")
    checkpoint = vm.dump()
    changes = db.total_changes
    for delta in ({"clock": -1}, {"clock": 0}, {"archive": None}, {"archive": {}}):
        with pytest.raises(ValueError):
            VMM.restore({**checkpoint, **delta}, connection=db, namespace="fork")
    assert db.total_changes == changes


def test_rolled_back_page_cannot_silently_serve_missing_archive_body(db):
    vm = VMM(1, connection=db)
    vm.put("a", "oversized")
    db.rollback()
    with pytest.raises(ValueError, match="revision"):
        vm.recall("oversized")


def test_summary_cuts_do_not_create_spurious_english_search_terms():
    vm = VMM(4)
    page = vm.put("clip", "abcdefghij " * 40)
    assert vm.recall("fghij") == []
    assert vm.recall("abcdefghij") == [page]
