import pytest

from webcam_aggregator.app import build_registry
from webcam_aggregator.extractors.base import Extractor, Resolved


class _Stub:
    def resolve(self, target_url: str) -> Resolved:
        return Resolved(url=target_url, stream_type="hls", ttl_seconds=None)


_EXTRACTORS: dict[str, Extractor] = {
    n: _Stub()
    for n in (
        "ytdlp",
        "direct",
        "metatag",
        "baltic",
        "ipcamlive",
        "skyline",
        "earthcam",
        "wetmet",
        "in2thebeach",
        "hdontap",
        "ozolio",
        "viewsurf",
        "beachcam",
    )
}


def _route(url: str) -> str | None:
    return build_registry(_EXTRACTORS).match(url)


def test_real_registry_predicates() -> None:
    assert _route("https://webtv.feratel.com/webtv/?cam=1") == "metatag"
    # the webtvfc. variant third-party embeds carry serves the same og:video
    assert (
        _route("https://webtvfc.feratel.com/webtv/?design=v5&pg=X&cam=5751")
        == "metatag"
    )
    assert _route("https://g0.ipcamlive.com/player/player.php?alias=x") == "ipcamlive"
    # the MAJORITY (direct ipcamlive m3u8) must route to DirectHls, NOT the resolver
    assert _route("https://s79.ipcamlive.com/streams/abc/stream.m3u8") == "direct"
    assert _route("https://balticlivecam.com/cameras/x/?embed") == "baltic"
    # skyline cam PAGE -> the skyline resolver; its youtube embeds fall through to ytdlp
    assert (
        _route("https://www.skylinewebcams.com/en/webcam/italia/x/cam.html")
        == "skyline"
    )
    assert _route("https://www.earthcam.com/usa/x/?cam=y") == "earthcam"
    assert _route("https://www.twitch.tv/somechannel") == "ytdlp"
    assert _route("https://www.youtube.com/watch?v=aaaaaaaaaaa") == "ytdlp"
    assert _route("https://worldcams.tv/player?url=https://x/p.m3u8") == "direct"
    # hdontap/ozolio cam PAGES -> their resolvers; the resolved CDN URLs (live.hdontap
    # HLS, *-relay.ozolio Wowza) don't match the page-path predicates
    assert _route("https://hdontap.com/stream/269629/carmel-by-the-sea/") == "hdontap"
    assert (
        _route("https://live.hdontap.com/hls/hosb1/x.stream/playlist.m3u8?t=1&e=2")
        == "direct"
    )
    assert _route("https://www.ozolio.com/explore/CID_BFWA000002E5") == "ozolio"
    assert (
        _route("https://platforms5.joada.net/embeded/embeded.html?uuid=ab-12&type=vod")
        == "viewsurf"
    )
    # host-anchored: an attacker URL merely CONTAINING a provider marker in its query
    # must not route to that provider's resolver
    assert _route("https://evil.example/x?u=hdontap.com/stream/1/") != "hdontap"
    assert _route("https://evil.example/?p=.feratel.com/webtv/?cam=1") != "metatag"
    assert (
        _route("https://evil.example/e?x=joada.net/embeded/embeded.html") != "viewsurf"
    )
    # the webtvfc variant still routes (any feratel host on a /webtv path)
    assert _route("https://webtvfc.feratel.com/webtv/?design=v5&cam=5") == "metatag"
    assert _route("https://example.com/page") is None


def test_unknown_extractor_name_fails_at_build() -> None:
    incomplete: dict[str, Extractor] = {
        k: v for k, v in _EXTRACTORS.items() if k != "baltic"
    }
    with pytest.raises(ValueError, match="unknown extractor"):
        build_registry(incomplete)


def test_bare_alias_landing_page_routes_to_the_resolver() -> None:
    """An ipcamlive share page routes to the ipcamlive resolver.

    The page is https://www.ipcamlive.com/<alias>, and some camscape embeds point at it.
    It carries no address/streamid, so without the rewrite it has no extractor.
    """
    assert _route("https://www.ipcamlive.com/campusmartius") == "ipcamlive"
    assert _route("https://www.ipcamlive.com/627b6e3cac4e9") == "ipcamlive"
    assert _route("http://ipcamlive.com/68094c989e733") == "ipcamlive"
    assert _route("https://www.ipcamlive.com/kobyla/") == "ipcamlive"


def test_alias_rule_does_not_steal_direct_ipcamlive_m3u8() -> None:
    """The alias rule stays anchored to the apex/www host.

    The s*/g* subdomains carry the direct m3u8s that have to reach DirectHls.
    """
    assert _route("https://s79.ipcamlive.com/streams/abc/stream.m3u8") == "direct"
    assert _route("https://s111.ipcamlive.com/streams/6f3obm/stream.m3u8") == "direct"
    assert _route("http://s2.ipcamlive.com/streams/02mih6/stream.m3u8") == "direct"


def test_wetmet_widget_frame_routes_to_its_resolver() -> None:
    assert (
        _route("https://api.wetmet.net/widgets/stream/frame.php?uid=2d864f52e2fd96")
        == "wetmet"
    )


def test_wetmet_direct_m3u8_still_routes_to_direct() -> None:
    """Only the widget frame needs the resolver; a wetmet CDN URL is plain HLS."""
    assert (
        _route("https://wmso-us-ea1.wetmet.net/live/289-06-01/playlist.m3u8?x=1")
        == "direct"
    )


def test_in2thebeach_camviewer_routes_to_its_resolver() -> None:
    for host in ("in2thebeach.es", "en.in2thebeach.es"):
        assert (
            _route(f"https://{host}/callbacks/camviewer_ext2.php?id=17")
            == "in2thebeach"
        )


def test_beachcam_playlist_routes_to_its_token_resolver() -> None:
    """A bare iol.pt m3u8 answers 403; only the resolver's token makes it play."""
    bare = "https://video-auth1.iol.pt/auth-beachcam/alvor/playlist.m3u8"
    assert _route(bare) == "beachcam"
    # a host merely named in the path or query is not the CDN
    assert _route(f"https://cdn.example/x.m3u8?u={bare}") == "direct"


@pytest.mark.parametrize(
    ("marker", "provider"),
    [
        ("balticlivecam.com/cameras/x/", "baltic"),
        ("ipcamlive.com/player/player.php?alias=x", "ipcamlive"),
        ("api.wetmet.net/widgets/stream/frame.php?uid=1", "wetmet"),
        ("in2thebeach.es/callbacks/camviewer_ext2.php?id=1", "in2thebeach"),
        ("www.skylinewebcams.com/en/webcam/italia/x/cam.html", "skyline"),
        ("www.earthcam.com/usa/x/?cam=y", "earthcam"),
        ("www.twitch.tv/somechannel", "ytdlp"),
        ("www.youtube.com/watch?v=aaaaaaaaaaa", "ytdlp"),
        ("youtu.be/aaaaaaaaaaa", "ytdlp"),
        ("www.dailymotion.com/video/x1", "ytdlp"),
        ("worldcams.tv/player?url=https://x/p", "direct"),
    ],
)
def test_a_provider_named_only_in_the_query_does_not_route(
    marker: str, provider: str
) -> None:
    """Every provider rule matches the target's own host, never a substring."""
    assert _route(f"https://evil.example/page?u=https://{marker}") != provider
