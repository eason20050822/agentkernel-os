"""Recall correctness when a warm distractor and a cold source share a topic."""

import sqlite3
from contextlib import closing

import pytest

from backend.kernel.retrieval import TermIndex
from backend.kernel.vmm import VMM


def test_scoring_context_excludes_parallel_branches_even_for_idf():
    original, mixed = TermIndex(), TermIndex()
    documents = {"a": "alpha", "b": "beta beta", "c": "alpha alpha"}
    for key, text in documents.items():
        original.add(key, text)
        mixed.add(key, text)
    for n in range(25):
        mixed.add(str(n), "beta " * (n + 1))
    assert mixed.rank("alpha beta", set(documents)) == original.rank("alpha beta")
    assert mixed.rank("beta", set()) == []
    assert mixed.rank("beta", {"a"}) == []
    assert mixed.rank("beta", {"b", "missing"}) == ["b"]


def test_index_replaces_all_terms_and_breaks_ties_by_key():
    index = TermIndex()
    index.add("z", "主机 RED")
    index.add("a", "主机 red")
    assert index.rank("主机 ＲＥＤ") == ["a", "z"]
    index.add("a", "主机 orange")
    assert index.rank("red") == ["z"]
    index.add("z", "")
    assert index.rank("red") == []
    assert index.rank("主机") == ["a"]
    assert index.rank("") == []


@pytest.mark.parametrize("policy", ["fifo", "lru", "importance"])
def test_body_postings_beat_a_summary_distractor_and_rebuild_after_fork(policy):
    with closing(sqlite3.connect(":memory:")) as db:
        vm = VMM(48, policy, connection=db, namespace="origin")
        vm.put("system", "只读")
        fact = vm.put("rule", "例行记录。" * 20 + "货运网关的接单上限为 47。" + "归档。" * 25)
        query = "货运网关 接单上限"
        vm.put("noise", "货运网关 日志")
        assert vm.recall(query) == [fact]
        assert vm.stats()["faults"] == 1
        child = VMM.restore(vm.dump(portable=False), connection=db, namespace="branch")
        assert child.recall(query) == [fact]
        newer = vm.put("rule", "路由优先级为 3")
        assert vm.recall("接单上限") == []
        assert vm.recall("路由优先级") == [newer]
        assert child.recall(query) == [fact]
        assert child.recall("路由优先级") == []


def test_no_undocumented_sibling_can_steal_the_only_recall_slot():
    vm = VMM(8, "fifo")
    older = vm.put("parent", "指标 指标 表")
    vm.put("parallel", "指标 指标 指标")
    vm.put("irrelevant", "监控巡检")
    assert vm.recall("指标", allowed={"parent"}) == [older]
    assert vm.recall("指标", allowed=set()) == []
    view = vm.resident_pages()
    view.clear()
    assert vm.resident_pages()["parent"] == older
