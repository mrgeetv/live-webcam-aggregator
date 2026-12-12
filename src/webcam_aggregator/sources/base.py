"""Shared source machinery: the `Source` protocol, extraction ladder, title helpers."""

from __future__ import annotations

import html as htmllib
import re
from abc import ABC, abstractmethod
from dataclasses import replace
from datetime import UTC, datetime
from html.entities import html5
from typing import TYPE_CHECKING, Protocol
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from webcam_aggregator.fetch import OK
from webcam_aggregator.hosts import on_host
from webcam_aggregator.models import Candidate
from webcam_aggregator.sources.page_cache import PageCache, Step, StepFetch

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator

    from webcam_aggregator.fetch import FetcherProtocol

# `embed/videoseries?list=` (a playlist) and `embed/live_stream?channel=` (a channel's
# current live) are 11 characters long, exactly like a video id: the lookahead keeps
# them from reading as one.
_YT_VIDEO = re.compile(
    r"youtube(?:-nocookie)?\.com/(?:embed/|watch\?v=|live/)"
    r"(?!(?:videoseries|live_stream)\b)([A-Za-z0-9_-]{11})"
)
# The video a YouTube URL plays: its path, or `v=` on /watch, never a scan of the URL.
_YT_ID_PATH = re.compile(r"/(?:embed|live)/([A-Za-z0-9_-]{11})/?")
_YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_YT_PLAYLIST = re.compile(r"youtube(?:-nocookie)?\.com/embed\?list=([A-Za-z0-9_-]+)")
_YT_CHANNEL = re.compile(
    r"youtube\.com/(channel/[A-Za-z0-9_-]+|@[A-Za-z0-9_.-]+)(?:/live)?"
)
# A playlist is a whole URL-like run that holds `.m3u8`, tested after matching: a
# greedy body before a required `.m3u8` re-scans the rest of the run from every `http`
# in it, and `re` holds the GIL while it does (see the AGENTS.md regex lesson).
_URL_RUN = re.compile(r"https?:[\\/]+[^\"'\s\\]+")
_WC_STREAMS = re.compile(
    r"""streams\[(\d+)\]\s*=\s*(["'])((?:\\.|(?!\2)[^\\\n])*+)\2"""
)
_WC_PLAYER = re.compile(r"worldcams\.tv\\?/player\?url=([^\"'\s\\]+)")
_IFRAME_SRC = re.compile(r'src=\\?"([^"\\]+)')
_IFRAME_TAG = re.compile(r'<iframe[^<>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
# Still-image "cams" listed alongside real streams (worldcams' streams[] array, the
# EarthCam long tail). Matched on the URL PATH so a query string can't false-trigger.
_IMAGE_EXT = re.compile(r"\.(?:jpe?g|png|gif|webp|bmp)$", re.IGNORECASE)
# A feratel cam's identity is its numeric id, not the URL shape: the same cam appears
# as webtv.feratel.com/webtv/?cam=<id> (our canonical form) and as webtvfc.… with
# extra design/pg params in third-party embeds, so keying on the id is what lets the
# feratel source's copy merge with the ones cxtvlive/camscape pick up.
_FERATEL_QUERY = re.compile(r"webtv(?:fc)?\.feratel\.com/webtv/\?([^\"'\s]*)")
_CAM_PARAM = re.compile(r"\bcam=(\d+)")
# viewsurf's joada player names the cam by uuid, among presentation params that vary
# by embedder; hdontap's cam pages carry the cam id before a slug that can vary.
# The whole id or none: a capture cut short would key two cams as one.
_JOADA_UUID = re.compile(r"[?&]uuid=([0-9a-f-]++)(?=[&#]|$)")
_HDONTAP_PAGE = re.compile(r"^https?://(?:www\.)?hdontap\.com/stream/(\d++)(?=[/?#]|$)")

# Iframes that can never carry a stream: the tag-manager/consent frames pages embed
# alongside their real player (GTM's <noscript> ns.html is the common one), and the
# Waze live traffic map that traffic-cam pages embed beside or instead of one. The
# extraction ladder falls back to a page's first iframe that could be a player, so
# without this list one of these would be taken for the player, or become a
# candidate and then a `no-extractor` drop — noise in the very list that is supposed
# to say which extractor to write next.
#
# Add a host here ONLY if it serves no video at all. A video embed we merely can't
# play (ivideon, rtsp.me, angelcam) must NOT go here: it is a real coverage gap, and
# its place is the `no-extractor` report where it stays visible as work someone
# could pick up.
_NEVER_A_STREAM_HOSTS = ("googletagmanager.com", "waze.com")

# Strips entire "Source: <a ...>...</a>" attribution block (including the URL inside).
# The link text stops at the next <a or </a, so an unclosed link costs one span, not
# a scan to the end of the page.
_ATTRIBUTION_BLOCK = re.compile(
    r"Source:\s*(?:&nbsp;\s*)?<a\b[^<>]*>(?:[^<]|<(?!/?a\b))*+</a>", re.IGNORECASE
)


class Source(Protocol):
    """A cam source: a `name` and a `discover()` that yields its candidates."""

    name: str
    # Hours between this source's refreshes, unless SOURCE_INTERVAL_HOURS overrides
    # it. Set it from what the site costs and how fast its cams change: a single-call
    # feed can run hourly, a crawl of thousands of pages daily.
    interval_hours: float

    def discover(self) -> Iterable[Candidate]:
        """Yield this source's candidate cams."""
        ...


def _strip_attribution(html: str) -> str:
    return _ATTRIBUTION_BLOCK.sub("", html)


def _not_a_stream(target: str) -> bool:
    """Return True for an embed target that can never be a stream.

    Such a target must not become a candidate: a non-http(s) placeholder (a consent
    manager parks embeds on about:blank), a still image (worldcams and the EarthCam long
    tail list JPEG cams beside real ones), or a host serving no video at all
    (_NEVER_A_STREAM_HOSTS, subdomain-aware so `www.`/`ns.` variants match without
    listing each one). Left in, each is a doomed `no-extractor` drop inflating the
    counts that say which extractor to write next.
    """
    parts = urlsplit(target)
    return (
        parts.scheme not in ("http", "https")
        or bool(_IMAGE_EXT.search(parts.path))
        or on_host(target, *_NEVER_A_STREAM_HOSTS)
    )


def _angle_targets(html: str) -> list[tuple[str | None, str]]:
    # worldcams multi-cam pages store each embed as streams[<stream-id>] = '<iframe…>'
    # (single OR double quoted). The stream-id is the join key to the per-cam name in
    # the streams__item selector, so carry it through as the angle_key.
    out: list[tuple[str | None, str]] = []
    for sid, _quote, raw in _WC_STREAMS.findall(html):
        m = _IFRAME_SRC.search(raw)
        if m:
            out.append((sid, m.group(1)))
    return out


def predisc_key(target: str) -> str | None:
    """Return the dedup key for a target URL, or None if it has none.

    With no key, `dedup.dedupe` merges a candidate only with an identical target.

    The key is `yt:<id>` for YouTube, the site's own cam id for feratel, viewsurf and
    hdontap (`feratel:`, `viewsurf:`, `hdontap:`), and `hls:<normalised url>` for a
    direct m3u8.
    """
    # a site's key only from a URL on that site, never one that merely mentions it
    video = _youtube_id(target)
    if video:
        return f"yt:{video}"
    for fq in _FERATEL_QUERY.finditer(target) if on_host(target, "feratel.com") else ():
        cam = _CAM_PARAM.search(fq.group(1))
        if cam:
            return f"feratel:{cam.group(1)}"
    if on_host(target, "joada.net") and "joada.net/embeded/" in target:
        uuid = _JOADA_UUID.search(target)
        if uuid:
            return f"viewsurf:{uuid.group(1)}"
    page = _HDONTAP_PAGE.match(target)
    if page:
        return f"hdontap:{page.group(1)}"
    # worldcams' player wraps a direct playlist, which keys as that playlist
    t = (
        unquote(re.sub(r"^https?:.*?url=", "", target))
        if on_host(target, "worldcams.tv") and "player?url=" in target
        else target
    )
    if ".m3u8" in t:
        # Strip only unambiguous token params. NOT generic single-letter names like
        # `st`/`e` — those can be legitimate stream selectors, and stripping them
        # would collapse two distinct streams to one key (dedup would drop one).
        norm = re.sub(r"[?&](token|expire|hdnts|wmsAuthSign)=[^&]*", "", t).rstrip("?&")
        return f"hls:{norm}"
    return None


def _youtube_id(url: str) -> str | None:
    """Return the id of the video a YouTube URL plays, else None."""
    if not on_host(url, "youtube.com", "youtube-nocookie.com"):
        return None
    parts = urlsplit(url)
    if parts.path == "/watch":
        video = next(iter(parse_qs(parts.query).get("v", [])), "")
    else:
        m = _YT_ID_PATH.fullmatch(parts.path)
        video = m.group(1) if m else ""
    if not _YT_ID.fullmatch(video) or video in ("videoseries", "live_stream"):
        return None
    return video


# Every title, and any other text read out of a page, goes through decode_entities:
# a source calls it as it reads the text, before stripping a site-name suffix or
# checking the title against its geo (both compare text, and `&#8211;` is not `–`),
# and each refresh calls it again on every title as candidates leave their source, for
# text a source passed straight through (Data API snippets, JSON feeds). So it must
# be safe on text that is already decoded: only a numeric reference or an exact
# `name;` entity is decoded, because html.unescape alone reads the legacy names HTML
# accepts without a `;` (`&not`, `&copy`) as a prefix, turning "Hot&notcold" into
# "Hot¬cold". The cost of decoding twice: a name whose real text is entity syntax
# (`&amp;`) shows its decoded form, which a cam name all but never is.
_CHAR_REF = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _decode_ref(m: re.Match[str]) -> str:
    ref = m[0]
    if ref[1] != "#" and ref[1:] not in html5:
        return ref
    return htmllib.unescape(ref)


def decode_entities(text: str) -> str:
    """`text` with its HTML character references decoded; see _CHAR_REF.

    A lone surrogate (what a JSON surrogate escape on its own decodes to) becomes
    U+FFFD, since neither the playlist's UTF-8 nor SQLite can encode it.
    """
    return _LONE_SURROGATE.sub("\ufffd", _CHAR_REF.sub(_decode_ref, text))


def _norm(s: str) -> str:
    """Lower-case, drop apostrophes, punctuation -> spaces (for substring matching)."""
    s = s.lower().replace("'", "").replace("’", "")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def _location_parts(page_url: str) -> list[str]:
    """Prettified URL path segments, general -> specific (country, place, name)."""
    path = urlsplit(page_url).path.strip("/")
    return [
        s.replace("-", " ").title() for s in path.split("/") if s and s != "live-camera"
    ]


def with_location_parts(title: str, parts: list[str], *, drop: str = "") -> str:
    """Append the location `parts` (general -> specific) the title doesn't already name.

    Keeps the cam's category (`drop`) out of the suffix and drops repeated parts (some
    breadcrumbs name the same place at two levels, e.g. a parish == its only town).
    Shared by URL-path sources and sources whose geo lives elsewhere (a breadcrumb).
    """
    nt = _norm(title)
    dn = _norm(drop)
    extra: list[str] = []
    seen: set[str] = set()
    for p in reversed(parts):
        n = _norm(p)
        if n and n != dn and n not in seen and (not title.strip() or n not in nt):
            extra.append(p)
            seen.add(n)
    if not title.strip():
        return ", ".join(extra) or title
    return f"{title} — {', '.join(extra)}" if extra else title


def with_location(title: str, page_url: str, *, drop: str = "") -> str:
    """Append the URL location segments the title doesn't already name.

    worldcams h1s usually already include the place, so we only add what's new
    (e.g. the country) — avoiding "Dusseldorf Airport — Dusseldorf, Germany" — while
    still distinguishing generic titles ("Italy Beaches — Cinque Terre"). `drop` is
    the cam's category: players show it as the group, so we keep it out of the suffix
    too (no "Playa del Inglés — Beaches, Gran Canaria, Spain").
    """
    return with_location_parts(title, _location_parts(page_url), drop=drop)


def _canonical_target(target: str) -> str:
    """Return one target per feratel cam, however its embed is shaped.

    Every source's copy of a cam then shares one liveness verdict (keyed on the
    target), and the feratel source's own `?cam=<id>` form is the one that resolves.
    """
    parts = urlsplit(target)
    if on_host(target, "feratel.com") and parts.path.startswith("/webtv"):
        cam = _CAM_PARAM.search(parts.query)
        if cam:
            return f"https://webtv.feratel.com/webtv/?cam={cam.group(1)}"
    return target


def extract_candidates(html: str, *, page_url: str, source: str) -> Iterator[Candidate]:
    """Yield the stream candidates embedded in a cam page's HTML.

    Targets that can never be a stream are dropped here, and site-relative embeds are
    resolved against `page_url`.
    """
    clean = _strip_attribution(html)
    # Prefer the structured streams[<id>] = '<iframe…>' embeds (keyed by stream-id);
    # fall back to a whole-page scan when a page has no such array.
    pairs: list[tuple[str | None, str]] = _angle_targets(clean)
    if not pairs:
        plain = [
            f"https://www.youtube.com/watch?v={m.group(1)}"
            for m in _YT_VIDEO.finditer(clean)
        ]
        plain.extend(
            f"https://www.youtube.com/embed?list={m.group(1)}"
            for m in _YT_PLAYLIST.finditer(clean)
        )
        plain.extend(
            "https://worldcams.tv/player?url=" + m.group(1)
            for m in _WC_PLAYER.finditer(clean)
        )
        plain.extend(
            m.group(0) for m in _URL_RUN.finditer(clean) if ".m3u8" in m.group(0)
        )
        cm = _YT_CHANNEL.search(clean)
        if cm:
            plain.append("https://www.youtube.com/" + cm.group(1) + "/live")
        if not plain:
            # The page's FIRST iframe that could carry a stream, not its first iframe:
            # CMS pages open <body> with GTM's <noscript> frame, ahead of the player.
            # The src is an HTML attribute, so its entities (`&amp;`) are decoded.
            for ifr in _IFRAME_TAG.finditer(clean):
                target = urljoin(page_url, htmllib.unescape(ifr.group(1)))
                if not _not_a_stream(target):
                    plain.append(target)
                    break
        multi = len(plain) > 1
        pairs = [(str(i) if multi else None, t) for i, t in enumerate(plain)]
    seen: set[str] = set()
    for key, raw_target in pairs:
        # Embeds are sometimes site-relative (worldcams' streams[] array mixes absolute
        # iframes with paths). Resolve against the page rather than dropping them: a
        # relative player path is perfectly usable once absolute, and a target with no
        # host is useless to every extractor and unattributable in the diagnostics.
        target = _canonical_target(urljoin(page_url, raw_target))
        if _not_a_stream(target) or target in seen:
            continue
        seen.add(target)
        yield Candidate(
            title="",
            angle_key=key,
            category=None,
            source=source,
            source_page_url=page_url,
            target_url=target,
            predisc_key=predisc_key(target),
        )


# A sitemap's <url> entry: its body stops at the next <url> or </url>, so an unclosed
# entry costs one span, not a rescan of the rest of the sitemap.
_SITEMAP_URL = re.compile(r"<url>((?:[^<]|<(?!/?url>))*+)</url>")
_SITEMAP_LOC = re.compile(r"<loc>([^<]+)</loc>")
_SITEMAP_LASTMOD = re.compile(r"<lastmod>([^<]+)</lastmod>")


def _seconds(stamp: str) -> int | None:
    try:
        when = datetime.fromisoformat(stamp.strip())
    except ValueError:
        return None
    return int((when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp())


def sitemap_lastmods(xml: str) -> dict[str, int | None]:
    """Map each `<loc>` in a sitemap to its `<lastmod>` in unix seconds, or None."""
    out: dict[str, int | None] = {}
    for entry in _SITEMAP_URL.finditer(xml):
        loc = _SITEMAP_LOC.search(entry.group(1))
        if loc:
            mod = _SITEMAP_LASTMOD.search(entry.group(1))
            out[loc.group(1).strip()] = _seconds(mod.group(1)) if mod else None
    return out


def newest(a: int | None, b: int | None) -> int | None:
    """Return the later of two `<lastmod>`s, for a page a sitemap lists twice."""
    return b if a is None else a if b is None else max(a, b)


# The version of what the base's own parsing yields (the extraction ladder, the
# page step); with each source's `record_version`, it says which records are stale.
RECORD_VERSION = 1


class HtmlScraperSource[Ctx](ABC):
    """Shared crawl loop for HTML scraper sources.

    Subclasses supply three hooks: how to find the cam detail-page URLs, the per-page
    (category, context), and the per-candidate title. The base owns the concurrent
    crawl: each worker runs one page's whole step (fetch, `_page_meta`,
    `_candidates` with any extra hop it makes, titles), so the stream carries cams
    rather than page bodies, and a second hop runs as concurrently as the first. The
    hooks therefore run on worker threads and must not mutate the source; per-refresh
    state is built in `_page_urls`, before the workers start. `Ctx` is whatever
    per-page state a source precomputes once (e.g. a stream-id -> name map) and reuses
    across that page's candidates in `_title_for`.
    """

    name: str
    interval_hours: float
    # Fresh page fetches per refresh, None for no cap; SOURCE_BUDGET overrides it.
    budget: int | None = None
    # How long a page record serves before the page is due again (each record is due
    # after a random 50-100% of it, so a big crawl spreads over the days).
    max_age_days: float = 7
    # Bump when a change alters what this source's pages yield (cams, titles,
    # categories, targets, keys), so its page records are fetched afresh.
    record_version: int = 1
    _fetch: StepFetch
    _pages: PageCache

    def __init__(
        self, fetch: FetcherProtocol, *, pages: PageCache | None = None
    ) -> None:
        """Take the `fetch` used to crawl the site, and the store's `pages` for it.

        With no `pages`, every page is fetched every refresh.
        """
        self._fetch = StepFetch(fetch)
        self._pages = pages if pages is not None else PageCache(None, self.name)
        if self._pages.source != self.name:
            msg = f"{self.name} given {self._pages.source}'s page records"
            raise ValueError(msg)

    @abstractmethod
    def _page_urls(self) -> list[str] | dict[str, int | None]:
        """Return the cam detail-page URLs to scrape (from a sitemap, a listing...).

        A dict maps each URL to its sitemap `<lastmod>` (see `sitemap_lastmods`), so a
        page changed since its record was made is fetched again.
        """

    @abstractmethod
    def _page_meta(self, html: str, url: str) -> tuple[str | None, Ctx]:
        """Return the per-page (category, context).

        Computed once per page; ctx is handed to `_title_for` for every candidate on the
        page.
        """

    @abstractmethod
    def _title_for(
        self, cand: Candidate, url: str, category: str | None, ctx: Ctx
    ) -> str:
        """Display title for one candidate, given its page's category + context."""

    def _listed(self, cam: Candidate) -> Candidate:
        """Apply what this refresh's index says about a cam's page to the cam.

        Runs on every cam as it leaves the crawl, fetched afresh or from its page
        record, so a category, name or place the index gives is never frozen into a
        record: `_page_meta` and `_title_for` say only what the page itself says.
        Defaults to the cam unchanged.
        """
        return cam

    def _candidates(self, html: str, url: str) -> Iterable[Candidate]:
        """Extract the candidates from one page.

        Defaults to the shared extraction ladder; override for sources whose embeds it
        doesn't recognise (a player config with a site-specific token, a YouTube id in a
        JS var, ...) or that need a second hop (a player page, a stream API) to reach
        the stream.
        """
        return extract_candidates(html, page_url=url, source=self.name)

    def _page_step(self, url: str) -> Step:
        """Fetch one cam page and return its titled cams, with each fetch's outcome."""
        with self._fetch.noting() as outcomes:
            html = self._fetch.get(url)
            if not html:
                return Step([], outcomes)
            category, ctx = self._page_meta(html, url)
            cams = [
                replace(
                    c,
                    title=self._title_for(c, url, category, ctx),
                    category=category,
                    target_url=_canonical_target(c.target_url),
                )
                for c in self._candidates(html, url)
            ]
        return Step(cams, outcomes)

    def discover(self) -> Iterator[Candidate]:
        """Crawl the cam pages concurrently and yield their cams in page order.

        Only the pages the page cache selects are fetched; the rest come from their
        records. A stream on several pages comes out once per page; `dedup.dedupe`
        merges the copies, as it does for every source.
        """
        with self._fetch.noting_index() as outcomes:
            urls = self._page_urls()
        index = urls if isinstance(urls, dict) else dict.fromkeys(urls)
        for cam in self._pages.crawl(
            index,
            self._page_step,
            budget=self.budget,
            max_age_seconds=self.max_age_days * 86400,
            version=f"{RECORD_VERSION}.{self.record_version}",
            complete=all(o == OK for o in outcomes),
        ):
            yield self._listed(cam)

    def evict(self, dead: Collection[str], offline: Collection[str]) -> None:
        """Hand the page cache the last refresh's liveness verdicts.

        `dead` targets failed with an answer (`dead-manifest`, `resolve-failed`), so
        their pages are fetched afresh; `offline` ones are YouTube cams off air.
        """
        self._pages.evict(dead, offline)
