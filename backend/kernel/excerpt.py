"""Read-only, query-directed selection of one contiguous slice of a page."""

from __future__ import annotations

import re
from collections import OrderedDict, deque
from collections.abc import Iterator
from unicodedata import normalize

from .tokens import count_tokens

_HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_RUN = re.compile(rf"([{_HAN}]+)|[^\W_{_HAN}]+")
_SENTENCE = re.compile(r"""[\r\n]+|(?:[。！？]+|[.?!](?=\s|$|["'”’」』]))["'”’」』)）]*""")
_CLAUSE = re.compile(r"[;；]|(?<!\d)[,，]|[,，](?!\d)")
_ATOM = re.compile(rf"[{_HAN}]|[^\s{_HAN}]+")
_NEGATION = re.compile(r"不|未|无|没|禁|勿|(?:\b(?:no|not|never|cannot|without)|n't)\b", re.I)
_NUMBER = re.compile(r"(?<![a-zA-Z0-9_])\d")
_UNIT = re.compile(
    rf"\s*(?:(摄氏度|[毫微千公厘兆][{_HAN}])|[{_HAN}]|[°%‰℃℉]|[a-zA-Zμ]{{1,6}}(?!\w))"
)
_CONTINUATION = re.compile(
    r"\s*(?:[=≤≥<>±]|\d|[+-]\d|不|禁|勿|(?:(?:must|may|should|shall|is|do)\s+)?"
    r"(?:not|cannot|never)\b)",
    re.I,
)


def _terms(text: str, *, query: bool = False) -> Iterator[str]:
    """Use the pager's word and overlapping Han bigram conventions."""
    for match in _RUN.finditer(normalize("NFKC", text).casefold()):
        run = match[0]
        if not match[1] or len(run) == 1:
            yield run
        else:
            for i in range(len(run)):
                if not query:
                    yield run[i]
                if i:
                    yield run[i - 1 : i + 1]


def _atoms(text: str, begin: int, end: int) -> Iterator[tuple[int, int]]:
    """Keep identifiers intact and avoid cuts just after negations or before units."""
    start = None
    keep = 0
    for match in _ATOM.finditer(text, begin, end):
        if start is None:
            start = match.start()
        word = match[0]
        keep -= 1
        if _NEGATION.search(word):
            # Include a short predicate, without coalescing repeated negations.
            if start != match.start():
                yield start, match.start()
                start = match.start()
            keep = 3 if len(word) == 1 else 2
            if word in ("无", "未") or text.startswith("禁用", start):
                keep = 1
        if word[-1].isdigit() and _NUMBER.search(word):
            unit = _UNIT.match(text, match.end(), end)
            if unit:
                keep = max(keep, len(unit[1]) if unit[1] else 1)
        elif word[-1] in "=<>≤≥±":
            keep = max(keep, 1)
        if keep <= 0:
            yield start, match.end()
            start = None
    if start is not None:
        yield start, end


def _parts(text: str, begin: int, end: int, level: int) -> Iterator[tuple[int, int]]:
    if not level:
        yield from _atoms(text, begin, end)
        return
    boundary = _SENTENCE if level == 2 else _CLAUSE
    for match in boundary.finditer(text, begin, end):
        # A label on its own line and the following value belong together.
        if match[0][0] in "\r\n" and match.start() > begin and text[match.start() - 1] in ":：=":
            continue
        yield begin, match.end()
        begin = match.end()
    if begin < end:
        yield begin, end


def _cuts_term(text: str, edge: int, wanted: set[str], hits: OrderedDict) -> bool:
    """Avoid partial Han matches; a repeated bigram may already be fully present."""
    pair = text[edge - 1 : edge + 1]
    return len(pair) == 2 and pair in wanted and pair not in hits


def evidence_excerpt(text: str, query: str, budget: int) -> str:
    """Return the original page if it fits, otherwise its best matching source span.

    Distinct query terms outrank repetition. Prefer whole sentences/log lines,
    then clauses, then word windows within an oversized clause. When even a
    word window is unsafe or nothing matches, omit the excerpt. Boundaries are
    lexical heuristics, not a semantic guarantee about arbitrary prose.

    Each subdivision scans disjoint regions, at most three times. Remembering
    only the latest occurrence of each term gives a linear sliding search.
    The window stores at most one start per budget token and one position
    per query term. The shared token counter itself uses linear scratch space.
    """
    if budget <= 0 or not text.strip():
        return ""
    if count_tokens(text) <= budget:
        return text
    wanted = set(_terms(query, query=True))
    if not wanted:
        return ""

    best = ()
    result = (0, 0)

    def scan(begin: int, end: int, level: int) -> None:
        nonlocal best, result
        if not level and budget < 4:
            # A few tokens can fit a whole record but rarely a clipped predicate.
            return
        hits: OrderedDict[str, tuple[int, int]] = OrderedDict()
        starts: deque[tuple[int, int]] = deque()
        total = 0
        number = negative = negative_end = -1
        previous = None
        for left, right in _parts(text, begin, end, level):
            piece = text[left:right]
            cost = count_tokens(piece)
            if not cost:
                continue
            if cost > budget:
                if level:
                    scan(left, right, level - 1)
                # No valid window can straddle an oversized part.
                starts.clear()
                hits.clear()
                previous = None
                negative_end = -1
                continue
            position = (left, total)
            total += cost
            if not level:
                starts.append(position)
                while starts and total - starts[0][1] > budget:
                    starts.popleft()
                # A Han bigram across a word boundary includes both atoms.
                if previous and left == previous[1]:
                    pair = text[left - 1 : left + 1]
                    if pair in wanted:
                        hits[pair] = previous[0]
                        hits.move_to_end(pair)
                previous = position, right
            for term in _terms(piece):
                if term in wanted:
                    hits[term] = position
                    hits.move_to_end(term)
            if _NUMBER.search(piece):
                number = left
            if _NEGATION.search(piece):
                negative = left
                negative_end = total
            while hits and total - next(iter(hits.values()))[1] > budget:
                hits.popitem(last=False)
            if not hits or (level and next(reversed(hits.values())) != position):
                continue
            hit = next(iter(hits.values()))
            first, prefix = hit if level else starts[0]
            if not level and (
                (number != left and _CONTINUATION.match(text, right, end))
                or (negative_end > 0 and 0 <= prefix - negative_end < 2)
                or _cuts_term(text, first, wanted, hits)
                or _cuts_term(text, right, wanted, hits)
            ):
                continue
            facts = int(number >= first) + int(negative >= first)
            size = total - prefix
            # Keep complete spans compact. For a word window spend spare
            # tokens on context, preferring the text following the query.
            score = (
                len(hits),
                level,
                bool(level and first == left),
                facts,
                -size if level else size,
                prefix - hit[1],
            )
            if score > best:
                best = score
                result = first, right

    scan(0, len(text), 2)
    return text[result[0] : result[1]].strip()
