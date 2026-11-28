"""The discovery cache: what each cam page held, so a refresh fetches only some pages.

A scraper's index is read fresh every refresh, but a page is fetched only when it has
no record (new, evicted, or its sitemap `<lastmod>` is newer than the record) or its
record is due, up to the source's budget. Every other page's cams come from its
record. A record is derived data, the titled cams a page held, never a response body.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from random import random
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from webcam_aggregator.fetch import (
    CONN_ERROR,
    HOST_BACKOFF,
    OK,
    TIMEOUT,
    FetcherProtocol,
    thread_imap,
)
from webcam_aggregator.models import Candidate

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterator, Mapping

    from webcam_aggregator.store import Store, Tx

log = logging.getLogger("webcam-aggregator.page-cache")

# Bulk writes go in chunks of this many rows, so no one transaction holds the write
# lock for long.
_CHUNK_ROWS = 5000


@runtime_checkable
class _OutcomeFetcher(Protocol):
    def get_with_outcome(
        self, url: str, timeout: float = ..., /
    ) -> tuple[str | None, str]: ...


# The outcome noted for a fetcher that reports only a body (None: it failed).
_FAILED = "failed"


class StepFetch:
    """A source's fetcher that notes each fetch's outcome while a page step runs.

    A page step (the page fetch and every extra hop its `_candidates` makes) runs on
    one worker thread, so the outcomes are noted per thread, and a hop's failure counts
    against its page without the source passing anything back.
    """

    _inner: FetcherProtocol
    _local: threading.local

    def __init__(self, inner: FetcherProtocol) -> None:
        """Wrap the source's own fetcher."""
        self._inner = inner
        self._local = threading.local()

    def get(self, url: str, timeout: float = 20.0, /) -> str | None:
        """Fetch `url` and return its body as text, or None on failure."""
        if isinstance(self._inner, _OutcomeFetcher):
            body, outcome = self._inner.get_with_outcome(url, timeout)
        else:
            body = self._inner.get(url, timeout)
            outcome = OK if body is not None else _FAILED
        noted: list[str] | None = getattr(self._local, "outcomes", None)
        if noted is not None:
            noted.append(outcome)
        return body

    @contextlib.contextmanager
    def noting(self) -> Generator[list[str]]:
        """Collect the outcomes of this thread's fetches for the length of a step."""
        self._local.outcomes = outcomes = []
        try:
            yield outcomes
        finally:
            self._local.outcomes = None


@dataclass(frozen=True)
class Step:
    """One page step's result: the titled cams, and every fetch's outcome in order."""

    cams: list[Candidate]
    outcomes: list[str]


@dataclass
class _Record:
    fetched_at: int | None = None
    due_at: int | None = None
    failures: int = 0
    cams: list[Candidate] = field(default_factory=list)


class PageCache:
    """One source's page records in the store: the rows bound to its name.

    With no store, nothing is remembered and every page is fetched every refresh.
    """

    source: str
    _store: Store | None
    clock: Callable[[], float]
    rng: Callable[[], float]
    # The last crawl's pages served from their records, for `evict`.
    _reused: dict[str, list[Candidate]]
    # Page-record writes the last crawl failed to save.
    _unsaved: int

    def __init__(
        self,
        store: Store | None,
        source: str,
        *,
        clock: Callable[[], float] = time.time,
        rng: Callable[[], float] = random,
    ) -> None:
        """Bind `store`'s page rows for `source`.

        `rng` returns [0, 1) and spreads each record's due time over half a max age.
        """
        self.source = source
        self._store = store
        self.clock = clock
        self.rng = rng
        self._reused = {}
        self._unsaved = 0

    def load(self) -> dict[str, _Record]:
        """Return the source's page records, by page URL."""
        if self._store is None:
            return {}
        rows = self._store.read(
            "SELECT p.page_url, p.fetched_at, p.due_at, p.failures, c.title, "
            "c.angle_key, c.category, c.target_url, c.predisc_key "
            "FROM page p LEFT JOIN page_cam c "
            "ON c.source = p.source AND c.page_url = p.page_url "
            "WHERE p.source = ? ORDER BY p.page_url, c.pos",
            (self.source,),
        )
        records: dict[str, _Record] = {}
        for url, fetched, due, failures, title, angle, cat, target, key in rows:
            rec = records.get(url)
            if rec is None:
                rec = records[url] = _Record(fetched, due, failures)
            if target is not None:
                rec.cams.append(
                    Candidate(title, angle, cat, self.source, url, target, key)
                )
        return records

    def _write(self, label: str, fn: Callable[[Tx], None]) -> None:
        # Keyed by source, as the refresh's own save is: that save, every refresh,
        # heals this source's page-record failures too.
        if self._store is not None and not self._store.write(
            f"{self.source}'s {label}", fn, key=self.source, quiet=True
        ):
            self._unsaved += 1

    def save_index(self, listed: list[str], missing: list[str]) -> None:
        """Add the pages new to the index, and delete the rows of those it dropped."""
        rows = [(u, True) for u in listed] + [(u, False) for u in missing]
        for i in range(0, len(rows), _CHUNK_ROWS):
            chunk = rows[i : i + _CHUNK_ROWS]

            def write(tx: Tx, chunk: list[tuple[str, bool]] = chunk) -> None:
                tx.executemany(
                    "INSERT INTO page (source, page_url) VALUES (?, ?) "
                    "ON CONFLICT DO NOTHING",
                    ((self.source, u) for u, add in chunk if add),
                )
                tx.executemany(
                    "DELETE FROM page WHERE source = ? AND page_url = ?",
                    ((self.source, u) for u, add in chunk if not add),
                )

            self._write("page index", write)

    def save(self, url: str, rec: _Record) -> None:
        """Write one page's record and its cams, replacing what it held."""

        def write(tx: Tx) -> None:
            tx.execute(
                "INSERT INTO page (source, page_url, fetched_at, due_at, failures) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (source, page_url) DO UPDATE SET "
                "fetched_at = excluded.fetched_at, due_at = excluded.due_at, "
                "failures = excluded.failures",
                (self.source, url, rec.fetched_at, rec.due_at, rec.failures),
            )
            tx.execute(
                "DELETE FROM page_cam WHERE source = ? AND page_url = ?",
                (self.source, url),
            )
            tx.executemany(
                "INSERT INTO page_cam (source, page_url, pos, title, angle_key, "
                "category, target_url, predisc_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        self.source,
                        url,
                        pos,
                        c.title,
                        c.angle_key,
                        c.category,
                        c.target_url,
                        c.predisc_key,
                    )
                    for pos, c in enumerate(rec.cams)
                ),
            )

        self._write("page record", write)

    def crawl(
        self,
        index: Mapping[str, int | None],
        step: Callable[[str], Step],
        *,
        budget: int | None,
        max_age_seconds: float,
    ) -> Iterator[Candidate]:
        """Yield the cams of every page in `index`, in its order.

        `index` maps each page URL to its `<lastmod>` (unix seconds) or None. `step`
        fetches and parses one page; it runs on worker threads, for the pages this
        refresh selects. Each record commits as its page is taken, so a refresh cut
        short keeps the pages it got through.
        """
        self._unsaved = 0
        r = _Crawl(self, index, max_age_seconds)
        self._reused = r.reused
        selected = r.select(budget)
        stop = threading.Event()

        def run(url: str) -> Step | None:
            return None if stop.is_set() else step(url)

        results = thread_imap(run, [u for u in index if u in selected])
        for url in index:
            if url in selected:
                yield from r.take(url, next(results), stop)
            else:
                yield from r.reuse(url)
        yield from r.finish()
        if self._unsaved:
            log.warning(
                "store: %d of %s's page-record writes not saved, carrying on in memory",
                self._unsaved,
                self.source,
            )

    def evict(self, dead_targets: Collection[str]) -> None:
        """Drop the records, reused by the last crawl, that hold a dead target.

        The page is fetched afresh next refresh, which heals a lapsed token or a
        changed embed. A page fetched in that crawl keeps its record: fetching it again
        would only find the same target.
        """
        urls = [
            u
            for u, cams in self._reused.items()
            if any(c.target_url in dead_targets for c in cams)
        ]
        self._reused = {}
        if not urls:
            return

        def write(tx: Tx) -> None:
            rows = [(self.source, u) for u in urls]
            tx.executemany(
                "UPDATE page SET fetched_at = NULL, due_at = NULL, failures = 0 "
                "WHERE source = ? AND page_url = ?",
                rows,
            )
            tx.executemany(
                "DELETE FROM page_cam WHERE source = ? AND page_url = ?", rows
            )

        self._write("evictions", write)


# A fresh fetch failing with one of these looks like the site refusing us, not like a
# page that is gone: enough of them in a row stops the refresh fetching.
_BLOCK_SHAPED = frozenset({"http-403", TIMEOUT, CONN_ERROR, HOST_BACKOFF})
_GONE = frozenset({"http-404", "http-410"})
# Consecutive failures after which a page waits a full max age, its old record serving.
_MAX_FAILURES = 3
# Re-fetched pages that had cams coming back empty, all of them and at least this many
# in one refresh, read as a soft block (a challenge page answering 200).
_SOFT_BLOCK_PAGES = 5
# Early stop: after this many fresh fetches, more than this share of the latest that
# many failing block-shaped stops the fetching.
_EARLY_STOP_WINDOW = 20
_EARLY_STOP_SHARE = 0.8
# A fresh index listing fewer than this share of the pages listed last time is broken.
_INDEX_KEEP_SHARE = 0.5


class _Crawl:
    """One refresh's pass over a source's index: its selection and verdicts."""

    reused: dict[str, list[Candidate]]
    _cache: PageCache
    _index: Mapping[str, int | None]
    _max_age: float
    _now: int
    _records: dict[str, _Record]
    _emptied: list[str]
    _kept_cams: int
    _recent: deque[bool]
    _fetched: int
    _skipped: int

    def __init__(
        self, cache: PageCache, index: Mapping[str, int | None], max_age: float
    ) -> None:
        self._cache = cache
        self._index = index
        self._max_age = max_age
        self._now = int(cache.clock())
        self._records = cache.load()
        self.reused = {}
        self._emptied = []  # re-fetched, had cams, came back with none
        self._kept_cams = 0  # re-fetched, had cams, still has some
        self._recent = deque(maxlen=_EARLY_STOP_WINDOW)
        self._fetched = 0
        self._skipped = 0
        self._read_index()

    def _read_index(self) -> None:
        listed = [u for u in self._index if u not in self._records]
        missing = [u for u in self._records if u not in self._index]
        if missing and len(self._index) < _INDEX_KEEP_SHARE * len(self._records):
            log.warning(
                "%s: index lists %d pages, under half the %d it listed before; "
                "keeping the records of the pages it left out",
                self._cache.source,
                len(self._index),
                len(self._records),
            )
            missing = []
        self._cache.save_index(listed, missing)

    def _has_record(self, url: str) -> bool:
        rec = self._records.get(url)
        if rec is None or rec.fetched_at is None:
            return False
        lastmod = self._index[url]
        return lastmod is None or lastmod <= rec.fetched_at

    def select(self, budget: int | None) -> set[str]:
        """Pick the pages to fetch, up to `budget`.

        Pages whose last fetch failed go first, then those with no record, then the
        due, the longest overdue first.
        """

        def failed(url: str) -> bool:
            rec = self._records.get(url)
            return rec is not None and rec.failures > 0

        new = [u for u in self._index if not self._has_record(u)]
        due = sorted(
            (
                u
                for u in self._index
                if self._has_record(u) and (self._records[u].due_at or 0) <= self._now
            ),
            key=lambda u: self._records[u].due_at or 0,
        )
        order = sorted(new + due, key=lambda u: not failed(u))
        return set(order if budget is None else order[:budget])

    def reuse(self, url: str) -> list[Candidate]:
        """Return the cams a page's record holds, for a page this refresh skips."""
        rec = self._records.get(url)
        if rec is None or rec.fetched_at is None:
            return []
        self.reused[url] = rec.cams
        return rec.cams

    def _record(self, url: str, cams: list[Candidate]) -> None:
        jitter = 0.5 + 0.5 * self._cache.rng()
        rec = _Record(self._now, self._now + int(self._max_age * jitter), 0, cams)
        self._records[url] = rec
        self._cache.save(url, rec)

    def _fail(self, url: str, fresh: list[Candidate]) -> list[Candidate]:
        """Count a failed fetch; return the old record's cams, or `fresh` if none."""
        rec = self._records.setdefault(url, _Record())
        rec.failures += 1
        if rec.failures >= _MAX_FAILURES:
            # Treated as just fetched: it waits a full max age, its old cams serving.
            if rec.fetched_at is None:
                rec.cams = fresh
            rec.fetched_at, rec.failures = self._now, 0
            rec.due_at = self._now + int(self._max_age)
        self._cache.save(url, rec)
        if rec.fetched_at is None:
            return fresh
        self.reused[url] = rec.cams
        return rec.cams

    def take(self, url: str, s: Step | None, stop: threading.Event) -> list[Candidate]:
        """Turn one selected page's step into its record; return the cams to serve."""
        if s is None:  # the refresh stopped fetching before this page
            self._skipped += 1
            return self.reuse(url)
        self._fetched += 1
        # The page's own fetch decides; an extra hop's 404/410 is an answer (that
        # embed is gone), not a failure, and the page keeps the cams it still has.
        failed = not s.outcomes or any(
            o != OK and (i == 0 or o not in _GONE) for i, o in enumerate(s.outcomes)
        )
        self._recent.append(failed and any(o in _BLOCK_SHAPED for o in s.outcomes))
        if self._fetched >= _EARLY_STOP_WINDOW and sum(
            self._recent
        ) > _EARLY_STOP_SHARE * len(self._recent):
            stop.set()
        if s.outcomes and s.outcomes[0] in _GONE:
            self._record(url, [])
            return []
        if failed:
            return self._fail(url, s.cams)
        old = self._records.get(url)
        had = old is not None and old.fetched_at is not None and old.cams
        if had and not s.cams:
            self._emptied.append(url)  # decided once the refresh has seen every page
            return []
        if had:
            self._kept_cams += 1
        self._record(url, s.cams)
        return s.cams

    def finish(self) -> Iterator[Candidate]:
        """Settle the pages that came back empty, and say why the crawl fell short."""
        name = self._cache.source
        if len(self._emptied) >= _SOFT_BLOCK_PAGES and not self._kept_cams:
            log.warning(
                "%s: %d re-fetched pages that held cams came back empty, and none "
                "kept theirs; a soft block? keeping their records",
                name,
                len(self._emptied),
            )
            for url in self._emptied:
                yield from self._fail(url, [])
        else:
            for url in self._emptied:
                self._record(url, [])
        if self._skipped:
            log.warning(
                "%s: stopped fetching after %d pages, most of the last %d refused "
                "(blocked?); %d pages left to their records",
                name,
                self._fetched,
                len(self._recent),
                self._skipped,
            )
