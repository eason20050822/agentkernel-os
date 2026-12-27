"""Bounded, process-local lexical similarity cache for a single asyncio loop.

Operations are synchronous. Callers own the values and must include all relevant
model, evidence and context revisions in the version or scope.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import Any
from unicodedata import normalize

_Key = tuple[str, str, str]
_HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]"
_HAN_SPACE = re.compile(rf"(?<={_HAN}) | (?={_HAN})")
# Restrict negated prompts to exact matches. Moving a negation to a different
# verb can reverse the instruction even when the number of negations is equal.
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
    text = normalize("NFKC", query).casefold().replace("’", "'")
    text = " ".join(text.split()).rstrip(" .!?。")
    return _HAN_SPACE.sub("", text) if any(c.isalnum() for c in text) else ""


def _shingles(text: str) -> frozenset[str]:
    if len(text) < 4 or _NEGATION.search(text):
        return frozenset()
    return frozenset(text[i : i + 3] for i in range(len(text) - 2))


@dataclass(frozen=True, slots=True)
class Hit:
    value: Any
    similarity: float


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
        threshold: float = 0.9,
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
        # Constant TTL + monotonic writes give a bounded, sorted expiry queue.
        self._expires: OrderedDict[_Key, float] = OrderedDict()
        self._exact_hits = self._semantic_hits = self._misses = 0
        self._puts = self._expirations = self._evictions = 0

    def _expire(self) -> float:
        now = self._clock()
        while self._expires:
            key, deadline = next(iter(self._expires.items()))
            if deadline > now:
                break
            del self._expires[key]
            del self._entries[key]
            self._expirations += 1
        return now

    def _nearest(self, key: _Key) -> tuple[_Key, float] | None:
        text = key[2]
        if self._threshold == 1 or not (grams := _shingles(text)):
            return None
        facts = _facts(text)
        best = None
        best_score = 0.0
        # Prefer the most recently used entry on a tie.
        for candidate, entry in reversed(self._entries.items()):
            if candidate[:2] != key[:2] or entry.facts != facts or not entry.shingles:
                continue
            shared = len(grams & entry.shingles)
            score = 2 * shared / (len(grams) + len(entry.shingles))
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
        self._expires[key] = now + self._ttl
        self._expires.move_to_end(key)
        self._puts += 1
        if len(self._entries) > self._capacity:
            evicted, _ = self._entries.popitem(last=False)
            del self._expires[evicted]
            self._evictions += 1

    def snapshot(self) -> dict[str, int | float]:
        """Return current occupancy and cumulative metrics without prompts or values."""
        self._expire()
        hits = self._exact_hits + self._semantic_hits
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
            "misses": self._misses,
            "hit_rate": hits / lookups if lookups else 0.0,
            "evictions": self._evictions,
            "expirations": self._expirations,
        }
