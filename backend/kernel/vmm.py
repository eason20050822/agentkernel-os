"""Synchronous three-tier context memory with deterministic replacement and replay.

L1 holds whole pages, L2 their extractive summaries when absent from L1, and
L3 the original non-pinned documents. SQLite writes are append-only so a compact
checkpoint can refer to an older revision even after a key is rewritten. The
caller owns its connection and transaction. Discard this instance on rollback.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass
from math import log1p
from unicodedata import normalize

from .tokens import count_tokens

_CJK = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)")
_WORD = re.compile(r"[^\W_]+")
_METRICS = {
    "evict": "evictions",
    "swap_in": "swap_ins",
    "swap_out": "swap_outs",
    "fault": "faults",
    "hit": "hits",
    "miss": "misses",
}


@dataclass(frozen=True, slots=True)
class Page:
    key: str
    text: str
    tokens: int
    importance: float = 0.5
    pinned: bool = False


@dataclass(slots=True)
class _Frame:
    page: Page
    loaded: int
    touched: int
    hits: int = 0


@dataclass(frozen=True, slots=True)
class _Entry:
    tokens: int
    importance: float
    summary: str
    summary_tokens: int
    revision: int | None
    # Without a database, the archive lives in the standalone checkpoint.
    text: str | None = None


def _page(key: str, text: str, importance: float, pinned: bool) -> Page:
    if not isinstance(key, str) or not key.strip() or not isinstance(text, str):
        raise ValueError("a non-empty page key and string text are required")
    if type(importance) not in (float, int) or not 0 <= importance <= 1:
        raise ValueError("importance must be between 0 and 1")
    if type(pinned) is not bool:
        raise ValueError("pinned must be a boolean")
    return Page(key, text, count_tokens(text), float(importance), pinned)


def _summarize(page: Page) -> str:
    """Keep the lead and conclusion, reserving full-text search for omitted terms."""
    text = " ".join(page.text.split())
    if page.tokens <= 24:
        return text
    width = min(len(text) // 2, 180)
    tail = width // 3
    lead, end = text[: width - tail], text[-tail:]
    # A cut inside an English word must not create a new searchable term.
    if text[len(lead)].isascii() and text[len(lead)].isalnum():
        lead = re.sub(r"[A-Za-z0-9]+$", "", lead)
    if text[-tail - 1].isascii() and text[-tail - 1].isalnum():
        end = re.sub(r"^[A-Za-z0-9]+", "", end)
    excerpt = lead.rstrip() + " … " + end.lstrip()
    return excerpt if count_tokens(excerpt) < page.tokens else text


def _terms(text: str, *, query: bool = False) -> list[str]:
    """Index Han characters and overlapping bigrams alongside case-folded words."""
    terms = []
    for i, run in enumerate(_CJK.split(normalize("NFKC", text).casefold())):
        if i % 2 == 0:
            terms.extend(_WORD.findall(run))
        else:
            if not query or len(run) == 1:
                terms.extend(run)
            terms.extend(run[j : j + 2] for j in range(len(run) - 1))
    return terms


def _rank(terms: list[str], docs: dict[str, str]) -> list[str]:
    """BM25 (k1=1.2, b=0.75), with stable term accumulation and tie-breaking."""
    postings = {}
    df = Counter()
    total = 0
    for key, text in docs.items():
        words = _terms(text)
        total += len(words)
        matches = Counter(words)
        overlap = {term: matches[term] for term in terms if term in matches}
        if overlap:
            df.update(overlap.keys())
            postings[key] = (len(words), overlap)
    if not postings:
        return []
    n = len(docs)
    avg = total / n
    idf = {word: log1p((n - freq + 0.5) / (freq + 0.5)) for word, freq in df.items()}
    scores = {}
    for key, (length, overlap) in postings.items():
        norm = 1.2 * (0.25 + 0.75 * length / avg)
        scores[key] = sum(idf[t] * f * 2.2 / (f + norm) for t, f in overlap.items())
    return sorted(scores, key=lambda key: (-scores[key], key))


class _Archive:
    """Versioned write-through storage. Only summary metadata stays in RAM with SQLite."""

    def __init__(self, connection: sqlite3.Connection | None, namespace: str):
        self.db = connection
        self.namespace = namespace
        self.entries: dict[str, _Entry] = {}
        if self.db is not None:
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS vmm_archive (
                    revision INTEGER PRIMARY KEY, namespace TEXT NOT NULL, page_key TEXT NOT NULL,
                    tokens INTEGER NOT NULL, importance REAL NOT NULL, summary TEXT NOT NULL,
                    summary_tokens INTEGER NOT NULL, body TEXT NOT NULL
                )"""
            )
            self.db.execute(
                """CREATE INDEX IF NOT EXISTS vmm_archive_latest
                   ON vmm_archive (namespace, page_key, revision)"""
            )
            for verb in ("UPDATE", "DELETE"):
                self.db.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS immutable_vmm_archive_{verb}
                        BEFORE {verb} ON vmm_archive
                        BEGIN SELECT RAISE(ABORT, 'immutable archive'); END"""
                )

    def load(self, source: str, refs: dict[str, int] | None = None) -> None:
        """Open the latest namespace view or precisely the revisions in a checkpoint."""
        if self.db is None:
            if refs:
                raise ValueError("a compact checkpoint requires its SQLite connection")
            return
        select = """SELECT page_key, tokens, importance, summary, summary_tokens, revision
                    FROM vmm_archive WHERE namespace = ? AND revision IN """
        if refs is None:
            rows = self.db.execute(
                select
                + "(SELECT MAX(revision) FROM vmm_archive WHERE namespace=? GROUP BY page_key)",
                (source, source),
            )
            self.entries = {key: _Entry(*values) for key, *values in rows}
            return
        # Keep the parameter count below older SQLite builds' 999-variable limit.
        ids = list(refs.values())
        for start in range(0, len(ids), 900):
            batch = ids[start : start + 900]
            slots = ",".join("?" for _ in batch)
            rows = self.db.execute(select + f"({slots})", (source, *batch))
            self.entries.update((key, _Entry(*values)) for key, *values in rows)
        if {key: entry.revision for key, entry in self.entries.items()} != refs:
            raise ValueError("missing or inconsistent archive revisions")
        if source != self.namespace:
            for key in refs:
                self.write(self.read(key, source), reuse=True)

    def write(self, page: Page, *, reuse: bool = False) -> None:
        # Reopening an older portable snapshot must not overwrite the latest
        # namespace view or create another copy of every revision on each read.
        if reuse and self.db is not None:
            row = self.db.execute(
                """SELECT tokens, importance, summary, summary_tokens, revision
                   FROM vmm_archive
                   WHERE namespace=? AND page_key=? AND importance=? AND body=?
                   ORDER BY revision DESC LIMIT 1""",
                (self.namespace, page.key, page.importance, page.text),
            ).fetchone()
            if row is not None:
                self.entries[page.key] = _Entry(*row)
                return
        summary = _summarize(page)
        info = (page.tokens, page.importance, summary, count_tokens(summary))
        if self.db is None:
            self.entries[page.key] = _Entry(*info, None, page.text)
            return
        cursor = self.db.execute(
            """INSERT INTO vmm_archive
               (namespace, page_key, tokens, importance, summary, summary_tokens, body)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (self.namespace, page.key, *info, page.text),
        )
        self.entries[page.key] = _Entry(*info, cursor.lastrowid)

    def read(self, key: str, source: str | None = None) -> Page:
        entry = self.entries[key]
        text = entry.text
        if self.db is not None:
            row = self.db.execute(
                "SELECT body FROM vmm_archive WHERE namespace=? AND page_key=? AND revision=?",
                (source or self.namespace, key, entry.revision),
            ).fetchone()
            if row is None:
                raise ValueError("missing archive revision")
            text = row[0]
        return Page(key, text, entry.tokens, entry.importance)


class VMM:
    """One namespace view. New instances see existing archives as of construction."""

    def __init__(
        self,
        budget: int = 4096,
        policy: str = "importance",
        *,
        connection: sqlite3.Connection | None = None,
        namespace: str = "default",
    ):
        if type(budget) is not int or budget <= 0:
            raise ValueError("budget must be a positive integer")
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("namespace must be a non-empty string")
        self.budget = budget
        self.policy = policy
        self.namespace = namespace
        self._clock = 0
        self._frames: dict[str, _Frame] = {}
        self._events: list[dict] = []
        self._counts = dict.fromkeys(_METRICS.values(), 0)
        self._archive = _Archive(connection, namespace)
        self._archive.load(namespace)

    @property
    def policy(self) -> str:
        return self._policy

    @policy.setter
    def policy(self, value: str) -> None:
        if value not in ("fifo", "lru", "importance"):
            raise ValueError("policy must be fifo, lru or importance")
        self._policy = value

    def _record(self, kind: str, key: str, **fields) -> None:
        self._counts[_METRICS[kind]] += 1
        self._events.append({"kind": kind, "key": key, **fields})

    def drain_events(self) -> list[dict]:
        """Return pending transitions once, leaving cumulative counters intact."""
        events, self._events = self._events, []
        return events

    def _priority(self, frame: _Frame) -> tuple[float, int]:
        if self.policy == "fifo":
            return frame.loaded, frame.loaded
        if self.policy == "lru":
            return frame.touched, frame.loaded
        # A bounded recency/frequency bonus keeps priority stable on long runs.
        recency = 1 / (1 + self._clock - frame.touched)
        frequency = min(frame.hits, 4) / 4
        return 0.7 * frame.page.importance + 0.2 * recency + 0.1 * frequency, frame.loaded

    def _admit(self, page: Page, protected: set[str] | None = None) -> bool:
        """Plan an admission before evicting. A failed admission preserves the working set."""
        incoming = _Frame(page, self._clock, self._clock)
        excess = sum(f.page.tokens for f in self._frames.values()) + page.tokens - self.budget
        if excess > 0:
            candidates = [
                f
                for f in self._frames.values()
                if not f.page.pinned and (not protected or f.page.key not in protected)
            ]
            # On a new write, a low-value page can go directly to secondary storage.
            # An explicit recall takes precedence, protecting higher-ranked results.
            if self.policy == "importance" and not page.pinned and protected is None:
                candidates.append(incoming)
            victims = []
            for frame in sorted(candidates, key=self._priority):
                if frame is incoming:
                    return False
                victims.append(frame.page)
                excess -= frame.page.tokens
                if excess <= 0:
                    break
            if excess > 0:
                return False
            for old in victims:
                del self._frames[old.key]
                self._record("evict", old.key, tokens=old.tokens, policy=self.policy)
                self._record("swap_out", old.key, tokens=old.tokens, source="l1", target="l2")
        self._frames[page.key] = incoming
        return True

    def put(
        self,
        key: str,
        text: str,
        *,
        importance: float = 0.5,
        pinned: bool = False,
    ) -> Page:
        """Write a page. System and previously pinned keys remain pinned on replacement."""
        page = _page(key, text, importance, pinned)
        old = self._frames.get(key)
        if key == "system" or pinned or (old and old.page.pinned):
            page = Page(key, text, page.tokens, page.importance, True)
            fixed = sum(
                f.page.tokens for k, f in self._frames.items() if k != key and f.page.pinned
            )
            if fixed + page.tokens > self.budget:
                raise ValueError("pinned pages exceed the context budget")
            self._archive.entries.pop(key, None)
        else:
            self._archive.write(page)
        self._clock += 1
        self._frames.pop(key, None)
        if not self._admit(page):
            self._record("swap_out", key, tokens=page.tokens, source="input", target="l2")
        return page

    def recall(self, query: str, k: int = 1) -> list[Page]:
        """Return whole matched pages, even when they cannot fit alongside the pins."""
        if not isinstance(query, str) or type(k) is not int:
            raise ValueError("query must be a string and k must be an integer")
        if k <= 0:
            return []
        terms = sorted(set(_terms(query, query=True)))
        cold = {key: e for key, e in self._archive.entries.items() if key not in self._frames}
        docs = {key: f.page.text for key, f in self._frames.items()}
        docs.update((key, e.summary) for key, e in cold.items())
        ranked = _rank(terms, docs) if terms else []
        if terms and len(ranked) < k:
            found = set(ranked)
            fallback = {
                key: self._archive.read(key).text
                for key, e in cold.items()
                if e.summary_tokens < e.tokens and key not in found
            }
            ranked.extend(_rank(terms, fallback))
        if not ranked:
            self._record("miss", "")
            return []

        pages = []
        protected = set()
        for key in ranked[:k]:
            self._clock += 1
            if key in self._frames:
                frame = self._frames[key]
                frame.hits += 1
                frame.touched = self._clock
                page = frame.page
                self._record("hit", key, tokens=page.tokens, source="l1")
            else:
                page = self._archive.read(key)
                self._record("fault", key, tokens=page.tokens, source="l3", target="l1")
                if self._admit(page, protected):
                    self._record("swap_in", key, tokens=page.tokens, source="l3", target="l1")
            protected.add(key)
            pages.append(page)
        return pages

    def context(self) -> str:
        """Render the system page first, then other pins, then pages in admission order."""
        pages = (f.page for f in self._frames.values())
        ordered = sorted(pages, key=lambda p: (p.key != "system", not p.pinned))
        return "\n".join(p.text for p in ordered)

    def stats(self) -> dict:
        """Hit rate is per page request (an empty result is one miss).
        Compression ratio is original L2 tokens divided by summary tokens.
        """
        cold = [e for key, e in self._archive.entries.items() if key not in self._frames]
        compact = sum(e.summary_tokens for e in cold)
        original = sum(e.tokens for e in cold)
        requests = sum(self._counts[name] for name in ("hits", "faults", "misses"))
        return {
            "budget": self.budget,
            "policy": self.policy,
            "namespace": self.namespace,
            "l1_pages": len(self._frames),
            "l1_tokens": sum(f.page.tokens for f in self._frames.values()),
            "pinned_pages": sum(f.page.pinned for f in self._frames.values()),
            "l2_pages": len(cold),
            "l2_tokens": compact,
            "l2_original_tokens": original,
            "compression_ratio": original / compact if compact else 1.0,
            "l3_pages": len(self._archive.entries),
            "hit_rate": self._counts["hits"] / requests if requests else 0.0,
            **self._counts,
        }

    def dump(self, *, portable: bool = True) -> dict:
        """Return a JSON-ready checkpoint. Use portable=False for SQLite revision references."""
        portable = portable or self._archive.db is None
        if portable:
            archive = {
                key: {"text": self._archive.read(key).text, "importance": entry.importance}
                for key, entry in self._archive.entries.items()
            }
        else:
            archive = {key: entry.revision for key, entry in self._archive.entries.items()}
        return {
            "version": 1,
            "budget": self.budget,
            "policy": self.policy,
            "namespace": self.namespace,
            "clock": self._clock,
            "frames": [asdict(frame) for frame in self._frames.values()],
            "archive": archive,
            "portable": portable,
            "counts": self._counts.copy(),
            "events": [event.copy() for event in self._events],
        }

    @classmethod
    def restore(
        cls,
        data: dict,
        *,
        connection: sqlite3.Connection | None = None,
        namespace: str | None = None,
    ) -> VMM:
        """Resume only the checkpoint's pages, cloning revisions for a new namespace."""
        if data.get("version") != 1:
            raise ValueError("unsupported VMM checkpoint version")
        if not isinstance(data.get("archive"), dict) or type(data.get("portable")) is not bool:
            raise ValueError("invalid checkpoint archive")
        source = data["namespace"]
        vm = cls(
            data["budget"], data["policy"], namespace=source if namespace is None else namespace
        )
        vm._clock = data["clock"]
        vm._counts = {name: data["counts"][name] for name in _METRICS.values()}
        if any(type(n) is not int or n < 0 for n in (vm._clock, *vm._counts.values())):
            raise ValueError("invalid checkpoint counters")
        for item in data["frames"]:
            raw = item["page"]
            page = _page(raw["key"], raw["text"], raw["importance"], raw["pinned"])
            if page.tokens != raw["tokens"] or page.key in vm._frames:
                raise ValueError("invalid resident page")
            if page.pinned == (page.key in data["archive"]) or (
                page.key == "system" and not page.pinned
            ):
                raise ValueError("inconsistent checkpoint archive")
            frame = _Frame(page, item["loaded"], item["touched"], item["hits"])
            if not 0 < frame.loaded <= frame.touched <= vm._clock or frame.hits < 0:
                raise ValueError("invalid checkpoint access history")
            vm._frames[page.key] = frame
        if sum(f.page.tokens for f in vm._frames.values()) > vm.budget:
            raise ValueError("checkpoint exceeds the context budget")
        vm._archive = _Archive(connection, vm.namespace)
        if data["portable"]:
            for key, values in data["archive"].items():
                page = _page(key, values["text"], values["importance"], False)
                vm._archive.write(page, reuse=True)
        else:
            vm._archive.load(source, data["archive"])
        vm._events = [event.copy() for event in data["events"]]
        return vm
