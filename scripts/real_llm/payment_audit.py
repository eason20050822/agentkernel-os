"""Offline cross-check of raw HTTP bodies, the kill boundary, event chain and ledger."""

from __future__ import annotations

import json
import re
from datetime import datetime

from backend.chaos.ledger_audit import require, verify_ledger
from backend.chaos.windows import AFTER, legacy_command
from backend.kernel.intent_log import AMBIGUOUS, PREPARED, RECONCILING
from backend.kernel.journal import GENESIS, apply, digest, digest_json, empty_state, encode
from backend.kernel.vmm import VMM

from .evidence import verify_body
from .payment_worker import CENTS, KEYS, ORDER_KEY, PAIR_ORDER, RUN_ID, workflow
from .service import SAMPLING, sha
from .worker import GGUF_SHA256, MODEL


def trace(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e["kind"] == kind]


def outbox(state: dict) -> list[dict]:
    claim = state["steps"]["pay"].get("outbox")
    return [{"run_id": RUN_ID, "step": "pay", **claim}] if claim else []


def replay(case: dict) -> None:
    local = case["local"]
    kill = case["workers"]["kill"]
    visible = kill["local_before"]
    require(visible == kill["local_after"], "kill changed committed WAL")
    require(visible["mode"] == "wal" and visible["run_id"] == RUN_ID, "wrong run snapshot")
    state, head = empty_state(), GENESIS
    events = local["events"]
    require(0 < visible["head_seq"] < len(events), "missing cut point")
    prefix = []
    for seq, event in enumerate(events, 1):
        row = event.copy()
        observed = row.pop("event_hash")
        require(
            row["run_id"] == RUN_ID
            and row["seq_id"] == seq
            and row["prev_hash"] == head
            and digest(row) == observed,
            "local journal chain",
        )
        if row["kind"] == "step.started":
            require(row["payload"]["checkpoint_hash"] == digest(state), "input checkpoint")
        apply(state, row)
        require(row["state_hash"] == digest(state), "replayed projection")
        head = observed
        prefix.append({k: event[k] for k in ("seq_id", "step", "kind", "event_hash")})
        if seq == visible["head_seq"]:
            require(
                visible["head_hash"] == head
                and visible["status"] == state["status"] == "running"
                and visible["last_event"] == prefix[-1]
                and (event["step"], event["kind"]) == ("pay", "tool.started")
                and visible["llm_receipts"] == trace(prefix, "llm.completed")
                and [x["step"] for x in visible["llm_receipts"]] == KEYS[:3]
                and visible["tool_receipts"] == trace(prefix, "tool.completed") == []
                and visible["completed"]
                == [x["step"] for x in trace(prefix, "step.completed")]
                == KEYS[:3]
                and visible["outbox"] == outbox(state)
                and events[seq]["kind"] == "run.recovered",
                "missing durable cut before recovery",
            )
    spec = workflow(case["policy"], case["arm"])
    require(
        digest(spec.model_dump(mode="json")) == state["spec_hash"]
        and local["head_hash"] == head
        and state["status"] == local["status"]
        and local["outbox"] == outbox(state)
        and state["recoveries"] == 1
        and not trace(events, "run.crashed"),
        "local head or recovery mismatch",
    )
    (recovered,) = trace(events, "run.recovered")
    prefix_usage = sum(
        row["input_tokens"] + row["output_tokens"] for row in trace(events, "llm.completed")[:3]
    )
    review = dict(recovered["payload"])
    review["completed"] = sorted(review["completed"])
    require(
        review
        == {
            "completed": sorted(KEYS[:3]),
            "reused_llm": 3,
            "reused_tools": 0,
            "replay_tokens": prefix_usage,
        },
        "wrong recovered receipts",
    )


def process_facts(case: dict, windows: bool, previous: int) -> None:
    k, r = (case["workers"][phase] for phase in ("kill", "resume"))
    for worker, phase in ((k, "kill"), (r, "resume")):
        require(
            worker["phase"] == phase
            and worker["policy"] == case["policy"]
            and worker["arm"] == case["arm"]
            and worker["pid"] > 0
            and worker["journal_mode"] == "wal"
            and worker["synchronous"] == 2,
            "wrong process identity or WAL durability",
        )
    require(
        k["method"] == ("TerminateProcess" if windows else "SIGKILL")
        and k["exit"] == (1 if windows else -9)
        and k["window"] == AFTER
        and k["wal_bytes_after_kill"] > 0
        and k["pid"] != r["pid"]
        and r["exit"] == 0
        and r["pending"] == []
        and r["status"] == case["local"]["status"]
        and r["queue"] == len(case["local"]["review_queue"])
        and previous
        <= k["start_us"]
        < k["observed_us"]
        <= k["kill_us"]
        < k["dead_us"]
        <= k["end_us"]
        <= r["start_us"]
        < r["end_us"],
        "writer death or restart order",
    )
    for checks in (case["local"]["checks"], case["gateway_checks"]):
        require(
            checks
            == {"sqlite": "ok", "foreign_key_errors": 0, "journal_mode": "wal", "synchronous": 2},
            "SQLite integrity",
        )


def model_calls(case: dict, posts: list[dict], held: bool) -> None:
    events = case["local"]["events"]
    steps = KEYS[:3] if held else KEYS
    for kind in ("llm.started", "llm.completed", "step.completed"):
        require([e["step"] for e in trace(events, kind)] == steps, f"wrong {kind} frontier")
    require(
        [e["step"] for e in trace(events, "step.started")] == (KEYS[:4] if held else KEYS)
        and [e["step"] for e in trace(events, "step.resumed")] == ([] if held else ["pay"]),
        "resumed wrong DAG frontier",
    )
    require(len(posts) == len(steps), "duplicate or missing model request")
    spec = workflow(case["policy"], case["arm"])
    memory = VMM(spec.budget, spec.policy)
    memory.put("system", spec.system, pinned=True)
    starts = trace(events, "step.started")
    receipts = trace(events, "llm.completed")
    previous = 0
    for i, post in enumerate(posts):
        step = spec.steps[i]
        phase = "kill" if i < 3 else "resume"
        stage = f"{case['policy']}/{case['arm']}/{phase}"
        process = case["workers"][phase]
        key = f"{RUN_ID}:{step.key}:llm"
        require(
            post["stage"] == stage
            and post["key"] == key
            and post["model"] == MODEL
            and post["status"] == 200
            and max(previous, process["start_us"])
            <= post["start_us"]
            < post["end_us"]
            <= process["end_us"],
            "model proxy timeline",
        )
        previous = post["end_us"]
        context = memory.window("", None).text
        require(starts[i]["payload"]["context"] == context, "different VMM input")
        tool_output = (
            trace(events, "tool.completed")[0]["payload"]["output"] if step.key == "pay" else ""
        )
        verify_body(post, step.model_copy(update={"evidence": tool_output}), context)
        require(
            sha(post["request_body"].encode()) == post["request_sha256"]
            and sha(post["response_body"].encode()) == post["response_sha256"]
            and sha(post["output"].encode()) == post["output_sha256"],
            "changed HTTP body",
        )
        result = json.loads(post["response_body"])
        (choice,) = result["choices"]
        usage = result["usage"]
        event = receipts[i]
        payload = event["payload"]
        require(
            result["id"] == post["response_id"]
            and result["model"] == MODEL == payload["model"]
            and choice["message"]["content"] == payload["output"] == post["output"]
            and choice["finish_reason"] == post["finish"] == "stop"
            and post["prompt_tokens"] == usage["prompt_tokens"] == event["input_tokens"] > 0
            and post["completion_tokens"]
            == usage["completion_tokens"]
            == event["output_tokens"]
            > 0
            and post["timings"] == result["timings"]
            and post["timings"]["predicted_ms"] > 0
            and payload["effect_key"] == key
            and not payload["cached"]
            and not payload["coalesced"],
            "model usage, output or cache mismatch",
        )
        memory.put(f"step.{step.key}", f"[{step.key}] {post['output']}", importance=step.importance)


def payment_calls(case: dict, posts: list[dict], held: bool) -> None:
    arm, policy = case["arm"], case["policy"]
    workers = case["workers"]
    k, r = workers["kill"], workers["resume"]
    before = verify_ledger(k["ledger_before"])[ORDER_KEY]
    accounts = verify_ledger(case["ledger"])
    require(len(accounts) == len(k["ledger_before"]["orders"]) == 1, "unexpected ledger scope")
    item = accounts[ORDER_KEY]
    order, operations, debits = item["order"], item["operations"], item["debits"]
    require(
        before["operations"] == operations[:1]
        and before["debits"] == debits[:1]
        and before["order"]["debited"] == CENTS
        and all(
            before["order"][key] == order[key]
            for key in ("key", "policy", "cents", "request_hash", "require_token")
        )
        and order["cents"] == CENTS
        and order["policy"] == policy
        and order["require_token"] == int(arm == "v3"),
        "order changed at restart",
    )
    events = case["local"]["events"]
    starts = trace(events, "tool.started")
    approvals = trace(events, "llm.completed")[2]["payload"]["output"]
    command = legacy_command(workflow(policy, arm).steps[3], {"approve": approvals}, policy)
    request_hash = digest_json(command)
    expected = ["APPLIED"]
    if not held:
        if policy == "idempotent":
            expected.append("REPLAYED")
        else:
            expected.append("FOUND" if arm == "v3" else "APPLIED")
    require([op["outcome"] for op in operations] == expected, "unexpected gateway effects")
    claims = trace(events, PREPARED)
    require(
        len(starts) == len(operations) == len(case["payment_proxy"])
        and len(claims) == (len(starts) if arm == "v3" else 0)
        and len(trace(events, RECONCILING)) == int("FOUND" in expected)
        and all(s["step"] == "pay" and s["payload"]["effect_key"] == ORDER_KEY for s in starts),
        "intent, reconciliation or attempt count",
    )
    for i, (op, post) in enumerate(zip(operations, case["payment_proxy"], strict=True)):
        headers = {"Idempotency-Key": ORDER_KEY, "X-Request-SHA256": request_hash}
        receipt = debits[op["debit_id"] - 1]["receipt"]
        if arm == "v3":
            epoch = claims[i]["seq_id"]
            headers["X-Fencing-Token"] = str(epoch)
            require(op["token"] == epoch == starts[i]["payload"]["fencing_token"], "stale dispatch")
            body = {
                "status": "APPLIED",
                "idempotency_key": ORDER_KEY,
                "fencing_token": epoch,
                "request_hash": request_hash,
                "output": receipt,
            }
        else:
            body = {"receipt": receipt, "outcome": op["outcome"]}
        action = "reconcile" if op["outcome"] == "FOUND" else "execute"
        require(
            post["headers"] == headers
            and post["generation"] == post["seq"] == op["generation"] == i + 1
            and post["action"] == op["action"] == action
            and op["request_hash"] == request_hash
            and post["request_body"] == ("{}" if action == "reconcile" else command)
            and post["response_body"] == encode(body)
            and post["request_sha256"] == sha(post["request_body"].encode())
            and post["response_sha256"] == sha(post["response_body"].encode())
            and post["status"] == op["code"] == 200
            and post["start_us"] < post["upstream_us"] <= post["end_us"],
            "mismatched proxy request, token, response or operation",
        )
        if i == 0:
            require(
                post["delivery"] == "withheld"
                and posts[2]["end_us"] <= post["start_us"]
                and post["upstream_us"] <= k["observed_us"]
                and k["dead_us"] <= post["end_us"] <= k["end_us"],
                "no physical response barrier",
            )
        else:
            require(
                post["delivery"] == "forwarded"
                and r["start_us"] <= post["start_us"]
                and post["end_us"] <= posts[3]["start_us"],
                "lost causal order at recovery",
            )
    local = case["local"]
    require(
        local["status"] == (AMBIGUOUS if held else "completed")
        and events[-1]["kind"] == ("run.suspended" if held else "run.completed")
        and len(trace(events, AMBIGUOUS)) == int(held)
        and len(trace(events, "tool.completed")) == int(not held)
        and local["review_queue"] == (local["outbox"] if held else []),
        "wrong terminal state",
    )
    if held:
        require(local["outbox"][0]["phase"] == AMBIGUOUS, "unsafe automatic restart")
    else:
        (event,) = trace(events, "tool.completed")
        payload = event["payload"]
        require(
            payload["output"] == debits[-1]["receipt"]
            and payload["effect_key"] == ORDER_KEY
            and payload["attempt"] == 2
            and not payload["overridden"]
            and payload.get("source", "legacy")
            == (
                "legacy"
                if arm == "v2"
                else ("reconcile" if policy == "queryable" else "idempotent_replay")
            ),
            "unjustified local tool receipt",
        )


def case_metrics(case: dict, posts: list[dict]) -> dict:
    k, r = case["workers"]["kill"], case["workers"]["resume"]
    ledger, local = case["ledger"], case["local"]
    events, requests = local["events"], case["payment_proxy"]
    receipts = trace(events, "tool.completed")
    first = requests[0]
    return {
        "status": local["status"],
        "source": receipts[0]["payload"].get("source", "legacy") if receipts else "review",
        "executes": sum(p["action"] == "execute" for p in requests),
        "queries": sum(p["action"] == "reconcile" for p in requests),
        "debits": len(ledger["debits"]),
        "duplicate_debits": max(0, len(ledger["debits"]) - 1),
        "debited_cents": ledger["orders"][0]["debited"],
        "operations": [op["outcome"] for op in ledger["operations"]],
        "intent_seq": [e["seq_id"] for e in trace(events, PREPARED)],
        "cut_seq": k["local_before"]["head_seq"],
        "recover_seq": trace(events, "run.recovered")[0]["seq_id"],
        "decision_seq": (receipts or trace(events, AMBIGUOUS))[0]["seq_id"],
        "review_count": len(local["review_queue"]),
        "completed_steps": len(trace(events, "step.completed")),
        "kill_gap_ms": round((k["kill_us"] - first["upstream_us"]) / 1000, 3),
        "restart_ms": round((r["end_us"] - r["start_us"]) / 1000, 3),
        "model_posts": len(posts),
        "prompt_tokens": sum(p["prompt_tokens"] for p in posts),
        "completion_tokens": sum(p["completion_tokens"] for p in posts),
        "model_seconds": round(sum(p["end_us"] - p["start_us"] for p in posts) / 1e6, 6),
        "repeated_prefix": sum(p["key"] in {r["key"] for r in posts[:3]} for p in posts[3:]),
    }


def analyze(data: dict) -> dict:
    engine = data["engine"]
    require(
        data["schema"] == 3
        and data["steps"] == KEYS
        and data["amount_cents"] == CENTS
        and datetime.fromisoformat(data["started_utc"])
        < datetime.fromisoformat(data["finished_utc"])
        and engine["model"] == MODEL
        and engine["sha256"] == GGUF_SHA256
        and engine["bytes"] == 4683073536
        and "--device" in engine["flags"]
        and engine["device"]
        and re.fullmatch("[0-9a-f]{64}", engine["server_sha256"])
        and engine["build"].startswith("version:")
        and engine["sampling"] == SAMPLING
        and {"--offline", "--no-cache-prompt", "--no-agent", "--no-ui"}.issubset(engine["flags"]),
        "unknown study, model or serving configuration",
    )
    require(
        tuple((c["policy"], c["arm"]) for c in data["cases"]) == PAIR_ORDER,
        "incomplete pairs",
    )
    rows = data["model_proxy"]
    require(
        [p["id"] for p in rows] == list(range(1, len(rows) + 1))
        and len(set(r["response_id"] for r in rows)) == len(rows),
        "model proxy response IDs or sequence",
    )
    position, last = 0, 0
    comparisons = {}
    for case in data["cases"]:
        policy, arm = case["policy"], case["arm"]
        held = policy == "non_idempotent" and arm == "v3"
        size = 3 if held else 6
        posts = rows[position : position + size]
        position += size
        process_facts(case, data["host"]["os"] == "Windows", last)
        replay(case)
        model_calls(case, posts, held)
        payment_calls(case, posts, held)
        last = case["workers"]["resume"]["end_us"]
        comparisons.setdefault(policy, {})[arm] = case_metrics(case, posts)
    require(position == len(rows), "unattributed model traffic")
    return {
        "model": MODEL,
        "method": data["cases"][0]["workers"]["kill"]["method"],
        "amount_cents": CENTS,
        "kills": len(data["cases"]),
        "model_posts": len(rows),
        "gateway_posts": sum(len(c["payment_proxy"]) for c in data["cases"]),
        "prompt_tokens": sum(p["prompt_tokens"] for p in rows),
        "completion_tokens": sum(p["completion_tokens"] for p in rows),
        "model_seconds": round(sum(p["end_us"] - p["start_us"] for p in rows) / 1e6, 6),
        "comparisons": comparisons,
    }
