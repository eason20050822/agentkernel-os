"""Cross-check independent observations and derive every displayed measurement offline."""

from __future__ import annotations

import json
import re
from collections import Counter
from itertools import pairwise

from backend.kernel.vmm import VMM
from backend.models import Step
from backend.providers.base import Request

from .experiment import STAGES
from .service import SAMPLING, sha
from .worker import FORK_PROMPT, GGUF_SHA256, MODEL, STEPS, batch, incident


def require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def seconds(microseconds: int) -> float:
    return round(microseconds / 1_000_000, 6)


def duration(row: dict) -> float:
    return seconds(row["end_us"] - row["start_us"])


def events(run: dict, kind: str) -> list[dict]:
    return [e for e in run["events"] if e["kind"] == kind]


def keys(run: dict, kind: str) -> list[str]:
    return [e["step"] for e in events(run, kind)]


def verify_body(row: dict, step: Step, context: str) -> None:
    """Rebuild the bytes the proxy sent, including roles and the full VMM window."""
    user = Request(step.prompt, context, step.agent, "fast", step.evidence, row["key"]).message
    body = {
        "model": MODEL,
        "messages": [{"role": "system", "content": context}, {"role": "user", "content": user}],
        "stream": False,
        **SAMPLING,
    }
    require(user == row["user"] and sha(context.encode()) == row["context_sha256"], "input drift")
    require(
        sha(json.dumps(body, ensure_ascii=False).encode()) == row["request_sha256"],
        "forwarded request digest mismatch",
    )


def verify_inputs(rows: list[dict]) -> None:
    by_key = {row["key"]: row for row in rows}
    for group in ("hold", "lend"):
        for rid, spec in batch(group).items():
            request = by_key.get(f"{rid}:answer:llm", by_key[f"{group}-0:answer:llm"])
            verify_body(request, spec.steps[0], spec.system)
    spec = incident()
    for rid in ("case", "fresh", "branch"):
        memory = VMM(spec.budget, spec.policy)
        memory.put("system", spec.system, pinned=True)
        for i, step in enumerate(spec.steps):
            # The fork inherits its prefix; no branch requests should exist before the cut.
            source = "case" if rid == "branch" and i < 3 else rid
            if rid == "branch" and i == 3:
                step = step.model_copy(update={"prompt": FORK_PROMPT})
            row = by_key[f"{source}:{step.key}:llm"]
            verify_body(row, step, memory.window("", None).text)
            memory.put(
                f"step.{step.key}", f"[{step.key}] {row['output']}", importance=step.importance
            )


def verify_proxy(data: dict) -> dict:
    rows, workers = data["proxy"], data["workers"]
    require(set(workers) == set(STAGES), "stage roster changed")
    last = 0
    for stage in STAGES:
        worker = workers[stage]
        require(last <= worker["start_us"] < worker["end_us"], "worker order or duration")
        last = worker["end_us"]
        if stage != "kill":
            require(worker["exit"] == 0, f"{stage} worker failed")
    expected = {
        "kill": ("case", STEPS[:3]),
        "resume": ("case", STEPS[3:]),
        "fresh": ("fresh", STEPS),
        "fork": ("branch", STEPS[3:]),
    }
    by_stage = {stage: [r for r in rows if r["stage"] == stage] for stage in STAGES}
    require(len(rows) == 21, "expected 6 original + 6 control + 3 fork + 6 batch POSTs")
    starts = [row["start_us"] for row in rows]
    require(starts == sorted(starts), "proxy log is not in arrival order")
    for stage, (rid, steps) in expected.items():
        observed = [r["key"] for r in by_stage[stage]]
        require(observed == [f"{rid}:{s}:llm" for s in steps], f"{stage} order or duplicate")
        serial = by_stage[stage]
        require(
            all(a["end_us"] <= b["start_us"] for a, b in pairwise(serial)),
            f"{stage} has overlapping dependent steps",
        )
    for group in ("hold", "lend"):
        expected_keys = [f"{group}-{i}:answer:llm" for i in (0, 8, 9)]
        require(sorted(r["key"] for r in by_stage[group]) == expected_keys, "singleflight count")
    receipts = {}
    for rid, run in data["runs"].items():
        ev = run["events"]
        seq = [e["seq"] for e in ev]
        require(seq == sorted(set(seq)), "reordered or duplicated event sequence")
        require(
            ev[0]["kind"] == "run.created" and ev[-1]["kind"] == "run.completed", "unfinished DAG"
        )
        require(not any(e["kind"].endswith(".failed") for e in ev), "unexpected error")
        outputs = [(e["step"], e["output_sha256"]) for e in events(run, "llm.completed")]
        require(
            outputs == [(e["step"], e["output_sha256"]) for e in events(run, "step.completed")],
            "committed step output does not match its model receipt",
        )
        for r in events(run, "llm.completed"):
            require(r["key"] == f"{rid}:{r['step']}:llm" and r["model"] == MODEL, "wrong receipt")
            if not r["cached"]:
                require(r["key"] not in receipts, "duplicate receipt")
                receipts[r["key"]] = r
            else:
                require(r["prompt_tokens"] == r["completion_tokens"] == 0, "billed cache hit")
    require(Counter(receipts.keys()) == Counter(r["key"] for r in rows), "HTTP / WAL mismatch")
    require(len({r["response_id"] for r in rows}) == len(rows), "duplicate response ID")
    for n, row in enumerate(rows, 1):
        worker = workers[row["stage"]]
        require(row["id"] == n and row["status"] == 200 and row["model"] == MODEL, "HTTP identity")
        require(
            worker["start_us"] <= row["start_us"] < row["end_us"] <= worker["end_us"],
            "HTTP clock outside worker",
        )
        receipt = receipts[row["key"]]
        require(
            row["output"].strip() and sha(row["output"].encode()) == row["output_sha256"],
            "output digest",
        )
        for attr in ("response_sha256", "request_sha256", "context_sha256"):
            require(re.fullmatch("[0-9a-f]{64}", row[attr]), "invalid digest")
        for attr in ("prompt_tokens", "completion_tokens"):
            require(type(row[attr]) is int and row[attr] > 0, "missing HTTP usage")
        timings = row["timings"]
        require(
            timings["cache_n"] == 0
            and timings["prompt_n"] == row["prompt_tokens"]
            and timings["predicted_n"] == row["completion_tokens"]
            and timings["prompt_ms"] > 0
            and timings["predicted_ms"] > 0,
            "missing inference timings or unexpected prompt reuse",
        )
        for attr in ("prompt_tokens", "completion_tokens", "output_sha256"):
            require(receipt[attr] == row[attr], f"receipt mismatch: {attr}")
    return by_stage


def verify_kill(data: dict, rows: dict) -> dict:
    killed, resumed, fresh = (data["workers"][s] for s in ("kill", "resume", "fresh"))
    case = data["runs"]["case"]
    win = data["host"]["os"] == "Windows"
    require(
        (killed["method"], killed["exit"]) == (("TerminateProcess", 1) if win else ("SIGKILL", -9))
        and killed["pid"] != resumed["pid"]
        and killed["pid"] > 0,
        "OS termination or restart identity",
    )
    require(
        killed["mode"] == "wal"
        and killed["synchronous"] == 2
        and killed["transaction"]
        and killed["wal_bytes_after_kill"] > 32
        and killed["http_requests"] == 3
        and rows["kill"][-1]["end_us"] <= killed["kill_us"] <= killed["end_us"],
        "missing WAL or kill evidence",
    )
    require(
        killed["staged_kind"] == "llm.started" and killed["staged_step"] == STEPS[3],
        "not inside step 4 dispatch",
    )
    for run in (case, data["runs"]["fresh"]):
        for kind in ("llm.started", "llm.completed", "step.completed", "tool.completed"):
            require(keys(run, kind) == STEPS, f"expected exactly six {kind} events")
    prefix = events(case, "llm.completed")[:3]
    require(
        killed["receipts"] == [{k: e[k] for k in ("step", "seq", "hash")} for e in prefix],
        "WAL prefix changed after recovery",
    )
    head = events(case, "tool.completed")[3]
    require(
        killed["head"] == {k: head[k] for k in ("step", "seq", "hash", "kind")}, "observer head"
    )
    (recovered,) = events(case, "run.recovered")
    (resumed_step,) = events(case, "step.resumed")
    require(
        head["seq"] + 1 == killed["staged_seq"] == recovered["seq"]
        # EventStore serializes map keys canonically, not in execution order.
        and sorted(recovered["completed"]) == sorted(STEPS[:3])
        and recovered["reused_llm"] == 3
        and recovered["reused_tools"] == 4
        and resumed_step["step"] == STEPS[3]
        and resumed_step["reuse_tool"]
        and not resumed_step["reuse_llm"],
        "uncommitted event survived or wrong resume point",
    )
    prompt = sum(r["prompt_tokens"] for r in rows["kill"])
    completion = sum(r["completion_tokens"] for r in rows["kill"])
    require(recovered["replay_tokens"] == prompt + completion, "recovered token count")
    return {
        "prefix_http_s": seconds(sum(r["end_us"] - r["start_us"] for r in rows["kill"])),
        "prefix_engine_s": round(
            sum(r["timings"]["prompt_ms"] + r["timings"]["predicted_ms"] for r in rows["kill"])
            / 1000,
            6,
        ),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "duplicate_prefix_requests": sum(
            r["key"].split(":")[1] in STEPS[:3] for r in rows["resume"]
        ),
        "fresh_wall_s": duration(fresh),
        "resume_wall_s": duration(resumed),
        "restart_saved_s": round(duration(fresh) - duration(resumed), 6),
        "matched_control_requests": sum(
            a["request_sha256"] == b["request_sha256"]
            for a, b in zip(rows["kill"] + rows["resume"], rows["fresh"], strict=True)
        ),
    }


def verify_batch(data: dict, group: str, calls: list[dict]) -> dict:
    scheduler = data["workers"][group]["scheduler"]
    coalesced = []
    answers = []
    for i, rid in enumerate(batch(group)):
        run = data["runs"][rid]
        (receipt,) = events(run, "llm.completed")
        require(receipt["cached"] == (1 <= i <= 7), "wrong shared vs independent cache hit")
        if i < 8:
            answers.append(receipt["output_sha256"])
        if receipt["coalesced"]:
            coalesced.append(rid)
    yielded = scheduler["slot_yields"]
    require(
        len(set(answers)) == 1
        and scheduler["concurrency"] == scheduler["peak_running"] == 2
        and scheduler["started"] == scheduler["completed"] == 10
        and scheduler["running"] == scheduler["parked"] == scheduler["ready"] == 0,
        "incomplete batch or slot accounting",
    )
    if group == "lend":
        require(
            scheduler["max_parked"] == 8
            and scheduler["peak_parked"] == yielded == len(coalesced) == 7,
            "missing lent slots or followers",
        )
    else:
        require(scheduler["max_parked"] == yielded == 0, "invalid hold control")
    leader, one, two = sorted(calls, key=lambda r: r["key"])
    base = min(r["start_us"] for r in calls)
    early = sum(r["end_us"] < leader["end_us"] for r in (one, two))
    require(duration(leader) >= 1, "shared inference must be at least one second")
    if group == "hold":
        require(min(one["start_us"], two["start_us"]) >= leader["end_us"], "control did not block")
    else:
        require(early == 2, "independent calls did not finish ahead of the shared call")
    return {
        "shared_http": sum(int(r["key"].split(":")[0].split("-")[-1]) < 8 for r in calls),
        "total_http": len(calls),
        "coalesced": len(coalesced),
        "slot_yields": yielded,
        "peak_running": scheduler["peak_running"],
        "independent_finished_first": early,
        "timeline": [
            {"start_s": seconds(r["start_us"] - base), "end_s": seconds(r["end_us"] - base)}
            for r in (leader, one, two)
        ],
    }


def verify_fork(data: dict, calls: list[dict]) -> dict:
    case, branch = (data["runs"][rid] for rid in ("case", "branch"))
    require(
        branch["parent_id"] == "case"
        and branch["fork_step"] == STEPS[3]
        and branch["fork_seq"] == events(case, "step.started")[3]["seq"]
        and data["integrity"]["parent_before_fork"] == case["head_hash"],
        "fork cut or parent changed",
    )
    inherited = sorted(events(branch, "step.inherited"), key=lambda e: e["source_seq"])
    for e, parent in zip(inherited, events(case, "step.completed")[:3], strict=True):
        require(
            e["source_seq"] == parent["seq"]
            and e["inherited_from"] == "case"
            and e["output_sha256"] == parent["output_sha256"]
            and e["step"] == parent["step"],
            "wrong inherited receipt",
        )
    require(data["fork_prompt"] == FORK_PROMPT and FORK_PROMPT in calls[0]["user"], "prompt edit")
    for kind in ("step.started", "llm.completed", "step.completed", "tool.completed"):
        require(keys(branch, kind) == STEPS[3:], f"wrong fork work: {kind}")
    return {
        "inherited": [e["step"] for e in inherited],
        "rerun": keys(branch, "step.started"),
        "http": len(calls),
        "cut_seq": branch["fork_seq"],
    }


def analyze(data: dict) -> dict:
    engine = data["engine"]
    require(
        data["schema"] == 1
        and engine["sha256"] == GGUF_SHA256
        and engine["bytes"] == 4_683_073_536
        and engine["model"] == MODEL
        and engine["sampling"] == SAMPLING
        and re.fullmatch("[0-9a-f]{64}", engine["server_sha256"])
        and "--no-cache-prompt" in engine["flags"]
        and engine["flags"][engine["flags"].index("--parallel") + 1] == "2",
        "unverified model",
    )
    require(data["steps"] == [s.model_dump(mode="json") for s in incident().steps], "DAG changed")
    audit = data["integrity"]
    require(
        audit["replays"] == len(data["runs"]) == 23
        and audit["sqlite"] == "ok"
        and audit["foreign_key_errors"] == 0,
        "integrity check",
    )
    rows = verify_proxy(data)
    verify_inputs(data["proxy"])
    for stage in ("hold", "lend"):
        rows[stage].sort(key=lambda r: r["key"])
    require(
        [r["request_sha256"] for r in rows["hold"]] == [r["request_sha256"] for r in rows["lend"]],
        "hold and lend workloads differ",
    )
    require(
        rows["resume"][0]["context_sha256"] == rows["fork"][0]["context_sha256"],
        "fork changed the prefix context",
    )
    require(
        [r["user"] for r in rows["resume"][1:]] == [r["user"] for r in rows["fork"][1:]],
        "more than one prompt changed",
    )
    return {
        "recovery": verify_kill(data, rows),
        "hold": verify_batch(data, "hold", rows["hold"]),
        "lend": verify_batch(data, "lend", rows["lend"]),
        "fork": verify_fork(data, rows["fork"]),
    }
