"""An in-memory BM25 index derived from one immutable view of the archive.

The checkpoint owns the originals. The derived index can always be rebuilt.
Neither a query nor a score changes the on-disk version of a page.
"""

from __future__ import annotations

import re
from collections import Counter
from math import log1p
from unicodedata import normalize

_CJK = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)")
_WORD = re.compile(r"[^\W_]+")


def terms(text: str, *, query: bool = False) -> list[str]:
    """Han unigrams and bigrams, plus Unicode case-folded words."""
    words = []
    for i, run in enumerate(_CJK.split(normalize("NFKC", text).casefold())):
        if i % 2 == 0:
            words.extend(_WORD.findall(run))
        else:
            if not query or len(run) == 1:
                words.extend(run)
            words.extend(run[j : j + 2] for j in range(len(run) - 1))
    return words


class TermIndex:
    """Page-key postings with exact replacement and deterministic tie breaks."""

    def __init__(self) -> None:
        self._lengths: dict[str, int] = {}
        self._size = 0
        self._postings: dict[str, dict[str, int]] = {}
        self._by_page: dict[str, tuple[str, ...]] = {}

    def add(self, key: str, text: str) -> None:
        if key in self._lengths:
            self._size -= self._lengths.pop(key)
            for word in self._by_page[key]:
                posting = self._postings[word]
                del posting[key]
                if not posting:
                    del self._postings[word]
        words = terms(text)
        self._lengths[key] = len(words)
        self._size += len(words)
        counts = Counter(words)
        self._by_page[key] = tuple(counts)
        for word, count in counts.items():
            self._postings.setdefault(word, {})[key] = count

    def rank(self, query: str, allowed: set[str] | None = None) -> list[str]:
        """Restrict both candidates and IDF statistics to visible ancestors."""
        if allowed is None:
            n, total = len(self._lengths), self._size
        else:
            visible = self._lengths.keys() & allowed
            n, total = len(visible), sum(self._lengths[key] for key in visible)
        if not total:
            return []
        avg = total / n
        scores: dict[str, float] = {}
        for term in sorted(set(terms(query, query=True))):
            posting = self._postings.get(term)
            if not posting:
                continue
            if allowed is not None:
                posting = {key: freq for key, freq in posting.items() if key in allowed}
            df = len(posting)
            idf = log1p((n - df + 0.5) / (df + 0.5))
            for key, freq in posting.items():
                norm = 1.2 * (0.25 + 0.75 * self._lengths[key] / avg)
                scores[key] = scores.get(key, 0.0) + idf * freq * 2.2 / (freq + norm)
        return sorted(scores, key=lambda key: (-scores[key], key))
