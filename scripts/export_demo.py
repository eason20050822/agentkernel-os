"""Record a real, simulator-only workload for the serverless console."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from backend.fleet import Fleet
from backend.kernel.durable import Runtime
from backend.kernel.journal import Doc, encode
from backend.kernel.scheduler import Scheduler
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.main import bundle
from backend.models import FaultRates, ForkRequest
from backend.providers.simulator import Simulator
from backend.workflows import SCENARIOS, scenario

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "frontend" / "src" / "data"
# Bursts interleave CPU work, concurrent effects, empty slots and a warm cache.
ARRIVALS = (0, 0.09, 0.25, 0.45, 1.40, 1.75, 2.05, 3.25, 3.40, 3.90, 5.10, 5.40, 6.70, 7.10, 8.10)
HOLD = {
    "gateway": "暂缓回滚，先只读核对新旧版本的连接等待",
    "inference": "暂缓回退，先观察排队长度和显存水位",
    "warehouse": "暂不补跑，先核对分区位点与幂等条件",
}


def write_json(path: Path, data: Doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(".tmp")
    staged.write_text(encode(data) + "\n", encoding="utf-8", newline="\n")
    staged.replace(path)


def identifier(index: int, branch: str = "A") -> str:
    return uuid5(NAMESPACE_URL, f"agentkernel-os/replay/{index}/{branch}").hex


async def record(store: EventStore, *, speed: float = 1.0) -> tuple[Doc, dict[str, Doc]]:
    runtime = Runtime(
        store,
        Simulator(round(170 * speed), round(560 * speed), seed=407),
        scheduler=Scheduler(concurrency=8, rate=18 / speed, burst=10),
        tools=Tools(36 * speed),
    )
    fleet = Fleet()
    samples = []
    names = tuple(SCENARIOS)
    policies = ("importance", "lru", "fifo")
    cases = {}

    async def submit(index: int, delay: float) -> str:
        await asyncio.sleep(delay * speed)
        name = names[index % len(names)]
        spec = scenario(
            name,
            seed=407 + index,
            policy=policies[(index // 3) % 3],
            inject_demo=index < 3 or index in (6, 10),
        )
        if not spec.injections:
            rates = FaultRates(
                rate_limit=0.04,
                timeout=0.04,
                malformed_json=0.03,
                tool_crash=0.04,
                worker_kill=0.02,
            )
            spec = spec.model_copy(update={"rates": rates})
        rid = identifier(index)
        cases[rid] = name
        return await runtime.run(spec, run_id=rid)

    tasks = [asyncio.create_task(submit(i, delay)) for i, delay in enumerate(ARRIVALS)]
    while any(not job.done() for job in tasks):
        samples.append(fleet.sample(runtime))
        await asyncio.sleep(max(0.015, 0.08 * speed))
    ids = await asyncio.gather(*tasks)
    samples.append(fleet.sample(runtime))
    documents = {}
    for rid in ids:
        if store.replay(rid)["status"] != "completed":
            raise RuntimeError(f"incomplete recording {rid}")
        documents[rid] = bundle(store, rid)
    runs = {row["run_id"]: row for row in store.recent()}
    manifest: Doc = {
        "schema": 1,
        "provider": runtime.provider.version,
        "scheduler": {
            key: runtime.scheduler.snapshot()[key]
            for key in ("concurrency", "rate", "burst", "max_parked")
        },
        "runs": [{**runs[rid], "scenario": cases[rid]} for rid in ids],
        "samples": samples,
        "branches": {},
    }
    # Capture activity over the full timeline, not only the sampler's final window.
    manifest["log"] = []
    projector = Fleet()
    for event in store.events(limit=-1):
        projector.observe(event)
        if projector.log and projector.log[-1]["seq_id"] == event["seq_id"]:
            manifest["log"].append(projector.log[-1])
    for i, name in enumerate(names):
        request = ForkRequest(step="report", prompt=HOLD[name], tier="fast", fault="timeout")
        child = await runtime.fork(ids[i], request, run_id=identifier(i, "B"))
        if store.replay(child)["status"] != "completed":
            raise RuntimeError("incomplete fork")
        documents[child] = bundle(store, child)
        manifest["branches"][ids[i]] = {
            "request": request.model_dump(exclude_none=True),
            "run_id": child,
        }
    await runtime.provider.aclose()
    return manifest, documents


def export(destination: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="ak-demo-") as folder:
        with EventStore(Path(folder) / "replay.db") as store:
            manifest, documents = asyncio.run(record(store))
    for rid, doc in documents.items():
        write_json(destination / "traces" / f"{rid}.json", doc)
    write_json(destination / "fleet.json", manifest)
    print(
        json.dumps(
            {
                "traces": len(documents),
                "samples": len(manifest["samples"]),
                "events": sum(len(d["events"]) for d in documents.values()),
                "last": manifest["samples"][-1],
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEST)
    export(parser.parse_args().output_dir)
