"""The on-disk and HTTP contracts. Changing a default can change replay semantics."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Tier = Literal["fast", "strong"]
Policy = Literal["fifo", "lru", "importance"]
Fault = Literal[
    "rate_limit", "timeout", "malformed_json", "tool_crash", "worker_kill", "bad_gateway"
]
Tool = Literal["read", "aggregate", "verify", "external", "payment"]
SideEffect = Literal["idempotent", "queryable", "non_idempotent"]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")]
Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Instruction = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class FaultRates(Contract):
    """Per eligible attempt. Failures are drawn on a stable, keyed fault tape."""

    rate_limit: Probability = 0
    timeout: Probability = 0
    malformed_json: Probability = 0
    tool_crash: Probability = 0
    worker_kill: Probability = 0


class Injection(Contract):
    step: Key
    fault: Fault
    attempt: int = Field(default=1, ge=1, le=32)


class Step(Contract):
    key: Key
    agent: Key
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    prompt: Instruction
    deps: tuple[Key, ...] = ()
    priority: int = Field(default=0, ge=-100, le=100)
    tool: Tool | None = None
    # Preserve the exact v1/v2 wire format, including the digest of archived specs.
    side_effect: SideEffect | None = Field(default=None, exclude_if=lambda value: value is None)
    evidence: str = Field(default="", max_length=4096)
    tool_result: str | None = Field(default=None, max_length=4096)
    tier: Tier | None = None
    importance: Probability = 0.5
    recall: str = Field(default="", max_length=256)

    @model_validator(mode="after")
    def consistent(self) -> Step:
        if len(set(self.deps)) != len(self.deps):
            raise ValueError("dependencies must be unique")
        if self.tool_result is not None and self.tool is None:
            raise ValueError("a tool override needs a tool")
        if self.tool in {"external", "payment"} and self.side_effect is None:
            raise ValueError("an external tool requires a side_effect policy")
        if self.side_effect and (not self.tool or self.tool_result is not None):
            raise ValueError("a side effect requires a tool and cannot use an override")
        return self


class RunSpec(Contract):
    schema_version: Literal[1] = 1
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    steps: tuple[Step, ...] = Field(min_length=1, max_length=128)
    system: Instruction = "仅使用提供的观测证据，标注不确定项，不虚构指标。"
    budget: int = Field(default=256, ge=32, le=32768)
    policy: Policy = "importance"
    seed: int = Field(default=42, ge=0, le=2147483647)
    rates: FaultRates = FaultRates()
    injections: tuple[Injection, ...] = Field(default=(), max_length=128)
    cache_scope: Key = "local"

    @property
    def side_effects(self) -> dict[str, SideEffect]:
        return {s.key: s.side_effect for s in self.steps if s.side_effect is not None}

    @model_validator(mode="after")
    def valid_graph(self) -> RunSpec:
        from graphlib import CycleError, TopologicalSorter

        from .kernel.tokens import count_tokens

        if count_tokens(self.system) > self.budget:
            raise ValueError("the pinned system page exceeds the context budget")
        by_key = {step.key: step for step in self.steps}
        if len(by_key) != len(self.steps):
            raise ValueError("each step key must be unique")
        graph = {s.key: s.deps for s in self.steps}
        if any(dep not in graph for deps in graph.values() for dep in deps):
            raise ValueError("unknown dependency")
        try:
            tuple(TopologicalSorter(graph).static_order())
        except CycleError as error:
            raise ValueError("workflow has a cycle") from error
        for item in self.injections:
            if item.step not in by_key:
                raise ValueError("fault references an unknown step")
            if item.fault == "tool_crash" and by_key[item.step].tool is None:
                raise ValueError("cannot crash a tool on a model-only step")
        return self


class ForkRequest(Contract):
    step: Key
    prompt: Instruction | None = None
    tier: Tier | Literal["auto"] | None = None
    tool_result: str | None = Field(default=None, max_length=4096)
    fault: Fault | None = None

    def apply(self, parent: RunSpec) -> RunSpec:
        """Preserve the DAG and omit the parent's explicit, single-use fault tape."""
        doc = parent.model_dump()
        steps = list(doc["steps"])
        selected = next((s for s in steps if s["key"] == self.step), None)
        if selected is None:
            raise ValueError("unknown checkpoint")
        if self.prompt is not None:
            selected["prompt"] = self.prompt
        if self.tier is not None:
            selected["tier"] = None if self.tier == "auto" else self.tier
        if self.tool_result is not None:
            selected["tool_result"] = self.tool_result
        doc["injections"] = [Injection(step=self.step, fault=self.fault)] if self.fault else []
        return RunSpec.model_validate(doc)
