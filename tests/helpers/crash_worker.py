"""Offline worker. The test parent kills it inside a real SQLite write transaction."""

import asyncio
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from backend.kernel.durable import Runtime
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.providers.simulator import Simulator


def run(path: Path, barrier: str | None = None):
    def record(key):
        # Outside the event store so its unique indexes cannot hide a duplicate call.
        with path.with_suffix(".calls").open("a", encoding="utf-8") as calls:
            print(key, file=calls, flush=True)
            os.fsync(calls.fileno())

    class RecordingTools(Tools):
        async def execute(self, step, inputs, *, idempotency_key, crash=False):
            result = await super().execute(
                step, inputs, idempotency_key=idempotency_key, crash=crash
            )
            record(idempotency_key)
            return result

    class RecordingModel(Simulator):
        async def complete(self, request, *, fault=None):
            result = await super().complete(request, fault=fault)
            record(request.idempotency_key)
            return result

    class PausingStore(EventStore):
        @contextmanager
        def edit(self, run_id):
            with super().edit(run_id) as tx:
                yield tx
                # The writer sees the staged event. Other readers still see the last receipt.
                event = tx.event(tx.head_seq)
                if event["step"] == "check" and event["kind"] == barrier:
                    print(os.getpid(), barrier, flush=True)
                    threading.Event().wait(timeout=60)
                    raise TimeoutError("parent did not terminate worker at barrier")

    store_type = PausingStore if barrier else EventStore
    with store_type(path, full_sync=True) as store:
        runtime = Runtime(store, RecordingModel(0, 0), tools=RecordingTools(0))
        asyncio.run(runtime.recover_pending())


if __name__ == "__main__":
    run(Path(sys.argv[1]), *sys.argv[2:])
