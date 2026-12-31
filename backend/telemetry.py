"""Read-only timeline projections. No prompt, context or result payload is exported."""

from __future__ import annotations

from collections import Counter

from .kernel.journal import Doc, digest


def derive_spans(run: Doc, events: list[Doc]) -> list[Doc]:
    """Fold a run's ordered journal (or a prefix) into spans in start order.

    Each step execution owns at most one concurrent effect or retry timer.
    Resuming opens a new parent. Only effects carry charges, including failed
    replies. A replayed receipt therefore cannot inflate usage.
    """
    trace_id = digest(run["run_id"])[:32]
    origin = run["created_ms"]
    spans: list[Doc] = []
    parents: dict[str, Doc] = {}
    children: dict[str, Doc] = {}
    attempts: Counter[str] = Counter()
    labels: dict[str, str] = {}

    def begin(event: Doc, kind: str, name: str, attempt: int) -> Doc:
        key, seq = event["step"], event["seq_id"]
        span = {
            "span_id": digest([trace_id, seq])[:16],
            "trace_id": trace_id,
            "parent_id": None if kind in {"step", "review"} else parents[key]["span_id"],
            "step": key,
            "kind": kind,
            "name": name,
            "status": "running",
            "start_ms": event["at_ms"] - origin,
            "duration_ms": 0,
            "start_seq": seq,
            "end_seq": None,
            "attempt": attempt,
            "tier": event["payload"].get("tier"),
            "tokens": 0,
            "cost_nano": 0,
            "cached": False,
            "fault": None,
        }
        spans.append(span)
        return span

    def finish(span: Doc, event: Doc, status: str) -> None:
        # Use one clock for nesting. The effect timers can include work done
        # before their start event (e.g. cache lookup).
        span.update(
            status=status,
            end_seq=event["seq_id"],
            duration_ms=event["at_ms"] - origin - span["start_ms"],
        )

    for index, event in enumerate(events):
        kind, key, data = event["kind"], event["step"], event["payload"]
        if kind in {"run.crashed", "run.recovered", "run.failed", "run.cancelled", "run.suspended"}:
            # A hard process loss leaves no crash event. Stop at the last
            # observation before recovery, excluding unobserved downtime.
            stop = events[index - 1] if kind == "run.recovered" else event
            failed = {data.get("step")} if kind == "run.crashed" else set()
            if kind in {"run.failed", "run.suspended"}:
                # Exhaustion records the reason on the run. An unretried
                # effect failure identifies the failed step among its peers.
                failed = {k for k, p in parents.items() if p["fault"]}
                if data.get("reason") in {"model_attempt_limit", "tool_attempt_limit"}:
                    # A resumed step can exhaust its budget before dispatch.
                    failed.update(parents.keys() - children.keys())
                if not failed:
                    failed = set(parents)
            for step, parent in parents.items():
                status = "error" if step in failed else "cancelled"
                if status == "error":
                    parent["fault"] = parent["fault"] or data.get("reason")
                if step in children:
                    child = children.pop(step)
                    if status == "error" and not child["fault"]:
                        child["fault"] = parent["fault"]
                    finish(child, stop, status)
                finish(parent, stop, status)
            parents.clear()
        elif kind == "step.inherited":
            span = begin(event, "step", data.get("label", key), 0)
            finish(span, event, "inherited")
        elif kind in {"step.started", "step.resumed"}:
            attempts[key] += 1
            label = labels.setdefault(key, data.get("label", key))
            parents[key] = begin(event, "step", label, attempts[key])
        elif kind in {"step.completed", "worker.killed"}:
            parent = parents.pop(key)
            if kind == "worker.killed":
                parent["fault"] = data["reason"]
                finish(parent, event, "error")
            else:
                parent.update(tier=data["tier"], cached=data["cached"])
                finish(parent, event, "ok")
        elif kind == "retry.scheduled":
            parents[key]["fault"] = None
            wait = begin(event, "retry", f"retry.{data['phase']}", data["attempt"])
            wait["fault"] = data["reason"]
            children[key] = wait
        elif kind in {"tool.started", "llm.started", "cache.wait", "circuit.open"}:
            # The next route check or dispatch ends the actual wait, which
            # can differ from the requested backoff under scheduler load.
            if key in children:
                finish(children.pop(key), event, "ok")
            if kind == "circuit.open":
                parents[key]["fault"] = "circuit_open"
            elif kind == "cache.wait":
                children[key] = begin(event, "cache", "cache.wait", data["attempt"])
            elif kind == "tool.started":
                name = "reconcile" if data.get("action") == "reconcile" else data["tool"]
                children[key] = begin(event, "tool", name, data["attempt"])
            else:
                parents[key]["tier"] = data["tier"]
                children[key] = begin(event, "llm", f"llm.{data['tier']}", data["attempt"])
        elif kind == "cache.hit":
            children[key]["cached"] = parents[key]["cached"] = True
        elif kind in {"tool.completed", "tool.failed", "llm.completed", "llm.failed"}:
            if kind == "tool.completed" and data.get("source") == "manual":
                span = begin(event, "review", "manual.confirmed", data["attempt"])
                finish(span, event, "ok")
                continue
            child = children.pop(key)
            child.update(
                tokens=event["input_tokens"] + event["output_tokens"],
                cost_nano=event["cost_nano"],
            )
            if kind.endswith(".failed"):
                child["fault"] = parents[key]["fault"] = data["reason"]
                finish(child, event, "error")
            else:
                if kind == "llm.completed":
                    child.update(name=data["model"], cached=data["cached"])
                finish(child, event, "ok")

    # Open spans advance only with observed events so offline replay is stable.
    for span in (*parents.values(), *children.values()):
        span["duration_ms"] = events[-1]["at_ms"] - origin - span["start_ms"]
    return spans


def chrome_trace(run: Doc, events: list[Doc]) -> Doc:
    """Chrome Trace Event JSON. Each DAG node has its own lane, in microseconds."""
    lanes: dict[str, int] = {}
    records = []
    for span in derive_spans(run, events):
        records.append(
            {
                "ph": "X",
                "pid": 1,
                "tid": lanes.setdefault(span["step"], len(lanes) + 1),
                "cat": span["kind"],
                "name": span["name"],
                "ts": span["start_ms"] * 1000,
                "dur": span["duration_ms"] * 1000,
                "args": span,
            }
        )
    return {"traceEvents": records, "displayTimeUnit": "ms"}
