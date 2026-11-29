import subprocess
import time
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL

from webcam_aggregator.extractors.direct_hls import DirectHls
from webcam_aggregator.extractors.in2thebeach import In2thebeachResolver
from webcam_aggregator.extractors.metatag import MetaTagExtractor
from webcam_aggregator.extractors.wetmet import WetmetResolver
from webcam_aggregator.extractors.ytdlp import YtDlpExtractor

FIX = Path(__file__).parent / "fixtures"


def test_directhls_unwraps_player_wrapper() -> None:
    inner = "https://stream1.example.no/cam/playlist.m3u8"
    out = DirectHls().resolve(f"https://worldcams.tv/player?url={inner}")
    assert out.url == inner
    assert out.stream_type == "hls"


def test_directhls_passthrough_plain_m3u8() -> None:
    out = DirectHls().resolve("https://cdn.x/live.m3u8")
    assert out.url == "https://cdn.x/live.m3u8"


def test_metatag_pulls_og_video() -> None:
    html = (FIX / "feratel.html").read_text()
    out = MetaTagExtractor(fetch=lambda _u: html).resolve(
        "https://webtv.feratel.com/webtv/?cam=1"
    )
    assert out.url.endswith("Vid.mp4")
    assert out.stream_type == "mp4"


def test_ytdlp_parses_expire_ttl() -> None:
    future = int(time.time()) + 6 * 3600
    url = (
        f"https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/{future}/x"
    )
    out = YtDlpExtractor(run=lambda _argv: url).resolve(
        "https://www.youtube.com/watch?v=abc"
    )
    assert out.stream_type == "hls"
    assert out.ttl_seconds is not None
    assert 5 * 3600 < out.ttl_seconds <= 6 * 3600


def test_ytdlp_requests_hls_format() -> None:
    captured: list[str] = []

    def _run(argv: list[str]) -> str:
        captured.extend(argv)
        return "https://x.googlevideo.com/playlist.m3u8"

    YtDlpExtractor(run=_run).resolve("https://www.youtube.com/watch?v=abc")
    # must select an HLS-protocol format so we never get served a DASH .mpd
    assert "-f" in captured
    assert "m3u8" in captured[captured.index("-f") + 1]


def test_ytdlp_pins_a_muxed_player_client() -> None:
    """The resolve asks for clients that still serve YouTube's muxed live ladder.

    We emit ONE url, and yt-dlp's default client serves video-only and audio-only
    formats this extractor cannot use.
    """
    captured: list[str] = []

    def _run(argv: list[str]) -> str:
        captured.extend(argv)
        return "https://x.googlevideo.com/playlist.m3u8"

    YtDlpExtractor(run=_run).resolve("https://www.youtube.com/watch?v=abc")
    assert "--extractor-args" in captured
    arg = captured[captured.index("--extractor-args") + 1]
    assert arg.startswith("youtube:player_client=")
    # namespaced to youtube, so the twitch resolves sharing this extractor are
    # unaffected
    assert "mweb" in arg


def test_ytdlp_rejects_a_split_format() -> None:
    """Two urls mean yt-dlp picked separate video and audio streams.

    Taking one would ship a cam that resolves clean and plays audio only.
    """
    split = (
        "https://x.googlevideo.com/video-only.m3u8\n"
        "https://x.googlevideo.com/audio-only.m3u8"
    )
    with pytest.raises(ValueError, match="split format"):
        YtDlpExtractor(run=lambda _argv: split).resolve(
            "https://www.youtube.com/watch?v=abc"
        )


def test_ytdlp_timeout_says_so_without_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout's message is cut without the target URL.

    A timeout's own message is the whole argv, target URL included: cut to the
    aggregated detail's width it reads `Command '['yt-dlp', '-q', ...` and nothing else.
    """

    def hang(argv: list[str], *, timeout: float, **_kwargs: object) -> object:
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(ValueError, match="yt-dlp timed out") as exc:
        YtDlpExtractor().resolve("https://www.youtube.com/watch?v=abc")
    assert str(exc.value) == "yt-dlp timed out after 60s"


# What yt-dlp writes to stderr for the two failures that name the cam in the message.
_NO_FORMATS = (
    "ERROR: [youtube] {vid}: No video formats found!; please report this issue on "
    " https://github.com/yt-dlp/yt-dlp/issues?q= , filling out the appropriate issue "
    "template. Confirm you are on the latest version using  yt-dlp -U\n"
)
_CHANNEL = "UCFBLgN9dJFwU9qF_Ju8QAAg"


def _not_live(who: str) -> str:
    return f"ERROR: [youtube:tab] {who}: The channel is not currently live\n"


@pytest.mark.parametrize(
    ("stderr_by_target", "expected"),
    [
        (
            {
                "https://www.youtube.com/watch?v=T_QsY01tIK0": _NO_FORMATS.format(
                    vid="T_QsY01tIK0"
                ),
                "https://www.youtube.com/watch?v=3PQQIMKVxKU": _NO_FORMATS.format(
                    vid="3PQQIMKVxKU"
                ),
            },
            "yt-dlp failed: ERROR: [youtube] No video formats found!",
        ),
        (
            {
                "https://www.youtube.com/@SDTVLiveAviation/live": _not_live(
                    "@SDTVLiveAviation"
                ),
                f"https://www.youtube.com/channel/{_CHANNEL}/live": _not_live(_CHANNEL),
            },
            "yt-dlp failed: ERROR: [youtube:tab] The channel is not currently live",
        ),
    ],
)
def test_ytdlp_failure_names_the_reason_not_the_video(
    monkeypatch: pytest.MonkeyPatch,
    stderr_by_target: dict[str, str],
    expected: str,
) -> None:
    """One failure mode reads the same for every cam.

    The resolve error is the bucket key of the build's `top resolve failures` line. Left
    in, the video or channel id splits a total outage into one small bucket per cam,
    which reads as a few dead streams.
    """

    def fail(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", stderr_by_target[argv[-1]])

    monkeypatch.setattr(subprocess, "run", fail)
    for target in stderr_by_target:
        with pytest.raises(ValueError, match="yt-dlp failed") as exc:
            YtDlpExtractor().resolve(target)
        assert str(exc.value) == expected


_CAMVIEWER = "https://en.in2thebeach.es/callbacks/camviewer_ext2.php?id=17"


def test_in2thebeach_reads_the_stream_its_camviewer_loads() -> None:
    """The fixture mirrors the real page: the player function, then its one call."""
    body = (
        "function loadWebcam($src, $parentelement, $poster='/logoHD.png') {\n"
        "\tplayer.src( {src: $src, type: 'application/x-mpegURL'} );\n}\n"
        "//\tloadWebcam(urlParams.get('src'), document.getElementById(\"camview\"));\n"
        "loadWebcam('https://camserver2.in2thebeach.es/streams/loscharcones1/index.m3u8',"
        " document.getElementById(\"camview\"), '/assets/images/logo.png', true);\n"
    )
    out = In2thebeachResolver(lambda _u: body).resolve(_CAMVIEWER)
    assert (
        out.url == "https://camserver2.in2thebeach.es/streams/loscharcones1/index.m3u8"
    )
    assert out.stream_type == "hls"


def test_in2thebeach_camviewer_without_a_stream_raises() -> None:
    with pytest.raises(ValueError, match="no stream"):
        In2thebeachResolver(lambda _u: "<html>gone</html>").resolve(_CAMVIEWER)


def test_wetmet_extracts_the_player_script_url() -> None:
    """The widget's inline script assigns the master playlist to `vurl`.

    It is plain, not JSON-escaped; the fixture mirrors the real page.
    """
    body = (
        "\t\t\t\tvar tuprun = false;\n"
        "\t\t\t\tvar vurl = 'https://wmso-us-ea1.wetmet.net/live/289-06-01"
        "/playlist.m3u8?wmsAuthSign=abc123';\n"
    )
    out = WetmetResolver(lambda _u: body).resolve(
        "https://api.wetmet.net/widgets/stream/frame.php?uid=deadbeef"
    )
    assert out.url == (
        "https://wmso-us-ea1.wetmet.net/live/289-06-01/playlist.m3u8?wmsAuthSign=abc123"
    )
    assert out.stream_type == "hls"
    assert out.ttl_seconds == 300  # wmsAuthSign is time-limited


def test_wetmet_missing_m3u8_raises() -> None:
    with pytest.raises(ValueError, match="no m3u8"):
        WetmetResolver(lambda _u: "<html>offline</html>").resolve(
            "https://api.wetmet.net/widgets/stream/frame.php?uid=deadbeef"
        )


# Fuerteventura airport's muxed HLS ladder above 360p: no 1080p30, a 1080p60 at
# 5.5 Mbps that a slow line can't keep up with.
_SIXTY_FPS_LADDER: list[tuple[str, int, int, int | None]] = [
    ("94", 480, 30, 1283),
    ("300", 720, 60, 2922),
    ("301", 1080, 60, 5553),
]
_THIRTY_FPS_LADDER: list[tuple[str, int, int, int | None]] = [
    ("94", 480, 30, 1283),
    ("95", 720, 30, 2448),
    ("96", 1080, 30, 4561),
]
# YouTube's other declared ladder: its 1080p30 is as heavy as the first's 1080p60.
_HEAVY_THIRTY_FPS_LADDER: list[tuple[str, int, int, int | None]] = [
    ("94", 480, 30, 1283),
    ("95", 720, 30, 2969),
    ("96", 1080, 30, 5421),
]


def _picked(ladder: list[tuple[str, int, int, int | None]], *, cap: bool) -> str:
    captured: list[str] = []

    def _run(argv: list[str]) -> str:
        captured.extend(argv)
        return "https://x.googlevideo.com/playlist.m3u8"

    YtDlpExtractor(run=_run, cap_bitrate=cap).resolve("https://youtu.be/abc")
    formats = [
        {
            "format_id": i,
            "protocol": "m3u8_native",
            "height": h,
            "fps": fps,
            "tbr": tbr,
            "vcodec": "avc1",
            "acodec": "mp4a",
            "ext": "mp4",
            "url": f"https://x/{i}",
        }
        for i, h, fps, tbr in ladder
    ]
    select = YoutubeDL({"quiet": True}).build_format_selector(
        captured[captured.index("-f") + 1]
    )
    ctx = {"formats": formats, "incomplete_formats": False, "has_merged_format": False}
    (chosen,) = select(ctx)
    return chosen["format_id"]


def test_ytdlp_bitrate_cap_steps_a_1080p60_cam_down_to_720p60() -> None:
    assert _picked(_SIXTY_FPS_LADDER, cap=True) == "300"


def test_ytdlp_bitrate_cap_leaves_a_light_1080p30_cam_alone() -> None:
    assert _picked(_THIRTY_FPS_LADDER, cap=True) == "96"


def test_ytdlp_bitrate_cap_steps_a_heavy_1080p30_cam_down_to_720p30() -> None:
    assert _picked(_HEAVY_THIRTY_FPS_LADDER, cap=True) == "95"


def test_ytdlp_bitrate_cap_takes_the_best_when_nothing_is_under_it() -> None:
    assert _picked([("301", 1080, 60, 5553)], cap=True) == "301"


def test_ytdlp_bitrate_cap_passes_a_format_with_no_stated_bitrate() -> None:
    assert _picked([("94", 480, 30, 1283), ("96", 1080, 30, None)], cap=True) == "96"


def test_ytdlp_without_the_cap_takes_the_best_hls() -> None:
    assert _picked(_SIXTY_FPS_LADDER, cap=False) == "301"
