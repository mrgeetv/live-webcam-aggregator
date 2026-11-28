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
    extract_candidates,
    with_location_parts,
)
from webcam_aggregator.sources.page_cache import index_shrank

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
# Hard ceiling on ONE enumeration pass's requests, so a dense corpus can never turn
# the grid scan into a five-figure burst at node.windy.com; it leaves headroom past
# the grid's own points for pagination without unbounding it.
_ENUM_MAX_REQUESTS = 7000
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
        [c for c in cams if isinstance(c, dict)] if isinstance(cams, list) else [],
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
            str(c.get("title") or ""),
            [str(loc.get("country") or ""), str(loc.get("city") or "")],
        )
    return out


@dataclass(frozen=True)
class _Scan:
    titles: dict[str, str]  # stream page URL -> display title
    truncated: bool  # the request ceiling cut it short
    failed: int  # list calls that failed or answered garbage

    def shortfall(self, stored: int) -> str | None:
        """Say how the scan fell short of a complete one, or None if it didn't."""
        if self.truncated:
            return "stopped at its request ceiling"
        if self.failed:
            return f"had {self.failed} failed list calls"
        if index_shrank(len(self.titles), stored):
            return f"listed {len(self.titles)} cams, under half the {stored} stored"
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

    def _scan(self) -> _Scan:
        """Grid-scan the list API, under the request ceiling."""
        points = _grid()
        first = [_LIST.format(lat=lat, lon=lon, off=0) for lat, lon in points]
        extras: list[str] = []
        titles: dict[str, str] = {}
        truncated, failed = False, 0
        for (lat, lon), raw in zip(
            points, thread_imap(self._fetch.get, first), strict=True
        ):
            got = _cams_of(raw)
            if got is None:
                failed += 1
                continue
            total, cams = got
            titles |= _titles(cams)
            for off in range(_PAGE, min(total, _CIRCLE_CAP), _PAGE):
                if len(first) + len(extras) >= _ENUM_MAX_REQUESTS:
                    truncated = True
                    break
                extras.append(_LIST.format(lat=lat, lon=lon, off=off))
            if truncated:
                break
        for raw in thread_imap(self._fetch.get, extras):
            got = _cams_of(raw)
            if got is None:
                failed += 1
            else:
                titles |= _titles(got[1])
        return _Scan(titles, truncated, failed)

    @override
    def _page_urls(self) -> dict[str, int | None]:
        """Return the stored scan until it is due, else a fresh one.

        Only a complete scan may drop the pages it no longer lists; one that fell
        short adds its pages to the stored ones and is due again sooner.
        """
        now = int(self._pages.clock())
        stored, due_at = self._pages.listing()
        if stored and due_at is not None and now < due_at <= now + _INDEX_MAX_AGE:
            self._listing = stored
            log.info(
                "windy: stored index of %d cams; rescan due in %.1f days",
                len(stored),
                (due_at - now) / _DAY,
            )
        else:
            scan = self._scan()
            short = scan.shortfall(len(stored))
            if short:
                log.warning("windy: grid scan %s; keeping the stored index", short)
            wait = _INDEX_RETRY if short else _INDEX_MAX_AGE
            self._pages.save_listing(scan.titles, due_at=now + wait)
            self._listing = stored | scan.titles if short else scan.titles
            log.info(
                "windy: grid scan listed %d cams; due again in %.1f days",
                len(scan.titles),
                wait / _DAY,
            )
        return dict.fromkeys(sorted(self._listing, key=_cam_id))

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
