"""in2thebeach extractor: camviewer page -> the open HLS its player loads."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from webcam_aggregator.extractors.base import Resolved

if TYPE_CHECKING:
    from collections.abc import Callable

# Sites embed in2thebeach cams as in2thebeach.es/callbacks/camviewer_ext2.php?id=<n>,
# whose inline script starts the player with one call:
#     loadWebcam('https://camserver2.in2thebeach.es/streams/<name>/index.m3u8', …)
# The stream is open HLS (no token, cookie or Referer), but the id-to-stream mapping
# lives only on that page, and its old stream paths now answer an HTML notice.
# The whole quoted URL, kept if it is an m3u8 (why: sources.base._URL_RUN).
_LOAD = re.compile(r"""loadWebcam\('(https://[^'\s<>]+)'""")


class In2thebeachResolver:
    """Resolve an in2thebeach camviewer page to the HLS URL its player loads."""

    _fetch: Callable[[str], str]

    def __init__(self, fetch: Callable[[str], str]) -> None:
        """Take the `fetch` callable that returns a page body as text."""
        self._fetch = fetch

    def resolve(self, target_url: str) -> Resolved:
        """Resolve `target_url` to its stream; raise if the page loads none."""
        body = self._fetch(target_url)
        m = next(
            (r for r in _LOAD.finditer(body) if r.group(1).endswith(".m3u8")), None
        )
        if not m:
            # no URL in the message — see the aggregated-detail rule in AGENTS.md
            msg = "in2thebeach: no stream in camviewer"
            raise ValueError(msg)
        return Resolved(url=m.group(1), stream_type="hls", ttl_seconds=None)
