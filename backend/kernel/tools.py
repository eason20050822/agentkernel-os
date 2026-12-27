"""Read-only fixture tools. The runtime never evaluates user code or opens a shell."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping

from ..models import Step


class ToolError(RuntimeError):
    """A retryable tool execution failure."""


class Tools:
    """Explicit, idempotent local tools for the demo workflows.

    The key is part of the adapter contract even for read-only effects. A real
    write-capable integration must durably deduplicate by this key itself.
    """

    def __init__(self, latency_ms: float = 12):
        if not math.isfinite(latency_ms) or latency_ms < 0:
            raise ValueError("latency must be finite and non-negative")
        self.latency_ms = latency_ms
        self.calls = 0

    async def execute(
        self, step: Step, inputs: Mapping[str, str], *, idempotency_key: str, crash: bool = False
    ) -> str:
        if not idempotency_key or step.tool is None:
            raise ValueError("a tool name and stable operation key are required")
        self.calls += 1
        await asyncio.sleep(self.latency_ms / 1000)
        if crash:
            raise ToolError("tool_crash")
        if step.tool_result is not None:
            return step.tool_result
        if step.tool == "read":
            return step.evidence
        if step.tool == "aggregate":
            # Each upstream result must be attributable, even when texts match.
            observations = [f"[{key}] {inputs[key][:90]}" for key in step.deps]
            return "\n".join(filter(None, [step.evidence, *observations]))
        if step.tool == "verify":
            missing = [key for key in step.deps if not inputs.get(key, "").strip()]
            check = "缺少结果 " + ", ".join(missing) if missing else f"已收齐 {len(inputs)} 项依赖"
            return f"{check}。{step.evidence}"
        raise ValueError("unsupported tool")
