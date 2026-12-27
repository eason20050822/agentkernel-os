"""Offline incident drill. Extract observations and apply explicit runbook rules.

No model, network, mutable RNG or per-job state participates in composing a reply.
Only observations are passed along as quoted evidence. A prior step's questions
and suggested actions must not become facts in the next step.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from dataclasses import dataclass
from hashlib import blake2b

from ..kernel.tokens import count_tokens
from ..models import Fault
from .base import Completion, ProviderError, Request

_STATUS = {"rate_limit": 429, "timeout": 504, "bad_gateway": 502}
_SOURCES = {"metrics": "指标", "change": "变更", "capacity": "容量", "logs": "日志"}
_PAGE = re.compile(r"^\[([\w.-]+)\]\s*(.+)$")
_QUOTE = re.compile(r"(指标|变更|容量|日志|记录)「([^」]+)」")
_WATCH = re.compile(r"复测|恢复|监控|观察|验收|缓解|追平")
_VERIFIED = re.compile(r"^已收齐 \d+ 项依赖。?")
_NO_CHANGE = re.compile(
    r"(无|没有|未|取消)[^，。]{0,8}(发布|上线|变更|调整|部署|改动|降低|修改)"
    r"|不变|已回滚|已回退|已撤销|保持原|未改|无关|未生效|无记录|未知|不明|待查"
)
_CHANGED = re.compile(
    r"发布|上线|下调|调低|调高|缩小|缩减|改为|调整|升级|切换|启用|部署|变更|v\d+\.", re.I
)
_HOLD = re.compile(
    r"(勿|禁止|避免|不|别|无需|暂缓|不要|不得|暂停|无法)"
    r"(自动|直接|执行|立即|做|建议|允许|支持|能)?(回滚|回退|变更|补跑|切回)|只读|仅观察|只观察"
)


@dataclass(frozen=True)
class _Guide:
    check: str
    countercheck: str
    mitigate: str
    revert: str
    monitor: str


_POOL = _Guide(
    "核对池上限与获取连接的等待时间",
    "按版本比较连接等待，排除流量突增和慢查询",
    "先查慢查询和数据库余量，必要时限制并发",
    "若仅新版获取连接变慢，先小流量回滚，再决定是否扩大范围",
    "复测 P95 和连接池占用",
)
_QUEUE = _Guide(
    "拆分排队与推理耗时，核对批量和并发上限",
    "按实例对比显存余量、批量和请求长度",
    "先限制低优先级请求，按可用显存分批扩容",
    "若原批量能缩短排队且显存有余量，再分批回退",
    "复测排队时长和首包延迟",
)
_SYNC = _Guide(
    "对比源端和目标端水位，定位滞后分区",
    "核对分区位点，区分上游断流和下游写入慢",
    "先核对断点和幂等性，再补跑受影响分区",
    "若仅新配置写入受阻，先在一个滞后分区验证回退效果",
    "复核同步延迟和两端行数",
)
_DEFAULT = _Guide(
    "对齐告警时间、版本和资源曲线",
    "对比同期健康实例，排除流量差异",
    "先定位受影响实例，核实可用余量再分流",
    "暂停放量，若仅新版异常则小流量回滚",
    "复查告警指标是否回到基线",
)


def _guide(text: str) -> _Guide:
    # 水位 alone also describes GPU memory and connection-pool utilization.
    if re.search(r"数据仓库|数仓|同步|分区|(?:源端|目标端|数据)水位|ETL|CDC", text, re.I):
        return _SYNC
    if re.search(r"推理|显存|首包|批量|GPU|batch|token", text, re.I):
        return _QUEUE
    if re.search(r"支付|连接池|连接数|借连接|获取连接", text):
        return _POOL
    return _DEFAULT


def _brief(text: str, limit: int) -> str:
    # Keep both ends so a changed suffix (often a value or a constraint) is visible.
    line = " ".join(text.split()).strip(" 。；").replace("「", "“").replace("」", "”")
    if len(line) <= limit:
        return line
    return line[: limit // 2] + "…" + line[-(limit // 2 - 1) :]


def _facts(request: Request) -> list[tuple[str, str]]:
    """Parse VMM pages and the fixture tools' aggregate and verify formats."""
    found = []
    direct = []
    for line in request.tool_result.splitlines():
        line = _VERIFIED.sub("", line).strip()
        if page := _PAGE.match(line):
            found.extend(_page_facts(page[1], page[2]))
        elif line:
            direct.append(line)
    for line in reversed(request.context.splitlines()):
        if page := _PAGE.match(line):
            found.extend(_page_facts(page[1], page[2]))

    # The critic carries complementary observations into a small context window.
    order = tuple(_SOURCES.values())
    if request.agent == "critic":
        order = ("日志", "容量", "变更", "指标")
    elif request.agent == "metrics" and _WATCH.search(request.prompt):
        order = ("指标", "容量", "日志", "变更")
    elif request.agent == "commander":
        order = ("指标", "变更", "容量", "记录", "日志")
    found.sort(key=lambda pair: order.index(pair[0]) if pair[0] in order else len(order))
    current = _brief(" ".join(direct), 52)
    if current:
        found.insert(0, (_SOURCES.get(request.agent, "记录"), current))
    unique: dict[str, str] = {}
    for source, value in found:
        if value:
            unique.setdefault(value, source)
    return [(source, value) for value, source in unique.items()]


def _page_facts(key: str, content: str) -> list[tuple[str, str]]:
    if key == "system":
        return []
    # A tool can trim a page at 90 characters. Only copy complete quotations.
    if "｜" in content or _QUOTE.search(content):
        return [(name, _brief(value, 52)) for name, value in _QUOTE.findall(content)]
    if key == "planner":
        return []
    return [(_SOURCES.get(key, "记录"), _brief(content, 52))]


def _has_change(facts: list[tuple[str, str]]) -> bool:
    # An explicit deployment report takes precedence over coincidental mentions
    # of a version elsewhere, such as a log from a long-running instance.
    reports = [value for source, value in facts if source == "变更"]
    candidates = reports or [value for _, value in facts]
    return any(_CHANGED.search(value) and not _NO_CHANGE.search(value) for value in candidates)


def _report(request: Request, facts: list[tuple[str, str]], guide: _Guide) -> str:
    strong = request.tier == "strong"
    decision = re.search(r"是否(?:需要)?(回滚|回退|补跑)", request.prompt)
    title = decision[1] + "建议" if decision else _brief(request.prompt, 20)
    selected = facts[: 4 if strong else 2]
    # Both a forked instruction and a tool result can impose a hold. Keep
    # instructions separate from evidence, even when they change the decision.
    holds = (
        _HOLD.search(request.prompt)
        or _HOLD.search(request.tool_result)
        or any(_HOLD.search(line) for line in request.context.splitlines() if _PAGE.match(line))
    )
    changed = _has_change(selected)
    if holds:
        action = "暂不变更，" + guide.countercheck
    elif changed:
        action = guide.revert
    elif decision and decision[1] in ("回滚", "回退"):
        action = f"暂无{decision[1]}依据。" + guide.mitigate
    elif guide is _SYNC and any("幂等" in value for _, value in selected):
        action = "确认后只补跑滞后分区"
    else:
        action = guide.mitigate
    if holds or not changed:
        # Do not carry a superseded rollout suggestion into a read-only report.
        selected = [
            (key, value)
            for key, value in selected
            if key != "记录" or not re.search(r"可.{0,16}(切回|试验|回滚|回退)", value)
        ] or selected
    observations = "。".join(value for _, value in selected)
    monitor = f"。{guide.monitor}" if strong else ""
    return f"{title}｜{observations}。{action}{monitor}。"


def _reply(request: Request) -> str:
    strong = request.tier == "strong"
    agent = request.agent
    focus = _brief(request.prompt, 24)
    facts = _facts(request)
    guide = _guide(" ".join(value for _, value in facts) + " " + request.prompt)
    if agent == "planner":
        plan = guide.check + ("，再比对变更前后的异常样本" if strong else "")
        evidence = f"记录「{facts[0][1]}」。" if facts else ""
        return f"{focus}｜{evidence}{plan}。"

    if not facts:
        return (
            f"{focus}｜缺少观测证据，先补采告警时段的指标和变更记录。"
            if strong
            else f"{focus}｜缺少观测证据，暂无法判断。"
        )

    if agent == "commander":
        return _report(request, facts, guide)

    if agent == "triage":
        limit, advice = (3 if strong else 2), guide.check
        if facts[0][0] == "记录":
            advice = "先在小范围验证，记录处置前后的差异"
    elif agent == "critic":
        limit, advice = (2 if strong else 1), guide.countercheck
        if _VERIFIED.match(request.tool_result):
            advice = "现有记录仍需同期对照才能判定因果"
    else:
        limit = 1 if request.tool_result.strip() or not strong else 2
        advice = guide.check if strong else ""
        if agent == "metrics" and not request.tool_result.strip():
            advice = (
                guide.monitor
                if _WATCH.search(request.prompt)
                else "按时段和实例拆分样本，核实影响范围"
            )
    observations = "，".join(f"{label}「{value}」" for label, value in facts[:limit])
    return f"{focus}｜{observations}" + (f"。{advice}。" if advice else "")


class Simulator:
    """Seed controls latency only. Calls count attempts, including cancellations."""

    version = "sim-v1"

    def __init__(self, min_ms: int = 80, max_ms: int = 240, seed: int = 42):
        if type(min_ms) is not int or type(max_ms) is not int or not 0 <= min_ms <= max_ms:
            raise ValueError("expected integer bounds 0 <= min_ms <= max_ms")
        if type(seed) is not int:
            raise ValueError("seed must be an integer")
        self.min_ms, self.max_ms, self.seed = min_ms, max_ms, seed
        self.calls = 0
        self.status_counts: Counter[int] = Counter()

    def latency_ms(self, request: Request) -> int:
        """Stable jitter in the lower (fast) or upper (strong) half of the interval."""
        if request.tier not in ("fast", "strong"):
            raise ProviderError("invalid_tier", retryable=False)
        if self.min_ms == self.max_ms:
            return self.min_ms
        data = (self.seed, request.agent, request.prompt, request.context, request.tool_result)
        digest = blake2b(json.dumps(data, ensure_ascii=False).encode(), digest_size=8)
        width = (self.max_ms - self.min_ms) // 2
        low = self.min_ms if request.tier == "fast" else self.max_ms - width
        return low + int.from_bytes(digest.digest(), "big") % (width + 1)

    async def complete(self, request: Request, *, fault: Fault | None = None) -> Completion:
        self.calls += 1
        delay = self.latency_ms(request)
        # Yield even at 0 ms so stress runs exercise concurrent work and cancellation.
        await asyncio.sleep((self.max_ms if fault == "timeout" else delay) / 1000)
        if fault is not None and fault != "malformed_json":
            if fault in _STATUS:
                self.status_counts[_STATUS[fault]] += 1
            raise ProviderError(fault)

        self.status_counts[200] += 1
        answer = _reply(request)
        inputs = count_tokens(request.context) + count_tokens(request.message)
        outputs = count_tokens(answer)
        payload = json.dumps({"text": answer}, ensure_ascii=False)
        if fault == "malformed_json":
            payload = payload[:-1]  # Lose the envelope after the model generated its tokens.
        try:
            text = json.loads(payload)["text"]
        except json.JSONDecodeError:
            raise ProviderError(
                "malformed_json", input_tokens=inputs, output_tokens=outputs
            ) from None
        return Completion(text, inputs, outputs, f"sim-{request.tier}")

    async def aclose(self) -> None:
        pass
