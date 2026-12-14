"""YouTube Data API source: live-stream search and the liveness lookup."""

from __future__ import annotations

import collections
import logging
import re
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from webcam_aggregator.logging_redaction import scrub
from webcam_aggregator.models import Candidate

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from googleapiclient._apis.youtube.v3.resources import YouTubeResource

log = logging.getLogger("webcam-aggregator.sources.youtube")

# YouTube's stable video-category IDs → names. Names then flow through
# categories.map_category (mapped to the unified taxonomy or kept as native).
_YT_CATEGORIES: dict[str, str] = {
    "1": "Film & Animation",
    "2": "Autos & Vehicles",
    "10": "Music",
    "15": "Pets & Animals",
    "17": "Sports",
    "19": "Travel & Events",
    "20": "Gaming",
    "22": "People & Blogs",
    "23": "Comedy",
    "24": "Entertainment",
    "25": "News & Politics",
    "26": "Howto & Style",
    "27": "Education",
    "28": "Science & Technology",
    "29": "Nonprofits & Activism",
}


# A live search matches any word in a video's text, so it returns talk shows, games,
# music loops and kids' channels beside the cams. Each search hit is vetted on the
# fields `videos.list` returns, in three layers; curated sources' YouTube cams are not.
_NOT_CAM_TOPICS = frozenset({"Entertainment", "Film", "Television_program", "Politics"})
_SPORT_TOPICS = frozenset(
    {
        "Sport",
        "American_football",
        "Association_football",
        "Baseball",
        "Basketball",
        "Boxing",
        "Cricket",
    }
)
_CAM_WORD = re.compile(
    r"\b(?:web)?cams?\b|\bcamera|c[âá]m[ae]ra|kamera|\bcctv\b|\bptz\b|livecam|webcam"
    r"|カメラ|即時影像|實況|直播|en (?:vivo|directo)"
    r"|\bstream(?:ing)?\b|feeder|\bnest\b",
    re.IGNORECASE,
)
_NOT_CAM_TITLE = re.compile(
    r"sleep|relax|ambien|meditat|white noise|\b\d{3}\s?hz\b|walking|virtual tour"
    r"|documentar|nursery|episodes?\b|music|jazz|bossa|hip hop|lofi|asmr|cartoon|kids"
    r"|toddler|baby sensory|compilation|highlights|mesmeri|dive into|concert",
    re.IGNORECASE,
)
# A cam keeps one broadcast going for weeks; a show starts fresh each time.
_NEW_STREAM_SECONDS = 3 * 86400
_VET_PARTS = "snippet,liveStreamingDetails,topicDetails"


def _started_ago(item: dict[str, Any], now: float) -> float | None:
    """Seconds since the broadcast started, or None when YouTube doesn't say."""
    start = item.get("liveStreamingDetails", {}).get("actualStartTime")
    if not start:
        return None
    try:
        return now - datetime.fromisoformat(start).timestamp()
    except ValueError:
        return None


def _not_a_cam(item: dict[str, Any], now: float) -> str | None:
    """Why a `videos.list` item is no cam (`topic`, `new` or `title`), or None."""
    snip = item.get("snippet", {})
    title = snip.get("title", "")
    topics = {
        t.rsplit("/", 1)[-1]
        for t in item.get("topicDetails", {}).get("topicCategories", [])
    }
    if topics & _NOT_CAM_TOPICS or any("game" in t for t in topics):
        return "topic"
    titled_cam = _CAM_WORD.search(title) is not None
    age = _started_ago(item, now)
    if age is not None and age < _NEW_STREAM_SECONDS:
        text = " ".join(
            [
                title,
                snip.get("description", ""),
                snip.get("channelTitle", ""),
                *snip.get("tags", []),
            ]
        )
        if _CAM_WORD.search(text) is None or (
            topics & _SPORT_TOPICS and not titled_cam
        ):
            return "new"
    if not titled_cam and _NOT_CAM_TITLE.search(title):
        return "title"
    return None


class YoutubeApiSource:
    """Discovery via the YouTube Data API.

    Takes a client FACTORY, not a client, and drops the cached client whenever a call
    fails. httplib2 evicts a connection from its pool only on `socket.timeout` — a
    `BrokenPipeError` leaves the dead socket in place, so every later call reuses it and
    fails instantly (no round trip) for as long as the client lives, which across a
    long-lived process means refresh after refresh. `num_retries` does not help:
    googleapiclient retries through that same pooled connection. Replacing the client
    replaces the Http object, and with it the pool. An idle pooled connection dies
    whenever the egress changes or a NAT forgets it, so a call that fails on the
    connection (an `OSError`) is retried once on the fresh client.
    """

    name: str = "youtube-api"
    interval_hours: float = 6
    _new_client: Callable[[], YouTubeResource]
    _c: YouTubeResource | None
    _query: str
    _max: int
    _clock: Callable[[], float]
    _lock: threading.Lock

    def __init__(
        self,
        client_factory: Callable[[], YouTubeResource],
        query: str,
        max_videos: int = 1000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Take a client factory (not a client), the search `query` and a video cap."""
        self._new_client = client_factory
        self._c = None
        self._query = query
        self._max = max_videos
        self._clock = clock
        # The single httplib2 client is NOT thread-safe, and its two callers run
        # concurrently during a build: this source's own discover() (search.list) in
        # its pool lane, and live_ids() (videos.list) invoked from EVERY other source's
        # liveness phase. Without serialising, two threads share one TLS socket and it
        # corrupts (SSLError RECORD_LAYER_FAILURE / a None read). This lock guards each
        # call in `_execute`, its retry and client rebuild included, never across
        # discover()'s yields.
        self._lock = threading.Lock()

    @property
    def _client(self) -> YouTubeResource:
        if self._c is None:
            self._c = self._new_client()
        return self._c

    def _drop_client(self) -> None:
        """Discard the client so the next call builds a fresh connection pool."""
        self._c = None

    def _execute(self, request: Callable[[YouTubeResource], Any]) -> Any:  # noqa: ANN401
        """Run one API call on the client, dropping the client if it fails.

        A connection failure is retried once on a fresh client; an API error reached
        YouTube, so a retry would only spend quota on the same answer.
        """
        with self._lock:
            try:
                return request(self._client).execute()
            except OSError as exc:
                self._drop_client()
                log.info(
                    "youtube: retrying on a fresh client after %s", type(exc).__name__
                )
            except Exception:
                self._drop_client()
                raise
            try:
                return request(self._client).execute()
            except Exception:
                self._drop_client()
                raise

    def discover(self) -> Iterator[Candidate]:
        """Yield live videos from `search.list`, paging back with `publishedBefore`."""
        seen: set[str] = set()
        rejected: collections.Counter[str] = collections.Counter()
        try:
            yield from self._search(seen, rejected)
        finally:
            if rejected:
                log.info(
                    "youtube: %d of %d search hits are not cams (%s)",
                    rejected.total(),
                    len(seen),
                    ", ".join(f"{n}x {why}" for why, n in rejected.most_common()),
                )

    def _search(
        self, seen: set[str], rejected: collections.Counter[str]
    ) -> Iterator[Candidate]:
        """Yield each page's search hits that pass `_vet`, counting the rest."""
        # YouTube caps an eventType=live search at ~100 results via pageToken (it
        # reports an inflated totalResults but returns an empty page 3). Paginate by
        # walking backwards in time with publishedBefore instead — each window is a
        # fresh query, so this reaches the deeper results (hundreds) tokens won't.
        published_before: str | None = None
        while len(seen) < self._max:
            params: dict[str, Any] = {
                "part": "id,snippet",
                "type": "video",
                "eventType": "live",
                "maxResults": 50,
                "order": "date",
                "q": self._query,
            }
            if published_before:
                params["publishedBefore"] = published_before
            try:
                resp = self._execute(lambda c, p=params: c.search().list(**p))
            # Any failure (an HttpError, a wedged socket's BrokenPipeError) ends this
            # search with what it has; it must never abort the refresh.
            except Exception as exc:  # noqa: BLE001
                # Report what ACTUALLY went wrong. Blaming API quota for every failure
                # misdiagnoses the common ones — a wedged socket raises BrokenPipeError
                # with no HTTP status at all. NEVER format the exception raw:
                # googleapiclient's HttpError __str__ prints the request URI, which
                # carries the developer key.
                status = getattr(getattr(exc, "resp", None), "status", None)
                hint = (
                    " — likely API quota; raise the quota or narrow SEARCH_QUERY"
                    if status in (403, 429)
                    else ""
                )
                log.warning(
                    "youtube search stopped after %d items (HTTP %s) — %s: %s%s",
                    len(seen),
                    status if status is not None else "n/a",
                    type(exc).__name__,
                    scrub(str(exc)),
                    hint,
                )
                return
            items = resp.get("items", [])
            if not items:
                break
            before = len(seen)
            hits: dict[str, str] = {}
            for it in items:
                # Both keys are optional in the API's schema: skip an item without
                # them rather than let one end the whole search.
                vid = it.get("id", {}).get("videoId")
                title = it.get("snippet", {}).get("title")
                if not vid or title is None or vid in seen:
                    continue
                seen.add(vid)
                hits[vid] = title
            verdicts = self._vet(list(hits))
            for vid, title in hits.items():
                if why := verdicts.get(vid):
                    rejected[why] += 1
                    continue
                yield Candidate(
                    title=title,
                    angle_key=None,
                    category=None,
                    source="youtube-api",
                    source_page_url=f"https://www.youtube.com/watch?v={vid}",
                    target_url=f"https://www.youtube.com/watch?v={vid}",
                    predisc_key=f"yt:{vid}",
                )
            next_before = items[-1].get("snippet", {}).get("publishedAt")
            if len(seen) == before or not next_before:
                break  # no new ids, or no timestamp to advance the window
            published_before = next_before

    def _vet(self, video_ids: list[str]) -> dict[str, str]:
        """Map each search hit that is no cam to why; a failed lookup vets nothing."""
        if not video_ids:
            return {}
        joined = ",".join(video_ids)
        try:
            resp = self._execute(lambda c: c.videos().list(part=_VET_PARTS, id=joined))
        except Exception as exc:  # noqa: BLE001 - the live check still runs later
            log.warning(
                "youtube: couldn't vet %d search hit(s) — %s: %s",
                len(video_ids),
                type(exc).__name__,
                scrub(str(exc)),
            )
            return {}
        now = self._clock()
        return {
            it["id"]: why
            for it in resp.get("items", [])
            if it.get("id") and (why := _not_a_cam(it, now))
        }

    def live_ids(self, video_ids: Iterable[str]) -> dict[str, str]:
        """Map of currently-live video id -> category name (name may be "")."""
        ids = list(video_ids)
        live: dict[str, str] = {}
        for i in range(0, len(ids), 50):
            chunk = ids[i : i + 50]
            joined = ",".join(chunk)
            resp = self._execute(
                lambda c, joined=joined: c.videos().list(
                    part="snippet,liveStreamingDetails", id=joined
                )
            )
            for it in resp.get("items", []):
                vid = it.get("id")
                snip = it.get("snippet", {})
                details = it.get("liveStreamingDetails", {})
                if (
                    vid
                    and snip.get("liveBroadcastContent") == "live"
                    and "actualEndTime" not in details
                ):
                    live[vid] = _YT_CATEGORIES.get(snip.get("categoryId", ""), "")
        return live
