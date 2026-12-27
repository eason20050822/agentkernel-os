"""Synchronous routing and circuit breaking for one asyncio event loop.

Finish each choose() exactly once with success(decision), failure(decision)
or release(decision) on cancellation. Passing a tier alone is supported for
serial callers. In concurrent code pass the decision so late completions from
an earlier circuit generation cannot affect a recovery probe.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from math import isfinite, log2
from time import monotonic

# Illustrative USD per million (input, output) tokens. Override for the provider.
DEFAULT_PRICES = {"fast": (0.15, 0.60), "strong": (2.50, 10.00)}
DEFAULT_ROUTE_THRESHOLD = 0.50

# A deep DAG may end in a transcription and a one-line root task may be
# irreversible. Classify the requested operation, not the length of its data.
_READ_ONLY = re.compile(
    r"^(?:请|麻烦|帮我|please\s+)?(?:只|仅|原样|逐字|直接|用一句话|一句话)?(?:"
    r"列出|查出|抽取|摘[录出]|提取|复述|转述|抄[写录下出]|翻译|转写|朗读|读取|格式化|"
    r"简述|概括|改写|换个说法|.{0,24}(?:只需|仅需|只要)(?:提取|列出|摘录|查找|显示)|"
    r"(?:从|把|将|用).{0,64}(?:摘出|提取|替换为|转成|转换成|转述|简述|改成|改写|翻译)|"
    r"(?:copy|repeat|quote|transcribe|translate|format|reformat|lowercase|uppercase|"
    r"give (?:only|just)|find the|summari[sz]e|convert|extract|return|read|print|list|"
    r"render|restate|reword|paraphrase|say)\b)",
    re.I,
)
_REASONING = re.compile(
    r"是否|能否|应该|可否|可以.{0,24}吗|能.{0,32}吗|判断|决策|评估|风险|给出.{0,10}条件|"
    r"如果|假设|若(?!干)|推断|逻辑推理|推理出|推导|反事实|因果|为什么|为何|归因|瓶颈|根因|"
    r"权衡|规划|设计|安排|确保|制定.{0,12}(?:方案|计划|策略)|最优|最短|推演|"
    r"\b(?:should|would|can we|could we|whether|what if|if|suppos(?:e|ing)|had we|without|"
    r"safe to|decide|assess|weigh|evaluate|justify|infer|indirectly|deduce|trace|"
    r"why|reason through|root cause|caus(?:al|ality)|reconcile|trade-?offs?|prioriti[sz]e|"
    r"plan|design|strategy|schedule|optimi[sz]e|recommend|propose)\b",
    re.I,
)
_QUOTED = re.compile(r"""“[^”]*”|「[^」]*」|"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`""")


def _intent(prompt: str) -> str:
    """Use the instruction head, not an attached dump or a quoted command."""
    head = prompt[:512].strip().partition("\n")[0]
    instruction = _QUOTED.sub("…", head)
    multiple_clues = instruction.endswith(("?", "？")) and (
        len(re.findall(r"[,，;；。]", instruction)) >= 2
        or re.search(r"\b(?:given|based on)\b.*\band\b", instruction, re.I)
    )
    if _REASONING.search(instruction) or multiple_clues:
        return "reason"
    return "extract" if _READ_ONLY.search(instruction) else "general"


class NoRouteAvailable(RuntimeError):
    """All eligible routes are cooling down or already have an active probe."""


@dataclass(frozen=True)
class Decision:
    tier: str
    score: float
    reason: str
    epoch: int = field(repr=False)


def _count(name: str, value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _nonnegative(name: str, value: float) -> None:
    if not isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative")


class CircuitBreaker:
    """Consecutive-failure breaker with one outstanding half-open probe.

    acquire() returns a generation number, or None when blocked. Keep the
    number and pass it to success, failure or release after awaiting the work.
    No state transition here yields control to another task.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown: float = 30.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        _count("failure_threshold", failure_threshold)
        if failure_threshold == 0:
            raise ValueError("failure_threshold must be positive")
        _nonnegative("cooldown", cooldown)
        self._threshold = failure_threshold
        self._cooldown = cooldown
        self._clock = clock
        self._failures = 0
        self._retry_at: float | None = None
        self._probing = False
        self._epoch = 1

    def acquire(self) -> int | None:
        if self._retry_at is not None:
            if self._probing or self._clock() < self._retry_at:
                return None
            self._probing = True
        return self._epoch

    def _accepts(self, epoch: int | None) -> bool:
        if epoch is not None and epoch != self._epoch:
            return False
        return self._retry_at is None or self._probing

    def success(self, epoch: int | None = None) -> None:
        if not self._accepts(epoch):
            return
        self._failures = 0
        if self._probing:
            self._probing = False
            self._retry_at = None
            self._epoch += 1

    def failure(self, epoch: int | None = None) -> None:
        if not self._accepts(epoch):
            return
        self._failures += 1
        if self._probing or self._failures >= self._threshold:
            self._probing = False
            self._retry_at = self._clock() + self._cooldown
            self._epoch += 1

    def release(self, epoch: int | None = None) -> None:
        """A cancelled probe frees its slot immediately without a new cooldown."""
        if self._probing and self._accepts(epoch):
            self._probing = False
            self._epoch += 1

    def snapshot(self) -> dict[str, str | int | float | bool]:
        state, remaining = "closed", 0.0
        if self._retry_at is not None:
            remaining = max(0.0, self._retry_at - self._clock())
            state = "open" if remaining else "half_open"
        return {
            "state": state,
            "failures": self._failures,
            "retry_after": remaining,
            "probe_in_flight": self._probing,
        }


def _score(prompt: str, depth: int, tools: int) -> tuple[float, str]:
    """Bounded heuristic, including entropy in bits for the first 4096 characters."""
    _count("depth", depth)
    _count("tools", tools)
    sample = prompt[:4096]
    fractions = (n / len(sample) for n in Counter(sample).values())
    entropy = sum(-p * log2(p) for p in fractions)
    d = 0.20 * min(depth, 3)
    t = 0.15 * min(tools, 4)
    length = 0.40 * min(len(prompt) / 2048, 1.0)
    diversity = 0.25 * min(entropy / 6, 1.0)
    score = min(1.0, d + t + length + diversity)
    intent = _intent(sample)
    if intent == "reason":
        score = max(score, 0.60 + 0.2 * score)
    elif intent == "extract" and tools <= 1:
        score = min(score, 0.45)
    score = round(score, 6)
    return score, (
        f"depth={depth}(+{d:.2f}), tools={tools}(+{t:.2f}), "
        f"chars={len(prompt)}(+{length:.2f}), entropy={entropy:.2f}(+{diversity:.2f}), "
        f"intent={intent}"
    )


class Router:
    """Choose an eligible tier and estimate its cost. A tier override is strict."""

    def __init__(
        self,
        *,
        prices: Mapping[str, tuple[float, float]] | None = None,
        threshold: float = DEFAULT_ROUTE_THRESHOLD,
        failure_threshold: int = 3,
        cooldown: float = 30.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if not 0 <= threshold <= 1:
            raise ValueError("threshold must be between 0 and 1")
        self._threshold = threshold
        self._prices = DEFAULT_PRICES.copy()
        if prices is not None:
            for tier, (in_price, out_price) in prices.items():
                self._validate_tier(tier)
                _nonnegative("input price", in_price)
                _nonnegative("output price", out_price)
                self._prices[tier] = (in_price, out_price)
        self._breakers = {
            tier: CircuitBreaker(
                failure_threshold=failure_threshold, cooldown=cooldown, clock=clock
            )
            for tier in self._prices
        }

    def _validate_tier(self, tier: str) -> None:
        if tier not in self._prices:
            raise ValueError(f"unknown model tier {tier!r}")

    def choose(
        self,
        prompt: str,
        *,
        depth: int = 0,
        tools: int = 0,
        override: str | None = None,
    ) -> Decision:
        """Reserve exactly one route. Raise NoRouteAvailable if none are eligible."""
        score, features = _score(prompt, depth, tools)
        reason = f"{features}, score={score:.6f}, threshold={self._threshold}"
        candidates: tuple[str, ...]
        if override is not None:
            self._validate_tier(override)
            candidates = (override,)
            reason += f", override={override}"
        else:
            prefer_strong = score >= self._threshold
            fast, strong = self._prices["fast"], self._prices["strong"]
            # Prefer higher quality when its price cannot be higher for any token mix.
            if (
                not prefer_strong
                and strong != fast
                and strong[0] <= fast[0]
                and strong[1] <= fast[1]
            ):
                prefer_strong = True
                reason += ", strong has lower rates"
            candidates = ("strong", "fast") if prefer_strong else ("fast", "strong")
        for tier in candidates:
            epoch = self._breakers[tier].acquire()
            if epoch is not None:
                if tier != candidates[0]:
                    reason += f", fallback={tier} ({candidates[0]} unavailable)"
                return Decision(tier, score, reason, epoch)
        raise NoRouteAvailable(f"No eligible model available for {', '.join(candidates)}")

    def cost(self, tier: str, input_tokens: int, output_tokens: int) -> float:
        """Estimated USD without rounding small requests down to zero."""
        self._validate_tier(tier)
        _count("input_tokens", input_tokens)
        _count("output_tokens", output_tokens)
        in_price, out_price = self._prices[tier]
        return (input_tokens * in_price + output_tokens * out_price) / 1_000_000

    def baseline_cost(self, input_tokens: int, output_tokens: int) -> float:
        """Counterfactual USD for the same usage if all tokens went to strong."""
        return self.cost("strong", input_tokens, output_tokens)

    def _resolve(self, tier: str | Decision) -> tuple[CircuitBreaker, int | None]:
        if isinstance(tier, Decision):
            return self._breakers[tier.tier], tier.epoch
        self._validate_tier(tier)
        return self._breakers[tier], None

    def success(self, tier: str | Decision) -> None:
        breaker, epoch = self._resolve(tier)
        breaker.success(epoch)

    def failure(self, tier: str | Decision) -> None:
        breaker, epoch = self._resolve(tier)
        breaker.failure(epoch)

    def release(self, tier: str | Decision) -> None:
        breaker, epoch = self._resolve(tier)
        breaker.release(epoch)

    def snapshot(self) -> dict[str, dict[str, str | int | float | bool]]:
        return {tier: breaker.snapshot() for tier, breaker in self._breakers.items()}
