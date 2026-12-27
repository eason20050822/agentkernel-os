"""Synchronous three-tier context memory with deterministic replacement and replay.

L1 holds whole pages, L2 their extractive summaries when absent from L1, and
L3 the original non-pinned documents. SQLite writes are append-only so a compact
checkpoint can refer to an older revision even after a key is rewritten. The
caller owns its connection and transaction. Discard this instance on rollback.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from .excerpt import evidence_excerpt
from .retrieval import TermIndex
from .tokens import count_tokens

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


@dataclass(frozen=True, slots=True)
class ContextWindow:
    text: str
    excerpt_key: str | None = None
    excerpt_tokens: int = 0


@dataclass(slots=True)
class _Frame:
    page: Page
    loaded: int
    touched: int
    hits: int = 0


@dataclass(frozen=True, slots=True)
class RetentionWeights:
    """Relative utility coefficients for non-pinned L1 pages."""

    recency: float
    frequency: float
    pin_bonus: float
    size_penalty: float

    def score(self, frame: _Frame, now: int, budget: int) -> float:
        page = frame.page
        value = (
            page.importance
            + self.recency / (1 + now - frame.touched)
            + self.frequency * min(frame.hits, 4) / 4
            + self.pin_bonus * (page.importance >= 0.8)
        )
        # A long item can evict multiple short ones. Protect small documents
        # from further length bias and always keep explicit pins out of ranking.
        return value / max(1.0, 6 * page.tokens / budget) ** self.size_penalty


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
    """Keep the lead and conclusion. The term index also covers omitted content."""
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

    def copy(self, pages: Iterable[Page]) -> None:
        """Clone a whole checkpoint atomically, preserving the caller's transaction."""
        db = self.db
        if db is None:
            for page in pages:
                self.write(page)
            return
        # A SAVEPOINT without an outer transaction commits on RELEASE. Match
        # sqlite3's ordinary DML behaviour for caller-managed connections.
        implicit = (
            not db.in_transaction
            and db.isolation_level is not None
            and getattr(db, "autocommit", None) is not True
        )
        if implicit:
            db.execute("BEGIN " + (db.isolation_level or "DEFERRED"))
        db.execute("SAVEPOINT vmm_copy")
        try:
            for page in pages:
                self.write(page, reuse=True)
            db.execute("RELEASE vmm_copy")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK TO vmm_copy")
                db.execute("RELEASE vmm_copy")
                if implicit:
                    db.rollback()
            raise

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

    # Calibrated with python -m backend.chaos.tune_pager. Hard pins are
    # unconditional; a further threshold bonus did not win on calibration.
    retention = RetentionWeights(0.08, 0.18, 0, 0.15)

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
        self._index: TermIndex | None = None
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
        return self.retention.score(frame, self._clock, self.budget), frame.loaded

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
        if self._index is not None:
            self._index.add(page.key, page.text)
        self._clock += 1
        self._frames.pop(key, None)
        if not self._admit(page):
            self._record("swap_out", key, tokens=page.tokens, source="input", target="l2")
        return page

    def _build_index(self) -> TermIndex:
        """Index full terms once per view. A summary hit cannot mask a better cold page."""
        index = TermIndex()
        for key, frame in self._frames.items():
            index.add(key, frame.page.text)
        for key, entry in self._archive.entries.items():
            if key not in self._frames:
                body = entry.summary if entry.tokens <= 24 else self._archive.read(key).text
                index.add(key, body)
        return index

    def recall(self, query: str, k: int = 1, *, allowed: set[str] | None = None) -> list[Page]:
        """Return whole matched pages, even when they cannot fit alongside the pins."""
        if not isinstance(query, str) or type(k) is not int:
            raise ValueError("query must be a string and k must be an integer")
        if k <= 0:
            return []
        if self._index is None:
            self._index = self._build_index()
        ranked = self._index.rank(query, allowed)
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

    def resident_pages(self) -> dict[str, Page]:
        """A detached mapping of immutable pages, without dumping the full archive."""
        return {key: frame.page for key, frame in self._frames.items()}

    def window(
        self, query: str, match: Page | None, *, order: Iterable[str] | None = None
    ) -> ContextWindow:
        """Render a single inference window, without changing whole-page residency.

        All pins precede a temporary extract of an oversized top match. The
        remaining budget admits visible whole pages in the caller's DAG order.
        Reload the current archive revision instead of trusting a stale match.
        """
        resident = self.resident_pages()
        visible = None if order is None else dict.fromkeys(order)
        pins = sorted((p for p in resident.values() if p.pinned), key=lambda p: p.key != "system")
        rendered = [p.text for p in pins]
        free = self.budget - sum(p.tokens for p in pins)
        excerpt_key, excerpt_tokens = None, 0
        if (
            match is not None
            and match.key not in resident
            and (visible is None or match.key in visible)
            and match.key in self._archive.entries
            and free > 0
        ):
            source = self._archive.read(match.key)
            excerpt = evidence_excerpt(source.text, query, free)
            if excerpt:
                rendered.append(excerpt)
                excerpt_key, excerpt_tokens = source.key, count_tokens(excerpt)
                free -= excerpt_tokens
        for key in resident if visible is None else visible:
            page = resident.get(key)
            if page is not None and not page.pinned and page.tokens <= free:
                rendered.append(page.text)
                free -= page.tokens
        return ContextWindow("\n".join(rendered), excerpt_key, excerpt_tokens)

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
            # Frame members are scalars. Avoid recursively deep-copying every
            # field while still detaching both mutable levels of the snapshot.
            "frames": [
                {
                    "loaded": f.loaded,
                    "touched": f.touched,
                    "hits": f.hits,
                    "page": {
                        "key": f.page.key,
                        "tokens": f.page.tokens,
                        "text": f.page.text,
                        "importance": f.page.importance,
                        "pinned": f.page.pinned,
                    },
                }
                for f in self._frames.values()
            ],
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
        if type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("unsupported VMM checkpoint version")
        if not isinstance(data.get("archive"), dict) or type(data.get("portable")) is not bool:
            raise ValueError("invalid checkpoint archive")
        source = data["namespace"]
        if not isinstance(source, str) or not source.strip() or "system" in data["archive"]:
            raise ValueError("invalid checkpoint namespace or archive key")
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
            if (
                type(raw["tokens"]) is not int
                or page.tokens != raw["tokens"]
                or page.key in vm._frames
            ):
                raise ValueError("invalid resident page")
            if page.pinned == (page.key in data["archive"]) or (
                page.key == "system" and not page.pinned
            ):
                raise ValueError("inconsistent checkpoint archive")
            frame = _Frame(page, item["loaded"], item["touched"], item["hits"])
            if (
                any(type(n) is not int for n in (frame.loaded, frame.touched, frame.hits))
                or not 0 < frame.loaded <= frame.touched <= vm._clock
                or frame.hits < 0
            ):
                raise ValueError("invalid checkpoint access history")
            vm._frames[page.key] = frame
        if sum(f.page.tokens for f in vm._frames.values()) > vm.budget:
            raise ValueError("checkpoint exceeds the context budget")
        if not isinstance(data["events"], list) or not all(
            isinstance(e, dict) for e in data["events"]
        ):
            raise ValueError("invalid checkpoint events")
        vm._events = [event.copy() for event in data["events"]]
        refs = data["archive"]
        # Validate all contents before writing any new revision. A conflicting
        # hot page must never turn into a different fact on the first page fault.
        if data["portable"]:
            pages = {
                key: _page(key, values["text"], values["importance"], False)
                for key, values in refs.items()
            }
            for key, page in pages.items():
                if key in vm._frames and page != vm._frames[key].page:
                    raise ValueError("resident page differs from its archive")
            vm._archive = _Archive(connection, vm.namespace)
            if pages:
                vm._archive.copy(pages.values())
        else:
            if any(type(rev) is not int or rev < 1 for rev in refs.values()):
                raise ValueError("invalid archive revision")
            vm._archive = _Archive(connection, vm.namespace)
            vm._archive.load(source, refs)
            for key, frame in vm._frames.items():
                if not frame.page.pinned and vm._archive.read(key, source) != frame.page:
                    raise ValueError("resident page differs from its archive")
            if source != vm.namespace and refs:
                vm._archive.copy(vm._archive.read(key, source) for key in refs)
        return vm
