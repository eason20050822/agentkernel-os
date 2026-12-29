"""Bounded, process-local lexical similarity cache for a single asyncio loop.

Lookup and replacement are synchronous. A miss may elect one asynchronous
producer. Include all model, evidence and context revisions in version or scope.
"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import Any
from unicodedata import normalize

_Key = tuple[str, str, str]
_Group = tuple[str, str, str | None]
DEFAULT_THRESHOLD = 0.70
_HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]"
_HAN_SPACE = re.compile(rf"(?<={_HAN}) | (?={_HAN})")
# Preserve case in code, paths, case-sensitive identifiers and measured units.
# Case folding is useful for natural prose, but "MBps" and "Mbps" differ by 8x.
_LITERAL = re.compile(
    r"[/\\_`$=#@\"“”]|[a-z][A-Z]|[a-zA-Z]\d|\d\s*[A-Za-z°]|[A-Za-z]\.[A-Za-z]"
    r"|变量|字段|函数|类名|列名|服务名|文件|目录|路径|参数名|标识符|键名|表名"
    r"|(?i:\b(?:path|filename|function|variable|field|column|symbol|identifier|"
    r"attribute|method|namespace|class|parameter|header|bucket|table|schema|key|branch)\b)"
)
_HAS_HAN = re.compile(_HAN)
_UNIT_GAP = re.compile(
    r"(?<=\d) (?=(?:[kKMGT]i?[Bb](?:ps)?|[mnμ]?s|[kMG]?Hz|°[FC])(?:\b|[\u3400-\u9fff]))"
)
# Only remove outer courtesies. Preserve the order of the substantive request,
# even when swapping actors or changing an action alters just one trigram.
_PREFIX = re.compile(
    r"^(?:请(?:帮我|帮忙|您)?(?!求|款|假|愿|示)|帮我|麻烦(?:您|你)?|劳烦|我想(?:了解|知道)(?:一下)?"
    r"|(?i:please\b|(?:(?:could|can|would) you|just wondering)\b))[,， ]*"
)
_SUFFIX = re.compile(r"(?:[,， ]*(?:谢谢(?:您|你)?|多谢)|[, ]+(?i:please|thanks|thank you))$")
# Don't fuzzy-match bare negations. Full instructions keep the entire ordered
# core, so a negation may not move even if its count remains the same.
_NEGATION = re.compile(
    r"[不未无無否没沒勿莫非别別禁忌免停拒]"
    r"|(?<![a-z])(?:no|not|none|never|nor|neither|nothing|nobody|nowhere|without|"
    r"cannot|avoid|exclude|except|deny|forbid|disable|[a-z]+n't|dont|cant|wont)(?![a-z])"
)
# Numbers are ordered, with repetitions. Preserve signs, decimal separators,
# comparisons, percentages and Chinese number words across fuzzy matching.
_FACTS = re.compile(
    r"[+\-−±负負正]?(?:\.\d+|\d+(?:[.,:/]\d+)*)(?:e[+\-]?\d+)?%?|[<>=!≤≥≠±+\-−]+"
    r"|[负負正]?[零〇一二三四五六七八九十百千万萬亿億兆两兩壹贰叁肆伍陆柒捌玖拾佰仟]+"
    r"|(?<![a-z])(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
    r"twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|"
    r"million|billion|trillion|minus|plus|negative|positive)(?![a-z])"
)
_UNIT = re.compile(rf" ?(?:[a-z]+|{_HAN}{{1,2}}|[%‰°])")


def _facts(text: str) -> tuple[str, ...]:
    # Include the adjacent word or two Han characters as a conservative unit
    # check (24 ms vs 24 s). Look ahead without swallowing the next number.
    facts = []
    for token in _FACTS.finditer(text):
        unit = _UNIT.match(text, token.end())
        facts.append(text[token.start() : unit.end()] if unit else token.group())
    return tuple(facts)


def _normalize(query: str) -> str:
    text = normalize("NFKC", query).replace("’", "'")
    text = " ".join(text.split()).rstrip(" .!?。")
    if not any(c.isalnum() for c in text):
        return ""
    # An embedded name in multilingual text can denote an object, a class,
    # or an environment value even without explicit quoting or type markers.
    if not _LITERAL.search(text) and not _HAS_HAN.search(text):
        text = text.casefold()
    return _UNIT_GAP.sub("", _HAN_SPACE.sub("", text))


def _group(key: _Key) -> _Group:
    scope, version, text = key
    core = _SUFFIX.sub("", _PREFIX.sub("", text))
    # Bare lower-case search terms allow typo matching. For full instructions
    # compare ordered content first; a high Dice score alone is insufficient.
    if text.isascii() and text.isalpha() and text.islower() and not _NEGATION.search(text):
        return scope, version, None
    return scope, version, core


def _shingles(text: str) -> frozenset[str]:
    if len(text) < 4:
        return frozenset()
    return frozenset(text[i : i + 3] for i in range(len(text) - 2))


@dataclass(frozen=True, slots=True)
class Hit:
    value: Any
    similarity: float
    coalesced: bool = False


@dataclass(slots=True)
class Reservation:
    """An already committed hit, or the exclusive right to fill this key."""

    hit: Hit | None = None
    _result: Hit | None = None

    def publish(self, value: Any) -> None:
        if self.hit or self._result:
            raise RuntimeError("only an unfilled miss can publish")
        self._result = Hit(value, 1.0, coalesced=True)


@dataclass(frozen=True, slots=True)
class _Entry:
    value: Any
    shingles: frozenset[str]
    facts: tuple[str, ...]


class SemanticCache:
    """Exact normalized lookup, then Sørensen–Dice similarity on character trigrams.

    The threshold is inclusive. A threshold of 1 selects exact-only lookup.
    Entries expire TTL seconds after their last write. Reads update only LRU.
    """

    def __init__(
        self,
        capacity: int = 256,
        ttl: float = 300.0,
        threshold: float = DEFAULT_THRESHOLD,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if type(ttl) not in (int, float) or not isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl must be finite and positive")
        if type(threshold) not in (int, float) or not 0 <= threshold <= 1:
            raise ValueError("threshold must be between 0 and 1")
        self._capacity = capacity
        self._ttl = ttl
        self._threshold = threshold
        self._clock = clock
        self._entries: OrderedDict[_Key, _Entry] = OrderedDict()
        self._groups: dict[_Group, OrderedDict[_Key, None]] = {}
        # Constant TTL + monotonic writes give a bounded, sorted expiry queue.
        self._expires: OrderedDict[_Key, float] = OrderedDict()
        self._exact_hits = self._semantic_hits = self._misses = 0
        self._pending: dict[_Key, asyncio.Future[_Entry | None]] = {}
        # A scheduling hint, never a source of answers. Courtesy variants with
        # the same ordered core can defer a second cold miss until publication.
        self._warming: dict[_Group, _Key] = {}
        self._coalesced = 0
        self._puts = self._expirations = self._evictions = 0

    def _expire(self) -> float:
        now = self._clock()
        while self._expires:
            key, deadline = next(iter(self._expires.items()))
            if deadline > now:
                break
            del self._expires[key]
            self._remove(key)
            self._expirations += 1
        return now

    def _remove(self, key: _Key) -> None:
        del self._entries[key]
        group = _group(key)
        candidates = self._groups[group]
        del candidates[key]
        if not candidates:
            del self._groups[group]

    def _nearest(self, key: _Key) -> tuple[_Key, float] | None:
        text = key[2]
        group = _group(key)
        candidates = self._groups.get(group)
        if self._threshold == 1 or not candidates or not (grams := _shingles(text)):
            return None
        facts = _facts(text)
        best = None
        best_score = 0.0
        # Prefer the most recently used entry on a tie.
        for candidate in reversed(candidates):
            entry = self._entries[candidate]
            if entry.facts != facts or not entry.shingles:
                continue
            shared = len(grams & entry.shingles)
            score = 2 * shared / (len(grams) + len(entry.shingles))
            # Standalone keywords lack an ordered phrase to use as a guard.
            # Keep only close spelling variants, never multi-letter prefixes
            # such as active/inactive or authenticated/unauthenticated.
            if group[2] is None and (score < 0.90 or abs(len(candidate[2]) - len(text)) > 1):
                continue
            # Different strings can have identical sets of trigrams. Do not
            # treat such ambiguous reordering or repetitions as exact hits.
            if best_score < score < 1 and score >= self._threshold:
                best_score = score
                best = (candidate, score)
        return best

    def lookup(self, query: str, *, scope: str, version: str) -> Hit | None:
        """Return the best admissible hit, including cached falsey values."""
        self._expire()
        key = (scope, version, _normalize(query))
        if key in self._entries:
            self._exact_hits += 1
            score = 1.0
        else:
            match = self._nearest(key)
            if match is None:
                self._misses += 1
                return None
            key, score = match
            self._semantic_hits += 1
        self._entries.move_to_end(key)
        self._groups[_group(key)].move_to_end(key)
        return Hit(self._entries[key].value, score)

    def put(self, query: str, value: Any, *, scope: str, version: str) -> None:
        """Insert or replace one normalized key. Ignore blank or punctuation-only input."""
        text = _normalize(query)
        if not text:
            return
        key = (scope, version, text)
        entry = _Entry(value, _shingles(text), _facts(text))
        now = self._expire()
        self._entries[key] = entry
        self._entries.move_to_end(key)
        group = self._groups.setdefault(_group(key), OrderedDict())
        group[key] = None
        group.move_to_end(key)
        self._expires[key] = now + self._ttl
        self._expires.move_to_end(key)
        self._puts += 1
        if len(self._entries) > self._capacity:
            evicted = next(iter(self._entries))
            self._remove(evicted)
            del self._expires[evicted]
            self._evictions += 1

    @asynccontextmanager
    async def reserve(
        self,
        query: str,
        *,
        scope: str,
        version: str,
        bypass: bool = False,
        on_wait: Callable[[], None] | None = None,
        wait_shared: Callable[[asyncio.Future[_Entry | None]], Awaitable[_Entry | None]]
        | None = None,
    ) -> AsyncIterator[Reservation]:
        """Coalesce identical in-flight requests. Share only after the owner's commit.

        Use the same normalized equality as an exact cache lookup. Approximate
        matches require completed values. A cancelled wait cannot cancel the owner.
        Failure wakes the other callers to elect a new owner on their own terms.
        """
        normalized = "" if bypass else _normalize(query)
        if not normalized:
            self._misses += 1
            yield Reservation()
            return
        key = (scope, version, normalized)
        group = _group(key)
        guarded = bool(group[2]) and self._threshold < 1 and wait_shared is not None
        if guarded and key not in self._pending and group not in self._groups:
            leader = self._warming.get(group)
            if leader and self._may_wait(normalized, leader[2]):
                # Only an existing producer can be awaited. Do not register
                # this waiter as a producer, or two misses could form a cycle.
                if on_wait:
                    on_wait()
                    on_wait = None
                await wait_shared(self._pending[leader])
                # Ignore the producer's value. A similar query still has to
                # pass the ordinary completed-entry lookup below.
        while pending := self._pending.get(key):
            if on_wait:
                on_wait()
                on_wait = None
            result = await (wait_shared(pending) if wait_shared else asyncio.shield(pending))
            if result is not None:
                # A follower may wait for a scheduler slot after publication.
                # Recheck TTL, eviction and replacement before granting a hit.
                self._expire()
                entry = self._entries.get(key)
                # Compare the write generation, not the value: an interned string
                # or a reused object can be published twice under the same key.
                if entry is not result:
                    continue
                self._entries.move_to_end(key)
                self._groups[_group(key)].move_to_end(key)
                self._coalesced += 1
                yield Reservation(Hit(entry.value, 1.0, coalesced=True))
                return
        if hit := self.lookup(query, scope=scope, version=version):
            yield Reservation(hit)
            return
        pending = asyncio.get_running_loop().create_future()
        self._pending[key] = pending
        if guarded:
            self._warming.setdefault(group, key)
        owner = Reservation()
        committed = None
        try:
            yield owner
            if owner._result is not None:
                self.put(query, owner._result.value, scope=scope, version=version)
                committed = self._entries[key]
        finally:
            del self._pending[key]
            if self._warming.get(group) == key:
                del self._warming[group]
            pending.set_result(committed)

    def _may_wait(self, text: str, other: str) -> bool:
        """Skip speculative waits when the completed lookup could not match."""
        left, right = _shingles(text), _shingles(other)
        if not left or not right or _facts(text) != _facts(other):
            return False
        score = 2 * len(left & right) / (len(left) + len(right))
        return self._threshold <= score < 1

    def snapshot(self) -> dict[str, int | float]:
        """Return current occupancy and cumulative metrics without prompts or values."""
        self._expire()
        hits = self._exact_hits + self._semantic_hits + self._coalesced
        lookups = hits + self._misses
        return {
            "size": len(self._entries),
            "capacity": self._capacity,
            "ttl": self._ttl,
            "threshold": self._threshold,
            "puts": self._puts,
            "lookups": lookups,
            "hits": hits,
            "exact_hits": self._exact_hits,
            "semantic_hits": self._semantic_hits,
            "coalesced_hits": self._coalesced,
            "in_flight": len(self._pending),
            "misses": self._misses,
            "hit_rate": hits / lookups if lookups else 0.0,
            "evictions": self._evictions,
            "expirations": self._expirations,
        }
