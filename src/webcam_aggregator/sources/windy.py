"""windy.com source: keyless API enumeration plus per-cam stream-page probes."""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, replace
from html import unescape
from typing import TYPE_CHECKING, override

from webcam_aggregator.fetch import thread_imap
from webcam_aggregator.sources.base import (
    HtmlScraperSource,
    decode_entities,
    extract_candidates,
    with_location_parts,
)
from webcam_aggregator.sources.page_cache import SHRUNK_READS, Listing, index_shrank

if TYPE_CHECKING:
    from collections.abc import Iterable

    from webcam_aggregator.models import Candidate

log = logging.getLogger("webcam-aggregator.windy")

# Windy's webcams platform hosts no video itself, but a live cam's stream page
# (webcams.windy.com/webcams/stream/<id>) is a tiny static HTML wrapper around the
# ORIGINAL provider's embed — one iframe, entity-encoded. That page is both the
# live-probe (a non-live cam answers 200 with a ~170-byte "not available" body) and
# the extraction fetch, so per-cam cost is one small request. The keyless internal
# list API (node.windy.com) is the only enumeration: nearby=<lat>,<lon> (radius max
# 250 km, limit max 25, offset paginates; verified past offset=3000) returns
# id/title/location per cam — but NO live flag, which is why liveness is per-id via
# the stream page.
_LIST = (
    "https://node.windy.com/webcams/v2.0/list"
    "?nearby={lat},{lon}&radius=250&limit=25&offset={off}"
)
_STREAM = "https://webcams.windy.com/webcams/stream/{id}"
_IFRAME = re.compile(r'<iframe[^<>]+src="([^"]+)"', re.IGNORECASE)

_DAY = 86400
# The corpus is far too big, and mostly off-air, to scan or probe every refresh. The
# scan is the page cache's index, stored with each cam's title and read again once
# due; the stream pages are its pages, fetched up to the budget, the rest serving
# from their records. Coverage therefore RAMPS over the first days of refreshes.
_INDEX_MAX_AGE = 7 * _DAY
# A scan that fell short (a call failed, the ceiling cut it, it shrank) is retried
# this soon: sooner would rescan every refresh while the shortfall lasts.
_INDEX_RETRY = _DAY
# Hard ceiling on ONE scan's list calls, so a dense corpus can't turn the weekly scan
# into an unbounded burst at node.windy.com. Every grid point's first page is read
# whatever it says; only the pagination they ask for is cut to fit.
_ENUM_MAX_REQUESTS = 12000
# a dense-region circle holds ~4.6k cams; past this cap the overlapping neighbour
# circles cover the remainder, so deeper paging is waste
_CIRCLE_CAP = 4500
_PAGE = 25
# 250 km-radius circles at ~350 km (~3.15°) spacing overlap enough for coverage;
# latitudes outside the band hold no cams worth a probe row
_STEP = 3.15
_LAT_MIN, _LAT_MAX = -60.0, 72.0
_LON_MIN, _LON_MAX = -180.0, 180.0
# a stream page smaller than this is the "not available" stub, not an embed
_MIN_STREAM_PAGE = 300


def _grid() -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    lat = _LAT_MIN
    while lat <= _LAT_MAX:
        step = _STEP / max(0.2, math.cos(math.radians(lat)))
        lon = _LON_MIN
        while lon < _LON_MAX:
            pts.append((round(lat, 2), round(lon, 2)))
            lon += step
        lat += _STEP
    return pts


def _cams_of(raw: str | None) -> tuple[int, list[dict[str, object]]] | None:
    """(total, cams) from a list-API response; None for a failed or malformed one."""
    try:
        doc = json.loads(raw or "")
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    cams = doc.get("cams")
    total = doc.get("total")
    return (
        total if isinstance(total, int) else 0,
        # no more than the call asked for, so a response can't grow the index
        [c for c in cams[:_PAGE] if isinstance(c, dict)]
        if isinstance(cams, list)
        else [],
    )


def _titles(cams: list[dict[str, object]]) -> dict[str, str]:
    """Each cam's stream page URL -> its display title."""
    out: dict[str, str] = {}
    for c in cams:
        cid = c.get("id")
        if not isinstance(cid, int):
            continue
        loc = c.get("location")
        loc = loc if isinstance(loc, dict) else {}
        out[_STREAM.format(id=cid)] = with_location_parts(
            decode_entities(str(c.get("title") or "")),
            [str(loc.get("country") or ""), str(loc.get("city") or "")],
        )
    return out


@dataclass(frozen=True)
class _Scan:
    titles: dict[str, str]  # stream page URL -> display title
    needed: int  # list calls a complete scan takes, the ceiling aside
    failed: int  # list calls that failed or answered garbage

    def shortfall(self) -> str | None:
        """Say how the scan was cut short, or None if it ran to the end."""
        if self.needed > _ENUM_MAX_REQUESTS:
            return (
                f"needed {self.needed} list calls, over its ceiling of "
                f"{_ENUM_MAX_REQUESTS}"
            )
        if self.failed:
            return f"had {self.failed} failed list calls"
        return None


def _cam_id(url: str) -> int:
    return int(url.rsplit("/", 1)[1])


class WindySource(HtmlScraperSource[None]):
    """windy.com webcams via the keyless internal API + per-cam stream pages.

    A meta-aggregator like camscape: the emitted candidates are the ORIGINAL
    providers' embeds (feratel, direct DOT m3u8s, YouTube, …), so the shared
    predisc keys make dedup against the first-party sources do real work.
    """

    name: str = "windy"
    interval_hours: float = 2
    budget: int | None = 3000
    # Each stream page's listed title, for this refresh's page steps.
    _listing: dict[str, str]
    # When a scan the store failed to save is due, while it is held in memory.
    _held_due: int | None = None

    def _scan(self) -> _Scan:
        """Grid-scan the list API: every point's first page, then its pages to fit."""
        points = _grid()
        first = [_LIST.format(lat=lat, lon=lon, off=0) for lat, lon in points]
        room = max(0, _ENUM_MAX_REQUESTS - len(first))
        extras: list[str] = []
        titles: dict[str, str] = {}
        failed = wanted = 0
        for (lat, lon), raw in zip(
            points, thread_imap(self._fetch.get, first), strict=True
        ):
            got = _cams_of(raw)
            if got is None:
                failed += 1
                continue
            total, cams = got
            titles |= _titles(cams)
            offsets = range(_PAGE, min(total, _CIRCLE_CAP), _PAGE)
            wanted += len(offsets)
            extras += (
                _LIST.format(lat=lat, lon=lon, off=off)
                for off in offsets[: room - len(extras)]
            )
        for raw in thread_imap(self._fetch.get, extras):
            got = _cams_of(raw)
            if got is None:
                failed += 1
            else:
                titles |= _titles(got[1])
        return _Scan(titles, len(first) + wanted, failed)

    @override
    def _page_urls(self) -> dict[str, int | None]:
        """Return the stored scan until it is due, else a fresh one."""
        now = int(self._pages.clock())
        if self._held_due is not None and now < self._held_due:
            log.info(
                "windy: index of %d cams held in memory; rescan due in %.1f days",
                len(self._listing),
                (self._held_due - now) / _DAY,
            )
        else:
            stored = self._pages.listing()
            due = stored.due_at
            if stored.titles and due is not None and now < due <= now + _INDEX_MAX_AGE:
                self._listing = stored.titles
                log.info(
                    "windy: stored index of %d cams; rescan due in %.1f days",
                    len(stored.titles),
                    (due - now) / _DAY,
                )
            else:
                self._listing = self._rescan(now, stored)
        return dict.fromkeys(sorted(self._listing, key=_cam_id))

    def _rescan(self, now: int, stored: Listing) -> dict[str, str]:
        """Scan the grid and store it; return the index to crawl.

        Only a complete scan drops the pages it no longer lists, and one listing under
        half the stored index counts as complete only on the second read in a row. One
        that fell short adds its pages to the stored ones and is due again sooner.
        """
        scan = self._scan()
        n, before = len(scan.titles), len(stored.titles)
        shrank = index_shrank(n, before)
        short = scan.shortfall()
        # A scan cut short says nothing about the index's size: the count stands.
        shrunk_reads = stored.shrunk_reads
        if short is None:
            shrunk_reads = shrunk_reads + 1 if shrank else 0
        if shrank and short is None and shrunk_reads < SHRUNK_READS:
            short = f"listed {n} cams, under half the {before} stored"
        drop = [] if short else [u for u in stored.titles if u not in scan.titles]
        if short:
            log.warning("windy: grid scan %s; dropping none, rescan in a day", short)
        elif shrank:
            log.warning(
                "windy: grid scan listed under half its stored cams %d scans in a "
                "row; dropping the %d cams it no longer lists",
                shrunk_reads,
                len(drop),
            )
            shrunk_reads = 0
        wait = _INDEX_RETRY if short else _INDEX_MAX_AGE
        saved = self._pages.save_listing(
            scan.titles, due_at=now + wait, shrunk_reads=shrunk_reads, drop=drop
        )
        # A store that can't save it must not cost a full rescan every refresh.
        self._held_due = None if saved else now + wait
        log.info(
            "windy: grid scan listed %d cams; %sdue again in %.1f days",
            n,
            "" if saved else "not saved, so held in memory; ",
            wait / _DAY,
        )
        return stored.titles | scan.titles if short else scan.titles

    @override
    def _page_meta(self, html: str, url: str) -> tuple[str | None, None]:
        return None, None

    @override
    def _title_for(
        self, cand: Candidate, url: str, category: str | None, ctx: None
    ) -> str:
        return ""

    @override
    def _listed(self, cam: Candidate) -> Candidate:
        # The stream page carries no name; the scan gives each cam its title.
        return replace(cam, title=self._listing.get(cam.source_page_url, ""))

    @override
    def _candidates(self, html: str, url: str) -> Iterable[Candidate]:
        if len(html) < _MIN_STREAM_PAGE or not _IFRAME.search(html):
            return []  # the "not available" stub: an empty record
        # the iframe src is HTML-entity-encoded; unescape before the ladder
        return extract_candidates(unescape(html), page_url=url, source=self.name)
