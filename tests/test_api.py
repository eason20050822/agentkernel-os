"""Exercise the loopback server through HTTP, including real lifespan transitions."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.main import create_app

PLAN = {"key": "plan", "agent": "planner", "label": "制定计划", "prompt": "核对网关延迟"}
METRICS = {
    "key": "metrics",
    "agent": "metrics",
    "label": "查看指标",
    "prompt": "检查告警前后耗时",
    "deps": ["plan"],
    "tool": "read",
    "evidence": "支付延迟 318 ms",
}
DAG = {"title": "自定义排查", "steps": [PLAN, METRICS]}


@pytest.fixture
def settings(tmp_path):
    return Settings(db=tmp_path / "run.db", provider="simulator", sim_min_ms=0, sim_max_ms=0)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as session:
        yield session


def launch(client, body, path="/api/runs"):
    response = client.post(path, json=body)
    assert response.status_code == 202, response.text
    return "/api/runs/" + response.json()["run_id"]


def wait_for(client, path, status="completed", *, ready=None):
    deadline = time.monotonic() + 45
    while True:
        response = client.get(path)
        assert response.status_code == 200, response.text
        doc = response.json()
        if ready and ready(doc):
            return doc
        if doc["status"] in {"completed", "failed", "cancelled"}:
            assert ready is None and doc["status"] == status, doc
            return doc
        assert time.monotonic() < deadline, doc
        time.sleep(0.02)


def test_local_runtime_and_browser_origins(client):
    assert client.get("/api/health").json()["status"] == "ok"
    runtime = client.get("/api/runtime").json()
    assert runtime["provider"].startswith("sim-")
    assert set(runtime["scenarios"]) == {"gateway", "inference", "warehouse"}
    assert set(runtime["circuits"]) == {"fast", "strong"}
    assert runtime["scheduler"]["active_runs"] == runtime["cache"]["size"] == 0
    for origin in ("https://localhost.example.org", "null", "https://example.org"):
        response = client.post("/api/runs", json=DAG, headers={"Origin": origin})
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers
    assert client.get("/api/runtime", headers={"Host": "remote.example"}).status_code == 400
    assert client.get("/api/runs").json() == []
    origin = "http://127.0.0.1:5173"
    response = client.post("/api/runs", json=DAG, headers={"Origin": origin})
    assert response.status_code == 202
    assert response.headers["access-control-allow-origin"] == origin
    wait_for(client, "/api/runs/" + response.json()["run_id"])
    assert client.get("/api/runtime").json()["scheduler"]["completed"] == 2


@pytest.mark.parametrize(
    ("scenario", "evidence"),
    [("gateway", "846 ms"), ("inference", "2.4 s"), ("warehouse", "47 分钟")],
)
def test_incident_report_and_replay(client, scenario, evidence):
    demo = scenario == "gateway"
    path = launch(client, {"scenario": scenario, "inject_demo": demo, "policy": "lru", "seed": 7})
    run = wait_for(client, path)
    assert run["title"] == client.get("/api/runtime").json()["scenarios"][scenario]
    assert (run["spec"]["policy"], run["spec"]["seed"]) == ("lru", 7)
    assert run["state"]["recoveries"] == int(demo)
    reports = [e for e in run["events"] if e["kind"] == "step.completed" and e["step"] == "report"]
    assert len(reports) == 1 and evidence in reports[0]["payload"]["output"]
    verified = client.get(path + "/verify").json()
    assert verified["verified"] is True and verified["state"] == run["state"]
    assert verified["head_hash"] == run["head_hash"] == run["events"][-1]["event_hash"]

    trace = client.get(path + "/trace.json")
    records = trace.json()["traceEvents"]
    assert [record["args"] for record in records] == run["spans"]
    assert {"step", "tool", "llm"} <= {r["cat"] for r in records}
    assert all(r["ph"] == "X" and r["dur"] == 1000 * r["args"]["duration_ms"] for r in records)
    assert sum(r["args"]["cost_nano"] for r in records) == run["state"]["cost_nano"] > 0
    assert evidence not in trace.text


def read_stream(client, path, after=0, last=None):
    headers = {} if last is None else {"Last-Event-ID": str(last)}
    response = client.get(path + "/events", params={"after": after}, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    blocks = response.text.replace("\r\n", "\n").strip().split("\n\n")
    frames = [
        dict(line.split(": ", 1) for line in b.splitlines())
        for b in blocks
        if not b.startswith(":")
    ]
    end = frames.pop()
    assert end["event"] == "end" and json.loads(end["data"]) == {"status": "completed"}
    events = [json.loads(f["data"]) for f in frames]
    assert [int(f["id"]) for f in frames] == [e["seq_id"] for e in events]
    return events


def test_sse_reconnect_across_batches(client):
    # The sequence is global, so a concurrent run may leave gaps in this stream.
    other = launch(client, DAG)
    steps = [{**PLAN, "key": f"probe{i}"} for i in range(27)]
    path = launch(client, {"title": "多批次回放", "steps": steps})
    events = read_stream(client, path)
    run = wait_for(client, path)
    assert events == run["events"] and all(e["run_id"] == run["run_id"] for e in events)
    ids = [e["seq_id"] for e in events]
    assert len(ids) > 128 and ids == sorted(set(ids))
    assert ids[-1] == run["head_seq"]
    for after, last in [
        (ids[5], None),
        (0, ids[8]),
        (ids[8], ids[127]),
        (ids[127], ids[8]),
        (ids[-1], None),
    ]:
        expected = [e for e in events if e["seq_id"] > max(after, last or 0)]
        assert read_stream(client, path, after, last) == expected
    assert client.get(path + "/events?after=-1").status_code == 422
    assert client.get(path + "/events", headers={"Last-Event-ID": str(2**63)}).status_code == 422
    wait_for(client, other)


def test_shutdown_resumes_unfinished_runs_but_not_user_cancellations(settings):
    # One dispatch token lets the first checkpoint commit, then holds its successor.
    limited = settings.model_copy(update={"burst": 1, "rate": 0.001})
    with TestClient(create_app(limited)) as client:
        path = launch(client, DAG)
        partial = wait_for(
            client, path, ready=lambda r: "completed" in r["state"]["steps"].get("plan", {})
        )
        assert partial["status"] == "running"
        assert client.post(path + "/fork", json={"step": "plan"}).status_code == 422
        other = launch(client, DAG)
        for _ in range(2):
            assert client.post(other + "/cancel").json()["status"] == "cancelled"
        cancelled = client.get(other).json()
        assert [e["kind"] for e in cancelled["events"]].count("run.cancelled") == 1
        assert client.post(other + "/fork", json={"step": "metrics"}).status_code == 422

    with TestClient(create_app(settings)) as client:
        resumed = wait_for(client, path)
        assert resumed["events"][: len(partial["events"])] == partial["events"]
        assert resumed["state"]["recoveries"] == 1
        assert [e["step"] for e in resumed["events"] if e["kind"] == "llm.completed"] == [
            "plan",
            "metrics",
        ]
        assert client.get(other).json() == cancelled
        assert client.post(path + "/cancel").json()["status"] == "completed"


def test_custom_dag_fork_edits_one_checkpoint(client):
    path = launch(client, DAG)
    parent = wait_for(client, path)
    for change in ({"step": "missing"}, {"step": "plan", "tool_result": "invalid"}):
        assert client.post(path + "/fork", json=change).status_code == 422
    override = "支付延迟 69 ms"
    changes = {"step": "metrics", "tier": "strong", "tool_result": override}
    child = wait_for(client, launch(client, changes, path + "/fork"))
    assert child["parent_id"] == parent["run_id"] and child["fork_step"] == "metrics"
    assert child["fork_seq"] == parent["state"]["steps"]["metrics"]["start"]
    (inherited,) = [e for e in child["events"] if e["kind"] == "step.inherited"]
    assert inherited["step"] == "plan" and inherited["cost_nano"] == 0
    assert inherited["payload"]["source_seq"] == parent["state"]["steps"]["plan"]["completed"]
    (output,) = [e["payload"] for e in child["events"] if e["kind"] == "step.completed"]
    assert output["tier"] == "strong" and override in output["output"]
    assert client.get(path).json() == parent
    assert [r["run_id"] for r in client.get("/api/runs?limit=1").json()] == [child["run_id"]]


def test_bad_requests_do_not_start_work(client):
    for body in (
        {"scenario": "unknown"},
        {"budget": 31},
        {"rates": {"timeout": 1.1}},
        {"title": "循环", "steps": [{**PLAN, "deps": ["plan"]}]},
    ):
        assert client.post("/api/runs", json=body).status_code == 422
    for suffix in ("", "/verify", "/trace.json", "/events"):
        assert client.get("/api/runs/unknown" + suffix).status_code == 404
    assert client.post("/api/runs/unknown/cancel").status_code == 404
    assert client.post("/api/runs/unknown/fork", json={"step": "plan"}).status_code == 404
    assert client.get("/api/runs?limit=201").status_code == 422
    assert client.get("/api/runs").json() == []
    assert client.get("/api/benchmarks/unknown").status_code == 404
    for body in ({"tasks": 0}, {"tasks": 201}, {"concurrency": 129}, {"rates": {"timeout": -1}}):
        assert client.post("/api/benchmarks", json=body).status_code == 422


def test_failed_run_is_replayable(client):
    path = launch(client, {**DAG, "rates": {"worker_kill": 1}})
    run = wait_for(client, path, "failed")
    assert run["events"][-1]["kind"] == "run.failed"
    assert run["events"][-1]["payload"]["reason"] == "recovery_limit"
    assert client.get(path + "/verify").json()["state"] == run["state"]


def test_concurrent_benchmarks_are_exclusive_and_isolated(client):
    # This seed kills the worker at mitigation, after its model receipt is durable.
    config = {"tasks": 1, "concurrency": 2, "seed": 2, "rates": {"worker_kill": 0.05}}
    gate = Barrier(2, timeout=10)

    def submit():
        gate.wait()
        return client.post("/api/benchmarks", json=config)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        responses = [f.result() for f in futures]
    assert sorted(r.status_code for r in responses) == [202, 409]
    (started,) = [r.json() for r in responses if r.status_code == 202]
    assert started["status"] == "running" and started["total"] == 1
    status = wait_for(client, "/api/benchmarks/" + started["benchmark_id"])
    assert status["done"] == status["total"] > 0
    result = status["result"]
    assert "trials" not in result and result["config"]["seed"] == 2
    assert {row["policy"] for row in result["vmm"]} == {"fifo", "lru", "importance"}
    runners = {row["key"]: row for row in result["runners"]}
    assert runners["naive"]["completed"] == 0 and runners["retry"]["duplicate_llm"] > 0
    kernel = runners["kernel"]
    assert kernel["completed"] == kernel["recoveries"] == 1
    assert kernel["duplicate_llm"] == kernel["duplicate_tools"] == 0
    assert kernel["replay_tokens"] > 0 and kernel["tokens"] > 0
    assert result["audit"]["verified_runs"] == 1 and result["audit"]["sqlite_check"] == "ok"
    assert result["audit"]["provider_calls"] == kernel["llm_calls"] == result["steps"]
    assert client.get("/api/runs").json() == []
