import logging
import threading
import time
from typing import TYPE_CHECKING, Any, cast, override

import pytest

from webcam_aggregator.sources.youtube_api import YoutubeApiSource

if TYPE_CHECKING:
    from collections.abc import Callable

    from googleapiclient._apis.youtube.v3.resources import YouTubeResource

# Fake, non-functional key in the real AIza… shape.
_FAKE_KEY = "AIzaSyFAKEKEY_notarealkey_1234567890"


# What a fake API call yields: a response body, or an error to raise.
_Response = dict[str, Any] | Exception


class _Req:
    _result: _Response

    def __init__(self, result: _Response) -> None:
        self._result = result

    def execute(self) -> dict[str, Any]:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _Endpoint:
    _results: list[_Response]
    _i: int
    calls: list[dict[str, object]]

    def __init__(self, results: list[_Response]) -> None:
        self._results = results
        self._i = 0
        self.calls = []

    def list(self, **kwargs: object) -> _Req:
        self.calls.append(kwargs)
        r = self._results[min(self._i, len(self._results) - 1)]
        self._i += 1
        return _Req(r)


class _FakeClient:
    _search: _Endpoint
    _videos: _Endpoint

    def __init__(
        self,
        search: list[_Response] | None = None,
        videos: list[_Response] | None = None,
    ) -> None:
        self._search = _Endpoint(search or [])
        self._videos = _Endpoint(videos or [{"items": []}])

    def search(self) -> _Endpoint:
        return self._search

    def videos(self) -> _Endpoint:
        return self._videos


# 2026-12-14T00:00:00Z, the fixed "now" the vetting tests date stream starts against.
_NOW = 1797206400.0


def _source(factory: Callable[[], object], query: str) -> YoutubeApiSource:
    """Build a source over a fake client standing in for googleapiclient's resource."""
    return YoutubeApiSource(
        cast("Callable[[], YouTubeResource]", factory), query=query, clock=lambda: _NOW
    )


def _item(
    vid: str, title: str = "t", published: str = "2026-01-01T00:00:00Z"
) -> dict[str, Any]:
    return {
        "id": {"videoId": vid},
        "snippet": {"title": title, "publishedAt": published},
    }


def _video(
    vid: str,
    *,
    title: str = "Harbour Cam",
    description: str = "",
    channel: str = "Some Channel",
    topics: tuple[str, ...] = (),
    started: str = "2024-01-01T00:00:00Z",
    tags: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build a live broadcast's videos.list item, with the fields the vetting reads."""
    return {
        "id": vid,
        "snippet": {
            "title": title,
            "description": description,
            "channelTitle": channel,
            "tags": list(tags),
            "liveBroadcastContent": "live",
        },
        "liveStreamingDetails": {"actualStartTime": started},
        "topicDetails": {
            "topicCategories": [f"https://en.wikipedia.org/wiki/{t}" for t in topics]
        },
    }


def _vetted(*videos: dict[str, Any]) -> list[str]:
    """Run discover over one search page holding `videos`; return the ids it yields."""
    page = {"items": [_item(v["id"], v["snippet"]["title"]) for v in videos]}
    client = _FakeClient(search=[page, {"items": []}], videos=[{"items": list(videos)}])
    src = _source(lambda: client, "q")
    return [c.predisc_key[3:] for c in src.discover() if c.predisc_key]


def test_discover_drops_a_hit_whose_topic_is_never_a_cam() -> None:
    game = _video(
        "game0000001", title="Animal Crossing Island", topics=("Video_game_culture",)
    )
    show = _video("show0000001", title="The Conservative Circus", topics=("Politics",))
    cam = _video("cam00000001", title="Harbour Cam", topics=("Tourism",))
    assert _vetted(game, show, cam) == ["cam00000001"]


def test_discover_asks_for_the_fields_it_vets_on() -> None:
    client = _FakeClient(search=[{"items": [_item("cam00000001")]}, {"items": []}])
    list(_source(lambda: client, "q").discover())
    parts = str(client.videos().calls[0]["part"]).split(",")
    assert {"snippet", "liveStreamingDetails", "topicDetails"} <= set(parts)


def test_discover_drops_a_new_stream_that_never_mentions_a_cam() -> None:
    talk = _video("talk0000001", title="Morning Show", started="2026-12-13T12:00:00Z")
    new_cam = _video(
        "newcam00001",
        title="Playa del Albir",
        description="24/7 webcam over the bay",
        started="2026-12-13T12:00:00Z",
    )
    old_loop = _video(
        "old00000001", title="Morning Show", started="2025-06-01T00:00:00Z"
    )
    assert _vetted(talk, new_cam, old_loop) == ["newcam00001", "old00000001"]


def test_discover_drops_a_new_sports_broadcast_unless_its_title_names_a_cam() -> None:
    match = _video(
        "match000001",
        title="Dum Dum Park Premier League",
        description="live stream",
        topics=("Cricket", "Sport"),
        started="2026-12-13T12:00:00Z",
    )
    ballpark = _video(
        "fenway00001",
        title="Fenway Park Live Cam",
        topics=("Baseball",),
        started="2026-12-13T12:00:00Z",
    )
    assert _vetted(match, ballpark) == ["fenway00001"]


def test_discover_drops_a_programme_title_unless_it_names_a_cam() -> None:
    loop = _video("loop0000001", title="Relaxing Ocean Waves for Deep Sleep")
    feeder = _video("feeder00001", title="Bird Feeder | Relaxing Nature Sounds")
    tour = _video("tour0000001", title="Pattaya Beach Road Walking Tour")
    film = _video("film0000001", title="The Best 4K Aquarium - Dive Into The Deep")
    exhibit = _video("exhibit0001", title="Georgia Aquarium - Ocean Voyager")
    assert _vetted(loop, feeder, tour, film, exhibit) == ["feeder00001", "exhibit0001"]


def test_discover_yields_unvetted_when_the_lookup_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    page = {"items": [_item("aaaaaaaaaaa"), _item("bbbbbbbbbbb")]}
    client = _FakeClient(search=[page, {"items": []}], videos=[RuntimeError("down")])
    with caplog.at_level(logging.WARNING):
        cands = list(_source(lambda: client, "q").discover())
    assert [c.predisc_key for c in cands] == ["yt:aaaaaaaaaaa", "yt:bbbbbbbbbbb"]
    assert "couldn't vet 2 search hit(s) — RuntimeError: down" in caplog.text


def test_discover_logs_how_many_hits_were_not_cams(
    caplog: pytest.LogCaptureFixture,
) -> None:
    game = _video("game0000001", topics=("Action_game",))
    loop = _video("loop0000001", title="Relaxing Jazz")
    with caplog.at_level(logging.INFO):
        _vetted(game, loop, _video("cam00000001"))
    assert "2 of 3 search hits are not cams (1x topic, 1x title)" in caplog.text


def test_discover_walks_published_windows() -> None:
    # discover walks back in time via publishedBefore (NOT pageToken, which YouTube
    # caps at ~100 for live searches), dedups, and stops when a window adds nothing new.
    page1 = {"items": [_item("aaaaaaaaaaa", published="2026-01-02T00:00:00Z")]}
    page2 = {"items": [_item("bbbbbbbbbbb", published="2026-01-01T00:00:00Z")]}
    client = _FakeClient(search=[page1, page2])
    cands = list(_source(lambda: client, query="cam").discover())
    assert [c.predisc_key for c in cands] == ["yt:aaaaaaaaaaa", "yt:bbbbbbbbbbb"]
    # 1st call has no window; 2nd carries publishedBefore = the 1st window's last
    # publishedAt
    assert "publishedBefore" not in client.search().calls[0]
    assert client.search().calls[1]["publishedBefore"] == "2026-01-02T00:00:00Z"


def test_discover_stops_on_quota_error(caplog: pytest.LogCaptureFixture) -> None:
    src = _source(lambda: _FakeClient(search=[RuntimeError("403 quota")]), query="cam")
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.sources.youtube"):
        assert list(src.discover()) == []
    assert "youtube search stopped" in caplog.text


class _Resp403:
    status: int = 403


class _DeniedError(Exception):
    resp: _Resp403 = _Resp403()


class _LeakyError(Exception):
    """An exception whose str carries a key, like googleapiclient's HttpError."""

    @override
    def __str__(self) -> str:
        return (
            "requesting https://youtube.googleapis.com/youtube/v3/search"
            f"?q=cam&key={_FAKE_KEY}"
        )


def test_search_warning_names_the_real_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A BrokenPipeError must not be reported as an API quota problem.

    It carries no HTTP status at all, and the fix is completely different.
    """
    src = _source(
        lambda: _FakeClient(search=[BrokenPipeError(32, "Broken pipe")]), query="cam"
    )
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.sources.youtube"):
        assert list(src.discover()) == []
    assert "BrokenPipeError" in caplog.text
    assert "Broken pipe" in caplog.text
    assert "HTTP n/a" in caplog.text
    assert "quota" not in caplog.text.lower()


def test_search_warning_mentions_quota_only_on_403(
    caplog: pytest.LogCaptureFixture,
) -> None:
    src = _source(lambda: _FakeClient(search=[_DeniedError("forbidden")]), query="cam")
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.sources.youtube"):
        assert list(src.discover()) == []
    assert "HTTP 403" in caplog.text
    assert "quota" in caplog.text.lower()


def test_search_warning_scrubs_the_api_key(caplog: pytest.LogCaptureFixture) -> None:
    """Non-vacuous: the exception's str CONTAINS a key and it must not survive."""
    src = _source(lambda: _FakeClient(search=[_LeakyError()]), query="cam")
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.sources.youtube"):
        assert list(src.discover()) == []
    assert _FAKE_KEY not in caplog.text
    assert "key=REDACTED" in caplog.text


def test_live_ids_filters_offair() -> None:
    resp = {
        "items": [
            {
                "id": "live1",
                "snippet": {"liveBroadcastContent": "live", "categoryId": "19"},
                "liveStreamingDetails": {},
            },
            {
                "id": "ended",
                "snippet": {"liveBroadcastContent": "live"},
                "liveStreamingDetails": {"actualEndTime": "x"},
            },
            {
                "id": "vod",
                "snippet": {"liveBroadcastContent": "none"},
                "liveStreamingDetails": {},
            },
        ]
    }
    src = _source(lambda: _FakeClient(videos=[resp]), query="cam")
    # returns {live_id: category_name}; categoryId 19 → "Travel & Events"
    assert src.live_ids(["live1", "ended", "vod"]) == {"live1": "Travel & Events"}


# ---------------------------------------------------------------------------
# Wedged-connection recovery. httplib2 evicts a pooled connection only on
# socket.timeout, so a BrokenPipeError leaves the dead socket in place and every
# later call reuses it, for the life of the client. num_retries can't help; the
# Http object has to be replaced.
# ---------------------------------------------------------------------------


def _failing_first(
    error: Exception, *, then: _FakeClient, failures: int = 1
) -> tuple[Callable[[], _FakeClient], list[_FakeClient]]:
    """Build a factory whose first `failures` clients raise `error` on every call."""
    built: list[_FakeClient] = []

    def factory() -> _FakeClient:
        c = (
            _FakeClient(search=[error], videos=[error])
            if len(built) < failures
            else then
        )
        built.append(c)
        return c

    return factory, built


_BROKEN_PIPE = BrokenPipeError(32, "Broken pipe")


def test_discover_retries_a_broken_pipe_on_a_fresh_client(
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, built = _failing_first(
        _BROKEN_PIPE, then=_FakeClient(search=[{"items": [_item("aaaaaaaaaaa")]}])
    )
    with caplog.at_level(logging.INFO, logger="webcam-aggregator.sources.youtube"):
        cands = list(_source(factory, query="cam").discover())
    assert [c.predisc_key for c in cands] == ["yt:aaaaaaaaaaa"]
    assert len(built) == 2
    assert "retrying on a fresh client after BrokenPipeError" in caplog.text


def test_live_ids_retries_a_broken_pipe_on_a_fresh_client() -> None:
    factory, built = _failing_first(
        _BROKEN_PIPE, then=_FakeClient(videos=[{"items": []}])
    )
    assert _source(factory, query="cam").live_ids(["a"]) == {}
    assert len(built) == 2


def test_a_second_broken_pipe_fails_and_the_next_call_starts_afresh() -> None:
    factory, built = _failing_first(
        _BROKEN_PIPE, then=_FakeClient(videos=[{"items": []}]), failures=2
    )
    src = _source(factory, query="cam")
    with pytest.raises(BrokenPipeError):
        src.live_ids(["a"])
    assert len(built) == 2  # one retry, not a loop
    assert src.live_ids(["a"]) == {}  # the wedged client was not kept
    assert len(built) == 3


@pytest.mark.parametrize("call", ["discover", "live_ids"])
def test_an_api_error_is_not_retried(call: str) -> None:
    # It reached YouTube, so a retry would only spend quota on the same answer.
    factory, built = _failing_first(
        _DeniedError(), then=_FakeClient(search=[{"items": []}], videos=[{"items": []}])
    )
    src = _source(factory, query="cam")
    if call == "discover":
        assert list(src.discover()) == []
    else:
        with pytest.raises(_DeniedError):
            src.live_ids(["a"])
    assert len(built) == 1
    src.live_ids(["a"])  # the failed client was still dropped
    assert len(built) == 2


def test_live_ids_asks_in_chunks_of_fifty() -> None:
    client = _FakeClient(videos=[{"items": []}])
    ids = [f"vid{n:08d}" for n in range(120)]
    _source(lambda: client, query="cam").live_ids(ids)
    sent = [str(call["id"]).split(",") for call in client.videos().calls]
    assert [len(chunk) for chunk in sent] == [50, 50, 20]
    assert [i for chunk in sent for i in chunk] == ids


def test_client_is_built_lazily_and_reused_while_healthy() -> None:
    built: list[_FakeClient] = []

    def factory() -> _FakeClient:
        c = _FakeClient(search=[{"items": []}], videos=[{"items": []}])
        built.append(c)
        return c

    src = _source(factory, query="cam")
    assert built == []  # nothing built until first use
    list(src.discover())
    src.live_ids(["a"])
    assert len(built) == 1  # healthy calls share one client/connection pool


def test_client_access_is_serialised_across_threads() -> None:
    # discover()'s search and live_ids()'s videos.list share ONE non-thread-safe
    # httplib2 client and run concurrently during a build; the internal lock must stop
    # them ever executing on it at the same time (else the TLS socket corrupts).
    state = {"inside": 0, "overlap": False}
    pages = iter([{"items": [_item("aaaaaaaaaaa")]}, {"items": []}])

    def _slow_execute() -> dict[str, Any]:
        state["inside"] += 1
        if state["inside"] > 1:
            state["overlap"] = True
        time.sleep(0.02)  # widen the window a real socket race would hit
        state["inside"] -= 1
        return next(pages, {"items": []})

    class _SlowReq:
        def execute(self) -> dict[str, Any]:
            return _slow_execute()

    class _SlowEndpoint:
        def list(self, **_kwargs: object) -> _SlowReq:
            return _SlowReq()

    class _SlowClient:
        def search(self) -> _SlowEndpoint:
            return _SlowEndpoint()

        def videos(self) -> _SlowEndpoint:
            return _SlowEndpoint()

    src = _source(_SlowClient, query="cam")
    t = threading.Thread(target=lambda: list(src.discover()))
    t.start()
    for _ in range(5):
        src.live_ids(["aaaaaaaaaaa"])
    t.join()
    assert not state["overlap"]  # the two callers never ran on the client concurrently


def test_discover_skips_a_sparse_search_item() -> None:
    # The Data API marks id.videoId and snippet.title optional; an item missing one
    # is skipped, and the rest of the page still yields.
    sparse = [{"id": {}, "snippet": {"title": "x"}}, {"id": {"videoId": "bbbbbbbbbbb"}}]
    page = {"items": [*sparse, _item("aaaaaaaaaaa")]}
    src = _source(lambda: _FakeClient(search=[page, {"items": []}]), query="cam")
    assert [c.predisc_key for c in src.discover()] == ["yt:aaaaaaaaaaa"]


def test_live_ids_skips_an_item_without_an_id() -> None:
    live = {"snippet": {"liveBroadcastContent": "live"}, "liveStreamingDetails": {}}
    resp = {"items": [live, {**live, "id": "aaaaaaaaaaa"}]}
    src = _source(lambda: _FakeClient(videos=[resp]), query="cam")
    assert src.live_ids(["aaaaaaaaaaa"]) == {"aaaaaaaaaaa": ""}
