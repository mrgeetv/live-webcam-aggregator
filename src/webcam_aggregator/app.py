"""App wiring: live catalogue, resolve cache, HTTP handler and the refresh scheduler."""

from __future__ import annotations

import contextlib
import json
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, ClassVar, override

import psutil

from webcam_aggregator import config
from webcam_aggregator.cache import ResolveCache
from webcam_aggregator.catalogue import (
    STALE_INTERVALS,
    Scheduler,
    failure_counts,
    top_counts,
)
from webcam_aggregator.extractors.baltic import BalticResolver
from webcam_aggregator.extractors.beachcam import BeachcamResolver
from webcam_aggregator.extractors.direct_hls import DirectHls
from webcam_aggregator.extractors.earthcam import EarthcamResolver
from webcam_aggregator.extractors.hdontap import HdontapResolver
from webcam_aggregator.extractors.in2thebeach import In2thebeachResolver
from webcam_aggregator.extractors.ipcamlive import IpcamliveResolver, is_alias_page
from webcam_aggregator.extractors.metatag import MetaTagExtractor
from webcam_aggregator.extractors.ozolio import OzolioResolver
from webcam_aggregator.extractors.skyline import SkylineResolver
from webcam_aggregator.extractors.viewsurf import ViewsurfResolver
from webcam_aggregator.extractors.wetmet import WetmetResolver
from webcam_aggregator.extractors.ytdlp import YtDlpExtractor
from webcam_aggregator.fetch import (
    MANIFEST_MAX_BYTES,
    NO_ANSWER,
    SCRAPE_WORKERS,
    Fetcher,
    FetcherPostProtocol,
    FetchStats,
    HostPacer,
)
from webcam_aggregator.hosts import on_host
from webcam_aggregator.logging_redaction import RedactingFilter, scrub, trim_urls
from webcam_aggregator.models import (
    DEAD_MANIFEST,
    NO_EXTRACTOR,
    RESOLVE_FAILED,
    UNREACHABLE,
    Candidate,
    CatalogueEntry,
    UnansweredError,
)
from webcam_aggregator.registry import Registry
from webcam_aggregator.serving import (
    SegmentResponse,
    first_variant,
    is_playable_manifest,
    render_playlist,
    serve_child_manifest,
    serve_segment,
    serve_stream,
)
from webcam_aggregator.sources.airportwebcams import AirportWebcamsSource
from webcam_aggregator.sources.base import HtmlScraperSource
from webcam_aggregator.sources.beachcam import BeachcamSource
from webcam_aggregator.sources.camscape import CamscapeSource
from webcam_aggregator.sources.camsecure import CamSecureSource
from webcam_aggregator.sources.cxtvlive import CxtvliveSource
from webcam_aggregator.sources.earthcam import EarthCamSource
from webcam_aggregator.sources.explore import ExploreOrgSource
from webcam_aggregator.sources.feratel import FeratelSource
from webcam_aggregator.sources.hdontap import HdOnTapSource
from webcam_aggregator.sources.livefromiceland import LiveFromIcelandSource
from webcam_aggregator.sources.livespotting import LivespottingSource
from webcam_aggregator.sources.ozolio import OzolioSource
from webcam_aggregator.sources.page_cache import PageCache
from webcam_aggregator.sources.resortcams import ResortCamsSource
from webcam_aggregator.sources.shareju import SharejuSource
from webcam_aggregator.sources.skyline import SkylineSource
from webcam_aggregator.sources.tomarigi import TomarigiSource
from webcam_aggregator.sources.viewsurf import ViewsurfSource
from webcam_aggregator.sources.webcamerapl import WebcameraPlSource
from webcam_aggregator.sources.whatsupcams import WhatsupcamsSource
from webcam_aggregator.sources.wildlife_trusts import WildlifeTrustsSource
from webcam_aggregator.sources.windy import WindySource
from webcam_aggregator.sources.worldcams import WorldcamsSource
from webcam_aggregator.sources.youtube_api import YoutubeApiSource
from webcam_aggregator.store import DB_PATH, Store, open_store

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from googleapiclient._apis.youtube.v3.resources import YouTubeResource

    from webcam_aggregator.extractors.base import Extractor, Resolved
    from webcam_aggregator.sources.base import Source

log = logging.getLogger("webcam-aggregator")
_HLS_CT = "application/vnd.apple.mpegurl"


def _total_rss() -> int:
    """Return the RSS of this process plus its live child processes.

    Children are the yt-dlp/deno processes spawned per resolve, so /health reflects the
    container footprint, not just the parent.
    """
    p = psutil.Process()
    total = p.memory_info().rss
    try:
        for child in p.children(recursive=True):
            # A child can exit between listing and measuring.
            with contextlib.suppress(psutil.Error):
                total += child.memory_info().rss
    except psutil.Error:
        pass
    return total


def origin_of(url: str) -> str:
    """Return `scheme://host/` for a URL."""
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.hostname}/"


def _fetch_error(outcome: str, msg: str) -> ValueError:
    return UnansweredError(msg) if outcome in NO_ANSWER else ValueError(msg)


def _resolver_get(fetcher: Fetcher) -> Callable[[str], str]:
    def get_text(url: str) -> str:
        body, outcome = fetcher.get_with_outcome(url)
        if body is None:
            # The outcome label, but no URL: the message feeds the aggregated
            # resolve-failure detail at INFO, where a URL would leak query tokens
            # AND split one failure mode into per-URL-prefix buckets (the detail is
            # truncated), making the count unreadable. The URL is already logged at
            # DEBUG by liveness, and serve-time failures log the cam's target.
            msg = f"resolver fetch failed: {outcome}"
            raise _fetch_error(outcome, msg)
        return body

    return get_text


def _baltic_post(fetcher: FetcherPostProtocol) -> Callable[[str, dict[str, str]], str]:
    def post(url: str, data: dict[str, str]) -> str:
        # baltic's admin-ajax POST needs an XHR header and Referer = the SITE
        # ORIGIN (not the ajax URL) or it 403s silently.
        body, outcome = fetcher.post_with_outcome(
            url,
            data,
            headers={"X-Requested-With": "XMLHttpRequest", "Referer": origin_of(url)},
        )
        if body is None:
            # No URL for the same reason as _resolver_get: the message becomes an
            # aggregated INFO detail.
            msg = f"resolver post failed: {outcome}"
            raise _fetch_error(outcome, msg)
        return body

    return post


def _is_ytdlp(u: str) -> bool:
    return on_host(u, "youtube.com", "youtu.be", "twitch.tv", "dailymotion.com")


def _path(u: str) -> str:
    return urllib.parse.urlsplit(u).path


def build_registry(extractors: dict[str, Extractor]) -> Registry:
    """Build the `Registry` that routes a target URL to one of `extractors` by name."""
    # Every provider rule matches the target's own host (+ a path marker), never a
    # substring:
    # `https://evil/?x=hdontap.com/stream/` must not reach a resolver that fetches it.
    rules: list[tuple[Callable[[str], bool], str]] = [
        (lambda u: on_host(u, "balticlivecam.com"), "baltic"),
        (
            lambda u: (
                (on_host(u, "ipcamlive.com") and _path(u) == "/player/player.php")
                or is_alias_page(u)
            ),
            "ipcamlive",
        ),
        # any feratel host (webtv. and the webtvfc. variant embeds carry) on a /webtv
        # path — both serve the og:video meta the metatag extractor reads
        (lambda u: on_host(u, "feratel.com") and "/webtv" in _path(u), "metatag"),
        (
            lambda u: (
                on_host(u, "api.wetmet.net") and _path(u) == "/widgets/stream/frame.php"
            ),
            "wetmet",
        ),
        (
            lambda u: (
                on_host(u, "in2thebeach.es")
                and _path(u).startswith("/callbacks/camviewer")
            ),
            "in2thebeach",
        ),
        (
            lambda u: (
                on_host(u, "skylinewebcams.com") and _path(u).startswith("/en/webcam/")
            ),
            "skyline",
        ),
        (
            lambda u: on_host(u, "earthcam.com", "myearthcam.com"),
            "earthcam",
        ),
        # the resolved live.hdontap.com/hls/… URL has no "/stream/" path, so it falls
        # through to DirectHls if it ever appears as a target
        (
            lambda u: on_host(u, "hdontap.com") and _path(u).startswith("/stream/"),
            "hdontap",
        ),
        (
            lambda u: on_host(u, "ozolio.com") and "/explore/" in _path(u),
            "ozolio",
        ),
        (
            lambda u: (
                on_host(u, "joada.net") and _path(u).startswith("/embeded/embeded.html")
            ),
            "viewsurf",
        ),
        # beachcam's bare playlists 403 without the token the resolver appends
        (lambda u: on_host(u, "video-auth1.iol.pt"), "beachcam"),
        (_is_ytdlp, "ytdlp"),
        (
            lambda u: (
                ".m3u8" in u or (on_host(u, "worldcams.tv") and _path(u) == "/player")
            ),
            "direct",
        ),
    ]
    for _predicate, name in rules:
        if name not in extractors:
            msg = f"registry rule references unknown extractor {name!r}"
            raise ValueError(msg)
    return Registry(rules)


class NoExtractorError(ValueError):
    """No registry rule matched the target URL.

    Its own type so liveness can tell "we have no code for this site" (a gap to fill)
    apart from "the extractor ran and failed" (a cam that is probably just off air).
    """


def make_resolve(
    registry: Registry, extractors: dict[str, Extractor]
) -> Callable[[str, str], Resolved]:
    """Build the resolve callback for `ResolveCache`.

    It routes the target URL through `registry` to its extractor, and raises
    `NoExtractorError` when none matches.
    """

    def resolve(_entry_id: str, target_url: str) -> Resolved:
        name = registry.match(target_url)
        if name is None:
            log.debug("no extractor matched target %s", target_url)
            msg = f"no extractor for {target_url}"
            raise NoExtractorError(msg)
        return extractors[name].resolve(target_url)

    return resolve


class LiveCatalogue:
    """The catalogue being served, swapped in whole after each merge."""

    _snapshot: dict[str, CatalogueEntry]
    serving: bool

    def __init__(self) -> None:
        """Start empty, and not serving until the first merge lands."""
        self._snapshot = {}
        self.serving = False

    def swap(self, entries: list[CatalogueEntry]) -> None:
        """Replace the snapshot with `entries`; the playlist serves from then on."""
        self._snapshot = {e.id: e for e in entries}  # atomic rebind
        self.serving = True

    def snapshot(self) -> dict[str, CatalogueEntry]:
        """Return the current snapshot, keyed by entry id."""
        return self._snapshot


# Reason labels live in models.py — see the note there. Returned instead of a bare
# False so the catalogue can count them per source; a dropped cam used to be recorded
# only in a per-cam DEBUG line, which meant nothing at all once DEBUG was off.
_DETAIL_CHARS = 80


# A first variant that fails with one of these is gone, or its origin can't produce
# it. Any other failure gets the benefit of the doubt: a 401/403 is a session or gate
# refusing THIS fetch (MediaMTX behaves as if it keeps one HLS session per client IP,
# so a build's concurrent probes 401 each other's variants), and shedding, gateway
# errors and timeouts say nothing about the cam.
_VARIANT_GONE = frozenset({"http-404", "http-410", "http-500"})


def make_liveness_check(
    resolve: Callable[[str, str], Resolved],
    fetch: Callable[[str], tuple[str | None, str]],
) -> Callable[[Candidate], str | None]:
    """Build the liveness probe: None if the cam is live, else the drop reason.

    `fetch` returns a body (None on failure) and its outcome label, as
    `Fetcher.get_with_outcome` does.
    """

    def check(c: Candidate) -> str | None:
        try:
            r = resolve("probe", c.target_url)
        except NoExtractorError:
            # Kept at DEBUG as well as counted: the aggregate says how many, but only
            # the URLs tell you what to write an extractor FOR.
            log.debug("no extractor for %s", c.target_url)
            return NO_EXTRACTOR
        # Any extractor can raise anything (yt-dlp, a parse, a fetch); each is a drop
        # reason for one cam, never a crash of the refresh.
        except Exception as exc:  # noqa: BLE001
            log.debug("liveness resolve failed for %s: %s", c.target_url, exc)
            # The detail separates "yt-dlp is broken" from "this cam is off air".
            # It is aggregated at INFO, so any URL it quotes is trimmed, query and
            # all: a cam's id would split one failure mode into a bucket per cam.
            detail = trim_urls(str(exc), keep_ids=False)[:_DETAIL_CHARS]
            label = UNREACHABLE if isinstance(exc, UnansweredError) else RESOLVE_FAILED
            return f"{label}:{detail}"
        if r.stream_type != "hls":
            return None  # mp4/other: trust the resolve
        return _manifest_verdict(fetch, c, r.url)

    return check


def _manifest_verdict(
    fetch: Callable[[str], tuple[str | None, str]], c: Candidate, url: str
) -> str | None:
    # Actually fetch the HLS manifest — DirectHls/ipcamlive resolve without
    # fetching, so this is what catches offline (404), DASH, and the empty
    # playlist a CDN serves for an expired token (a 200 that looks like HLS
    # until you notice it lists nothing — see serving.is_playable_manifest).
    manifest, outcome = fetch(url)
    if manifest is None and outcome in NO_ANSWER:
        return UNREACHABLE
    if manifest is None or not is_playable_manifest(manifest):
        log.debug("liveness: dead/non-HLS manifest %s -> %s", c.target_url, url)
        return DEAD_MANIFEST
    # A master can answer 200 while the variant behind it is gone (an empty
    # body, a header-only stub, a 404 chunklist), so judge the variant a player
    # starts on as well.
    if "#EXT-X-STREAM-INF" in manifest and not _variant_alive(fetch, c, manifest, url):
        return DEAD_MANIFEST
    return None


def _variant_alive(
    fetch: Callable[[str], tuple[str | None, str]], c: Candidate, master: str, url: str
) -> bool:
    variant = first_variant(master, url)
    if variant is None:
        log.debug("liveness: master names no variant %s", c.target_url)
        return False
    body, outcome = fetch(variant)
    if (body is not None and not is_playable_manifest(body)) or (
        outcome in _VARIANT_GONE
    ):
        log.debug("liveness: dead variant %s -> %s", c.target_url, variant)
        return False
    return True


@dataclass(frozen=True)
class _HandlerDeps:
    """What the HTTP handler serves from."""

    catalogue: LiveCatalogue
    cache: ResolveCache
    base_url: str
    manifest_fetch: Callable[[str], tuple[str | None, str]]
    source_status: Callable[[], dict[str, Any]]
    store_status: Callable[[], str]
    segment_fetch: Callable[[str, str | None], tuple[SegmentResponse | None, str]]
    proxy_youtube: bool


class _Handler(BaseHTTPRequestHandler):
    """Serve the playlist, `/health` and `/stream/<id>` from `deps`."""

    deps: ClassVar[_HandlerDeps]

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if path == "/playlist.m3u8":
            self._playlist()
        elif path == "/health":
            self._health()
        elif path.startswith("/stream/") and path.endswith("/m"):
            # /stream/<id>/m?u=<url>&sig=<hmac>
            self._child_manifest(path[len("/stream/") : -len("/m")], qs)
        elif path.startswith("/stream/") and path.endswith("/s"):
            # /stream/<id>/s?u=<url>&sig=<hmac>
            self._segment(path[len("/stream/") : -len("/s")], qs)
        elif path.startswith("/stream/"):
            self._stream(path[len("/stream/") :])
        else:
            self._respond(404, "text/plain", b"not found")

    def _playlist(self) -> None:
        if not self.deps.catalogue.serving:
            self._respond(503, "text/plain", b"not ready yet")
            return
        body = render_playlist(
            list(self.deps.catalogue.snapshot().values()), base_url=self.deps.base_url
        )
        self._respond(200, _HLS_CT, body.encode())

    def _child_manifest(self, entry_id: str, qs: dict[str, list[str]]) -> None:
        u_list = qs.get("u", [])
        if not u_list:
            self._respond(400, "text/plain", b"missing u= param")
            return
        status, ct, body = serve_child_manifest(
            entry_id,
            u_list[0],
            qs.get("sig", [""])[0],  # a missing sig fails verify, logged
            cache=self.deps.cache,
            fetch=self.deps.manifest_fetch,
            base_url=self.deps.base_url,
        )
        self._respond(status, ct, body)

    def _segment(self, entry_id: str, qs: dict[str, list[str]]) -> None:
        u_list = qs.get("u", [])
        if not u_list:
            self._respond(400, "text/plain", b"missing u= param")
            return
        seg_status, seg_ct, seg_cr, seg_body = serve_segment(
            entry_id,
            u_list[0],
            qs.get("sig", [""])[0],  # a missing sig fails verify, logged
            fetch_segment=self.deps.segment_fetch,
            range_header=self.headers.get("Range"),
        )
        self.send_response(seg_status)
        self.send_header("Content-Type", seg_ct)
        self.send_header("Accept-Ranges", "bytes")
        if seg_cr is not None:
            self.send_header("Content-Range", seg_cr)
        self.send_header("Content-Length", str(len(seg_body)))
        self.end_headers()
        self.wfile.write(seg_body)

    def _stream(self, entry_id: str) -> None:
        status, ct_or_loc, body = serve_stream(
            entry_id,
            catalogue=self.deps.catalogue.snapshot(),
            cache=self.deps.cache,
            fetch=self.deps.manifest_fetch,
            base_url=self.deps.base_url,
            proxy_youtube=self.deps.proxy_youtube,
            range_header=self.headers.get("Range"),
        )
        if status == HTTPStatus.FOUND:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", ct_or_loc)
            self.end_headers()
            return
        self._respond(status, ct_or_loc, body)

    def _health(self) -> None:
        snapshot = self.deps.catalogue.snapshot()
        st = self.deps.source_status()
        unhealthy = st["unhealthy"]
        # Single rollup for a JSON-query uptime monitor ($.healthy == true).
        # False before every source has refreshed once, while any source is failing
        # (even if the empty-guard masks it), and while the store isn't saving
        # (writes failing, or running storeless).
        store = self.deps.store_status()
        healthy = st["ready"] and not unhealthy and store == "ok"
        payload = {
            "ready": st["ready"],
            "healthy": healthy,
            "streams": len(snapshot),
            "unhealthy_sources": unhealthy,
            "sources": st["sources"],
            "store": store,
            "rss_mb": round(_total_rss() / 1048576, 1),
        }
        self._respond(200, "application/json", json.dumps(payload).encode())

    def _respond(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # The uptime check polls /health every 60s — 4k lines/day of pure noise
        # that buries everything else whenever DEBUG is on to investigate.
        # Match the PARSED path: testing a substring of the raw request line would
        # let /stream/x?y=/health suppress its own access-log entry.
        if urllib.parse.urlsplit(self.path).path == "/health":
            return
        super().log_request(code, size)

    @override
    def log_message(self, format: str, *args: Any) -> None:
        log.debug(format, *args)


def make_handler(
    catalogue: LiveCatalogue,
    cache: ResolveCache,
    base_url: str,
    *,
    manifest_fetch: Callable[[str], tuple[str | None, str]],
    source_status: Callable[[], dict[str, Any]],
    store_status: Callable[[], str],
    segment_fetch: Callable[[str, str | None], tuple[SegmentResponse | None, str]],
    proxy_youtube: bool = False,
) -> type[BaseHTTPRequestHandler]:
    """Build the handler class serving the playlist, `/health` and `/stream/<id>`."""
    deps = _HandlerDeps(
        catalogue=catalogue,
        cache=cache,
        base_url=base_url,
        manifest_fetch=manifest_fetch,
        source_status=source_status,
        store_status=store_status,
        segment_fetch=segment_fetch,
        proxy_youtube=proxy_youtube,
    )

    class Handler(_Handler):
        pass

    Handler.deps = deps
    return Handler


class _QuietHTTPServer(ThreadingHTTPServer):
    @override
    def handle_error(self, request: Any, client_address: Any) -> None:
        # A player closing a stream mid-write is normal, not an error to dump.
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def run_http_server(
    handler_cls: type[BaseHTTPRequestHandler], port: int = 8000
) -> None:
    """Serve `handler_cls` on `port` from a daemon thread."""
    server = _QuietHTTPServer(("", port), handler_cls)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    log.info("HTTP server listening on port %d", port)


def _utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def source_status_for(scheduler: Scheduler, now: float) -> dict[str, Any]:
    """Build /health's per-source block, the failing sources and `ready`.

    Values are each source's RAW last refresh even when the empty-guard is masking a
    failure in the served playlist, so a dying source surfaces here immediately. A
    source that hasn't refreshed yet is `unknown` and never counted unhealthy: the
    top-level `ready` (every source has refreshed at least once) gates that window.

    WHAT-only: the WHY — per-host fetch outcomes, drop reasons, no-extractor hosts,
    pacing — lives on the log lines.
    """
    sources: dict[str, Any] = {}
    unhealthy: list[str] = []
    for name, h in scheduler.history.items():
        interval = scheduler.intervals[name]
        if h.last_refresh_at is None:
            status = "unknown"
        elif now - h.last_refresh_at > STALE_INTERVALS * interval * 3600:
            status = "overdue"
        else:
            status = h.status
        sources[name] = {
            "kept": h.last_raw_kept,
            "discovered": h.last_discovered,
            "crashed": h.last_crashed,
            "status": status,
            "last_refresh_at": _utc(h.last_refresh_at),
            "last_refresh_seconds": h.last_refresh_seconds,
            "interval_hours": interval,
        }
        if h.last_refresh_at is not None and (
            h.last_crashed or h.last_raw_kept == 0 or status == "overdue"
        ):
            unhealthy.append(name)
    ready = all(h.last_refresh_at is not None for h in scheduler.history.values())
    return {"sources": sources, "unhealthy": unhealthy, "ready": ready}


def _build_resolvers(
    pacer: HostPacer, *, refreshes: int, cap_youtube_bitrate: bool
) -> tuple[ResolveCache, Callable[[str, str], Resolved], FetchStats]:
    """Build the serve-time resolve cache and the build-time resolve, from one factory.

    Return the cache, the build-time resolve and the build-time fetcher's stats.
    """
    # The resolve path exists TWICE, from one factory: the build-time set (paced,
    # stats-wired — liveness hammers a source's own site a second time, so it must
    # be measured and paced) and the serve-time set (unpaced, stats deliberately
    # unwired — a build-inflicted cooldown must never stall a player's /stream
    # request, which holds a ResolveCache per-entry lock while resolving).
    serve_fetcher = Fetcher(delay=0.0, retries=2)
    resolver_stats = FetchStats()
    # Every running refresh's liveness workers resolve through this one Fetcher.
    build_fetcher = Fetcher(
        delay=0.0,
        retries=2,
        stats=resolver_stats,
        pacer=pacer,
        pool_size=refreshes * SCRAPE_WORKERS,
    )
    # stateless, shared across both sets
    ytdlp = YtDlpExtractor(cap_bitrate=cap_youtube_bitrate)
    direct = DirectHls()

    def _extractor_set(f: Fetcher) -> dict[str, Extractor]:
        # BOTH extractor sets come from this one factory, so an extractor added
        # here exists for the build-time liveness resolve AND the serve-time
        # resolve — two hand-maintained dicts would let one silently drift.
        rget = _resolver_get(f)
        return {
            "ytdlp": ytdlp,
            "direct": direct,
            "metatag": MetaTagExtractor(rget),
            "baltic": BalticResolver(rget, _baltic_post(f)),
            "ipcamlive": IpcamliveResolver(rget),
            "skyline": SkylineResolver(rget),
            "earthcam": EarthcamResolver(rget),
            "wetmet": WetmetResolver(rget),
            "in2thebeach": In2thebeachResolver(rget),
            "hdontap": HdontapResolver(rget),
            "ozolio": OzolioResolver(rget),
            "viewsurf": ViewsurfResolver(rget),
            "beachcam": BeachcamResolver(rget),
        }

    serve_extractors = _extractor_set(serve_fetcher)
    build_extractors = _extractor_set(build_fetcher)
    registry = build_registry(serve_extractors)  # same keys in both (one factory)
    cache = ResolveCache(make_resolve(registry, serve_extractors), clock=time.monotonic)
    return cache, make_resolve(registry, build_extractors), resolver_stats


def _youtube_source(cfg: config.Config) -> YoutubeApiSource | None:
    """Return the YouTube Data API source, or None when its client can't be built."""

    def new_client() -> YouTubeResource:
        # Imported here, inside the try below: a broken googleapiclient install must
        # disable this one source, not stop the app at import.
        import googleapiclient.discovery  # noqa: PLC0415

        # static_discovery=True uses the bundled discovery document, so rebuilding the
        # client after a wedged connection costs ~5 ms and no network call.
        return googleapiclient.discovery.build(
            "youtube",
            "v3",
            developerKey=cfg.youtube_api_key,
            static_discovery=True,
            cache_discovery=False,
        )

    try:
        new_client()  # fail fast at startup on a bad key or a broken install
    # Startup must survive whatever a bad key or broken client raises: the source is
    # disabled and the scrapers still run.
    except Exception as exc:  # noqa: BLE001
        # No log.exception: the traceback's last line is str(exc), and googleapiclient
        # puts the developer key in the discovery-doc URL it reports.
        log.warning(
            "YouTube client init failed; youtube-api source disabled — %s: %s",
            type(exc).__name__,
            scrub(str(exc)),
        )
        return None
    return YoutubeApiSource(new_client, cfg.search_query)


def _build_sources(
    yt_source: YoutubeApiSource | None,
    pacer: HostPacer,
    store: Store,
    budgets: Mapping[str, int],
) -> tuple[list[Source], dict[str, FetchStats]]:
    """Build every active source, each with its own fetcher, and their fetch stats.

    Each scraper on `HtmlScraperSource` also gets its page records in `store`, and
    its budget from `budgets` where that overrides it.
    """
    # One Fetcher — and one FetchStats — PER SOURCE. A shared fetcher could not say
    # which source's fetches failed, and a process-global counter would also collect
    # serve-time player traffic between refreshes, so the line meant to explain an
    # empty source would name hosts its refresh never touched.
    source_stats: dict[str, FetchStats] = {}

    def _source_fetcher(name: str, *, impersonate: bool = False) -> Fetcher:
        # impersonate=True for a site whose Cloudflare gate 403s the requests client
        # on its TLS/HTTP2 fingerprint (see fetch._ImpersonatingSession).
        stats = FetchStats()
        source_stats[name] = stats
        return Fetcher(stats=stats, pacer=pacer, impersonate=impersonate)

    paged: set[str] = set()

    def _pages(name: str) -> PageCache:
        paged.add(name)
        return PageCache(store, name)

    active_sources: list[Source] = [
        s
        for s in (
            yt_source,  # googleapiclient, not Fetcher — no fetch stats to collect
            WorldcamsSource(_source_fetcher("worldcams"), pages=_pages("worldcams")),
            CxtvliveSource(
                _source_fetcher("cxtvlive", impersonate=True), pages=_pages("cxtvlive")
            ),
            SkylineSource(_source_fetcher("skyline"), pages=_pages("skyline")),
            CamscapeSource(_source_fetcher("camscape"), pages=_pages("camscape")),
            EarthCamSource(_source_fetcher("earthcam")),
            CamSecureSource(_source_fetcher("camsecure"), pages=_pages("camsecure")),
            ExploreOrgSource(_source_fetcher("explore")),
            WildlifeTrustsSource(_source_fetcher("wildlife-trusts", impersonate=True)),
            LivespottingSource(_source_fetcher("livespotting")),
            LiveFromIcelandSource(
                _source_fetcher("livefromiceland"), pages=_pages("livefromiceland")
            ),
            BeachcamSource(_source_fetcher("beachcam"), pages=_pages("beachcam")),
            ResortCamsSource(_source_fetcher("resortcams"), pages=_pages("resortcams")),
            HdOnTapSource(_source_fetcher("hdontap"), pages=_pages("hdontap")),
            OzolioSource(_source_fetcher("ozolio"), pages=_pages("ozolio")),
            FeratelSource(_source_fetcher("feratel"), pages=_pages("feratel")),
            WhatsupcamsSource(
                _source_fetcher("whatsupcams"), pages=_pages("whatsupcams")
            ),
            ViewsurfSource(_source_fetcher("viewsurf"), pages=_pages("viewsurf")),
            WebcameraPlSource(
                _source_fetcher("webcamerapl"), pages=_pages("webcamerapl")
            ),
            AirportWebcamsSource(
                _source_fetcher("airportwebcams"), pages=_pages("airportwebcams")
            ),
            SharejuSource(_source_fetcher("shareju")),
            TomarigiSource(_source_fetcher("tomarigi"), pages=_pages("tomarigi")),
            WindySource(_source_fetcher("windy"), pages=_pages("windy")),
        )
        if s is not None
    ]
    # The stats keys must match each source's own .name, or the per-source fetch line
    # silently reports nothing. Fail loudly at startup instead.
    unmapped = {s.name for s in active_sources} - set(source_stats) - {"youtube-api"}
    if unmapped:
        msg = f"source_stats key mismatch: {sorted(unmapped)}"
        raise ValueError(msg)
    # Likewise every scraper on the base must be on the page cache.
    scrapers = [s for s in active_sources if isinstance(s, HtmlScraperSource)]
    uncached = {s.name for s in scrapers} - paged
    if uncached:
        msg = f"scrapers without page records: {sorted(uncached)}"
        raise ValueError(msg)
    _apply_budgets(scrapers, budgets)
    return active_sources, source_stats


def _apply_budgets(
    scrapers: list[HtmlScraperSource[Any]], overrides: Mapping[str, int]
) -> None:
    """Set each override on its scraper; any other name warns and is ignored."""
    for s in scrapers:
        if s.name in overrides:
            s.budget = overrides[s.name]
    unknown = sorted(set(overrides) - {s.name for s in scrapers})
    if unknown:
        log.warning(
            "SOURCE_BUDGET: ignoring %s, not a page-cached source (those are: %s)",
            ", ".join(unknown),
            ", ".join(sorted(s.name for s in scrapers)),
        )


# How long a live check's answer about a video stands in for one that couldn't ask.
_YT_VERDICT_KEEP_SECONDS = 6 * 3600


def _youtube_live_for(
    yt_source: YoutubeApiSource | None, clock: Callable[[], float] = time.time
) -> Callable[[Iterable[str]], Mapping[str, str | None]]:
    """Build the refreshes' YouTube live check: live video id -> category name.

    An id YouTube couldn't be asked about maps to None, which says nothing about the
    cam. A check that fails answers from each video's last answer instead, while that
    is under `_YT_VERDICT_KEEP_SECONDS` old, so one failed call doesn't empty every
    source's YouTube cams. The refreshes call it one at a time, so its memory needs no
    lock of its own.
    """
    answers: dict[str, tuple[str | None, float]] = {}  # id -> (category if live, when)

    def from_memory(ids: list[str], now: float) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for vid in ids:
            known = answers.get(vid)
            if known is None or now - known[1] > _YT_VERDICT_KEEP_SECONDS:
                out[vid] = None
            elif known[0] is not None:
                out[vid] = known[0]
        return out

    def youtube_live(video_ids: Iterable[str]) -> Mapping[str, str | None]:
        ids = list(video_ids)
        now = clock()
        if yt_source is None:
            return dict.fromkeys(ids)
        try:
            live = yt_source.live_ids(ids)
        except Exception as exc:  # noqa: BLE001 - see below
            # A YouTube quota/transient error must not abort the refresh.
            # No log.exception: a traceback ends in str(exc), and HttpError's str
            # prints the request URI, which carries the developer key.
            out = from_memory(ids, now)
            unknown = sum(v is None for v in out.values())
            log.warning(
                "youtube live_ids failed — %s: %s; %d of %d answered from the last "
                "%dh, %d unreachable",
                type(exc).__name__,
                scrub(str(exc)),
                len(ids) - unknown,
                len(ids),
                _YT_VERDICT_KEEP_SECONDS // 3600,
                unknown,
            )
            return out
        for vid in ids:
            answers[vid] = (live.get(vid), now)
        for vid in [
            v for v, (_, at) in answers.items() if now - at > _YT_VERDICT_KEEP_SECONDS
        ]:
            del answers[vid]
        return live

    return youtube_live


def _intervals_for(
    sources: list[Source], overrides: Mapping[str, float]
) -> dict[str, float]:
    """Return each source's interval: its declared default, or its override."""
    names = {s.name for s in sources}
    unknown = sorted(set(overrides) - names)
    if unknown:
        log.warning(
            "SOURCE_INTERVAL_HOURS: ignoring unknown source(s) %s (known: %s)",
            ", ".join(unknown),
            ", ".join(sorted(names)),
        )
    return {s.name: overrides.get(s.name, s.interval_hours) for s in sources}


def _report_last_hour(liveness: dict[str, FetchStats], pacer: HostPacer) -> None:
    """Log the cross-source liveness fetch failures and pacing since the last call.

    The liveness fetchers and pacer serve every source's refreshes, so they report on
    a timer rather than on a source's own line. One aggregate INFO line each, only
    when something failed or a host was paced (a 429/503, or one that stopped taking
    connections, a dead cam's host included).
    """
    for label, stats in liveness.items():
        fetches = stats.drain()
        failures = failure_counts(fetches)
        if failures:
            total = sum(sum(o.values()) for o in fetches.values())
            log.info(
                "last hour: liveness %s: %d fetched, %d failed: %s",
                label,
                total,
                sum(failures.values()),
                top_counts(failures, 3),
            )
    pacing = pacer.drain()
    if pacing:
        top_pace = sorted(pacing.items(), key=lambda kv: (-kv[1]["penalties"], kv[0]))[
            :3
        ]
        log.info(
            "last hour: pacing: %s",
            ", ".join(
                f"{int(v['penalties'])}x {h} ({v['backoff_seconds']:.0f}s backoff)"
                for h, v in top_pace
            ),
        )


@dataclass(frozen=True)
class App:
    """The wired app: what `main` serves and runs."""

    catalogue: LiveCatalogue
    cache: ResolveCache
    scheduler: Scheduler
    store: Store
    # /health's per-source block, failing sources and `ready`
    source_status: Callable[[], dict[str, Any]]
    # logs the cross-source liveness and pacing lines since its last call
    report_last_hour: Callable[[], None]


def build_app(cfg: config.Config, db_path: Path = DB_PATH) -> App:
    """Wire sources, extractors, resolve cache, scheduler and catalogue from `cfg`.

    The store at `db_path` restores what sources learned before a restart; playback
    never reads it, only the scheduler.
    """
    # One pacer shared by every BUILD-side fetcher (sources, liveness resolver,
    # probe). Reactive: it is a no-op until a host answers 429/503 or fails to
    # connect, then that host
    # is spaced and its retries are gated past the shedding window so they succeed
    # instead of re-entering the burst. Serve-side fetchers stay unpaced.
    pacer = HostPacer()
    cache, resolve_build, resolver_stats = _build_resolvers(
        pacer,
        refreshes=cfg.max_parallel_sources,
        cap_youtube_bitrate=cfg.youtube_bitrate_cap,
    )
    yt_source = _youtube_source(cfg)
    store = open_store(db_path)
    active_sources, source_stats = _build_sources(
        yt_source, pacer, store, cfg.source_budget
    )
    catalogue = LiveCatalogue()
    # delay=0: liveness verify-fetches hit CDNs (not the scraped sites) and run
    # concurrently, so politeness spacing isn't needed here. retries=2 so a paced
    # 503 gets its post-cooldown retry (range(retries) means retries=1 is ZERO
    # retries), but retry_only_shedding keeps the dead-cam long tail (404s,
    # 20s timeouts) at one attempt each, exactly as before.
    probe_stats = FetchStats()
    probe_fetcher = Fetcher(
        delay=0.0,
        retries=2,
        stats=probe_stats,
        pacer=pacer,
        retry_only_shedding=True,
        pool_size=cfg.max_parallel_sources * SCRAPE_WORKERS,
    )

    def drain_source_stats(name: str) -> dict[str, dict[str, int]]:
        stats = source_stats.get(name)
        return stats.drain() if stats is not None else {}

    scheduler = Scheduler(
        active_sources,
        _intervals_for(active_sources, cfg.source_interval_hours),
        drop_reason_for=make_liveness_check(
            resolve_build, probe_fetcher.get_with_outcome
        ),
        youtube_live=_youtube_live_for(yt_source),
        on_merge=catalogue.swap,
        store=store,
        exclude_categories=cfg.exclude_categories,
        max_parallel_sources=cfg.max_parallel_sources,
        fetch_stats=drain_source_stats,
    )
    return App(
        catalogue=catalogue,
        cache=cache,
        scheduler=scheduler,
        store=store,
        source_status=lambda: source_status_for(scheduler, time.time()),
        report_last_hour=lambda: _report_last_hour(
            {"resolver": resolver_stats, "probe": probe_stats}, pacer
        ),
    )


# The period `_report_last_hour`'s "last hour:" lines cover.
_LAST_HOUR_SECONDS = 3600


def _every(seconds: float, label: str, fn: Callable[[], None]) -> None:
    """Call `fn` every `seconds`, forever; a failing call is logged, not fatal."""
    while True:
        time.sleep(seconds)
        try:
            fn()
        except Exception:
            log.exception("%s failed; trying again next time", label)


def stop_on_sigterm(store: Store) -> None:
    """Exit at once on SIGTERM, as Python's default does, deleting a storeless store.

    At once: waiting on a running refresh would outlast a container's stop timeout.
    """

    def stop(_signum: int, _frame: object) -> None:
        store.discard()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)


_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"

# Beside the store, so a redeploy that recreates the container keeps the log history
# its own log driver loses.
LOG_PATH = DB_PATH.parent / "webcam-aggregator.log"


class _LogFile(logging.handlers.RotatingFileHandler):
    """A rotating log file that says once when its writes fail, and once when they heal.

    The stdlib default prints a traceback per failed line, which on a full disk buries
    the container log, the only one still writing.
    """

    _failing: bool = False
    _ok: bool = True

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self._ok = True
        super().emit(record)
        if self._ok and self._failing:
            self._failing = False
            log.info("log: writing %s again", self.baseFilename)

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        self._ok = False
        if self._failing:
            return
        # Set first: this WARNING comes back through this handler.
        self._failing = True
        exc = sys.exc_info()[1]
        log.warning(
            "log: can't write %s (%s: %s); it misses lines until it writes again",
            self.baseFilename,
            type(exc).__name__,
            exc,
        )


def log_to_file(
    path: Path, *, max_bytes: int = 10_000_000, backups: int = 5
) -> logging.Handler | None:
    """Copy every log line to a rotating file at `path`, `backups` kept beside it."""
    try:
        handler = _LogFile(
            path,
            maxBytes=max_bytes,
            backupCount=backups,
            encoding="utf-8",
            errors="backslashreplace",
        )
    except OSError as exc:
        log.warning(
            "log: can't write %s (%s: %s); logging to the container log only",
            path,
            type(exc).__name__,
            exc.strerror,
        )
        return None
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    handler.addFilter(RedactingFilter())
    logging.getLogger().addHandler(handler)
    return handler


def main() -> None:
    """Serve HTTP and refresh each source on its interval."""
    # Root stays at WARNING so third-party libs (googleapiclient, urllib3) never
    # log request URLs at DEBUG — those carry the API key as a query param. Only
    # our own loggers honour LOG_LEVEL.
    logging.basicConfig(
        level=logging.WARNING,
        format=_LOG_FORMAT,
    )
    # Backstop for credentials in log output. On the HANDLER, not the logger: a logger's
    # filters only see records logged directly on it, and every module here logs through
    # a child logger (webcam-aggregator.catalogue, .fetch, .sources.youtube, …).
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactingFilter())
    log_to_file(LOG_PATH)
    cfg = config.load()
    logging.getLogger("webcam-aggregator").setLevel(
        getattr(logging, cfg.log_level, logging.INFO)
    )
    app = build_app(cfg)
    stop_on_sigterm(app.store)

    # Unpaced by design: this is the serve-time hot path (manifest refreshes every
    # few seconds per viewer, plus segment relay) — per-host pacing here would stall
    # playback, and CDN traffic is not what the pacer protects against.
    # Cookieless: it is shared by every viewer, so upstream session state must travel
    # in the (signed, per-viewer) URLs rather than in one process-wide jar.
    manifest_fetcher = Fetcher(
        delay=0.0, retries=1, byte_cap=MANIFEST_MAX_BYTES, keep_cookies=False
    )
    handler_cls = make_handler(
        app.catalogue,
        app.cache,
        cfg.public_base_url,
        manifest_fetch=manifest_fetcher.get_with_outcome,
        source_status=app.source_status,
        store_status=lambda: app.store.status,
        segment_fetch=manifest_fetcher.get_segment,
        proxy_youtube=cfg.proxy_youtube,
    )
    run_http_server(handler_cls)
    threading.Thread(
        target=_every,
        args=(_LAST_HOUR_SECONDS, "last-hour report", app.report_last_hour),
        daemon=True,
        name="last-hour",
    ).start()
    app.scheduler.run_forever()
