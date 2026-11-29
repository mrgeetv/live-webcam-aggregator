"""yt-dlp extractor: resolve a video or channel URL to one muxed HLS stream URL."""

from __future__ import annotations

import re
import subprocess
import time
from typing import TYPE_CHECKING

from webcam_aggregator.extractors.base import Resolved

if TYPE_CHECKING:
    from collections.abc import Callable

# We hand the player ONE url, so we need a *muxed* rendition (youtube's live
# itags 91-96, video and audio in a single HLS ladder). Only some player clients
# offer those: yt-dlp's default clients rotate, and can serve only video-only +
# audio-only formats, which this extractor cannot use.
# mweb and web_embedded both carry the muxed ladder at full quality; the
# second is a fallback for mweb being withdrawn, and costs ~1s per resolve.
# Revisit whenever yt-dlp changes its default clients — this pin exists to buy a
# muxed format, not because mweb is special.
_MUXED_CLIENTS = "youtube:player_client=mweb,web_embedded"


_TIMEOUT = 60

# yt-dlp names the video or channel in every error (`ERROR: [youtube] <id>: …`) and
# tacks a bug-report plea onto many. The error is the bucket key of a refresh's
# resolve-failure aggregate, so both go: with the id left in, one failure mode
# across every cam reads as a handful of single-cam buckets. The serve-path warning
# names the cam through its target URL.
_ERROR_SUBJECT = re.compile(r"^(ERROR: \[[\w:]+\]) [^\s:]+: ", re.MULTILINE)
_REPORT_PLEA = re.compile(r";? please report this issue on [^\n]*")


def _default_run(argv: list[str]) -> str:
    try:
        # No shell, and the argv ends its options with `--`, so a target URL can
        # never be read as a flag.
        r = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, timeout=_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        # its own message is the whole argv, which buries the reason in the
        # truncated resolve-failure detail
        msg = f"yt-dlp timed out after {_TIMEOUT}s"
        raise ValueError(msg) from None
    if r.returncode != 0 or not r.stdout.strip():
        reason = _REPORT_PLEA.sub("", _ERROR_SUBJECT.sub(r"\1 ", r.stderr)).strip()
        msg = f"yt-dlp failed: {reason[:200]}"
        raise ValueError(msg)
    return r.stdout.strip()


# Prefer an HLS (m3u8) format: some live streams default to a DASH .mpd, which the
# HLS proxy can't serve. Fall back to the best of any kind if there is no HLS.
_BEST_HLS = "b[protocol*=m3u8]/b"
# A ceiling on what one player must keep up with, since it gets one format and can't
# step down: YouTube's lighter ladder keeps its 1080p30 (~4.6 Mbps), while its
# 1080p60s and the heavier ladder's 1080p30 (~5.4 Mbps and up) take the next one
# down. A format with no bitrate stated passes (`?`).
_CAPPED = "b[protocol*=m3u8][tbr<=?4700]/"


class YtDlpExtractor:
    """Resolve a target URL to a muxed HLS stream URL by running yt-dlp."""

    _run: Callable[[list[str]], str]
    _format: str

    def __init__(
        self,
        run: Callable[[list[str]], str] = _default_run,
        *,
        cap_bitrate: bool = True,
    ) -> None:
        """Take the `run` callable that runs yt-dlp's argv and returns its stdout.

        `cap_bitrate` prefers a format no richer than a 1080p30 stream, falling back to
        the best HLS when a cam offers none.
        """
        self._run = run
        self._format = (_CAPPED if cap_bitrate else "") + _BEST_HLS

    def resolve(self, target_url: str) -> Resolved:
        """Resolve `target_url` to one muxed HLS URL; its expiry, if any, is the TTL."""
        out = self._run(
            [
                "yt-dlp",
                "-q",
                "--no-warnings",
                "--extractor-args",
                _MUXED_CLIENTS,
                "-f",
                self._format,
                "-g",
                "--",
                target_url,
            ]
        )
        # `-g` prints one url per selected format, so two lines means a split
        # (video-only + audio-only) format slipped through. Fail loudly: picking
        # a line would silently serve an audio-only cam that looks healthy.
        lines = out.splitlines()
        if len(lines) != 1:
            msg = "yt-dlp returned a split format, not a muxed stream"
            raise ValueError(msg)
        url = lines[0]
        m = re.search(r"expire[/=](\d+)", url)
        ttl = int(m.group(1)) - int(time.time()) if m else None
        return Resolved(url=url, stream_type="hls", ttl_seconds=ttl)
