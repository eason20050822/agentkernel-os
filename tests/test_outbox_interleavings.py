"""Three live dispatchers, all 6 × 6 packet/response orders for three takeover cuts.

No fake account or wall-clock race. A newer local owner does not retroactively
fence packets at the bank. The bank can legitimately debit an earlier request
until it sees a higher generation. Only the newest worker may publish a receipt.
"""

import asyncio
from contextlib import ExitStack
from itertools import permutations

import pytest

from backend.chaos.ledger import Ledger, Order
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import CLEAN, Case, Gateway, Window
from backend.kernel.durable import Runtime
from backend.kernel.intent_log import PREPARED, StaleFence
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator

GENERATIONS = (1, 2, 3)
ORDERS = list(permutations(GENERATIONS))


class Flight(Window):
    """Park one exchange. Allow the other half of a query + send to finish."""

    def __init__(self, case, pause_at):
        super().__init__(case)
        self.pause_at = pause_at
        self.sent, self.arrive = asyncio.Event(), asyncio.Event()
        self.banked, self.reply = asyncio.Event(), asyncio.Event()

    async def call(self, ledger, generation, action, token, request_hash, body):
        blocked = action == self.pause_at
        if blocked:
            self.sent.set()
            await self.arrive.wait()
        result = await super().call(ledger, generation, action, token, request_hash, body)
        if blocked:
            self.banked.set()
            await self.reply.wait()
        return result


@pytest.mark.parametrize("arrival", ORDERS)
@pytest.mark.parametrize(
    ("policy", "reserved"), [("idempotent", False), ("queryable", False), ("queryable", True)]
)
async def test_only_current_owner_can_publish_even_if_the_bank_charges_an_old_packet(
    tmp_path, policy, reserved, arrival
):
    for responses in ORDERS:
        case = Case(0, policy, 600, 0, CLEAN)
        root = tmp_path / "".join(map(str, responses))
        root.mkdir()
        db = root / "local.db"
        with ExitStack() as stack:
            ledger = stack.enter_context(Ledger(root / "bank.db"))
            ledger.provision([Order(case.key, policy, case.cents, True)])
            reader = stack.enter_context(EventStore(db))
            reader.create(workflow(case, "v3"), run_id=case.run_id)
            flights, jobs, models = {}, {}, {}
            try:
                for gen in GENERATIONS:
                    query = policy == "queryable" and gen > 1 and not (reserved and gen == 2)
                    flight = flights[gen] = Flight(case, "reconcile" if query else "execute")
                    adapter = Gateway(ledger, {case.key: flight}, gen)
                    store = stack.enter_context(EventStore(db))
                    models[gen] = Simulator(0, 0)
                    runtime = Runtime(store, models[gen], side_effects=adapter)
                    jobs[gen] = asyncio.create_task(runtime.execute(case.run_id))
                    await asyncio.wait_for(flight.sent.wait(), 5)
                for gen in arrival:
                    flights[gen].arrive.set()
                    await asyncio.wait_for(flights[gen].banked.wait(), 5)
                for gen in responses:
                    flights[gen].reply.set()
                    if gen == 3:
                        result = await asyncio.wait_for(jobs[gen], 5)
                        assert result["status"] == "completed"
                    else:
                        with pytest.raises(StaleFence):
                            await asyncio.wait_for(jobs[gen], 5)
            finally:
                for job in jobs.values():
                    job.cancel()
                await asyncio.gather(*jobs.values(), return_exceptions=True)

            # Predict the accounting result from transport order alone.
            if policy == "idempotent":
                winner = arrival[0]
            elif reserved:
                # Generation 2 fenced out 1 before parking its authorized execute.
                winner = next(g for g in arrival if g != 1)
            else:
                # If a query crossed first, generation 2 has already lost the
                # local lease when its response arrives. Only 3 can send again.
                winner = 1 if arrival[0] == 1 else 3
            account = ledger.snapshot()
            (debit,) = account["debits"]
            assert debit["generation"] == winner and debit["cents"] == case.cents
            events = reader.events(case.run_id)
            tokens = [e["seq_id"] for e in events if e["kind"] == PREPARED]
            assert len(tokens) == 3 and tokens == sorted(set(tokens))
            (receipt,) = (e["payload"] for e in events if e["kind"] == "tool.completed")
            assert receipt["fencing_token"] == tokens[-1] == account["orders"][0]["high_water"]
            assert receipt["output"] == debit["receipt"]
            assert [m.calls for m in models.values()] == [0, 0, 2]
            assert reader.replay(case.run_id)["status"] == "completed"
            assert not reader.review_queue()
