"""whatsupcams.com source: Yoast sitemaps -> cam pages -> CDN API direct HLS."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, override
from urllib.parse import urlsplit

from webcam_aggregator.fetch import thread_imap
from webcam_aggregator.hosts import on_host
from webcam_aggregator.models import Candidate
from webcam_aggregator.sources.base import (
    HtmlScraperSource,
    decode_entities,
    extract_candidates,
    newest,
    predisc_key,
    sitemap_lastmods,
    with_location_parts,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_SITEMAP_INDEX = "https://www.whatsupcams.com/en/sitemap_index.xml"
_LOC = re.compile(r"<loc>([^<]+)</loc>")
# The Yoast index also lists post/page/country/region/town/camera_type sitemaps;
# only the webcams-sitemap*.xml files carry the cam detail pages.
_CAM_SITEMAP = re.compile(r"/webcams-sitemap\d*\.xml$")
# The page's own cam id is the JSON-LD embedUrl (services.whatsupcams.com/wgt/<id>/).
# The snapshot thumbnail URLs also carry ids but include the "nearby cams" strip's,
# so only the wgt URL is unambiguous.
_WGT_ID = re.compile(r"services\.whatsupcams\.com/wgt/([A-Za-z0-9_]+)")
_OG_TITLE = re.compile(r'property="og:title" content="([^"]+)"')
# Per-id stream JSON: `hls.url` is a stable tokenless media playlist (open CDN —
# no Referer, no session binding; served by DirectHls). The cdn-0NN host varies
# per cam, so the URL cannot be derived from the id — this API is the mapping.
_API = "https://www.whatsupcams.com/cdn-api/streams/"
# The page's player is this Elementor shortcode widget, up to the next widget. A page
# without a wgt cam carries another provider's player there (YouTube, an m3u8,
# ipcamlive, feratel); the description below it can link a YouTube channel or embed a
# promo, which are not the cam, so only the player is read for those.
_PLAYER = "wuc-player elementor-widget"
_WIDGET = "data-widget_type="
# Path segments in a cam page URL: en/webcams/<country>/<region>/<town>/<slug>.
_CAM_PAGE_DEPTH = 6


def _player(html: str) -> str:
    """Return the page's player widget, or "" if it has none."""
    start = html.find(_PLAYER)
    if start < 0:
        return ""
    own = html.find(_WIDGET, start)  # the player's own attribute
    end = -1 if own < 0 else html.find(_WIDGET, own + len(_WIDGET))
    return html[start:] if end < 0 else html[start:end]


class WhatsupcamsSource(HtmlScraperSource[str]):
    """whatsupcams.com: a Croatian-run, Adriatic-heavy network of cams.

    Yoast sitemap -> per-cam pages (cam id + title) -> per-id CDN API (direct open HLS),
    the API call being the page's second hop; an id the API answers 404 is a retired
    cam. A page without a wgt id carries another provider's player, read with the
    standard ladder from the player widget alone. No per-cam category in the page ->
    "Other" (title fallback).
    """

    name: str = "whatsupcams"
    interval_hours: float = 6
    record_version: int = 2

    @override
    def _page_urls(self) -> dict[str, int | None]:
        idx = self._fetch.get(_SITEMAP_INDEX) or ""
        maps = [
            u
            for u in _LOC.findall(idx)
            if on_host(u, "whatsupcams.com") and _CAM_SITEMAP.search(urlsplit(u).path)
        ]
        pages: dict[str, int | None] = {}
        for sm in thread_imap(self._fetch.get, maps):
            for loc, lastmod in sitemap_lastmods(sm or "").items():
                # cam pages sit at /en/webcams/<country>/<region>/<town>/<slug>/,
                # each cam again under every other language (/de/, /hr/, ...), and
                # the sitemap also lists the bare /en/webcams/ archive page. Anchor to
                # our own host too: a tampered sitemap must not steer the build-time
                # fetcher at arbitrary third-party hosts.
                path = urlsplit(loc).path
                depth = len(path.strip("/").split("/"))
                if (
                    on_host(loc, "whatsupcams.com")
                    and path.startswith("/en/webcams/")
                    and depth >= _CAM_PAGE_DEPTH
                ):
                    pages[loc] = newest(pages.get(loc), lastmod)
        return dict(sorted(pages.items()))

    @override
    def _page_meta(self, html: str, url: str) -> tuple[str | None, str]:
        tm = _OG_TITLE.search(html)
        # no category in the page -> "Other" (title fallback)
        return None, decode_entities(tm.group(1)).strip() if tm else ""

    @override
    def _candidates(self, html: str, url: str) -> Iterator[Candidate]:
        m = _WGT_ID.search(html)
        if not m:
            yield from extract_candidates(_player(html), page_url=url, source=self.name)
            return
        try:
            data = json.loads(self._fetch.get(_API + m.group(1)) or "")
        except ValueError:
            return
        hls = data.get("hls") if isinstance(data, dict) else None
        stream = str(hls.get("url") or "") if isinstance(hls, dict) else ""
        if ".m3u8" not in stream:
            return
        yield Candidate(
            title="",
            angle_key=None,
            category=None,
            source=self.name,
            source_page_url=url,
            target_url=stream,
            predisc_key=predisc_key(stream),
        )

    @override
    def _title_for(
        self, cand: Candidate, url: str, category: str | None, ctx: str
    ) -> str:
        # country/region/town from the page path, appended when the title doesn't
        # already name them
        parts = [
            s.replace("-", " ").title()
            for s in urlsplit(url).path.strip("/").split("/")[2:5]
        ]
        return with_location_parts(ctx, parts)
