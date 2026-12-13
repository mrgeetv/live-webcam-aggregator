---
paths:
  - "src/webcam_aggregator/extractors/**"
  - "src/webcam_aggregator/registry.py"
  - "tests/extractors_*_test.py"
  - "tests/registry_test.py"
  - "tests/registry_build_test.py"
---

# Extractors: resolving a target to a playable URL

A site's own quirks are in `.claude/rules/sites/<site>.md`; read the one for the site
you are changing.

## Add an extractor

1. Implement the `Extractor` protocol (`extractors/base.py`):
   `resolve(target_url) -> Resolved(url, stream_type, ttl_seconds)`.
2. Add it to the `_extractor_set` factory in `app._build_resolvers` AND a predicate to
   `build_registry` (startup validation raises if a rule names an extractor not in the
   dict). The predicate matches the target's host with `hosts.on_host` (plus a path
   marker), never a substring; every other check of which site a URL is on goes through
   `on_host` too.
3. If the CDN's tokens are IP-bound, ALSO add its host to `_DIRECT_PLAYBACK_HOSTS`
   (passthrough) or `_PROXY_SEGMENT_HOSTS` (segment relay) in `serving.py`, or segments
   will 403.
4. If the page or CDN gates on `Referer`, add the host to `_REFERER_HOSTS` in
   `fetch.py`: a missing Referer can 403, or worse, serve a decoy 200.

## Two extractor sets from one factory

The factory builds TWO sets: the build-time one (its fetcher is paced and stats-wired,
because liveness re-fetches source sites en masse) and the serve-time one (unpaced: a
build-inflicted cooldown must never stall a player's `/stream` resolve, which holds a
`ResolveCache` per-entry lock). Both come from `_extractor_set`, so they can't drift.

## The extractor body

- **Error messages carry no URL and no per-cam id.** They feed the aggregated
  `resolve-failed` detail at INFO: a URL leaks paths and tokens, and a URL or id
  shatters one failure mode into per-cam buckets. Liveness already logs the URL at
  DEBUG, and `ytdlp.py` strips the video/channel id yt-dlp puts in every error.
- **`ttl_seconds` sits BELOW the upstream token's real lifetime.** `ResolveCache`
  serves the entry for ttl × 0.8, and `None` means ~8 min. A too-long TTL hands players
  a token that lapsed while nobody watched; short is cheap, since a re-resolve is one
  fetch on the unpaced serve path.
