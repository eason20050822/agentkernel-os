"""Verify public simulator recordings offline with python -m scripts.verify_recordings.

Checks internal consistency of the exported data. The public bundles include
memory digests only. The private SQLite images and authenticity are out of scope.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from backend.fleet import MEMORY_FIELDS, Fleet
from backend.kernel.effects import nano
from backend.kernel.journal import GENESIS, Doc, IntegrityError, apply, digest, empty_state, encode
from backend.kernel.router import Router
from backend.kernel.tokens import count_tokens
from backend.models import ForkRequest, RunSpec
from backend.providers.simulator import Simulator
from backend.telemetry import chrome_trace, derive_spans
from backend.workflows import SCENARIOS, scenario

DATA_DIR = Path(__file__).resolve().parents[1] / "frontend" / "src" / "data"
SUMMARY = (
    "run_id",
    "title",
    "status",
    "created_ms",
    "updated_ms",
    "head_seq",
    "parent_id",
    "fork_step",
)
USAGE = ("input_tokens", "output_tokens", "cost_nano", "baseline_nano", "saved_tokens")
PRIVATE = re.compile(
    r'(?:\b|_)(?:api[_-]?key|authorization|cookie|password|secret|access[_-]?token|base[_-]?url)"?\s*[:=]'
    r"|\bbearer\s+\S+|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{8,}|-----BEGIN [\w ]*PRIVATE KEY"
    r"|https?://|[a-z]:[\\/]|/(?:Users|home)/",
    re.I,
)


class RecordingError(ValueError):
    """Diagnostics must never interpolate untrusted keys, values or parser errors."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise RecordingError(reason)


@contextmanager
def _at(location: str) -> Iterator[None]:
    try:
        yield
    except RecordingError as error:
        raise RecordingError(f"{location}: {error}") from None
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        ArithmeticError,
        RecursionError,
        IntegrityError,
    ):
        raise RecordingError(f"{location}: invalid or missing recording data") from None


def _unique(pairs: list[tuple[str, object]]) -> Doc:
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON key")
    return result


def _read(path: Path) -> Doc:
    _require(path.is_file() and not path.is_symlink(), "expected a regular file")
    doc = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    _require(isinstance(doc, dict), "expected a JSON object")
    # Inspect decoded JSON too, so Unicode escapes cannot hide private markers.
    _require(not PRIVATE.search(encode(doc)), "possible credential or private endpoint")
    return doc


def _charges(event: Doc, router: Router) -> None:
    if event["kind"] not in {"llm.completed", "llm.failed"}:
        _require(not any(event[k] for k in USAGE), "unexpected non-model charge")
        return
    data = event["payload"]
    before, after = event["input_tokens"], event["output_tokens"]
    _require(event["cost_nano"] == nano(router.cost(data["tier"], before, after)), "cost_nano")
    if data.get("cached"):
        _require(before == after == 0, "billed cache hit")
        after = count_tokens(data["output"])
        before = event["saved_tokens"] - after
    else:
        _require(event["saved_tokens"] == 0, "unexpected token savings")
    _require(event["baseline_nano"] == nano(router.baseline_cost(before, after)), "baseline_nano")


def _spans(trace: Doc) -> None:
    events, spans, state = trace["events"], trace["spans"], trace["state"]
    expected = derive_spans(trace, events)
    _require(len(spans) == len(expected), "span count")
    for i, span in enumerate(expected):
        _require(encode(span) == encode(spans[i]) and span["end_seq"] is not None, f"spans[{i}]")
    _require(sum(s["cost_nano"] for s in spans) == state["cost_nano"], "span cost ledger")
    billed = state["input_tokens"] + state["output_tokens"]
    _require(sum(s["tokens"] for s in spans) == billed, "span token ledger")

    # Full simulator bundles contain public fixtures. Timeline exports should
    # include metadata only, even if an event label or model name changes.
    exported = encode(chrome_trace(trace, events))
    private = ("prompt", "context", "evidence", "output", "tool_result", "effect_key")
    _require(not any(f'"{key}":' in exported for key in private), "private field in Chrome Trace")
    for row in [*trace["spec"]["steps"], *(e["payload"] for e in events)]:
        for key in private:
            if row.get(key):
                _require(encode(row[key])[1:-1] not in exported, "body text in Chrome Trace")


def _replay(trace: Doc, rid: str) -> None:
    events, spec = trace["events"], trace["spec"]
    _require(
        trace.keys() == {*SUMMARY, "spec", "state", "events", "spans", "fork_seq", "head_hash"},
        "trace fields",
    )
    _require(trace["run_id"] == rid and trace["title"] == spec["title"], "trace identity")
    _require(
        events[0]["kind"] == "run.created" and events[-1]["kind"] == "run.completed", "run bounds"
    )
    created = events[0]["payload"]
    for key in ("title", "parent_id", "fork_step", "fork_seq"):
        _require(created.get(key) == trace[key], f"run.created {key}")
    steps = {step["key"]: step for step in spec["steps"]}
    _require(created["step_count"] == events[-1]["payload"]["steps"] == len(steps), "DAG size")
    state, router = empty_state(), Router()
    previous, last, stamp = GENESIS, 0, trace["created_ms"]
    for i, event in enumerate(events):
        with _at(f"events[{i}]"):
            seq, at, data = event["seq_id"], event["at_ms"], event["payload"]
            _require(
                type(seq) is int and seq > last and event["run_id"] == rid, "sequence or owner"
            )
            _require(type(at) is int and at >= stamp and event["duration_ms"] >= 0, "time order")
            record = event.copy()
            actual = record.pop("event_hash")
            _require(
                event["prev_hash"] == previous and digest(record) == actual, "event hash chain"
            )
            if "memory" in data or "memory_hash" in data:
                memory = data["memory"]
                _require(
                    memory["namespace"] == rid
                    and memory["policy"] == spec["policy"]
                    and 0 <= memory["l1_tokens"] <= memory["budget"] == spec["budget"]
                    and re.fullmatch("[0-9a-f]{64}", data["memory_hash"]) is not None,
                    "memory snapshot metadata",
                )
            if event["kind"] == "step.inherited":
                _require(trace["parent_id"] is not None, "inherited step in original run")
            if event["kind"] == "step.started" or "checkpoint_hash" in data:
                _require(
                    event["kind"] == "step.started" and data["checkpoint_hash"] == digest(state),
                    "input checkpoint",
                )
                step = steps[event["step"]]
                _require(
                    all(step[k] == data[k] for k in ("label", "agent", "deps", "priority"))
                    and all("completed" in state["steps"][dep] for dep in step["deps"]),
                    "DAG step or dependency order",
                )
            if event["kind"] in {"llm.completed", "step.completed", "step.inherited"}:
                _require(
                    data["tier"] in ("fast", "strong") and data["model"] == f"sim-{data['tier']}",
                    "non-simulator receipt",
                )
            apply(state, event)
            _require(digest(state) == event["state_hash"], "state hash")
            _charges(event, router)
            previous, last, stamp = actual, seq, at
    _require(
        (last, previous, stamp) == (trace["head_seq"], trace["head_hash"], trace["updated_ms"]),
        "journal head",
    )
    _require(state["spec_hash"] == digest(spec), "spec hash")
    _require(
        encode(state) == encode(trace["state"])
        and trace["status"] == state["status"] == "completed",
        "materialized state",
    )
    _require(
        state["steps"].keys() == steps.keys()
        and all("completed" in s for s in state["steps"].values()),
        "incomplete DAG",
    )
    _spans(trace)


def _branch(parent: Doc, child: Doc, branch: Doc) -> None:
    _require(branch.keys() == {"run_id", "request"}, "fork fields")
    request = ForkRequest.model_validate(branch["request"])
    spec = request.apply(RunSpec.model_validate(parent["spec"]))
    _require(encode(spec.model_dump(mode="json")) == encode(child["spec"]), "fork request")
    cut = parent["state"]["steps"][request.step]["start"]
    _require(
        child["parent_id"] == parent["run_id"]
        and child["fork_step"] == request.step
        and child["fork_seq"] == cut,
        "fork checkpoint",
    )
    inherited, memory = {}, {}
    for event in parent["events"]:
        if event["seq_id"] >= cut:
            break
        if "memory" in event["payload"]:
            memory = event["payload"]["memory"]
        if event["kind"] == "step.completed":
            data = {k: v for k, v in event["payload"].items() if k not in {"memory", "memory_hash"}}
            inherited[event["step"]] = {
                **data,
                "inherited_from": parent["run_id"],
                "source_seq": event["seq_id"],
            }
    actual = {e["step"]: e["payload"] for e in child["events"] if e["kind"] == "step.inherited"}
    _require(encode(inherited) == encode(actual), "inherited receipts")
    _require(
        child["events"][0]["payload"]["memory"] == {**memory, "namespace": child["run_id"]},
        "fork memory at checkpoint",
    )


def _sample(fleet: Fleet, sample: Doc, scheduler: Doc) -> None:
    # Scheduler gauges are instantaneous observations, unlike the journal counters.
    for key, limit in (
        ("running", scheduler["concurrency"]),
        ("ready", sample["planned_steps"]),
        ("active_runs", sample["submitted"] - sample["completed"]),
    ):
        _require(type(sample[key]) is int and 0 <= sample[key] <= limit, f"scheduler {key}")
    _require(0 <= sample["bucket"] <= scheduler["burst"], "scheduler bucket")
    if "max_parked" in scheduler:
        _require(
            type(sample["parked"]) is int and 0 <= sample["parked"] <= scheduler["max_parked"],
            "scheduler parked",
        )
    while fleet.window and fleet.window[0][0] <= sample["at_ms"] - 1000:
        fleet.window.popleft()
    usage = fleet.usage
    expected = {
        "submitted": usage["run.created"],
        "completed": usage["run.completed"],
        "failed": usage["run.failed"],
        "steps": usage["step.completed"],
        "retries": usage["retry.scheduled"],
        "recoveries": usage["run.recovered"],
        "llm_calls": usage["llm.started"],
        "cache_hits": usage["cache.hit"],
        "billable_tokens": usage["input_tokens"] + usage["output_tokens"],
        "tokens_per_s": sum(t for _, t, _ in fleet.window),
        "steps_per_s": sum(n for _, _, n in fleet.window),
        "memory": {k: fleet.totals[k] for k in MEMORY_FIELDS},
    }
    for key in (
        "planned_steps",
        "fast",
        "strong",
        "saved_tokens",
        "replay_tokens",
        "cost_nano",
        "baseline_nano",
    ):
        expected[key] = usage[key]
    for key, value in expected.items():
        _require(encode(sample[key]) == encode(value), f"sample {key}")


def _fleet(manifest: Doc, events: list[Doc]) -> None:
    samples, scheduler = manifest["samples"], manifest["scheduler"]
    _require(all(scheduler[k] > 0 for k in ("concurrency", "burst", "rate")), "scheduler settings")
    _require(samples[0]["seq"] == 0 and samples[-1]["seq"] == len(events), "sample coverage")
    _require(all(samples[-1][k] == 0 for k in ("running", "ready", "active_runs")), "final gauges")
    _require(samples[-1].get("parked", 0) == 0, "parked work after final sample")
    fleet, stamp, log = Fleet(), 0, []
    for i, sample in enumerate(samples):
        with _at(f"samples[{i}]"):
            seq, at = sample["seq"], sample["at_ms"]
            _require(type(seq) is int and fleet.cursor <= seq <= len(events), "sample cursor")
            _require(type(at) is int and stamp <= at, "sample time")
            _require(not seq or events[seq - 1]["at_ms"] <= at, "sample before cursor")
            _require(seq == len(events) or at <= events[seq]["at_ms"], "sample after next event")
            for event in events[fleet.cursor : seq]:
                fleet.observe(event)
                if fleet.log and fleet.log[-1]["seq_id"] == fleet.cursor:
                    log.append(fleet.log[-1])
            _sample(fleet, sample, scheduler)
            stamp = at
    _require(len(log) == len(manifest["log"]), "activity log length")
    for i, row in enumerate(log):
        _require(encode(row) == encode(manifest["log"][i]), f"log[{i}]")


def verify_recordings(data_dir: Path = DATA_DIR) -> Doc:
    """Check only fleet.json and its public trace files. Never load a runtime or database."""
    directory = data_dir / "traces"
    with _at("fleet.json"):
        manifest = _read(data_dir / "fleet.json")
        _require(
            manifest.keys()
            == {"schema", "provider", "scheduler", "runs", "samples", "log", "branches"},
            "manifest fields",
        )
        _require(
            manifest["schema"] == 1 and manifest["provider"] == Simulator.version,
            "simulator source",
        )
        runs, branches = manifest["runs"], manifest["branches"]
        _require(len(runs) == 15 and len(branches) == 3, "expected 15 runs and 3 forks")
        roots = {row["run_id"]: row for row in runs}
        children = {branch["run_id"]: pid for pid, branch in branches.items()}
        _require(
            len(roots) == 15 and len(children) == 3 and roots.keys().isdisjoint(children),
            "duplicate run",
        )
        _require(
            branches.keys() <= roots.keys()
            and {roots[p]["scenario"] for p in branches} == set(SCENARIOS),
            "fork parent coverage",
        )
        ids = [*roots, *children]
        _require(all(re.fullmatch("[0-9a-f]{32}", rid) for rid in ids), "invalid run identifier")
        _require(
            not directory.is_symlink()
            and {p.name for p in directory.glob("*.json")} == {f"{rid}.json" for rid in ids},
            "missing or orphan trace",
        )

    documents, events = {}, []
    for rid in ids:
        with _at(f"traces/{rid}.json"):
            trace = documents[rid] = _read(directory / f"{rid}.json")
            _replay(trace, rid)
            if rid in roots:
                row = roots[rid]
                _require(
                    all(trace[k] is None for k in ("parent_id", "fork_step", "fork_seq")),
                    "root linkage",
                )
                _require(
                    row == {**{k: trace[k] for k in SUMMARY}, "scenario": row["scenario"]},
                    "fleet summary",
                )
                spec = RunSpec.model_validate(trace["spec"])
                public = scenario(
                    row["scenario"],
                    seed=spec.seed,
                    policy=spec.policy,
                    budget=spec.budget,
                    inject_demo=bool(spec.injections),
                )
                _require(public.model_copy(update={"rates": spec.rates}) == spec, "public scenario")
            else:
                parent = children[rid]
                _branch(documents[parent], trace, branches[parent])
            events.extend(trace["events"])

    with _at("fleet.json"):
        events.sort(key=lambda e: e["seq_id"])
        count = sum(len(documents[rid]["events"]) for rid in roots)
        for i, event in enumerate(events):
            _require(
                event["seq_id"] == i + 1 and (event["run_id"] in roots) == (i < count),
                f"global sequence {i + 1}",
            )
        _fleet(manifest, events[:count])
    return {
        "runs": len(roots),
        "forks": len(children),
        "events": len(events),
        "samples": len(manifest["samples"]),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DATA_DIR,
        help="directory containing fleet.json and traces/ from scripts.export_demo",
    )
    args = parser.parse_args(argv)
    try:
        result = verify_recordings(args.output_dir)
    except RecordingError as error:
        print(f"Recording verification failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified simulator recordings {encode(result)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
