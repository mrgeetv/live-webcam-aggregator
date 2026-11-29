"""Environment configuration: a bad value warns and falls back to its default."""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from webcam_aggregator.categories import unknown_categories

_DEFAULT_SEARCH_QUERY = (
    "cam|webcam|live|beach|wildlife|aquarium|space|harbor|park|mountain|coast|city"
    "|traffic|nature|zoo -gameplay -playing -subscriber -donation -follower -facecam"
    " -reaction -chatting -gaming -fortnite -troll -asmr -twitch"
)

log = logging.getLogger("webcam-aggregator.config")
_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}

# Env vars that no longer do anything, and the one to use instead (None: gone).
_LEGACY_VARS: dict[str, str | None] = {
    "CATALOGUE_INTERVAL_HOURS": "SOURCE_INTERVAL_HOURS",
    "UPDATE_INTERVAL_HOURS": None,
    "EXCLUDED_CATEGORIES": "EXCLUDE_CATEGORIES",
    "MAX_VIDEOS_PER_CYCLE": None,
    "CONCURRENT_EXTRACTIONS": None,
}


@dataclass(frozen=True)
class Config:
    """Validated settings read from the environment by `load`."""

    youtube_api_key: str
    public_base_url: str
    search_query: str
    log_level: str
    exclude_categories: frozenset[str]
    proxy_youtube: bool
    max_parallel_sources: int
    youtube_bitrate_cap: bool = True
    # Per-source interval overrides in hours, by source name. Names are checked
    # against the real sources where they are known (app wiring), not here.
    source_interval_hours: dict[str, float] = field(default_factory=dict[str, float])
    # Per-source page-fetch budgets per refresh, checked the same way.
    source_budget: dict[str, int] = field(default_factory=dict[str, int])


def _int_env(env: dict[str, str], key: str, default: int, minimum: int) -> int:
    raw = env.get(key)
    # Blank means unset, not invalid: docker-compose passes `FOO=${FOO:-}` through as an
    # empty string when the var isn't in .env, and warning about that would be noise.
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        log.warning("invalid %s=%r — using default %d", key, raw, default)
        return default


def _csv_set(raw: str) -> frozenset[str]:
    # Comma-separated, stored casefolded so category matching is case-insensitive.
    return frozenset(p.strip().casefold() for p in raw.split(",") if p.strip())


def _per_source_env[T: (int, float)](
    env: dict[str, str], key: str, kind: type[T], unit: str
) -> dict[str, T]:
    """Parse `name=<unit>,…`; a bad entry warns and is skipped, the rest still apply."""
    out: dict[str, T] = {}
    for entry in env.get(key, "").split(","):
        if not entry.strip():
            continue
        name, sep, raw = (p.strip() for p in entry.partition("="))
        try:
            value = kind(raw)
        except ValueError:
            value = None
        if not (
            sep and name and value is not None and math.isfinite(value) and value > 0
        ):
            log.warning(
                "%s: ignoring %r — expected name=%s with %s > 0; that source keeps "
                "its default",
                key,
                entry.strip(),
                unit,
                unit,
            )
            continue
        out[name] = value
    return out


def _bool_env(env: dict[str, str], key: str, *, default: bool) -> bool:
    raw = env.get(key)
    # Blank means unset, not "false": same contract as _int_env — docker-compose passes
    # `FOO=${FOO:-}` through as an empty string when the var isn't in .env, and that
    # must take the DEFAULT, whatever the default is.
    if raw is None or not raw.strip():
        return default
    v = raw.strip().lower()
    if v in ("true", "1"):
        return True
    if v in ("false", "0"):
        return False
    log.warning(
        "invalid %s=%r — expected true/false; using default %s", key, raw, default
    )
    return default


def _warn_on_suspect_config(cfg: Config) -> None:
    if cfg.log_level not in _VALID_LOG_LEVELS:
        log.warning("unknown LOG_LEVEL=%r — falling back to INFO", cfg.log_level)
    host = urlsplit(cfg.public_base_url).hostname or ""
    if host in ("localhost", "127.0.0.1", "::1"):
        log.warning(
            "PUBLIC_BASE_URL is %s — fine for local use, but remote players won't "
            "reach the /stream URLs; set it to an address clients can actually reach",
            cfg.public_base_url,
        )
    unknown = unknown_categories(cfg.exclude_categories)
    if unknown:
        log.warning(
            "EXCLUDE_CATEGORIES: ignoring unknown categories %s (see the README list)",
            ", ".join(sorted(unknown)),
        )


def _warn_legacy_env(env: dict[str, str]) -> None:
    for old, new in _LEGACY_VARS.items():
        if not env.get(old, "").strip():
            continue
        if new:
            log.warning("%s is no longer used — did you mean %s?", old, new)
        else:
            log.warning("%s is no longer used (removed)", old)


def load(env: dict[str, str] | None = None) -> Config:
    """Read and validate the configuration from `env` (default `os.environ`).

    Raise `ValueError` if `YOUTUBE_API_KEY` is missing.
    """
    e = env if env is not None else dict(os.environ)
    key = e.get("YOUTUBE_API_KEY", "").strip()
    if not key:
        msg = "YOUTUBE_API_KEY is required"
        raise ValueError(msg)
    cfg = Config(
        youtube_api_key=key,
        public_base_url=e.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"),
        search_query=e.get("SEARCH_QUERY", "").strip() or _DEFAULT_SEARCH_QUERY,
        log_level=e.get("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        exclude_categories=_csv_set(e.get("EXCLUDE_CATEGORIES", "")),
        proxy_youtube=_bool_env(e, "PROXY_YOUTUBE", default=False),
        youtube_bitrate_cap=_bool_env(e, "YOUTUBE_BITRATE_CAP", default=True),
        max_parallel_sources=_int_env(e, "MAX_PARALLEL_SOURCES", 4, 1),
        source_interval_hours=_per_source_env(
            e, "SOURCE_INTERVAL_HOURS", float, "hours"
        ),
        source_budget=_per_source_env(e, "SOURCE_BUDGET", int, "pages"),
    )
    _warn_on_suspect_config(cfg)
    _warn_legacy_env(e)
    return cfg
