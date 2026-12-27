"""Exercise live SSE disconnects and FastAPI recovery over loopback TCP."""

import asyncio
import json
import socket
from contextlib import aclosing, asynccontextmanager

import httpx
import pytest
import uvicorn

from backend.config import Settings
from backend.main import create_app

WORKFLOW = {
    "title": "断线重放",
    "steps": [
        {
            "key": "read",
            "agent": "metrics",
            "label": "读数",
            "prompt": "检查支付延迟",
            "tool": "read",
            "evidence": "P95 为 318 ms",
        },
        {
            "key": "report",
            "agent": "commander",
            "label": "汇总",
            "prompt": "汇总观测值",
            "tool": "aggregate",
            "deps": ["read"],
        },
    ],
}


@pytest.fixture
def settings(tmp_path):
    return Settings(db=tmp_path / "events.db", provider="simulator", sim_min_ms=0, sim_max_ms=0)


@asynccontextmanager
async def _serve(settings, *, hold=False):
    # Spend the only dispatch token on "read". The next step stays queued until restart.
    if hold:
        settings = settings.model_copy(update={"burst": 1, "rate": 0.001})
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        workers=1,
        proxy_headers=False,
        forwarded_allow_ips="",
        log_config=None,
        ws="none",
        lifespan="on",
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind((config.host, config.port))
        # Queue the first connection while lifespan starts. Never release and rebind the port.
        listener.listen()
        url = f"http://{config.host}:{listener.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=5) as client:
                yield client, app
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)


async def _launch(client, **options):
    response = await client.post("/api/runs", json={**WORKFLOW, **options})
    assert response.status_code == 202, response.text
    return "/api/runs/" + response.json()["run_id"]


async def _events(client, path, *, after=0, last=None, status=None):
    headers = {} if last is None else {"Last-Event-ID": str(last)}
    async with client.stream(
        "GET", path + "/events", params={"after": after}, headers=headers
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no"
        frame = {}
        ended = False
        async for line in r.aiter_lines():
            if line.startswith(":"):
                continue
            if line:
                key, value = line.split(": ", 1)
                assert key not in frame
                frame[key] = value
            elif frame:
                assert not ended
                data = json.loads(frame.pop("data"))
                if frame.get("event") == "end":
                    assert frame == {"event": "end"} and data == {"status": status}
                    ended = True
                else:
                    assert frame == {"id": str(data["seq_id"])}
                    yield data
                frame = {}
        assert ended and not frame


async def _through(stream, kind):
    events = []
    async for event in stream:
        events.append(event)
        if event["kind"] == kind:
            return events
    pytest.fail(f"Stream ended before {kind}")


async def test_disconnect_and_resume_while_running(settings):
    async with _serve(settings, hold=True) as (client, _):
        path = await _launch(client)
        # Close the socket with unread frames. Only the last delivered id is acknowledged.
        async with aclosing(_events(client, path)) as stream:
            prefix = await _through(stream, "llm.completed")
        run = (await client.get(path)).json()
        assert run["status"] == "running" and run["head_seq"] > prefix[-1]["seq_id"]

        resumed = _events(
            client, path, after=prefix[0]["seq_id"], last=prefix[-1]["seq_id"], status="cancelled"
        )
        async with aclosing(resumed):
            replayed = await _through(resumed, "step.completed")
            # Force a gap in the global ids while the reconnected stream is still live.
            other = await _launch(client)
            assert (await client.post(other + "/cancel")).json()["status"] == "cancelled"
            gap = (await client.get(other)).json()["head_seq"]
            assert (await client.post(path + "/cancel")).json()["status"] == "cancelled"
            tail = [event async for event in resumed]

        assert [e["kind"] for e in tail] == ["run.cancelled"]
        assert replayed[-1]["seq_id"] < gap < tail[0]["seq_id"]
        assert prefix + replayed + tail == (await client.get(path)).json()["events"]
        # A cursor from another run is a valid global position, even inside a gap.
        in_gap = _events(client, path, after=gap, last=prefix[-1]["seq_id"], status="cancelled")
        assert [event async for event in in_gap] == tail


async def test_failed_stream_reconnect_after_worker_loss(settings):
    async with _serve(settings) as (client, _):
        path = await _launch(client, rates={"worker_kill": 1})
        async with aclosing(_events(client, path)) as stream:
            prefix = await _through(stream, "worker.killed")
        resumed = _events(client, path, last=prefix[-1]["seq_id"], status="failed")
        suffix = [event async for event in resumed]
        assert suffix[-1]["kind"] == "run.failed"
        assert prefix + suffix == (await client.get(path)).json()["events"]


async def test_resume_stream_after_server_restart(settings):
    async with _serve(settings, hold=True) as (client, app):
        path = await _launch(client)
        async with aclosing(_events(client, path)) as stream:
            prefix = await _through(stream, "step.completed")
        before = (await client.get(path)).json()
        assert before["status"] == "running" and before["events"] == prefix
        runtime = app.state.supervisor.runtime
        assert runtime.provider.calls == runtime.tools.calls == 1

    # A fresh app must discover the unfinished run without another POST.
    async with _serve(settings) as (client, app):
        resumed = _events(
            client, path, after=prefix[-1]["seq_id"], last=prefix[0]["seq_id"], status="completed"
        )
        suffix = [event async for event in resumed]
        run = (await client.get(path)).json()
        assert run["status"] == "completed" and run["state"]["recoveries"] == 1
        assert prefix + suffix == run["events"]
        assert suffix[0]["kind"] == "run.recovered"
        assert suffix[0]["prev_hash"] == before["head_hash"] == prefix[-1]["event_hash"]
        recovery = suffix[0]["payload"]
        assert recovery["completed"] == ["read"]
        assert recovery["reused_llm"] == recovery["reused_tools"] == 1
        runtime = app.state.supervisor.runtime
        assert runtime.provider.calls == runtime.tools.calls == 1
        for phase in ("tool", "llm"):
            receipts = [e for e in run["events"] if e["kind"] == f"{phase}.completed"]
            assert [e["payload"]["effect_key"] for e in receipts] == [
                f"{run['run_id']}:{step}:{phase}" for step in ("read", "report")
            ]
        verified = (await client.get(path + "/verify")).json()
        assert verified["verified"] and verified["state"] == run["state"]
        assert verified["head_hash"] == run["head_hash"] == suffix[-1]["event_hash"]
        at_head = _events(client, path, last=run["head_seq"], status="completed")
        assert [event async for event in at_head] == []
