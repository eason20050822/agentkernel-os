"""Stop exactly after a model rejection, before the supervisor records run.failed."""

from __future__ import annotations

import asyncio

import pytest

from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.store import EventStore
from backend.models import ForkRequest, RunSpec, Step
from backend.providers.base import Completion, ProviderError

SPEC = RunSpec(
    title="permanent refusal",
    steps=(Step(key="read", label="取样", agent="reader", prompt="read the last report"),),
)


class InterruptingProvider:
    version = "test-terminal"
    owner: asyncio.Task
    calls = 0

    def __init__(self, retryable):
        self.retryable = retryable

    async def complete(self, request, *, fault=None):
        self.calls += 1
        if self.calls == 1:
            # The executor notices cancellation at the next suspension. The
            # failure record has already been committed on this worker by then.
            self.owner.cancel()
            raise ProviderError(
                "timeout" if self.retryable else "authentication",
                retryable=self.retryable,
                input_tokens=3,
            )
        return Completion("OK", 3, 2, "test")


@pytest.mark.parametrize("retryable, recoveries", [(True, 4), (False, 4), (False, 0)])
async def test_restart_respects_the_committed_provider_decision(tmp_path, retryable, recoveries):
    db = tmp_path / "request.sqlite"
    provider = InterruptingProvider(retryable)
    with EventStore(db, full_sync=True) as store:
        run_id = store.create(SPEC)
        runtime = Runtime(store, provider, retry=RetryPolicy(base_ms=0))
        provider.owner = asyncio.create_task(runtime.execute(run_id))
        with pytest.raises(asyncio.CancelledError):
            await provider.owner
        assert provider.calls == 1
        state = store.replay(run_id)
        failure = next(x for x in store.events(run_id) if x["kind"] == "llm.failed")
        assert failure["payload"]["retryable"] is retryable
        assert state["status"] == "running" and state["input_tokens"] == 3

    with EventStore(db, full_sync=True) as store:
        runtime = Runtime(store, provider, retry=RetryPolicy(recoveries=recoveries, base_ms=0))
        assert await runtime.recover_pending() == [run_id]
        state = store.replay(run_id)
        if retryable:
            assert state["status"] == "completed" and provider.calls == 2
            assert state["input_tokens"] == 6 and state["recoveries"] == 1
            assert "terminal_failure" not in state
        else:
            assert state["status"] == "failed" and provider.calls == 1
            assert state["terminal_failure"] == failure["seq_id"]
            assert state["input_tokens"] == 3 and state["recoveries"] == 0
            assert store.events(run_id)[-1]["payload"] == {
                "cause_seq": failure["seq_id"],
                "reason": "authentication",
            }
            # An explicit fork is a new request and is allowed to try again.
            child = await runtime.fork(
                run_id, ForkRequest(step="read", prompt="try another report")
            )
            assert store.replay(child)["status"] == "completed" and provider.calls == 2
            assert store.replay(run_id) == state
        assert await runtime.recover_pending() == []


async def test_unannotated_legacy_failure_preserves_original_projection_and_retry_behavior():
    with EventStore() as store:
        run = store.create(SPEC)
        with store.edit(run) as tx:
            tx.append("run.started")
            tx.append("step.started", "read", {"context": ""})
            tx.append("llm.started", "read", {"attempt": 1})
            tx.append("llm.failed", "read", {"reason": "timeout"})
        assert "terminal_failure" not in store.replay(run)
        assert await Runtime(store).recover_pending() == [run]
        assert store.replay(run)["status"] == "completed"
