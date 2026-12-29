"""Offline integration tests for both application adapters."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend.kernel.store import EventStore
from backend.kernel.tools import ToolError
from backend.kernel.vmm import VMM
from examples import durable_deepresearch_dag as research
from examples import durable_sql_pipeline_dag as sql


def select(events, kind):
    return [e for e in events if e["kind"] == kind]


async def test_parallel_research_checks_sources_and_recovers_after_reopening(tmp_path):
    path = tmp_path / "research.db"
    await research.demo(path)
    with EventStore(path) as store:
        state = store.replay("review")
        assert state["status"] == "completed" and state["recoveries"] == 1
        events = store.events("review")
        starts = {e["step"]: e for e in select(events, "step.started")}
        ends = {e["step"]: e for e in select(events, "step.completed")}
        for key in ("archive", "catalog"):
            assert starts[key]["payload"]["deps"] == ["plan"]
            assert starts[key]["seq_id"] < min(ends[k]["seq_id"] for k in ("archive", "catalog"))
            assert ends[key]["seq_id"] < starts["check"]["seq_id"]
        (resumed,) = select(events, "step.resumed")
        assert resumed["step"] == "check" and resumed["payload"]["reuse_tool"]
        assert resumed["payload"]["reuse_llm"]
        assert len(select(events, "llm.completed")) == len(select(events, "tool.completed")) == 5
        assert "2023 首发，2024 收录" in ends["report"]["payload"]["output"]
        assert select(events, "memory.swap_out") and select(events, "memory.fault")
        vm = VMM.restore(store.read_image(state["memory"]), connection=store.db)
        stats = vm.stats()
        assert stats["l1_tokens"] <= 64 and stats["l2_pages"] > 0 and stats["l3_pages"] == 5
        assert store.replay("revision")["status"] == "completed"
        child = store.events("revision")
        assert {e["step"] for e in select(child, "step.inherited")} == {
            "plan",
            "archive",
            "catalog",
            "check",
        }
        assert [e["step"] for e in select(child, "llm.completed")] == ["report"]
        assert select(child, "step.completed")[0]["payload"]["output"].startswith("审稿意见")
        assert store.replay("review") == state


def test_research_example_fits_in_80_lines():
    assert len(Path(research.__file__).read_text(encoding="utf-8").splitlines()) < 80


async def test_consistent_sources_need_no_supplement():
    step = next(s for s in research.workflow().steps if s.key == "check")
    result = await research.Research().execute(
        step, {"archive": "2023", "catalog": "2023"}, idempotency_key="test:check:tool"
    )
    assert "一致" in result and "补查" not in result


async def test_sql_fallback_keeps_committed_read_receipt(tmp_path):
    await sql.demo(tmp_path)
    with EventStore(tmp_path / "journal.db") as store:
        assert store.replay("sales")["status"] == "completed"
        events = store.events("sales")
        receipts = select(events, "tool.completed")
        assert [e["payload"]["effect_key"] for e in receipts] == [
            f"sales:{step}:tool" for step in ("total", "drivers", "check")
        ]
        (failed,) = select(events, "llm.failed")
        assert failed["payload"]["tier"] == "fast" and failed["payload"]["reason"] == "bad_gateway"
        attempts = select(events, "llm.started")
        assert [e["payload"]["tier"] for e in attempts] == ["fast", "strong", "strong", "strong"]
        assert receipts[0]["seq_id"] < failed["seq_id"] < attempts[1]["seq_id"]
        assert "净变化 -20" in receipts[-1]["payload"]["output"]
        assert "对账通过" in receipts[-1]["payload"]["output"]


async def test_sql_adapter_rejects_unknown_queries_and_never_executes_prompt_sql(tmp_path):
    path = tmp_path / "source.db"
    sql.fixture(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tools = sql.ReadOnlySQL(db)
        assert db.execute("PRAGMA query_only").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("UPDATE sales SET after=1")
        step = sql.workflow().steps[0].model_copy(update={"prompt": "DROP TABLE sales"})
        result = await tools.execute(step, {}, idempotency_key="test:total:tool")
        assert result == "[[100, 80, -20]]"
        with pytest.raises(ValueError, match="unregistered"):
            await tools.execute(step.model_copy(update={"key": "unknown"}), {}, idempotency_key="k")
        assert db.execute("SELECT COUNT(*) FROM sales").fetchone() == (2,)


async def test_source_breaker_stops_second_query_and_is_independent_of_provider():
    with closing(sqlite3.connect(":memory:")) as db:
        tools = sql.ReadOnlySQL(db)
        step = sql.workflow().steps[0]
        with pytest.raises(ToolError, match="sales query failed"):
            await tools.execute(step, {}, idempotency_key="test:total:tool")
        with pytest.raises(ToolError, match="source circuit open"):
            await tools.execute(step, {}, idempotency_key="test:total:tool")
        assert tools.breaker.snapshot()["state"] == "open" and tools.calls == 1


async def test_bad_attribution_cannot_be_published_as_balanced(tmp_path):
    source = tmp_path / "sales.db"
    sql.fixture(source)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        adapter = sql.ReadOnlySQL(db)
        wrong = {"total": "[[100,80,-20]]", "drivers": '[["搜索",-15],["直达",5]]'}
        with pytest.raises(ToolError, match="do not reconcile"):
            await adapter.execute(sql.workflow().steps[-1], wrong, idempotency_key="x:check:tool")
        assert adapter.breaker.snapshot()["state"] == "closed"
