"""python -m examples.durable_sql_pipeline_dag. Only fixed, read-only statements reach SQLite."""

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.router import CircuitBreaker, Router
from backend.kernel.store import EventStore
from backend.kernel.tools import ToolError, Tools
from backend.models import Injection, RunSpec, Step
from examples._writer import TemplateWriter

QUERIES = {
    "total": "SELECT SUM(before), SUM(after), SUM(after-before) FROM sales",
    "drivers": "SELECT channel, after-before AS delta FROM sales ORDER BY delta,channel",
    "check": "SELECT COUNT(*), SUM(after)-SUM(before) FROM sales",
}


class ReadOnlySQL(Tools):
    def __init__(self, db: sqlite3.Connection):
        super().__init__(0)
        self.db = db
        self.db.execute("PRAGMA query_only=ON")
        self.breaker = CircuitBreaker(failure_threshold=1, cooldown=30)

    async def execute(self, step, inputs, *, idempotency_key, crash=False):
        if step.key not in QUERIES or step.tool != "read" or not idempotency_key:
            raise ValueError("unregistered query")
        epoch = self.breaker.acquire()
        if epoch is None:
            raise ToolError("source circuit open")
        try:
            self.calls += 1
            if crash:
                raise ToolError("fixture failure")
            rows = self.db.execute(QUERIES[step.key]).fetchall()
        except (sqlite3.Error, ToolError) as exc:
            self.breaker.failure(epoch)
            raise ToolError("sales query failed") from exc
        self.breaker.success(epoch)
        if step.key == "check":
            before, after, change = json.loads(inputs["total"])[0]
            channels = json.loads(inputs["drivers"])
            count, audit = rows[0]
            attributed = sum(delta for _, delta in channels)
            if len(channels) != count or not (after - before == change == audit == attributed):
                raise ToolError("channel totals do not reconcile")
            return f"{before} → {after}，净变化 {change}。渠道贡献 {channels}。对账通过"
        return json.dumps(rows, ensure_ascii=False)


def workflow() -> RunSpec:
    def query(key, label, *deps, agent="analyst", prompt="{evidence}"):
        return Step(key=key, label=label, agent=agent, deps=deps, prompt=prompt, tool="read")

    return RunSpec(
        title="按渠道归因",
        steps=(
            query("total", "总额"),
            query("drivers", "拆分", "total"),
            query(
                "check", "对账", "total", "drivers", agent="auditor", prompt="审计摘要｜{evidence}"
            ),
        ),
        injections=(Injection(step="total", fault="bad_gateway"),),  # Provider, not SQL
    )


def fixture(path: Path):
    # Create the offline fixture before opening the runtime's separate read-only connection.
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE sales(channel TEXT PRIMARY KEY, before INTEGER, after INTEGER)")
        db.executemany("INSERT INTO sales VALUES (?,?,?)", [("搜索", 60, 35), ("直达", 40, 45)])
        db.commit()


async def demo(directory: Path):
    source = directory / "source.db"
    fixture(source)
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db,
        EventStore(directory / "journal.db") as store,
    ):
        tools = ReadOnlySQL(db)
        db.execute("BEGIN")  # Pin all three reads to one sales snapshot.
        runtime = Runtime(
            store,
            TemplateWriter(),
            tools=tools,
            router=Router(failure_threshold=1),
            retry=RetryPolicy(attempts=2, base_ms=0),
        )
        rid = await runtime.run(workflow(), run_id="sales")
        seq = store.replay(rid)["steps"]["check"]["completed"]
        print(store.event(rid, seq)["payload"]["output"])
        print("SQL", tools.calls, "fast", runtime.router.snapshot()["fast"]["state"])


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(demo(Path(folder)))
