from __future__ import annotations

import errno
import io
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast, override

import googleapiclient.discovery
import pytest

import webcam_aggregator.app as _app
from webcam_aggregator.app import (
    NoExtractorError,
    make_liveness_check,
    origin_of,
)
from webcam_aggregator.config import Config
from webcam_aggregator.extractors.base import Resolved
from webcam_aggregator.fetch import (
    Fetcher,
    FetchStats,
    HostPacer,
    _ImpersonatingSession,  # pyright: ignore[reportPrivateUsage]
)
from webcam_aggregator.models import Candidate
from webcam_aggregator.sources.base import HtmlScraperSource
from webcam_aggregator.store import Store

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from webcam_aggregator.sources.youtube_api import YoutubeApiSource

# ---------------------------------------------------------------------------
# origin_of helper — must return the scheme+host with trailing slash
# ---------------------------------------------------------------------------


def test_origin_of_typical_url() -> None:
    assert (
        origin_of("https://balticlivecam.com/wp-admin/admin-ajax.php")
        == "https://balticlivecam.com/"
    )


def test_origin_of_with_path_and_query() -> None:
    assert origin_of("http://example.com/some/path?foo=bar") == "http://example.com/"


def test_origin_of_preserves_scheme() -> None:
    assert origin_of("http://insecure.example.com/x").startswith("http://")
    assert origin_of("https://secure.example.com/x").startswith("https://")


def test_origin_of_no_trailing_slash_duplication() -> None:
    result = origin_of("https://balticlivecam.com/wp-admin/admin-ajax.php")
    assert result.endswith("/")
    assert not result.endswith("//")


# ---------------------------------------------------------------------------
# _baltic_post — Referer must be the SITE ORIGIN, not the ajax URL
# ---------------------------------------------------------------------------


def test_resolver_fetch_failures_carry_the_outcome_but_no_url() -> None:
    """The resolver error message carries the outcome but no URL.

    The message feeds the aggregated resolve-failure detail and the serve-time
    resolve-failed line: the outcome says why, and a URL would leak its query.
    """
    resolver_get = _app._resolver_get  # pyright: ignore[reportPrivateUsage]
    baltic_post = _app._baltic_post  # pyright: ignore[reportPrivateUsage]
    f = Fetcher(delay=0.0, retries=1)  # loopback: refused before any request
    with pytest.raises(ValueError, match="resolver fetch failed") as got:
        resolver_get(f)("http://127.0.0.1/cam?tok=SECRET")
    assert str(got.value) == "resolver fetch failed: blocked-ip"
    with pytest.raises(ValueError, match="resolver post failed") as posted:
        baltic_post(f)("http://127.0.0.1/ajax", {"a": "b"})
    assert str(posted.value) == "resolver post failed: blocked-ip"


def test_baltic_post_sends_xhr_and_site_origin_referer() -> None:
    _baltic_post = _app._baltic_post  # pyright: ignore[reportPrivateUsage]

    captured: dict[str, Any] = {}

    class _FakeFetcher:
        def post_with_outcome(
            self,
            _url: str,
            _data: dict[str, str],
            *,
            headers: dict[str, str] | None = None,
            timeout: float = 20.0,
        ) -> tuple[str, str]:
            del timeout  # unused; present to satisfy FetcherPostProtocol signature
            captured["headers"] = headers
            return "ok", "ok"

    out = _baltic_post(_FakeFetcher())(
        "https://balticlivecam.com/wp-admin/admin-ajax.php", {"action": "auth_token"}
    )
    assert out == "ok"
    headers: dict[str, str] = captured["headers"]
    assert (
        headers["Referer"] == "https://balticlivecam.com/"
    )  # site origin, NOT the ajax URL
    assert headers["X-Requested-With"] == "XMLHttpRequest"


def _probe_candidate(target: str = "https://x/p.m3u8") -> Candidate:
    return Candidate(
        title="x",
        angle_key=None,
        category=None,
        source="s",
        source_page_url="https://x/p",
        target_url=target,
        predisc_key=None,
    )


def _upstream(
    pages: dict[str, str | tuple[None, str]],
) -> Callable[[str], tuple[str | None, str]]:
    """Fake the probe fetch.

    A str is a 200 body, a tuple a failed fetch and its outcome, and an unlisted URL a
    404.
    """

    def fetch(url: str) -> tuple[str | None, str]:
        page = pages.get(url, (None, "http-404"))
        return (page, "ok") if isinstance(page, str) else page

    return fetch


def test_liveness_check_fetch_verifies_hls() -> None:
    def resolve(_id: str, _url: str) -> Resolved:
        return Resolved(url="https://cdn.x/p.m3u8", stream_type="hls", ttl_seconds=None)

    cand = _probe_candidate()
    live = "#EXTM3U\n#EXTINF:3.000,\nseg.ts\n"
    check = make_liveness_check(resolve, _upstream({"https://cdn.x/p.m3u8": live}))
    assert check(cand) is None
    assert make_liveness_check(resolve, _upstream({}))(cand) == "dead-manifest"
    dash = _upstream({"https://cdn.x/p.m3u8": "<?xml?><MPD/>"})
    assert make_liveness_check(resolve, dash)(cand) == "dead-manifest"


@pytest.mark.parametrize(
    "outcome", ["timeout", "conn-error", "host-backoff", "http-503"]
)
def test_liveness_says_unreachable_when_the_manifest_never_answered(
    outcome: str,
) -> None:
    def resolve(_id: str, _url: str) -> Resolved:
        return Resolved(url="https://cdn.x/p.m3u8", stream_type="hls", ttl_seconds=None)

    fetch = _upstream({"https://cdn.x/p.m3u8": (None, outcome)})
    assert make_liveness_check(resolve, fetch)(_probe_candidate()) == "unreachable"


def test_liveness_says_unreachable_when_the_resolver_never_got_an_answer() -> None:
    class _TimingOut(Fetcher):
        @override
        def get_with_outcome(
            self, url: str, timeout: float = 20.0
        ) -> tuple[str | None, str]:
            return None, "timeout"

    get = _app._resolver_get(_TimingOut())  # pyright: ignore[reportPrivateUsage]

    def resolve(_id: str, url: str) -> Resolved:
        get(url)
        raise AssertionError

    check = make_liveness_check(resolve, _upstream({}))
    assert check(_probe_candidate()) == "unreachable:resolver fetch failed: timeout"


def test_liveness_rejects_an_empty_playlist() -> None:
    """An empty 200 playlist is dead, whatever its header says.

    A CDN handed an expired token answers 200 with a well-formed but empty playlist
    rather than a 404. Listing that cam ships a stream no player can start, so liveness
    must judge on content, not the #EXTM3U header.
    """
    url = "https://hd-auth.x/live.m3u8?a=x"

    def resolve(_id: str, _url: str) -> Resolved:
        return Resolved(url=url, stream_type="hls", ttl_seconds=60)

    stub = "#EXTM3U\n#EXT-X-TARGETDURATION:0\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-ENDLIST\n"
    check = make_liveness_check(resolve, _upstream({url: stub}))
    assert check(_probe_candidate()) == "dead-manifest"


_MASTER_URL = "https://cdn.x/cam/master.m3u8"
_VARIANT_URL = "https://cdn.x/cam/media_0.m3u8"
_MASTER = (
    "#EXTM3U\n#EXT-X-VERSION:7\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=446743,CODECS="avc1.4d4028"\nmedia_0.m3u8\n'
)


def _master_resolve(_id: str, _url: str) -> Resolved:
    return Resolved(url=_MASTER_URL, stream_type="hls", ttl_seconds=60)


def test_liveness_accepts_a_master_playlist() -> None:
    """Requiring segments alone would drop every master playlist.

    Variants, not #EXTINF — which is what most CDN top-level URLs return.
    """
    variant = "#EXTM3U\n#EXTINF:2.0,\nseg.ts\n"
    fetch = _upstream({_MASTER_URL: _MASTER, _VARIANT_URL: variant})
    assert make_liveness_check(_master_resolve, fetch)(_probe_candidate()) is None


def test_liveness_rejects_a_master_whose_variant_is_dead() -> None:
    """A master playlist can answer 200 while the variant behind it is gone.

    A 15-byte `#EXT-X-ENDLIST` body, a header-only stub, a 404 chunklist, an origin 500
    — so the master alone says nothing about whether a player can start it.
    """
    dead: list[str | tuple[None, str]] = [
        "#EXT-X-ENDLIST\n",
        "#EXTM3U\n#EXT-X-VERSION:3\n",
        (None, "http-404"),
        (None, "http-410"),
        (None, "http-500"),
    ]
    for variant in dead:
        fetch = _upstream({_MASTER_URL: _MASTER, _VARIANT_URL: variant})
        check = make_liveness_check(_master_resolve, fetch)
        assert check(_probe_candidate()) == "dead-manifest", variant
    # a variant tag with no URI after it: nothing for a player to start on
    nameless = _upstream({_MASTER_URL: "#EXTM3U\n#EXT-X-STREAM-INF:BW=1\n"})
    check = make_liveness_check(_master_resolve, nameless)
    assert check(_probe_candidate()) == "dead-manifest"


def test_liveness_keeps_a_master_whose_variant_was_refused() -> None:
    """A refused or failed variant fetch is not a dead cam.

    MediaMTX behaves as if it keeps one HLS session per client IP, 401ing the earlier
    one when a build's concurrent probes open another; a shedding or flaky host fails
    for reasons of its own.
    """
    for outcome in ("http-401", "http-403", "http-503", "timeout", "conn-error"):
        fetch = _upstream({_MASTER_URL: _MASTER, _VARIANT_URL: (None, outcome)})
        check = make_liveness_check(_master_resolve, fetch)
        assert check(_probe_candidate()) is None, outcome


def test_liveness_check_distinguishes_missing_extractor() -> None:
    """A gap in our coverage must not read the same as a cam being off air."""

    def resolve(_id: str, url: str) -> Resolved:
        msg = f"no extractor for {url}"
        raise NoExtractorError(msg)

    check = make_liveness_check(resolve, _upstream({}))
    assert check(_probe_candidate("https://rtsp.me/abc")) == "no-extractor"


def test_liveness_check_reports_resolver_detail() -> None:
    """The detail is what separates "yt-dlp is broken" from "this cam is off air"."""

    def resolve(_id: str, _url: str) -> Resolved:
        msg = "yt-dlp failed: Sign in to confirm you are not a bot"
        raise ValueError(msg)

    reason = make_liveness_check(resolve, _upstream({}))(_probe_candidate())
    assert reason is not None
    assert reason.startswith("resolve-failed:")
    assert "Sign in to confirm" in reason


def test_liveness_check_detail_strips_url_query_strings() -> None:
    """An extractor error can embed its target URL, token-carrying query and all.

    The detail is aggregated at INFO, where the rule is hostnames/paths only.
    """

    def resolve(_id: str, _url: str) -> Resolved:
        msg = "no address/streamid in https://g0.ipcamlive.com/player/player.php?alias=TOKEN"
        raise ValueError(msg)

    reason = make_liveness_check(resolve, _upstream({}))(_probe_candidate())
    assert reason is not None
    assert "TOKEN" not in reason
    assert "g0.ipcamlive.com/player/player.php" in reason


def test_liveness_check_trusts_non_hls_resolve() -> None:
    def resolve(_id: str, _url: str) -> Resolved:
        return Resolved(url="https://cdn.x/v.mp4", stream_type="mp4", ttl_seconds=None)

    assert make_liveness_check(resolve, _upstream({}))(_probe_candidate()) is None


def test_build_app_starts_without_youtube_when_client_init_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed YouTube client init degrades gracefully.

    The scrapers still build, and startup does not crash.
    """

    def _boom(*_a: object, **_k: object) -> NoReturn:
        msg = "no creds"
        raise RuntimeError(msg)

    monkeypatch.setattr(googleapiclient.discovery, "build", _boom)

    cfg = Config(
        youtube_api_key="dummy",
        public_base_url="http://localhost",
        search_query="q",
        log_level="INFO",
        exclude_categories=frozenset(),
        proxy_youtube=False,
        max_parallel_sources=4,
        youtube_bitrate_cap=True,
    )
    app = _app.build_app(cfg, tmp_path / "s.db")
    assert "youtube-api" not in app.scheduler.intervals
    # Cold start: no refresh has run, so nothing is unhealthy yet (`ready` gates that
    # window) and every expected source is listed — never an empty {}.
    st = app.source_status()
    assert st["unhealthy"] == []
    assert st["ready"] is False
    assert st["sources"], "expected the source roster to be listed at cold start"
    assert all(
        s["status"] == "unknown" and s["last_refresh_at"] is None
        for s in st["sources"].values()
    )


def _cfg(source_interval_hours: dict[str, float] | None = None) -> Config:
    return Config(
        # a key, so googleapiclient never goes looking for cloud credentials
        youtube_api_key="k",
        public_base_url="http://localhost",
        search_query="q",
        log_level="INFO",
        exclude_categories=frozenset(),
        proxy_youtube=False,
        max_parallel_sources=4,
        youtube_bitrate_cap=True,
        source_interval_hours=source_interval_hours or {},
    )


def test_each_source_refreshes_on_its_declared_interval(tmp_path: Path) -> None:
    intervals = _app.build_app(_cfg(), tmp_path / "s.db").scheduler.intervals
    hourly = {"explore", "shareju", "earthcam", "livespotting", "livefromiceland"}
    daily = {"skyline", "tomarigi"}
    assert {n for n, h in intervals.items() if h == 1} == hourly
    assert {n for n, h in intervals.items() if h == 24} == daily
    assert intervals["windy"] == 2
    rest = set(intervals) - hourly - daily - {"windy"}
    assert rest
    assert all(intervals[n] == 6 for n in rest)


def test_interval_overrides_apply_and_unknown_names_warn(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    cfg = _cfg(source_interval_hours={"skyline": 48, "skyfine": 2})
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator"):
        intervals = _app.build_app(cfg, tmp_path / "s.db").scheduler.intervals
    assert intervals["skyline"] == 48
    assert "skyfine" not in intervals
    assert "SOURCE_INTERVAL_HOURS" in caplog.text
    assert "skyfine" in caplog.text


def test_budget_overrides_apply_to_page_cached_sources_only(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    budgets = {"skyline": 5, "explore": 3, "skyfine": 2}
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator"):
        sources, _ = _app._build_sources(  # pyright: ignore[reportPrivateUsage]
            None, HostPacer(), Store(tmp_path / "s.db"), budgets
        )
    by_name = {s.name: s for s in sources}
    assert isinstance(by_name["skyline"], HtmlScraperSource)
    assert by_name["skyline"].budget == 5
    feratel = by_name["feratel"]
    assert isinstance(feratel, HtmlScraperSource)
    assert feratel.budget is None
    assert "SOURCE_BUDGET" in caplog.text
    assert "explore, skyfine" in caplog.text  # not page-cached, and unknown


def test_last_hour_lines_carry_the_prefix(caplog: pytest.LogCaptureFixture) -> None:
    """The cross-source liveness and pacing lines say which window they summarise."""
    resolver, probe = FetchStats(), FetchStats()
    resolver.record("www.skylinewebcams.com", "http-404")
    probe.record("cdn.example", "ok")
    pacer = HostPacer()
    with caplog.at_level(logging.INFO, logger="webcam-aggregator"):
        _app._report_last_hour(  # pyright: ignore[reportPrivateUsage]
            {"resolver": resolver, "probe": probe}, pacer
        )
    assert (
        "last hour: liveness resolver: 1 fetched, 1 failed: "
        "1x http-404 www.skylinewebcams.com"
    ) in caplog.text
    assert "liveness probe" not in caplog.text  # nothing failed: no line


def test_only_fingerprint_gated_sources_get_the_impersonating_transport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """wildlife-trusts' index 403s the requests client on its TLS fingerprint.

    The `impersonate=True` it is built with is the whole fix, so it must survive wiring
    changes — and must not leak onto sources that don't need it.
    """
    seen: dict[str, Any] = {}

    def recorder(name: str) -> type:
        class _Rec:
            def __init__(self, fetch: object) -> None:
                seen[name] = fetch

            def discover(self) -> Iterator[Candidate]:
                return iter(())

        _Rec.name = name  # pyright: ignore[reportAttributeAccessIssue]
        _Rec.interval_hours = 6  # pyright: ignore[reportAttributeAccessIssue]
        return _Rec

    monkeypatch.setattr(_app, "WildlifeTrustsSource", recorder("wildlife-trusts"))
    monkeypatch.setattr(_app, "ExploreOrgSource", recorder("explore"))
    _app.build_app(_cfg(), tmp_path / "s.db")
    assert isinstance(seen["wildlife-trusts"]._session, _ImpersonatingSession)
    assert not isinstance(seen["explore"]._session, _ImpersonatingSession)


def test_build_app_runs_storeless_when_the_store_cannot_open(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    unusable = tmp_path / "no-such-dir" / "webcam-aggregator.db"
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.store"):
        app = _app.build_app(_cfg(), unusable)
    assert "running storeless" in caplog.text
    st = app.source_status()
    assert st["ready"] is False
    assert st["sources"]


_STOPPED_STORELESS = """
import time
from webcam_aggregator import app, store
s = store.open_storeless()
app.stop_on_sigterm(s)
print("ready", flush=True)
time.sleep(60)
"""


def test_sigterm_removes_a_storeless_store(tmp_path: Path) -> None:
    """Without it, each storeless restart leaves a DB and its WAL in /tmp."""
    src = Path(_app.__file__).parents[1]
    env = {**os.environ, "TMPDIR": str(tmp_path), "PYTHONPATH": str(src)}
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", _STOPPED_STORELESS],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        assert any(tmp_path.iterdir())
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()
        proc.wait()
    assert not any(tmp_path.iterdir())


# ---------------------------------------------------------------------------
# log_to_file: the persistent copy of the log under /data
# ---------------------------------------------------------------------------


@pytest.fixture
def our_logger_at_info() -> Iterator[logging.Logger]:
    """Set the app's logger to INFO, as main() leaves it, restoring it afterwards."""
    ours = logging.getLogger("webcam-aggregator")
    before = ours.level
    ours.setLevel(logging.INFO)
    yield ours
    ours.setLevel(before)


@pytest.fixture
def file_handlers() -> Iterator[list[logging.Handler]]:
    """Collect the root handlers a test adds; remove and close them after."""
    added: list[logging.Handler] = []
    yield added
    for h in added:
        logging.getLogger().removeHandler(h)
        h.close()


def test_log_to_file_writes_our_info_lines(
    tmp_path: Path,
    our_logger_at_info: logging.Logger,
    file_handlers: list[logging.Handler],
) -> None:
    path = tmp_path / "app.log"
    handler = _app.log_to_file(path)
    assert handler is not None
    file_handlers.append(handler)
    our_logger_at_info.getChild("catalogue").info("skyline: 12 kept / 20 discovered")
    handler.flush()
    assert "INFO [webcam-aggregator.catalogue] skyline: 12 kept / 20 discovered" in (
        path.read_text()
    )


def test_log_to_file_redacts_credentials(
    tmp_path: Path,
    our_logger_at_info: logging.Logger,
    file_handlers: list[logging.Handler],
) -> None:
    path = tmp_path / "app.log"
    handler = _app.log_to_file(path)
    assert handler is not None
    file_handlers.append(handler)
    our_logger_at_info.warning(
        "search failed: %s", "https://youtube.googleapis.com/v3/search?key=SECRETVALUE"
    )
    handler.flush()
    text = path.read_text()
    assert "search?key=REDACTED" in text
    assert "SECRETVALUE" not in text


def test_log_to_file_rotates_at_its_cap(
    tmp_path: Path,
    our_logger_at_info: logging.Logger,
    file_handlers: list[logging.Handler],
) -> None:
    path = tmp_path / "app.log"
    handler = _app.log_to_file(path, max_bytes=200, backups=2)
    assert handler is not None
    file_handlers.append(handler)
    for n in range(20):
        our_logger_at_info.info("line %d of a log that outgrows its cap", n)
    handler.flush()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "app.log",
        "app.log.1",
        "app.log.2",
    ]
    assert path.stat().st_size <= 200
    assert "line 19 " in path.read_text()


def test_log_to_file_that_cant_open_warns_and_carries_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "missing-dir" / "app.log"
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator"):
        assert _app.log_to_file(path) is None
    assert f"log: can't write {path}" in caplog.text
    assert "logging to the container log only" in caplog.text


class _FlakyStream(io.StringIO):
    """A log file's stream whose writes fail while `failing` is set."""

    failing: bool = False

    @override
    def write(self, s: str, /) -> int:
        if self.failing:
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(s)


def test_log_file_write_failures_warn_once_and_recover(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    file_handlers: list[logging.Handler],
) -> None:
    handler = _app.log_to_file(tmp_path / "app.log")
    assert isinstance(handler, logging.StreamHandler)
    file_handlers.append(handler)
    stream = _FlakyStream()
    handler.setStream(stream)
    ours = logging.getLogger("webcam-aggregator.catalogue")
    with caplog.at_level(logging.INFO, logger="webcam-aggregator"):
        stream.failing = True
        for n in range(3):
            ours.info("lost line %d", n)
        stream.failing = False
        ours.info("kept line")
    assert caplog.text.count("can't write") == 1
    assert "No space left on device" in caplog.text
    assert caplog.text.count("log: writing") == 1
    assert "--- Logging error ---" not in capsys.readouterr().err
    assert "kept line" in stream.getvalue()
    assert "lost line" not in stream.getvalue()


def test_log_to_file_keeps_a_line_utf8_cant_encode(
    tmp_path: Path, file_handlers: list[logging.Handler]
) -> None:
    path = tmp_path / "app.log"
    handler = _app.log_to_file(path)
    assert handler is not None
    file_handlers.append(handler)
    # Straight to the handler: pytest's own log capture can't carry a lone surrogate
    # back from an xdist worker.
    handler.handle(
        logging.makeLogRecord(
            {
                "name": "webcam-aggregator",
                "levelno": logging.INFO,
                "levelname": "INFO",
                "msg": "title %s from a feed",
                "args": ("Cam \ud800",),
            }
        )
    )
    handler.flush()
    assert "title Cam \\ud800 from a feed" in path.read_text()


class _ScriptedYoutube:
    """A YouTube source whose live checks answer, or raise, from a script."""

    _script: list[dict[str, str] | Exception]

    def __init__(self, *script: dict[str, str] | Exception) -> None:
        self._script = list(script)

    def live_ids(self, _ids: object) -> dict[str, str]:
        answer = self._script.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _live_check(
    yt: _ScriptedYoutube | None, clock: Callable[[], float]
) -> Callable[[list[str]], Mapping[str, str | None]]:
    source = None if yt is None else cast("YoutubeApiSource", cast("object", yt))
    return _app._youtube_live_for(source, clock=clock)  # pyright: ignore[reportPrivateUsage]


def test_a_failed_youtube_check_answers_from_recent_verdicts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [0.0]
    live = _live_check(
        _ScriptedYoutube({"LIVE": "Travel & Events"}, BrokenPipeError(32, "pipe")),
        lambda: now[0],
    )
    assert live(["LIVE", "ENDED"]) == {"LIVE": "Travel & Events"}
    now[0] += 3600
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator"):
        answer = live(["LIVE", "ENDED", "NEW"])
    # Still live, still off air, and never asked about.
    assert answer == {"LIVE": "Travel & Events", "NEW": None}
    assert "youtube live_ids failed" in caplog.text
    assert "BrokenPipeError" in caplog.text
    assert "2 of 3 answered from the last 6h, 1 unreachable" in caplog.text


def test_a_failed_youtube_check_forgets_verdicts_over_six_hours_old() -> None:
    now = [0.0]
    live = _live_check(
        _ScriptedYoutube({"LIVE": ""}, BrokenPipeError(32, "pipe")), lambda: now[0]
    )
    live(["LIVE", "ENDED"])
    now[0] += 6 * 3600 + 1
    assert live(["LIVE", "ENDED"]) == {"LIVE": None, "ENDED": None}


def test_without_a_youtube_client_every_cam_is_unreachable() -> None:
    assert _live_check(None, lambda: 0.0)(["A", "B"]) == {"A": None, "B": None}
