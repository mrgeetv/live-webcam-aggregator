import contextlib
import logging
import threading
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, override

import pytest

from webcam_aggregator import fetch as fetch_mod
from webcam_aggregator.models import Candidate
from webcam_aggregator.sources import base, page_cache
from webcam_aggregator.sources.base import (
    HtmlScraperSource,
    decode_entities,
    extract_candidates,
    predisc_key,
    with_location,
    with_location_parts,
)
from webcam_aggregator.sources.page_cache import PageCache
from webcam_aggregator.store import Store

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from webcam_aggregator.fetch import FetcherProtocol


class _FakeFetch:
    _pages: dict[str, str]

    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages

    def get(self, url: str, _timeout: float = 20.0) -> str | None:
        return self._pages.get(url)


class _StubSource(HtmlScraperSource[str]):
    name: str = "stub"
    _urls: list[str] | dict[str, int | None]

    def __init__(
        self,
        fetch: FetcherProtocol,
        urls: list[str] | dict[str, int | None],
        *,
        pages: PageCache | None = None,
    ) -> None:
        super().__init__(fetch, pages=pages)
        self._urls = urls

    @override
    def _page_urls(self) -> list[str] | dict[str, int | None]:
        return self._urls

    @override
    def _page_meta(self, html: str, url: str) -> tuple[str | None, str]:
        return "Beaches", "Page Title"

    @override
    def _title_for(
        self, cand: Candidate, url: str, category: str | None, ctx: str
    ) -> str:
        return f"{ctx} [{category}]"


def test_html_scraper_base_crawls_skips_empty_and_titles() -> None:
    pages = {
        "https://s/a": '<iframe src="https://www.youtube.com/embed/aaaaaaaaaaa"></iframe>',
        "https://s/b": "",  # empty body -> skipped by the base loop
    }
    src = _StubSource(
        _FakeFetch(pages), ["https://s/a", "https://s/b", "https://s/missing"]
    )
    cands = list(src.discover())
    assert len(cands) == 1  # empty + missing (get -> None) pages dropped
    c = cands[0]
    assert c.source == "stub"
    assert c.source_page_url == "https://s/a"
    assert c.category == "Beaches"
    assert c.title == "Page Title [Beaches]"
    assert c.predisc_key == "yt:aaaaaaaaaaa"


class _CountingFetch(_FakeFetch):
    fetched: int = 0
    _lock: threading.Lock = threading.Lock()

    @override
    def get(self, url: str, _timeout: float = 20.0) -> str | None:
        with self._lock:
            self.fetched += 1
        return super().get(url)


def test_html_scraper_base_parses_pages_before_the_crawl_ends() -> None:
    """A page is parsed while later ones are still to be fetched.

    A big sitemap's bodies are then never all held in memory at once.
    """
    urls = [f"https://s/{i}" for i in range(200)]
    embed = '<iframe src="https://www.youtube.com/embed/{:011d}"></iframe>'
    fetch = _CountingFetch({u: embed.format(i) for i, u in enumerate(urls)})
    cands = _StubSource(fetch, urls).discover()
    first = next(cands)
    assert first.source_page_url == "https://s/0"
    assert fetch.fetched < len(urls)
    assert [c.source_page_url for c in cands] == urls[1:]


def test_decode_entities_decodes_character_references() -> None:
    assert (
        decode_entities("Ryan&#39;s &quot;View&quot; &#x2013; Fish &amp; Chips")
        == 'Ryan\'s "View" \u2013 Fish & Chips'
    )


def test_decode_entities_replaces_a_lone_surrogate() -> None:
    assert decode_entities("Beach \ud83d \U0001f30a") == "Beach \ufffd \U0001f30a"


def test_decode_entities_leaves_already_decoded_text_alone() -> None:
    # Text may be decoded twice (a source, then the build). A bare `&` is just an
    # ampersand, even when the letters after it spell a legacy entity name HTML
    # would decode without its `;`, or a `;` follows a name that isn't an entity.
    text = "Hot&notcold Smith&copy Q&A R&D Hot&notcold; &copyright;"
    assert decode_entities(text) == text


def test_with_location_appends_only_new_parts() -> None:
    wc = "https://worldcams.tv"
    # generic title gains the distinguishing place (redundant country/word dropped)
    assert (
        with_location("Italy Beaches Webcam", f"{wc}/italy/cinque-terre/beach")
        == "Italy Beaches Webcam — Cinque Terre"
    )
    # h1 already names the place -> only the country is added (no double-up)
    assert (
        with_location("Dusseldorf Airport Webcam", f"{wc}/germany/dusseldorf/airport")
        == "Dusseldorf Airport Webcam — Germany"
    )
    # apostrophes/parens normalised so the place still dedupes
    assert (
        with_location(
            "Hog's Breath Saloon (Key West) Webcam",
            f"{wc}/united-states/key-west/hogs-breath-saloon",
        )
        == "Hog's Breath Saloon (Key West) Webcam — United States"
    )
    # title already names everything -> no suffix
    assert (
        with_location("Cinque Terre Beach Italy", f"{wc}/italy/cinque-terre/beach")
        == "Cinque Terre Beach Italy"
    )
    # empty title -> full location, most-specific first
    assert (
        with_location("", f"{wc}/italy/cinque-terre/beach")
        == "Beach, Cinque Terre, Italy"
    )


def test_with_location_drops_category_from_suffix() -> None:
    wc = "https://worldcams.tv"
    url = f"{wc}/spain/gran-canaria/beaches"
    # the category is shown as the group, so keep it out of the suffix
    assert (
        with_location("Playa del Inglés", url, drop="Beaches")
        == "Playa del Inglés — Gran Canaria, Spain"
    )
    # a drop value not present in the path leaves the suffix unchanged
    assert (
        with_location("Maspalomas Beach", url, drop="Webcams")
        == "Maspalomas Beach — Beaches, Gran Canaria, Spain"
    )


def test_with_location_parts_dedupes_repeated_breadcrumb_levels() -> None:
    # some breadcrumbs name the same place at two levels (a parish == its only town)
    assert (
        with_location_parts(
            "St. George's Town Square - Bermuda",
            ["Bermuda", "St George's Parish", "St George's Parish"],
        )
        == "St. George's Town Square - Bermuda — St George's Parish"
    )


def test_ignores_source_attribution_link() -> None:
    html = '<div class="player"></div> Source: <a href="https://www.youtube.com/@SlowTVLive">x</a>'
    cands = list(
        extract_candidates(html, page_url="https://worldcams.tv/x", source="worldcams")
    )
    assert cands == []


def test_youtube_playlist_embed() -> None:
    html = '<iframe src="https://www.youtube.com/embed?list=UUabc&playnext=1"></iframe>'
    cands = list(
        extract_candidates(
            html, page_url="https://www.cxtvlive.com/live-camera/x", source="cxtvlive"
        )
    )
    assert any("list=UUabc" in c.target_url for c in cands)


def test_youtube_video_predisc_key() -> None:
    html = '<iframe src="https://www.youtube.com/embed/aaaaaaaaaaa"></iframe>'
    cands = list(extract_candidates(html, page_url="https://s/x", source="cxtvlive"))
    assert cands[0].predisc_key == "yt:aaaaaaaaaaa"


def test_reserved_embed_paths_are_not_video_ids() -> None:
    """`embed/videoseries` and `embed/live_stream` are 11 characters, like an id."""
    html = (
        '<iframe src="https://www.youtube.com/embed/videoseries?list=PLx"></iframe>'
        '<iframe src="https://www.youtube.com/embed/live_stream?channel=UCx"></iframe>'
        '<iframe src="https://www.youtube.com/embed/bbbbbbbbbbb"></iframe>'
    )
    cands = list(extract_candidates(html, page_url="https://s/x", source="t"))
    assert [c.target_url for c in cands] == [
        "https://www.youtube.com/watch?v=bbbbbbbbbbb"
    ]


def test_multiangle_distinct_keys() -> None:
    html = (
        'streams[0] = "<iframe src=\\"https://www.youtube.com/embed/aaaaaaaaaaa\\"></iframe>";'
        'streams[1] = "<iframe src=\\"https://www.youtube.com/embed/bbbbbbbbbbb\\"></iframe>";'
    )
    cands = list(
        extract_candidates(html, page_url="https://worldcams.tv/x", source="worldcams")
    )
    assert len({c.angle_key for c in cands}) == 2


def test_single_quote_streams_keyed_by_stream_id() -> None:
    # worldcams multi-cam pages use streams[<id>] = '<iframe …>' (SINGLE quotes),
    # keyed by the site's stream-id (not a 0..n index). Each candidate's angle_key
    # IS that stream-id, so it survives the page reordering its cams.
    html = (
        "streams[0] = '<iframe src=\\\"https://www.youtube.com/embed/aaaaaaaaaaa\\\"></iframe>';"
        "streams[1378] = '<iframe src=\\\"https://en.example.es/cam\\\"></iframe>';"
    )
    cands = list(
        extract_candidates(html, page_url="https://worldcams.tv/x", source="worldcams")
    )
    by_key = {c.angle_key: c.target_url for c in cands}
    assert by_key["0"].endswith("/embed/aaaaaaaaaaa")
    assert by_key["1378"] == "https://en.example.es/cam"


def test_feratel_embeds_key_on_the_cam_id() -> None:
    # the same cam appears as webtv.…?cam=<id> and webtvfc.…?design=…&cam=<id>
    # across sources; keying on the id is what lets dedup merge them
    html = (
        '<iframe src="https://webtvfc.feratel.com/webtv/'
        '?design=v5&pg=DA7D2F22&cam=5751&lg=en"></iframe>'
    )
    cands = list(extract_candidates(html, page_url="https://s/x", source="cxtvlive"))
    assert cands[0].predisc_key == "feratel:5751"
    assert cands[0].predisc_key == predisc_key(
        "https://webtv.feratel.com/webtv/?cam=5751"
    )


@pytest.mark.parametrize(
    "mention",
    [
        "youtube.com/watch?v=aaaaaaaaaaa",
        "webtv.feratel.com/webtv/?cam=5751",
        "platforms5.joada.net/embeded/embeded.html?uuid=0b1c-2d3e",
    ],
)
def test_a_site_key_comes_only_from_a_url_on_that_site(mention: str) -> None:
    """Another host's URL that merely mentions a cam keys as its own stream."""
    target = f"https://cdn.example/live.m3u8?ref={mention}"
    assert predisc_key(target) == f"hls:{target}"


def test_a_wrapped_url_keys_only_as_a_playlist() -> None:
    """The worldcams player wraps direct HLS; what it wraps claims no site's key."""
    wrapped = "https%3A%2F%2Fwww.youtube.com%2Fembed%2Faaaaaaaaaaa"
    assert predisc_key(f"https://worldcams.tv/player?url={wrapped}") is None
    hls = "https://cdn.example/live.m3u8"
    assert predisc_key(f"https://worldcams.tv/player?url={hls}") == f"hls:{hls}"
    assert predisc_key(f"https://other.example/player?url={hls}") == (
        f"hls:https://other.example/player?url={hls}"
    )


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://www.youtube.com/watch?feature=x&v=bbbbbbbbbbb", "yt:bbbbbbbbbbb"),
        (
            "https://www.youtube.com/watch?v=bbbbbbbbbbb&z=youtube.com/embed/aaaaaaaaaaa",
            "yt:bbbbbbbbbbb",
        ),
        ("https://www.youtube.com/embed/aaaaaaaaaaa?autoplay=1", "yt:aaaaaaaaaaa"),
        ("https://www.youtube-nocookie.com/embed/aaaaaaaaaaa", "yt:aaaaaaaaaaa"),
        ("https://www.youtube.com/live/aaaaaaaaaaa?si=x", "yt:aaaaaaaaaaa"),
        ("//www.youtube.com/embed/aaaaaaaaaaa", "yt:aaaaaaaaaaa"),
        ("https://www.youtube.com/embed/videoseries?list=PLx", None),
        ("https://www.youtube.com/x?y=youtube.com/embed/aaaaaaaaaaa", None),
    ],
)
def test_a_youtube_key_is_the_video_the_url_plays(url: str, key: str | None) -> None:
    assert predisc_key(url) == key


def test_a_wowza_token_is_not_part_of_the_predisc_key() -> None:
    bare = "https://video-auth1.iol.pt/auth-beachcam/alvor/playlist.m3u8"
    tokened = f"{bare}?wmsAuthSign=c2VydmVyX3RpbWU9MQ=="
    assert predisc_key(tokened) == predisc_key(bare) == f"hls:{bare}"


def test_channel_has_no_predisc_key() -> None:
    html = '<a href="https://www.youtube.com/@SomeCam/live">live</a>'
    # NOTE: a bare channel link with no attribution prefix is a stream candidate
    cands = list(extract_candidates(html, page_url="https://s/x", source="cxtvlive"))
    assert cands
    assert cands[0].predisc_key is None


def test_relative_embed_is_resolved_against_the_page() -> None:
    """Worldcams' streams[] array mixes absolute iframes with site-relative paths.

    A target with no host is useless to every extractor and shows up in the diagnostics
    as an unattributable '?', so resolve it rather than emitting it raw.
    """
    html = (
        "streams[0] = '<iframe src=\"https://www.youtube.com/embed/3nyPER2kzqk\">';"
        "streams[7] = '<iframe src=\"/player/live?id=9\">';"
    )
    cands = list(
        extract_candidates(
            html, page_url="https://worldcams.tv/ireland/dublin/temple-bar", source="w"
        )
    )
    targets = [c.target_url for c in cands]
    assert "https://worldcams.tv/player/live?id=9" in targets
    assert not any(t.startswith("/") for t in targets)


def test_still_image_entries_are_not_candidates() -> None:
    """Worldcams lists JPEG stills in streams[] beside real embeds.

    They can never be a stream, so they must not become candidates — otherwise they
    inflate the 'no extractor' counts that are supposed to say which extractor to write
    next.
    """
    html = (
        "streams[0] = '<iframe src=\"https://www.youtube.com/embed/3nyPER2kzqk\">';"
        "streams[449] = '<iframe src=\"/images/live/big/227.jpg\">';"
    )
    cands = list(
        extract_candidates(
            html, page_url="https://worldcams.tv/ireland/dublin/temple-bar", source="w"
        )
    )
    # streams[] embeds pass through verbatim (the watch?v= normalisation is only on
    # the fallback whole-page scan), so assert on the embed URL as-is.
    assert [c.target_url for c in cands] == [
        "https://www.youtube.com/embed/3nyPER2kzqk"
    ]


def test_image_check_uses_the_path_not_the_query() -> None:
    """A real stream URL may carry .jpg in a query param (a poster image)."""
    html = "streams[0] = '<iframe src=\"https://e.example/play?poster=/a/b.jpg\">';"
    cands = list(extract_candidates(html, page_url="https://e.example/cam", source="w"))
    assert len(cands) == 1


def test_only_the_gtm_iframe_leaves_no_candidates() -> None:
    """A page whose only iframe is the tag manager yields nothing at all.

    That beats one doomed candidate.
    """
    html = '<iframe src="https://www.googletagmanager.com/ns.html?id=GTM-X"></iframe>'
    cands = list(
        extract_candidates(
            html, page_url="https://www.example-trust.org/x", source="wt"
        )
    )
    assert cands == []


def test_unservable_video_embeds_are_still_reported() -> None:
    """The denylist is for hosts that can never carry video.

    NOT for embeds we simply have no extractor for. Those must keep surfacing as
    no-extractor, since each one is a real gap someone could close.
    """
    for host in ("open.ivideon.com", "rtsp.me", "v.angelcam.com"):
        html = f'<iframe src="https://{host}/embed/abc"></iframe>'
        cands = list(
            extract_candidates(html, page_url="https://cams.example/x", source="s")
        )
        assert [c.target_url for c in cands] == [f"https://{host}/embed/abc"], host


def test_a_leading_tag_manager_iframe_does_not_hide_the_player() -> None:
    """CMS pages open <body> with GTM's <noscript> iframe, ahead of the real player.

    The player further down is the page's cam and must be read.
    """
    html = (
        '<noscript><iframe src="https://www.googletagmanager.com/ns.html?id=GTM-X"'
        ' height="0" width="0"></iframe></noscript>'
        '<iframe src="https://camsecure.co.uk/httpswebcam/trust.html"></iframe>'
    )
    cands = list(
        extract_candidates(
            html, page_url="https://www.example-trust.org/x", source="wt"
        )
    )
    assert [c.target_url for c in cands] == [
        "https://camsecure.co.uk/httpswebcam/trust.html"
    ]


def test_a_placeholder_iframe_is_skipped_for_the_player_after_it() -> None:
    """A consent manager parks embeds on about:blank until consent is given.

    The placeholder can never be a stream; the player after it is the cam.
    """
    html = (
        '<iframe src="about:blank" data-src-cmplz="https://x.example/p"></iframe>'
        '<iframe src="https://g1.ipcamlive.com/player/player.php?alias=a"></iframe>'
    )
    cands = list(
        extract_candidates(
            html, page_url="https://www.example-trust.org/x", source="wt"
        )
    )
    assert [c.target_url for c in cands] == [
        "https://g1.ipcamlive.com/player/player.php?alias=a"
    ]


def test_a_traffic_map_iframe_is_not_a_candidate() -> None:
    """Traffic-cam pages embed a Waze live map beside (or instead of) the player.

    A map serves no video, so it must not surface as a no-extractor gap.
    """
    html = '<iframe src="https://embed.waze.com/iframe?zoom=14&lat=-23.5&lon=-46.6">'
    cands = list(
        extract_candidates(html, page_url="https://www.cxtvlive.com/x", source="c")
    )
    assert cands == []


@pytest.mark.parametrize(
    "embed",
    [
        "https://webtvfc.feratel.com/webtv/?design=v3&amp;pg=20F5&amp;cam=5030",
        "//webtv.feratel.com/webtv/?design=v5&amp;sound=muted&amp;cam=5030",
        "https://webtv.feratel.com/webtv/?cam=5030&amp;lg=en",
    ],
)
def test_every_feratel_embed_of_a_cam_becomes_one_target(embed: str) -> None:
    # one target per cam, so every source's copy shares one liveness check
    html = f'<iframe src="{embed}"></iframe>'
    (c,) = extract_candidates(html, page_url="https://x.example/cam", source="s")
    assert c.target_url == "https://webtv.feratel.com/webtv/?cam=5030"


def test_the_fallback_iframe_is_read_as_an_html_attribute() -> None:
    """The walk skips a leading still image and resolves a relative player path.

    It also decodes entities: `&amp;` in a src is `&` in the URL.
    """
    html = (
        '<iframe src="/img/cam.jpg"></iframe>'
        '<iframe src="/player/embed.php?cam=7&amp;autoplay=1"></iframe>'
    )
    cands = list(
        extract_candidates(html, page_url="https://cams.example/live/7", source="s")
    )
    assert [c.target_url for c in cands] == [
        "https://cams.example/player/embed.php?cam=7&autoplay=1"
    ]


def test_an_m3u8_url_is_taken_whole_from_the_page() -> None:
    """A playlist URL keeps its query, and a page link without `.m3u8` is not one.

    A wrapper URL carrying the playlist in its query is taken whole, wrapper and all.
    """
    html = (
        '<a href="https://cams.example/about">about</a>'
        '<video src="https://cdn.example/live/cam.m3u8?token=abc"></video>'
        "<script>var p='https://relay.example/play?u=https://cdn.example/b.m3u8';"
        "</script>"
    )
    cands = list(
        extract_candidates(html, page_url="https://cams.example/live/7", source="s")
    )
    assert [c.target_url for c in cands] == [
        "https://cdn.example/live/cam.m3u8?token=abc",
        "https://relay.example/play?u=https://cdn.example/b.m3u8",
    ]


class _SecondHopSource(_StubSource):
    """Each page's cams need a second hop, which waits until two pages are in it."""

    _hop: threading.Barrier

    def __init__(self, fetch: _FakeFetch, urls: list[str]) -> None:
        super().__init__(fetch, urls)
        self._hop = threading.Barrier(2, timeout=5)

    @override
    def _candidates(self, html: str, url: str) -> Iterable[Candidate]:
        self._hop.wait()
        return super()._candidates(html, url)


def test_html_scraper_base_runs_second_hops_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page's extra hop runs in the crawl's workers, not one page at a time."""
    # Two workers whatever SCRAPE_WORKERS the environment sets: with one, the two
    # hops can't meet at the barrier however the base runs them.
    monkeypatch.setattr(
        page_cache, "thread_imap", partial(fetch_mod.thread_imap, workers=2)
    )
    urls = ["https://s/a", "https://s/b"]
    embed = '<iframe src="https://www.youtube.com/embed/{}"></iframe>'
    fetch = _FakeFetch({u: embed.format(u[-1] * 11) for u in urls})
    cands = list(_SecondHopSource(fetch, urls).discover())
    assert [c.source_page_url for c in cands] == urls


def test_html_scraper_base_yields_every_pages_copy_of_a_target() -> None:
    """A stream on several pages comes out once per page; the merge picks its fields."""
    pages = {
        "https://s/a": '<iframe src="https://www.youtube.com/embed/aaaaaaaaaaa"></iframe>',
        "https://s/b": (
            '<iframe src="https://www.youtube.com/embed/aaaaaaaaaaa"></iframe>'
            '<iframe src="https://www.youtube.com/embed/bbbbbbbbbbb"></iframe>'
        ),
    }
    src = _StubSource(_FakeFetch(pages), ["https://s/a", "https://s/b"])
    got = [(c.source_page_url, c.predisc_key) for c in src.discover()]
    assert got == [
        ("https://s/a", "yt:aaaaaaaaaaa"),
        ("https://s/b", "yt:aaaaaaaaaaa"),
        ("https://s/b", "yt:bbbbbbbbbbb"),
    ]


def test_cam_id_keys_merge_every_url_shape_of_a_cam() -> None:
    """A site's own cam id is the identity, whatever page or player URL carries it."""
    joada = "https://platforms5.joada.net/embeded/embeded.html?uuid=d26-9f&type=live"
    assert predisc_key(joada) == "viewsurf:d26-9f"
    assert predisc_key(joada.replace("?uuid", "?autoplay=1&uuid")) == "viewsurf:d26-9f"
    page = "https://hdontap.com/stream/269629/carmel-by-the-sea-live-webcam/"
    assert predisc_key(page) == "hdontap:269629"
    assert predisc_key(page.replace("carmel-by-the-sea", "carmel")) == "hdontap:269629"
    assert predisc_key("https://hdontap.com/stream/269629") == "hdontap:269629"


def test_a_cam_id_key_never_takes_part_of_an_id() -> None:
    """An id the key's pattern can't read whole gives no key, never a prefix of it."""
    joada = "https://platforms5.joada.net/embeded/embeded.html?uuid=5eAB12&type=live"
    assert not (predisc_key(joada) or "").startswith("viewsurf:")
    assert not (predisc_key("https://hdontap.com/stream/2696x9/") or "").startswith(
        "hdontap:"
    )


# --- The discovery cache -------------------------------------------------------------

_DAY = 86400.0


class _Site:
    """A fake site: page bodies, outcomes forced per URL, and the URLs fetched."""

    bodies: dict[str, str]
    outcomes: dict[str, str]
    fetched: list[str]
    _lock: threading.Lock

    def __init__(self, bodies: dict[str, str]) -> None:
        self.bodies = bodies
        self.outcomes = {}
        self.fetched = []
        self._lock = threading.Lock()

    def get(self, url: str, timeout: float = 20.0, /) -> str | None:
        return self.get_with_outcome(url, timeout)[0]

    def get_with_outcome(
        self, url: str, _timeout: float = 20.0
    ) -> tuple[str | None, str]:
        with self._lock:
            self.fetched.append(url)
        outcome = self.outcomes.get(url)
        if outcome is not None:
            return None, outcome
        if url not in self.bodies:
            return None, "http-404"
        return self.bodies[url], fetch_mod.OK


def _yt(n: int) -> str:
    return f'<iframe src="https://www.youtube.com/embed/{n:011d}"></iframe>'


def _target(n: int) -> str:
    return f"https://www.youtube.com/watch?v={n:011d}"


class _Clock:
    now: float

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _cached(
    site: _Site,
    urls: list[str] | dict[str, int | None],
    db: Path,
    clock: _Clock,
    *,
    jitter: float = 1.0,
) -> _StubSource:
    """Return a stub source on the page cache, its store opened afresh (a restart)."""
    pages = PageCache(Store(db), "stub", clock=clock, rng=lambda: jitter)
    return _StubSource(site, urls, pages=pages)


def _refresh(src: _StubSource) -> list[str]:
    return [c.target_url for c in src.discover()]


def test_a_restart_refetches_only_new_pages(tmp_path: Path) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    site = _Site({"https://s/a": _yt(1), "https://s/b": _yt(2)})
    assert _refresh(_cached(site, ["https://s/a", "https://s/b"], db, clock)) == [
        _target(1),
        _target(2),
    ]
    site.fetched.clear()
    site.bodies["https://s/c"] = _yt(3)

    src = _cached(site, ["https://s/a", "https://s/b", "https://s/c"], db, clock)
    cams = list(src.discover())

    assert site.fetched == ["https://s/c"]
    assert [(c.title, c.category, c.target_url, c.predisc_key) for c in cams] == [
        ("Page Title [Beaches]", "Beaches", _target(n), f"yt:{n:011d}")
        for n in (1, 2, 3)
    ]
    assert [c.source_page_url for c in cams] == [
        "https://s/a",
        "https://s/b",
        "https://s/c",
    ]


def _pages(n: int) -> dict[str, str]:
    return {f"https://s/{i}": _yt(i) for i in range(n)}


@pytest.mark.parametrize(("jitter", "days"), [(0.0, 3.5), (1.0, 7.0)])
def test_a_record_serves_until_its_jittered_max_age(
    tmp_path: Path, jitter: float, days: float
) -> None:
    clock, site = _Clock(), _Site(_pages(1))
    src = _cached(site, list(site.bodies), tmp_path / "s.db", clock, jitter=jitter)
    _refresh(src)
    site.fetched.clear()

    clock.now += (days - 0.1) * _DAY
    assert _refresh(src) == [_target(0)]
    assert site.fetched == []

    clock.now += 0.2 * _DAY
    assert _refresh(src) == [_target(0)]
    assert site.fetched == ["https://s/0"]


def test_the_budget_takes_new_pages_then_the_longest_due(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(4))
    a, b, c, d = list(site.bodies)
    _refresh(_cached(site, [a], db, clock))
    clock.now += _DAY
    _refresh(_cached(site, [a, b], db, clock))
    site.fetched.clear()
    clock.now += 30 * _DAY  # both a and b are due, a the longer
    src = _cached(site, [a, b, c, d], db, clock)
    src.budget = 3

    assert _refresh(src) == [_target(i) for i in range(4)]  # b from its record
    assert sorted(site.fetched) == [a, c, d]


def test_a_refresh_says_how_many_pages_it_fetched_and_why_it_left_the_rest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(5))
    a, b, c, d, e = list(site.bodies)
    _refresh(_cached(site, [a, b, c], db, clock))
    clock.now += _DAY
    _refresh(_cached(site, [a, b, c, d], db, clock))
    clock.now += 6.5 * _DAY  # a, b and c are due, d is not
    src = _cached(site, [a, b, c, d, e], db, clock)
    src.budget = 2
    caplog.set_level(logging.INFO)

    _refresh(src)

    assert "stub: 5 pages listed — 2 fetched, 1 not due, 2 due but over budget" in (
        caplog.text
    )


def test_a_bumped_record_version_refetches_pages_while_old_records_serve(
    tmp_path: Path,
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(3))
    urls = list(site.bodies)
    _refresh(_cached(site, urls, db, clock))
    site.fetched.clear()
    src = _cached(site, urls, db, clock)
    src.record_version += 1
    src.budget = 1

    assert _refresh(src) == [_target(i) for i in range(3)]
    assert len(site.fetched) == 1
    _refresh(src)
    _refresh(src)
    site.fetched.clear()
    assert _refresh(src) == [_target(i) for i in range(3)]
    assert site.fetched == []


class _ListedSource(_StubSource):
    """Its category comes from the index, read afresh each refresh."""

    listed: str | None = None

    @override
    def _page_meta(self, html: str, url: str) -> tuple[str | None, str]:
        return None, "Page Title"

    @override
    def _listed(self, cam: Candidate) -> Candidate:
        return replace(cam, category=self.listed)


def test_what_the_index_says_reaches_cams_served_from_records(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(1))
    pages = PageCache(Store(db), "stub", clock=clock)
    src = _ListedSource(site, list(site.bodies), pages=pages)
    src.listed = None  # the category index failed on the refresh that fetched it
    _refresh(src)
    site.fetched.clear()
    src.listed = "Beaches"

    assert [c.category for c in src.discover()] == ["Beaches"]
    assert site.fetched == []


def test_a_newer_lastmod_refetches_a_page_before_it_is_due(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(2))
    a, b = list(site.bodies)
    stamp = int(clock.now)
    _refresh(_cached(site, {a: stamp, b: stamp}, db, clock))
    site.fetched.clear()
    clock.now += _DAY

    _refresh(_cached(site, {a: stamp + 10, b: stamp - 10}, db, clock))

    assert site.fetched == [a]


def test_liveness_evicts_a_reused_record_holding_a_dead_target(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(2))
    a, b = list(site.bodies)
    src = _cached(site, [a, b], db, clock)
    _refresh(src)
    src.evict({_target(1)}, set())  # fetched this refresh: its record stands
    site.fetched.clear()
    _refresh(src)
    assert site.fetched == []
    src.evict({_target(0)}, set())  # reused this refresh: evicted
    site.bodies[a] = _yt(9)

    assert _refresh(_cached(site, [a, b], db, clock)) == [_target(9), _target(1)]
    assert site.fetched == [a]


def test_an_evicted_dead_cam_waits_behind_older_due_pages(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(2))
    a, dead = list(site.bodies)
    src = _cached(site, [a, dead], db, clock)
    src.budget = 1
    _refresh(src)  # a
    _refresh(src)  # dead
    for _ in range(3):  # reused and evicted, fetched afresh, reused and evicted
        clock.now += _DAY
        _refresh(src)
        src.evict({_target(1)}, set())
    site.fetched.clear()
    clock.now += 4.1 * _DAY  # a is due, and was fetched before dead last was

    _refresh(src)

    assert site.fetched == [a]


def test_liveness_failing_most_reused_records_at_once_evicts_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(10))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    _refresh(src)
    src.evict({_target(i) for i in range(9)}, set())
    site.fetched.clear()

    assert len(_refresh(src)) == 10
    assert site.fetched == []
    assert "would evict 9 of 10" in caplog.text


def test_a_reused_record_whose_cams_are_all_off_air_is_due_in_a_day(
    tmp_path: Path,
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(2))
    a, b = list(site.bodies)
    src = _cached(site, [a, b], db, clock)
    _refresh(src)
    _refresh(src)
    src.evict(set(), {_target(0)})
    site.fetched.clear()

    clock.now += 0.9 * _DAY
    assert _refresh(src) == [_target(0), _target(1)]
    assert site.fetched == []
    clock.now += 0.2 * _DAY
    _refresh(src)
    assert site.fetched == [a]


def test_a_failed_fetch_keeps_its_record_and_is_retried(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(1))
    a = "https://s/0"
    src = _cached(site, [a], db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    site.outcomes[a] = "timeout"

    for _ in range(2):
        site.fetched.clear()
        assert _refresh(src) == [_target(0)]  # the old record's cam still ships
        assert site.fetched == [a]
    site.fetched.clear()
    assert _refresh(src) == [_target(0)]  # third failure in a row
    assert site.fetched == [a]

    site.fetched.clear()
    clock.now += 6.9 * _DAY  # it now waits a full max age
    _refresh(src)
    assert site.fetched == []
    clock.now += 0.2 * _DAY
    _refresh(src)
    assert site.fetched == [a]


def test_a_failed_page_is_retried_first(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(3))
    a, b, new = list(site.bodies)
    _refresh(_cached(site, [a, b], db, clock))
    clock.now += 8 * _DAY
    site.outcomes[b] = "http-503"
    _refresh(_cached(site, [a, b], db, clock))
    del site.outcomes[b]
    site.fetched.clear()
    src = _cached(site, [a, b, new], db, clock)  # a is due, new has no record
    src.budget = 1

    _refresh(src)

    assert site.fetched == [b]


class _HopSource(_StubSource):
    """Each page has its own embed plus one stream an extra fetch away (camscape's)."""

    @override
    def _candidates(self, html: str, url: str) -> Iterable[Candidate]:
        yield from extract_candidates(html, page_url=url, source=self.name)
        hop = self._fetch.get(url.replace("https://s/", "https://hop/"))
        if hop:
            yield Candidate("", "hop", None, self.name, url, hop, None)


def test_a_hop_that_fails_counts_against_its_page(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(1))
    a = "https://s/0"
    src = _HopSource(site, [a], pages=PageCache(Store(db), "stub", clock=clock))
    site.bodies["https://hop/0"] = "https://cdn/0.m3u8"
    assert _refresh(src) == [_target(0), "https://cdn/0.m3u8"]
    clock.now += 8 * _DAY
    site.outcomes["https://hop/0"] = "conn-error"

    assert _refresh(src) == [_target(0), "https://cdn/0.m3u8"]  # the old record


def test_a_hop_that_is_gone_leaves_its_page_with_the_rest(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(1))
    src = _HopSource(
        site, ["https://s/0"], pages=PageCache(Store(db), "stub", clock=clock)
    )

    assert _refresh(src) == [_target(0)]  # https://hop/0 answers 404
    site.fetched.clear()
    assert _refresh(src) == [_target(0)]
    assert site.fetched == []  # recorded, not retried as a failure


def test_a_new_page_failing_three_times_keeps_what_it_found(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(1))
    src = _HopSource(
        site, ["https://s/0"], pages=PageCache(Store(db), "stub", clock=clock)
    )
    site.outcomes["https://hop/0"] = "timeout"

    for _ in range(3):
        assert _refresh(src) == [_target(0)]
    site.fetched.clear()
    assert _refresh(src) == [_target(0)]  # now a record, waiting a day
    assert site.fetched == []
    clock.now += 1.1 * _DAY
    _refresh(src)
    assert "https://s/0" in site.fetched


@pytest.mark.parametrize("status", ["http-404", "http-410"])
def test_a_gone_page_writes_an_empty_record_at_once(
    tmp_path: Path, status: str
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(1))
    a = "https://s/0"
    src = _cached(site, [a], db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    site.outcomes[a] = status

    assert _refresh(src) == []
    site.fetched.clear()
    clock.now += _DAY
    assert _refresh(src) == []
    assert site.fetched == []


def test_an_empty_page_writes_an_empty_record(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(2))
    a, b = list(site.bodies)
    src = _cached(site, [a, b], db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    site.bodies[a] = "<p>no cam here any more</p>"

    assert _refresh(src) == [_target(0), _target(1)]  # once could be a blip
    assert _refresh(src) == [_target(1)]  # twice, while b still shows its cam
    site.fetched.clear()
    assert _refresh(src) == [_target(1)]
    assert site.fetched == []


def test_pages_that_all_come_back_empty_keep_their_records(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(5))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    for u in site.bodies:
        site.bodies[u] = "<p>Just a moment...</p>"

    for _ in range(2):
        assert _refresh(src) == [_target(i) for i in range(5)]  # in index order
    assert "soft block" in caplog.text
    site.fetched.clear()
    _refresh(src)
    assert len(site.fetched) == 5  # counted as failures, so retried


def test_pages_relisted_with_a_newer_lastmod_count_towards_a_soft_block(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(5))
    stamp = int(clock.now)
    _refresh(_cached(site, dict.fromkeys(site.bodies, stamp), db, clock))
    clock.now += _DAY
    for u in site.bodies:
        site.bodies[u] = "<p>Just a moment...</p>"

    cams = _refresh(_cached(site, dict.fromkeys(site.bodies, stamp + 10), db, clock))

    assert sorted(cams) == [_target(i) for i in range(5)]
    assert "soft block" in caplog.text


def test_one_page_keeping_its_cams_means_the_empties_are_real(
    tmp_path: Path,
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(6))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    for u in list(site.bodies)[:5]:
        site.bodies[u] = "<p>gone</p>"

    _refresh(src)
    assert _refresh(src) == [_target(5)]


def test_a_small_site_drops_a_removed_cam_without_crying_soft_block(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(6))
    urls = list(site.bodies)
    src = _cached(site, urls[:1], db, clock)
    for i in range(6):  # one page fetched a day, so one comes due a day
        src._urls = urls[: i + 1]  # pyright: ignore[reportPrivateUsage]
        _refresh(src)
        clock.now += _DAY
    site.bodies[urls[1]] = "<p>no cam here any more</p>"
    clock.now += 1.05 * _DAY
    _refresh(src)  # page 0 comes due, still with its cam

    got: list[str] = []
    for _ in range(5):  # page 1 comes due empty, then is retried alone
        clock.now += 0.4 * _DAY
        got = _refresh(src)

    assert _target(1) not in got
    assert "soft block" not in caplog.text


def test_evicted_pages_answering_empty_under_a_block_keep_their_cams(
    tmp_path: Path,
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(10))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    _refresh(src)
    src.evict({_target(i) for i in range(7)}, set())  # a block answering 200
    for u in site.bodies:
        site.bodies[u] = "<p>Just a moment...</p>"

    for _ in range(3):
        assert _refresh(src) == [_target(i) for i in range(10)]


def test_a_soft_block_on_a_small_site_keeps_every_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(6))
    urls = list(site.bodies)
    for i in range(6):  # one page fetched a day, so one comes due a day
        _refresh(_cached(site, urls[: i + 1], db, clock))
        clock.now += _DAY
    for u in urls:
        site.bodies[u] = "<p>Just a moment...</p>"

    got: list[str] = []
    for _ in range(8):
        clock.now += _DAY
        got = _refresh(_cached(site, urls, db, clock))

    assert got == [_target(i) for i in range(6)]
    assert "soft block" in caplog.text


def test_a_first_crawl_that_finds_no_cams_anywhere_records_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(10))
    real = dict(site.bodies)
    for u in site.bodies:
        site.bodies[u] = "<p>Just a moment...</p>"
    src = _cached(site, list(real), db, clock)

    assert _refresh(src) == []
    assert "soft block" in caplog.text
    site.bodies = real
    site.fetched.clear()
    clock.now += _DAY

    assert _refresh(src) == [_target(i) for i in range(10)]
    assert len(site.fetched) == 10


def test_a_small_site_refusing_every_fetch_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(5))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    site.outcomes = dict.fromkeys(site.bodies, "http-403")

    assert len(_refresh(src)) == 5  # the old records still serve

    assert "the last 5 fresh fetches were all refused" in caplog.text


def test_a_hop_host_refusing_never_stops_a_refresh(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        page_cache, "thread_imap", partial(fetch_mod.thread_imap, workers=1)
    )
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(40))
    for u in list(site.bodies):
        site.outcomes[u.replace("https://s/", "https://hop/")] = "conn-error"
    src = _HopSource(
        site, list(site.bodies), pages=PageCache(Store(db), "stub", clock=clock)
    )

    _refresh(src)

    assert "stopped fetching" not in caplog.text


def test_a_refresh_stops_fetching_when_most_fetches_are_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        page_cache, "thread_imap", partial(fetch_mod.thread_imap, workers=1)
    )
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(100))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    site.fetched.clear()
    site.outcomes = dict.fromkeys(site.bodies, "http-403")

    assert len(_refresh(src)) == 100  # untried pages keep their records
    assert len(site.fetched) < 30
    assert f"last 20 refused ({len(site.fetched)}x http-403; blocked?)" in (caplog.text)


def _blocked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[_Site, _StubSource]:
    """Crawl a 100-page site once, then once more while it refuses every fetch."""
    monkeypatch.setattr(
        page_cache, "thread_imap", partial(fetch_mod.thread_imap, workers=1)
    )
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(100))
    src = _cached(site, list(site.bodies), db, clock)
    _refresh(src)
    clock.now += 8 * _DAY
    site.outcomes = dict.fromkeys(site.bodies, "http-403")
    _refresh(src)  # blocked: stops early
    site.fetched.clear()
    return site, src


@pytest.mark.parametrize("blip", [None, "https://s/1"])
def test_a_refresh_after_a_blocked_one_judges_the_site_afresh(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    blip: str | None,
) -> None:
    site, src = _blocked_once(tmp_path, monkeypatch)
    site.outcomes = {blip: "timeout"} if blip else {}
    caplog.clear()

    _refresh(src)

    assert len(site.fetched) == 100
    assert "stopped fetching" not in caplog.text


def test_a_site_still_blocked_stops_early_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, src = _blocked_once(tmp_path, monkeypatch)

    _refresh(src)

    assert len(site.fetched) < 30


def test_a_few_refusals_never_stop_a_refresh(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        page_cache, "thread_imap", partial(fetch_mod.thread_imap, workers=1)
    )
    site = _Site(_pages(100))
    site.outcomes = {u: "http-403" for i, u in enumerate(site.bodies) if i % 5 == 0}

    _refresh(_cached(site, list(site.bodies), tmp_path / "s.db", _Clock()))

    assert len(site.fetched) == 100
    assert "stopped fetching" not in caplog.text


def test_gone_pages_never_stop_a_refresh(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock, site = _Clock(), _Site({})
    urls = [f"https://s/{i}" for i in range(40)]

    _refresh(_cached(site, urls, tmp_path / "s.db", clock))

    assert len(site.fetched) == 40
    assert "stopped fetching" not in caplog.text


def test_a_shrunken_index_deletes_no_records(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(10))
    urls = list(site.bodies)
    _refresh(_cached(site, urls, db, clock))
    site.bodies["https://s/new"] = _yt(99)

    assert _refresh(_cached(site, [*urls[:3], "https://s/new"], db, clock)) == [
        *(_target(i) for i in range(3)),
        _target(99),
    ]
    assert "keeping the records" in caplog.text
    site.fetched.clear()
    assert len(_refresh(_cached(site, urls, db, clock))) == 10
    assert site.fetched == []


def test_an_index_that_lists_half_drops_the_missing_records(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(10))
    urls = list(site.bodies)
    _refresh(_cached(site, urls, db, clock))
    _refresh(_cached(site, urls[:5], db, clock))
    site.fetched.clear()

    _refresh(_cached(site, urls, db, clock))

    assert sorted(site.fetched) == sorted(urls[5:])


def test_an_index_that_stays_shrunk_drops_the_missing_records_next_time(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(10))
    urls = list(site.bodies)
    src = _cached(site, urls, db, clock)
    _refresh(src)
    src._urls = urls[:3]  # pyright: ignore[reportPrivateUsage]
    _refresh(src)
    _refresh(src)  # the second shrunk refresh in a row: a real shrink
    assert "dropping the records" in caplog.text
    site.fetched.clear()
    src._urls = urls  # pyright: ignore[reportPrivateUsage]

    _refresh(src)

    assert sorted(site.fetched) == sorted(urls[3:])


class _SitemapSource(_StubSource):
    """Its index is two sitemaps, either of which can fail."""

    @override
    def _page_urls(self) -> list[str]:
        return [
            u
            for m in ("https://s/map-a", "https://s/map-b")
            for u in (self._fetch.get(m) or "").split()
        ]


def test_an_index_with_a_failed_part_deletes_no_records(tmp_path: Path) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(6))
    urls = list(site.bodies)
    site.bodies["https://s/map-a"] = " ".join(urls[:4])
    site.bodies["https://s/map-b"] = " ".join(urls[4:])
    pages = PageCache(Store(db), "stub", clock=clock)
    src = _SitemapSource(site, [], pages=pages)
    _refresh(src)
    site.outcomes["https://s/map-b"] = "timeout"
    _refresh(src)
    del site.outcomes["https://s/map-b"]
    site.fetched.clear()

    assert len(_refresh(src)) == 6

    assert [u for u in site.fetched if "map" not in u] == []


def test_a_failed_store_read_fetches_every_page_and_overwrites_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, clock, site = tmp_path / "s.db", _Clock(), _Site(_pages(3))
    urls = list(site.bodies)
    _refresh(_cached(site, urls, db, clock))
    site.outcomes = dict.fromkeys(urls, "timeout")
    site.fetched.clear()
    with monkeypatch.context() as m:
        m.setattr(Store, "read", lambda *_a, **_k: None)
        assert _refresh(_cached(site, urls, db, clock)) == []
    assert sorted(site.fetched) == sorted(urls)
    site.outcomes = {}
    site.fetched.clear()

    assert _refresh(_cached(site, urls, db, clock)) == [_target(i) for i in range(3)]
    assert site.fetched == []


def test_a_store_that_fails_writes_says_so_once_per_refresh(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock, site = _Clock(), _Site(_pages(20))
    store = Store(tmp_path / "s.db")
    src = _StubSource(
        site, list(site.bodies), pages=PageCache(store, "stub", clock=clock)
    )
    with contextlib.closing(store._conn):  # pyright: ignore[reportPrivateUsage]
        pass  # a closed write connection: every write fails

    assert len(_refresh(src)) == 20
    lines = [r.getMessage() for r in caplog.records if "not saved" in r.getMessage()]
    assert len(lines) == 2  # the first failure, naming the error; then the count
    assert "stub's page index not saved, carrying on in memory —" in lines[0]
    assert lines[1] == (
        "store: 21 of stub's page-record writes not saved, carrying on in memory"
    )


def test_sitemap_lastmods_reads_each_entrys_date() -> None:
    xml = """<urlset>
    <url><loc>https://s/a</loc><lastmod>2026-11-01T10:00:00+00:00</lastmod></url>
    <url><loc>https://s/b</loc><lastmod>2026-11-02</lastmod></url>
    <url><loc>https://s/c</loc></url>
    <url><loc>https://s/d</loc><lastmod>yesterday</lastmod></url>
    </urlset>"""
    assert base.sitemap_lastmods(xml) == {
        "https://s/a": 1793527200,
        "https://s/b": 1793577600,
        "https://s/c": None,
        "https://s/d": None,
    }
