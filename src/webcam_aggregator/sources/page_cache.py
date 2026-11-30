"""The discovery cache: what each cam page held, so a refresh fetches only some pages.

A scraper's index is read every refresh (one too costly for that is stored and read
again once due), but a page is fetched only when it has no record (new, evicted, or
its sitemap `<lastmod>` is newer than the record) or its record is due, up to the
source's budget. Every other page's cams come from its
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
    # While an index is read: every thread's outcomes, since `_page_urls` may fan out.
    _index_outcomes: list[str] | None
    _lock: threading.Lock

    def __init__(self, inner: FetcherProtocol) -> None:
        """Wrap the source's own fetcher."""
        self._inner = inner
        self._local = threading.local()
        self._index_outcomes = None
        self._lock = threading.Lock()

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
        with self._lock:
            if self._index_outcomes is not None:
                self._index_outcomes.append(outcome)
        return body

    @contextlib.contextmanager
    def noting_index(self) -> Generator[list[str]]:
        """Collect the outcomes of every thread's fetches while the index is read."""
        self._index_outcomes = outcomes = []
        try:
            yield outcomes
        finally:
            self._index_outcomes = None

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
    # The parsing code's version that made it; a record from another is due.
    version: str | None = None


@dataclass(frozen=True)
class Listing:
    """A source's stored index, for one read less often than its pages are."""

    titles: dict[str, str]  # page URL -> the title the index gives it
    due_at: int | None  # when to read it again; None if never read
    shrunk_reads: int  # reads in a row that listed under half the pages before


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
    # Refreshes in a row whose index listed under half the pages before it.
    shrunk_streak: int
    # The last read of the records failed: write none until one succeeds.
    _blind: bool
    # Across refreshes: whether each recent fresh fetch was refused (early stop), and
    # whether each recent telling answer (a page that has or had cams) showed cams.
    recent_refused: deque[bool]
    refused_streak: int
    recent_telling: deque[bool]
    last_serving: bool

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
        self.recent_refused = deque(maxlen=_EARLY_STOP_WINDOW)
        self.refused_streak = 0
        self.shrunk_streak = 0
        self._blind = False
        self.recent_telling = deque(maxlen=_TELLING_PAGES)
        self.last_serving = False

    def load(self) -> dict[str, _Record] | None:
        """Return the source's page records, by page URL; None if they can't be read.

        After a failed read, nothing is written until a read succeeds.
        """
        if self._store is None:
            return {}
        rows = self._store.read(
            "SELECT p.page_url, p.fetched_at, p.due_at, p.failures, "
            "p.record_version, c.title, "
            "c.angle_key, c.category, c.target_url, c.predisc_key "
            "FROM page p LEFT JOIN page_cam c "
            "ON c.source = p.source AND c.page_url = p.page_url "
            "WHERE p.source = ? ORDER BY p.page_url, c.pos",
            (self.source,),
        )
        self._blind = rows is None
        if rows is None:
            return None
        records: dict[str, _Record] = {}
        for (
            url,
            fetched,
            due,
            failures,
            version,
            title,
            angle,
            cat,
            target,
            key,
        ) in rows:
            rec = records.get(url)
            if rec is None:
                rec = records[url] = _Record(fetched, due, failures, version=version)
            if target is not None:
                rec.cams.append(
                    Candidate(title, angle, cat, self.source, url, target, key)
                )
        return records

    def _write(self, label: str, fn: Callable[[Tx], None]) -> None:
        # Keyed by source, as the refresh's own save is: that save, every refresh,
        # heals this source's page-record failures too.
        if self._blind:
            return
        if self._store is not None and not self._store.write(
            f"{self.source}'s {label}", fn, key=self.source, quiet=True
        ):
            self._unsaved += 1

    def listing(self) -> Listing:
        """Return the stored index: each page URL's listed title, and its read state.

        For a source whose index costs too much to read every refresh: it reads it
        again once it is due, and hands `crawl` this one meanwhile.
        """
        if self._store is None:
            return Listing({}, None, 0)
        rows = self._store.read(
            "SELECT page_url, listed_title FROM page WHERE source = ?", (self.source,)
        )
        state = self._store.read(
            "SELECT due_at, shrunk_reads FROM page_index WHERE source = ?",
            (self.source,),
        )
        # An unreadable listing reads as none: the source reads its index afresh.
        due, shrunk = state[0] if state else (None, 0)
        return Listing({u: t or "" for u, t in rows or []}, due, shrunk)

    def save_listing(
        self,
        titles: Mapping[str, str],
        *,
        due_at: int,
        shrunk_reads: int,
        drop: Collection[str] = (),
    ) -> bool:
        """Store an index read's pages and titles, and when to read it again.

        `drop` is the pages it no longer lists, deleted with their records. The read
        state (and the drop) is saved only once every page is, so a failed write leaves
        the index due rather than marking a partial one read. Returns whether it was.
        """
        unsaved = self._unsaved
        rows = list(titles.items())
        for i in range(0, len(rows), _CHUNK_ROWS):
            chunk = rows[i : i + _CHUNK_ROWS]

            def write(tx: Tx, chunk: list[tuple[str, str]] = chunk) -> None:
                tx.executemany(
                    "INSERT INTO page (source, page_url, listed_title) "
                    "VALUES (?, ?, ?) ON CONFLICT (source, page_url) DO UPDATE SET "
                    "listed_title = excluded.listed_title",
                    ((self.source, u, t) for u, t in chunk),
                )

            self._write("page listing", write)
        if self._unsaved != unsaved:
            return False

        def stamp(tx: Tx) -> None:
            tx.executemany(
                "DELETE FROM page WHERE source = ? AND page_url = ?",
                ((self.source, u) for u in drop),
            )
            tx.execute(
                "INSERT INTO page_index (source, due_at, shrunk_reads) "
                "VALUES (?, ?, ?) ON CONFLICT (source) DO UPDATE SET "
                "due_at = excluded.due_at, shrunk_reads = excluded.shrunk_reads",
                (self.source, due_at, shrunk_reads),
            )

        self._write("page listing", stamp)
        return self._unsaved == unsaved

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
                "INSERT INTO page (source, page_url, fetched_at, due_at, failures, "
                "record_version) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source, page_url) DO UPDATE SET "
                "fetched_at = excluded.fetched_at, due_at = excluded.due_at, "
                "failures = excluded.failures, "
                "record_version = excluded.record_version",
                (
                    self.source,
                    url,
                    rec.fetched_at,
                    rec.due_at,
                    rec.failures,
                    rec.version,
                ),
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
        version: str,
        complete: bool,
    ) -> Iterator[Candidate]:
        """Yield the cams of every page in `index`, in its order.

        `index` maps each page URL to its `<lastmod>` (unix seconds) or None; one not
        `complete` (a part of it failed to fetch) only adds pages, never drops one.
        A record made by another `version` of the parsing code is due.
        `step` fetches and parses one page; it runs on worker threads, for the pages
        this refresh selects. Each record commits as its page is taken, so a refresh cut
        short keeps the pages it got through.
        """
        r = _Crawl(self, index, max_age_seconds, version, complete=complete)
        self._reused = r.reused
        selected = r.select(budget)
        stop = threading.Event()

        def run(url: str) -> Step | None:
            return None if stop.is_set() else step(url)

        results = thread_imap(run, [u for u in index if u in selected])
        # Cams stream out in index order until a page answers empty, whose verdict
        # waits for the crawl's end; from there on they are held back to keep order.
        held: list[tuple[str, list[Candidate] | None]] = []
        for url in index:
            cams = r.take(url, next(results), stop) if url in selected else r.reuse(url)
            if held or cams is None:
                held.append((url, cams))
            else:
                yield from cams
        settled = r.finish()
        for url, cams in held:
            yield from settled[url] if cams is None else cams
        stopped = f", {r.skipped} left by the early stop" if r.skipped else ""
        log.info(
            "%s: %d pages listed — %d fetched, %d not due, %d due but over budget%s",
            self.source,
            len(index),
            r.fetched,
            len(index) - r.wanted,
            r.wanted - len(selected),
            stopped,
        )
        if self._unsaved:
            log.warning(
                "store: %d of %s's page-record writes not saved, carrying on in memory",
                self._unsaved,
                self.source,
            )
        self._unsaved = 0

    def evict(self, dead: Collection[str], offline: Collection[str]) -> None:
        """Act on liveness for the records the last crawl reused.

        A record holding a `dead` target is evicted: due at once, ranked by its age
        like any due page, so the next refresh with budget for it fetches the page
        afresh (a lapsed token, a changed embed). It keeps its cams meanwhile, so an
        empty answer then still reads as a page that had cams. One whose cams are all
        `offline` is due within a day, since its page may now embed a new broadcast. A
        page fetched in that crawl keeps its record: fetching it again would only find
        the same targets.
        """
        reused, self._reused = self._reused, {}
        evict = [
            u for u, cams in reused.items() if any(c.target_url in dead for c in cams)
        ]
        held = sum(len(cams) for cams in reused.values())
        failing = sum(c.target_url in dead for cams in reused.values() for c in cams)
        if len(evict) >= _MASS_EVICT_PAGES and failing > _MASS_EVICT_SHARE * held:
            log.warning(
                "%s: liveness would evict %d of %d reused page records at once; "
                "a probe-side outage? keeping them",
                self.source,
                len(evict),
                len(reused),
            )
            evict = []
        soon = int(self.clock()) + _OFFLINE_RECHECK
        off_air = [
            u
            for u, cams in reused.items()
            if u not in evict and cams and all(c.target_url in offline for c in cams)
        ]
        for i in range(0, len(evict), _CHUNK_ROWS):
            rows = [(self.source, u) for u in evict[i : i + _CHUNK_ROWS]]

            def due_now(tx: Tx, rows: list[tuple[str, str]] = rows) -> None:
                tx.executemany(
                    "UPDATE page SET due_at = fetched_at, failures = 0 "
                    "WHERE source = ? AND page_url = ?",
                    rows,
                )

            self._write("liveness rechecks", due_now)
        for i in range(0, len(off_air), _CHUNK_ROWS):
            rows = [(soon, self.source, u) for u in off_air[i : i + _CHUNK_ROWS]]

            def recheck(tx: Tx, rows: list[tuple[int, str, str]] = rows) -> None:
                tx.executemany(
                    "UPDATE page SET due_at = MIN(due_at, ?) "
                    "WHERE source = ? AND page_url = ?",
                    rows,
                )

            self._write("liveness rechecks", recheck)


# A fresh fetch failing with one of these looks like the site refusing us, not like a
# page that is gone: enough of them in a row stops the refresh fetching.
_BLOCK_SHAPED = frozenset({"http-403", TIMEOUT, CONN_ERROR, HOST_BACKOFF})
_GONE = frozenset({"http-404", "http-410"})
# Consecutive failures after which a page waits as a fresh record would, its old record
# serving (a page with no record yet waits `_NO_RECORD_WAIT` instead of a max age).
_MAX_FAILURES = 3
_NO_RECORD_WAIT = 86400
# Early stop: more than this share of the latest this-many fresh fetches, across
# refreshes, refused by the page's own host stops the fetching.
_EARLY_STOP_WINDOW = 20
_EARLY_STOP_SHARE = 0.8
# This many fresh fetches refused in a row, across refreshes, WARN even short of an
# early stop: a small site never fetches enough in a refresh to trip one.
_REFUSED_WARN_STREAK = 5
# Liveness evicting at least this many reused records, with this share of their cams
# failing, reads as an outage on the probe's side rather than that many dead cams: a
# source's dead share runs well short of it.
_MASS_EVICT_PAGES = 5
_MASS_EVICT_SHARE = 0.8
# The evidence an empty answer needs. A telling answer is a page showing cams, or one
# that had cams answering empty for the first time (a retry tells nothing new). One of
# the refresh's telling answers showing cams; short of this many, one of the latest
# this-many across refreshes; with none, the last refresh's verdict.
_TELLING_PAGES = 5
# A reused record whose cams are all off air is due again within this many seconds.
_OFFLINE_RECHECK = 86400
# A fresh index listing fewer than this share of the pages listed last time is broken.
_INDEX_KEEP_SHARE = 0.5
# Reads in a row an index must stay that small before it is believed, as the
# empty-guard takes two bad refreshes to accept a collapse.
SHRUNK_READS = 2


def index_shrank(listed: int, before: int) -> bool:
    """Say whether a fresh index of `listed` pages is broken, `before` listed last."""
    return listed < _INDEX_KEEP_SHARE * before


class _Crawl:
    """One refresh's pass over a source's index: its selection and verdicts."""

    reused: dict[str, list[Candidate]]
    _cache: PageCache
    _index: Mapping[str, int | None]
    _max_age: float
    _version: str
    _now: int
    _records: dict[str, _Record]
    _empty: list[str]
    _telling: list[bool]
    fetched: int
    skipped: int
    # This refresh's block-shaped answers to the pages' own fetches, by outcome.
    _refusals: dict[str, int]
    # Pages new or due this refresh, budget aside.
    wanted: int

    def __init__(
        self,
        cache: PageCache,
        index: Mapping[str, int | None],
        max_age: float,
        version: str,
        *,
        complete: bool,
    ) -> None:
        self._cache = cache
        self._version = version
        self._index = index
        self._max_age = max_age
        self._now = int(cache.clock())
        # Unreadable records: crawl as if there were none (`load` then saves nothing).
        self._records = cache.load() or {}
        self.reused = {}
        self._empty = []  # pages that answered with no cams, for `finish`
        self._telling = []
        self.fetched = 0
        self.skipped = 0
        self._refusals = {}
        self.wanted = 0
        self._read_index(complete=complete)

    def _read_index(self, *, complete: bool) -> None:
        listed = [u for u in self._index if u not in self._records]
        missing = [u for u in self._records if u not in self._index] if complete else []
        cache = self._cache
        shrank = bool(missing) and index_shrank(len(self._index), len(self._records))
        cache.shrunk_streak = cache.shrunk_streak + 1 if shrank else 0
        if shrank and cache.shrunk_streak < SHRUNK_READS:
            log.warning(
                "%s: index lists %d pages, under half the %d it listed before; "
                "keeping the records of the pages it left out",
                cache.source,
                len(self._index),
                len(self._records),
            )
            missing = []
        elif shrank:
            log.warning(
                "%s: index has listed under half its pages %d refreshes in a row; "
                "dropping the records of the %d pages it left out",
                cache.source,
                cache.shrunk_streak,
                len(missing),
            )
            cache.shrunk_streak = 0
        cache.save_index(listed, missing)

    def _has_record(self, url: str) -> bool:
        rec = self._records.get(url)
        if rec is None or rec.fetched_at is None:
            return False
        lastmod = self._index[url]
        return lastmod is None or lastmod <= rec.fetched_at

    def select(self, budget: int | None) -> set[str]:
        """Pick the pages to fetch, up to `budget`.

        Pages whose last fetch failed go first, then those with no record, then the
        due (evicted ones included), the oldest record first.
        """

        def failed(url: str) -> bool:
            rec = self._records.get(url)
            return rec is not None and rec.failures > 0

        new = [u for u in self._index if not self._has_record(u)]
        due = sorted(
            (
                u
                for u in self._index
                if self._has_record(u) and self._is_due(self._records[u])
            ),
            key=lambda u: self._records[u].fetched_at or 0,
        )
        order = sorted(new + due, key=lambda u: not failed(u))
        self.wanted = len(order)
        return set(order if budget is None else order[:budget])

    def _is_due(self, rec: _Record) -> bool:
        return (rec.due_at or 0) <= self._now or rec.version != self._version

    def reuse(self, url: str) -> list[Candidate]:
        """Return the cams a page's record holds, for a page this refresh skips."""
        rec = self._records.get(url)
        if rec is None or rec.fetched_at is None:
            return []
        self.reused[url] = rec.cams
        return rec.cams

    def _due(self, wait: float) -> int:
        return self._now + int(wait * (0.5 + 0.5 * self._cache.rng()))

    def _record(self, url: str, cams: list[Candidate]) -> None:
        rec = _Record(self._now, self._due(self._max_age), 0, cams, self._version)
        self._records[url] = rec
        self._cache.save(url, rec)

    def _fail(self, url: str, fresh: list[Candidate]) -> list[Candidate]:
        """Count a failed fetch; return the old record's cams, or `fresh` if none."""
        rec = self._records.setdefault(url, _Record())
        rec.failures += 1
        if rec.failures >= _MAX_FAILURES:
            # Treated as just fetched: it waits as a record does, its old cams (or
            # what it found) serving.
            wait = self._max_age
            if rec.fetched_at is None:
                rec.cams, rec.version, wait = fresh, self._version, _NO_RECORD_WAIT
            rec.fetched_at, rec.failures = self._now, 0
            rec.due_at = self._due(wait)
        self._cache.save(url, rec)
        if rec.fetched_at is None:
            return fresh
        self.reused[url] = rec.cams
        return rec.cams

    def take(
        self, url: str, s: Step | None, stop: threading.Event
    ) -> list[Candidate] | None:
        """Turn one selected page's step into its record; return the cams to serve.

        None for an empty answer, which `finish` settles once the crawl has seen
        whether the site still shows cams.
        """
        if s is None:  # the refresh stopped fetching before this page
            self.skipped += 1
            return self.reuse(url)
        self.fetched += 1
        own = s.outcomes[0] if s.outcomes else _FAILED
        # The page's own fetch decides; an extra hop's 404/410 is an answer (that
        # embed is gone), not a failure, and the page keeps the cams it still has.
        failed = not s.outcomes or any(
            o != OK and (i == 0 or o not in _GONE) for i, o in enumerate(s.outcomes)
        )
        refused = self._cache.recent_refused
        refused.append(own in _BLOCK_SHAPED)
        if own in _BLOCK_SHAPED:
            self._refusals[own] = self._refusals.get(own, 0) + 1
        self._cache.refused_streak = (
            self._cache.refused_streak + 1 if own in _BLOCK_SHAPED else 0
        )
        # Only a refusal stops: the window spans refreshes, and an answer must never
        # stop a refresh on what the site did last time.
        if (
            own in _BLOCK_SHAPED
            and len(refused) == refused.maxlen
            and sum(refused) > _EARLY_STOP_SHARE * len(refused)
        ):
            stop.set()
        if own in _GONE:
            self._record(url, [])
            return []
        if failed:
            return self._fail(url, s.cams)
        if not s.cams:
            self._empty.append(url)
            return None
        self._telling.append(True)
        self._record(url, s.cams)
        return s.cams

    def _first_empty(self, url: str) -> bool:
        """Say whether an empty answer is the first from a page that had cams."""
        old = self._records.get(url)
        return (
            old is not None
            and old.fetched_at is not None
            and bool(old.cams)
            and not old.failures
        )

    def finish(self) -> dict[str, list[Candidate]]:
        """Settle the empty answers, say why the crawl fell short, return their cams.

        An empty answer is believed while the site still shows cams (see
        `_TELLING_PAGES`), and a page that had cams must come back empty twice, since
        once could be a blip. Otherwise it counts as a failure, keeping the page's
        record: a challenge page answering 200 empties every page, including those that
        had cams.
        """
        name = self._cache.source
        cache = self._cache
        for url in self._empty:
            if self._first_empty(url):
                self._telling.append(False)
        cache.recent_telling.extend(self._telling)
        if len(self._telling) >= _TELLING_PAGES:
            cache.last_serving = any(self._telling)
        elif self._telling:
            cache.last_serving = any(cache.recent_telling)
        serving = cache.last_serving
        settled: dict[str, list[Candidate]] = {}
        doubted = 0
        for url in self._empty:
            if serving and not self._first_empty(url):
                self._record(url, [])
                settled[url] = []
            else:
                doubted += not serving
                settled[url] = self._fail(url, [])
        if doubted:
            log.warning(
                "%s: %d fetched pages came back empty while no page showed cams; "
                "a soft block? keeping their records",
                name,
                doubted,
            )
        refused = self._cache.recent_refused
        if self.skipped:
            log.warning(
                "%s: stopped fetching after %d pages, most of the last %d refused "
                "(%s; blocked?); %d pages not fetched serve their records, if any",
                name,
                self.fetched,
                len(refused),
                ", ".join(
                    f"{n}x {o}"
                    for o, n in sorted(self._refusals.items(), key=lambda kv: -kv[1])
                ),
                self.skipped,
            )
        elif self.fetched and self._cache.refused_streak >= _REFUSED_WARN_STREAK:
            log.warning(
                "%s: the last %d fresh fetches were all refused (blocked?)",
                name,
                self._cache.refused_streak,
            )
        return settled
