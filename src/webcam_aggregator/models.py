"""Data contracts: candidates, catalogue entries, stable ids and drop reasons."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
}


@dataclass(frozen=True)
class Candidate:
    """A cam a source discovered, before the liveness check and dedup."""

    title: str
    angle_key: str | None
    category: str | None
    source: str
    source_page_url: str
    target_url: str
    predisc_key: str | None
    # How well this copy names its cam, lower is better, for a source that finds one
    # cam in several places of differing authority. Compared only between copies that
    # both carry one; None has no say. See dedup.dedupe.
    name_rank: int | None = None


@dataclass(frozen=True)
class CatalogueEntry:
    """A cam in the built catalogue, as served in the playlist."""

    id: str
    title: str
    category: str
    source: str
    source_page_url: str
    target_url: str


def _canonical_url(url: str) -> str:
    s = urlsplit(url)
    host = s.hostname.lower() if s.hostname else ""
    path = s.path.rstrip("/") or "/"
    kept = [(k, v) for k, v in parse_qsl(s.query) if k.lower() not in _TRACKING]
    return urlunsplit(("https", host, path, urlencode(kept), ""))


def stable_id(c: Candidate) -> str:
    """Return the stable 16-hex id of a candidate's cam.

    The id derives from its source, canonical page URL and angle, not from the title or
    target.
    """
    basis = f"{c.source}|{_canonical_url(c.source_page_url)}|{c.angle_key or '0'}"
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


# Liveness drop reasons — why a discovered candidate did not make the catalogue.
# Here rather than in app.py or catalogue.py because both ends of the contract need
# them (app's liveness probe produces them, catalogue counts them) and models.py is
# the one module both already import. A reason may carry ":<detail>"; consumers bucket
# on the part before the colon.
NO_EXTRACTOR = "no-extractor"  # no registry rule matches — a gap to fill
RESOLVE_FAILED = "resolve-failed"  # an extractor ran and failed
DEAD_MANIFEST = "dead-manifest"  # resolved, but the HLS manifest is dead/not HLS
YT_OFFLINE = "yt-offline"  # the YouTube Data API says it is not live
UNREACHABLE = "unreachable"  # no answer from a fetch (`fetch.NO_ANSWER`) or the API


class UnansweredError(ValueError):
    """A resolver fetch got no answer, so it says nothing about the cam."""
