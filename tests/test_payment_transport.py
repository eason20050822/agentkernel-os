"""CI exercises the OS and HTTP fault gate with a clearly named test-only text endpoint.

Nothing here can publish a Study v3 capture. The published run requires real
server responses, pinned weights and an independent offline model audit.
"""

import json
import os
import secrets
import time

import pytest

from backend.chaos.ledger import DESTINATION, Ledger, Order
from backend.chaos.outbox_bench import workflow
from backend.chaos.windows import CLEAN, Case
from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.intent_log import AMBIGUOUS
from backend.kernel.journal import encode
from backend.kernel.side_effects import Dispatch, HttpSideEffects
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator
from scripts.real_llm.payment_audit import payment_calls, process_facts, replay
from scripts.real_llm.payment_experiment import capture_case, export_case
from scripts.real_llm.payment_proxy import PaymentProxy, _listen
from scripts.real_llm.payment_worker import CENTS, ORDER_KEY, PAIR_ORDER, RUN_ID
from scripts.real_llm.service import counting_proxy


def now():
    return time.perf_counter_ns() // 1000


class TextFixture:
    """Minimal protocol test endpoint, no inference, usage or mock Qwen response."""

    def __init__(self):
        self.requests = []
        self.stage = ""
        self.token = secrets.token_hex(32)
        self.now = now

    def forward(self, key: str, body: bytes) -> bytes:
        self.requests.append({"key": key, "stage": self.stage, "start_us": now(), "end_us": now()})
        return encode(
            {
                "model": "ci-text-fixture",
                "choices": [{"message": {"content": f"fixture for {key}"}}],
            }
        ).encode()


@pytest.mark.stress
@pytest.mark.parametrize(("policy", "arm"), PAIR_ORDER)
def test_real_process_barrier_and_independent_http_ledger(tmp_path, policy, arm):
    clock = TextFixture()
    root = tmp_path / "physical"
    with counting_proxy(clock) as port:
        raw = capture_case(root, policy, arm, port, clock)
    case = export_case(root, raw)
    held = policy == "non_idempotent" and arm == "v3"
    process_facts(case, os.name == "nt", 0)
    replay(case)
    payment_calls(case, clock.requests, held)
    assert len(clock.requests) == (3 if held else 6)
    assert all("Authorization" not in p["headers"] for p in case["payment_proxy"])
    assert case["local"]["status"] == (AMBIGUOUS if held else "completed")
    assert len(case["ledger"]["debits"]) == (2 if arm == "v2" and policy != "idempotent" else 1)
    assert not any(e["kind"] == "run.crashed" for e in case["local"]["events"])


async def test_http_receiver_persists_fence_and_rejects_late_packet(tmp_path):
    proxy = PaymentProxy(now)
    body = encode({"tool": "payment", "policy": "queryable", "destination": DESTINATION})
    old, new = [Dispatch(ORDER_KEY, n, body) for n in (5, 6)]
    with Ledger(tmp_path / "http.db") as book, proxy.serve(book) as port:
        book.provision([Order(ORDER_KEY, "queryable", CENTS, True)])
        url = f"http://127.0.0.1:{port}"
        async with HttpSideEffects(url, DESTINATION, bearer=proxy.credentials[2]) as active:
            proof = await active.reconcile(**new.identity)
            assert proof.matches(new) and proof.status == "ABSENT_FENCED"
            applied = await active.execute(new)
            assert json.loads(applied.output)["cents"] == CENTS
        async with HttpSideEffects(url, DESTINATION, bearer=proxy.credentials[1]) as stale:
            with pytest.raises(ValueError, match="unconfirmed"):
                await stale.execute(old)
        assert len(book.snapshot()["debits"]) == 1
        assert [o["outcome"] for o in book.snapshot()["operations"]] == [
            "ABSENT_FENCED",
            "APPLIED",
            "STALE_FENCE",
        ]


@pytest.mark.parametrize(
    ("policy", "drop", "expected", "held"),
    [
        ("queryable", 1, ["APPLIED", "FOUND"], False),
        ("queryable", 2, ["APPLIED", "FOUND", "FOUND"], False),
        ("queryable", 3, ["APPLIED", "FOUND", "FOUND"], True),
        ("idempotent", 1, ["APPLIED", "REPLAYED"], False),
        ("idempotent", 3, ["APPLIED", "REPLAYED", "REPLAYED"], True),
        ("non_idempotent", 1, ["APPLIED"], True),
    ],
)
async def test_connection_closes_after_commit_without_killing_the_worker(
    tmp_path, policy, drop, expected, held
):
    """Lost execute and lost lookup responses consume the same finite retry budget."""
    auth = secrets.token_hex(32)
    seen = []
    with Ledger(tmp_path / "bank.db") as bank, EventStore(tmp_path / "local.db") as db:
        bank.provision([Order(ORDER_KEY, policy, CENTS, True)])

        def receive(generation, action, headers, body):
            seen.append(headers)
            r = bank.handle(
                action,
                headers["Idempotency-Key"],
                int(headers["X-Fencing-Token"]),
                headers["X-Request-SHA256"],
                body.decode(),
                generation=generation,
            )
            # _listen closes the real socket without forwarding a status or a body.
            if len(seen) <= drop:
                return None
            return r.code, encode(r.body()).encode()

        with _listen({1: auth}, receive) as port:
            url = f"http://127.0.0.1:{port}"
            async with HttpSideEffects(url, DESTINATION, bearer=auth) as api:
                run = Runtime(
                    db, Simulator(0, 0), side_effects=api, retry=RetryPolicy(attempts=3, base_ms=0)
                )
                await run.run(workflow(Case(0, policy, CENTS, 0, CLEAN), "v3"), run_id=RUN_ID)
                assert await run.recover_pending() == []
        facts = bank.snapshot()
        assert len(facts["debits"]) == 1 and facts["orders"][0]["debited"] == CENTS
        assert [op["outcome"] for op in facts["operations"]] == expected
        assert {h["Idempotency-Key"] for h in seen} == {ORDER_KEY}
        assert len({h["X-Request-SHA256"] for h in seen}) == 1
        tokens = [int(h["X-Fencing-Token"]) for h in seen]
        assert tokens == sorted(set(tokens))
        assert db.replay(RUN_ID)["status"] == (AMBIGUOUS if held else "completed")
        assert len(db.review_queue()) == int(held)
        assert run.provider.calls == (0 if held else 2)
        assert auth not in encode(db.events())


@pytest.mark.parametrize("code", [202, 301, 401, 404, 409, 503])
async def test_http_ambiguity_is_never_a_negative_certificate(code):
    observed = []

    def handler(generation, action, headers, body):
        observed.append((generation, action, headers, body))
        return code, b"{}"

    auth = secrets.token_hex(32)
    request = Dispatch(ORDER_KEY, 37, "{}")
    with _listen({2: auth}, handler) as port:
        async with HttpSideEffects(f"http://127.0.0.1:{port}", DESTINATION, bearer=auth) as api:
            with pytest.raises(ValueError, match="unconfirmed"):
                await api.reconcile(**request.identity)
    assert observed == [
        (
            2,
            "reconcile",
            {
                "X-Request-SHA256": request.request_hash,
                "Idempotency-Key": ORDER_KEY,
                "X-Fencing-Token": "37",
            },
            b"{}",
        )
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://user:unsafe@example.org",
        "file:///test",
        "https://localhost?a=b",
        "https://localhost#fragment",
    ],
)
def test_http_rejects_untrusted_destinations_before_opening_a_connection(url):
    with pytest.raises(ValueError, match="trusted"):
        HttpSideEffects(url, DESTINATION)
