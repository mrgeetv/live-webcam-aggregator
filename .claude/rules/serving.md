---
paths:
  - "src/webcam_aggregator/serving.py"
  - "src/webcam_aggregator/cache.py"
  - "src/webcam_aggregator/signing.py"
  - "src/webcam_aggregator/app.py"
  - "tests/serving_test.py"
  - "tests/cache_test.py"
  - "tests/handler_test.py"
---

# The serve phase: resolve on play, proxy the manifest

The playlist holds stable `/stream/<id>` URLs. On play, `ResolveCache` resolves the
upstream via the `Registry`→`Extractor`, and the HLS manifest is proxied: child
manifests are rewritten through `/stream/<id>/m?u=…&sig=…`.

## Manifest rewrite

- A ref in an `#EXT-X-` tag attribute takes the same rewrite as a ref on its own line.
  Left relative, a player resolves it against `/stream/<id>` and 404s (e.g. viewsurf's
  fMP4 `#EXT-X-MAP` init segment). Which attributes count is
  `serving._URI_ATTRIBUTES`, taken from the reference attributes RFC 8216bis defines,
  not just those named `URI`; the attribute list is parsed, not searched, so free text
  in a quoted `NAME` can't pose as one.
- Proxied **DVR** playlists are trimmed to the live edge (`truncate_to_live_edge`) so
  we never relay the multi-MB rewind buffer (the manifest fetcher uses
  `MANIFEST_MAX_BYTES`, not the 8 MB default). Keep that trim even though the pinned
  YouTube player clients usually answer with a short live-edge window: the window size
  is the client's choice and the url still says `playlist_type/DVR`, so it is not a
  guarantee. The trim also runs on every other proxied manifest, and hdontap's DVR
  edges serve ~10h windows (~6000 segments) whatever YouTube does. It carries the
  `#EXT-X-KEY` / `#EXT-X-MAP` in force at the cut onto the first kept segment, since
  either tag governs every segment after it.

## Where segments go

Segments go **direct to the CDN by default**, with two per-host exceptions, whose
tokens are IP-bound to the fetcher:

- `_DIRECT_PLAYBACK_HOSTS` (pixelcaster) get a **302 passthrough**, so the player
  fetches the whole chain itself.
- `_PROXY_SEGMENT_HOSTS` (balticlivecam, enhd.es, skylinewebcams, earthcam, wetmet,
  iol.pt/beachcam, hdontap, ozolio, webcamera.pl, explore's MediaMTX edges) get their
  **segments relayed** through `/stream/<id>/s?u=…&sig=…`.

That manifest/segment fetcher is ONE `Fetcher` shared by every viewer, so it is built
`keep_cookies=False`: a cookie jar there would carry one viewer's upstream session onto
every other fetch to that host (MediaMTX keys its HLS session on a cookie when it gets
one, so a second cam on the same edge would 401 the first). On this path upstream
session state travels in the URLs, which the rewrite carries per viewer.

**YouTube cams 302-redirect straight to googlevideo by default** (`PROXY_YOUTUBE`
off): lower latency and less buffering on shallow live windows, but playback stops when
the ~6h googlevideo token expires. `PROXY_YOUTUBE=true` proxies them like the rest
(survives expiry via re-resolve).

## Judge a manifest on its content

An expired token usually answers 200, not 404, with an EMPTY playlist: handed a lapsed
or bogus token, a CDN commonly returns a well-formed HLS document listing nothing
(skyline: `#EXTM3U` + `#EXT-X-ENDLIST`, zero segments, 109 bytes). Testing for the
`#EXTM3U` header reads that dead stream as live. Every gate (`app.make_liveness_check`,
`serving.serve_stream`, `serving.serve_child_manifest`) therefore judges on CONTENT via
`serving.is_playable_manifest`: a media playlist with `#EXTINF`, or a master playlist
with `#EXT-X-STREAM-INF`. Accepting either matters, since requiring segments alone
would reject every master playlist, which is what most CDN top-level URLs return.

A live master says nothing about its variants: a webcamera.pl master keeps answering
200 while its chunklist 404s, a baltic one while its track 500s, and viewsurf's
variants can answer a 15-byte `#EXT-X-ENDLIST`. So liveness also fetches the master's
first variant (where a player starts) and drops the cam on an unplayable 200 or a
404/410/500 (`app._VARIANT_GONE`, via `Fetcher.get_with_outcome`), and ONLY those. Any
other failure keeps the cam: a 401 there is usually our own probes evicting each
other's MediaMTX session (see `.claude/rules/sites/explore.md`), not a dead cam. Content-based
detection catches this class rather than one domain at a time (the rtsp.me stub is the
same failure shape).

`serve_stream` rejects any non-`#EXTM3U` body, so DASH-only cams are dropped, not
served broken.

## A cached resolve gone bad is resolved afresh, on every kind of cam

A token lapses, a host moves, or (YouTube) a cached URL goes dud well before its token
expires: its segments 403 while a fresh resolve of the same broadcast (same
`id/<vid>.N`, so not a reconnect) plays. How the server finds out depends on the path:

- **Proxied** (most non-YouTube cams): it fetches the manifest itself, so when
  `/stream`'s manifest fetch fails or is unplayable it resolves afresh once and tries
  again before refusing the player (`manifest failed, re-resolving` at INFO), unless
  the fresh resolve hands back the same URL. A child playlist that fails through `/m`
  marks the cached resolve (`ResolveCache.mark_failed`), so the player's next
  `/stream` gets a fresh one (`child playlist failed, re-resolving`).
- **Redirected** (an mp4, a `_DIRECT_PLAYBACK_HOSTS` session, YouTube by default): the
  player fetches the upstream itself and the server never sees it fail. So
  `ResolveCache.record_redirect` reads a player back for the same `/stream/<id>`
  between `RETRY_MIN_GAP` and `RETRY_WINDOW` after the last redirect as a retry, and
  serves it a fresh resolve (`player retry, re-resolving` at INFO). The gap floor skips
  the start-up double-open players such as TiviMate and IPTV Player do; requests
  inside it don't restart it, so a fast retry loop still counts. A request whose
  `Range` starts part way into the file is a player carrying on an mp4, never a retry:
  a fresh resolve could hand it a different clip at that offset. A feratel clip ending
  inside the window does read as a retry, which is harmless: the fresh resolve is the
  next clip.

Either way:

- An entry refreshed within `RETRY_MIN_AGE` stands, so a dead upstream (not a dead URL)
  costs one resolve a window.
- Each failure claims its re-resolve (`ResolveCache.claim_reresolve`, `take_failure`,
  `record_redirect`), so failures seen together claim one between them, and anyone
  arriving during the fresh resolve waits for it.
- Failures that keep coming, of any kind, double the age floor per resolve, up to
  `RETRY_MAX_AGE`, until the cam goes quiet for a window: then fresh URLs are failing
  too (a leash, yt-dlp blocked, a dead variant), and re-resolving at the floor rate
  would only hammer the upstream.
- A failed fresh resolve keeps the old URL, since the "retry" may be a second viewer of
  a working cam. The cost of a false retry (a second viewer, zapping back) is a
  resolve's wait on channel open for everyone opening that cam meanwhile.

What stays unseen: a proxied cam whose segments alone fail, since segments go straight
to the CDN by default, holds its cached resolve until its TTL (with
`PROXY_YOUTUBE=true`, a dud YouTube resolve is this case).

## Security on the serve path

- Proxied `/m` and `/s` URLs are HMAC-signed with their stream id (`signing.py`), so
  only server-emitted URLs are fetched, each under the cam it was issued for. The
  signing key is per-process.
- A relayed `/s` body is served on our origin, so it keeps the upstream's type only
  when no browser renders it as a page (audio, video, an HLS playlist, MP4, WebVTT).
  Anything else, HTML, SVG and any `+xml` included, goes as
  `application/octet-stream`, with `nosniff`, and its `Content-Range` only when well
  formed.
- Titles and categories are scraped text, so `render_playlist` neutralises line breaks
  and `"` before writing `#EXTINF`: a newline in a title would otherwise inject a
  playlist line.
- **Known residual** (mitigate by running behind your own network controls): the
  egress-proxy surface. The proxy will sign and fetch any *public* host that appears
  in an upstream manifest; the durable fix is a CDN-host allowlist on the rewritten
  `/m`/`/s` URLs.

Serve-path WARNING logging is in `.claude/rules/diagnostics.md`.
