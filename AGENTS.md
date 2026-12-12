# Project: Live Webcam Aggregator (multi-source)

> **Note**: CLAUDE.md is a symlink to this file. Edit AGENTS.md only.

## Development Context

@DEVELOPMENT.md

**Every change must leave the repo better than it found it.** Fix what you touch —
don't bolt new code onto known-bad old code, and don't leave a wart you noticed for
the next person. (Surfacing a genuinely separate fix for a decision is fine; silently
skipping it is not.)

## Architecture & Extension Points

The app is two phases, decoupled by the live catalogue (`app.LiveCatalogue`):

1. **Per-source refreshes** (`catalogue.Scheduler`): each source refreshes — discover,
   then liveness — on its own interval: `Source.interval_hours`, declared on the source
   class, unless `SOURCE_INTERVAL_HOURS` overrides it (`app._intervals_for`). One
   scheduler thread (`run_forever`) starts due sources, most overdue first, on a pool
   of `MAX_PARALLEL_SOURCES` workers, so total build concurrency stays ~cap ×
   `SCRAPE_WORKERS` no matter how many sources exist. A source is due once its interval
   has passed since its last refresh **finished**, and never runs two refreshes at
   once, so one that overruns its interval doesn't restart the moment it ends. A source
   that crashes is isolated (reuses its kept set, the rest proceed). Each
   `Source.discover()` yields `Candidate`s, every title passed once more through
   `base.decode_entities` as it leaves the source (see *Add a source*) →
   liveness filter (YouTube via the Data API batch; everything else via a
   **fetch-verified probe** — `make_liveness_check`
   actually fetches the HLS manifest (and a master playlist's first variant) and drops
   dead/404 and DASH cams; probed **once per distinct `target_url` across sources** —
   `catalogue.VerdictTable` is one process-wide table whose verdicts answer for
   `VERDICT_TTL_SECONDS` (~30 min, in memory only), so two sources carrying the
   identical URL inside that window share one probe and the verdict counts in each's
   stats. The key is `target_url`, NOT
   `predisc_key`: the merge identity is lossy (strips tokens, collapses feratel URL
   shapes), so sharing a verdict across it would apply one URL's result to a different
   one) → per-source
   empty-guard, run when the refresh ends (keeps its previous kept set if a source
   collapses ≥50%, needs 2 bad refreshes to accept) → **merge after every refresh**,
   over every source's latest kept set: `dedupe()`, the one place repeats merge,
   whether a stream is on several pages of one source or found by several sources:
   one stream is a shared `predisc_key`, or with none the identical `target_url`. No
   source drops a repeated stream itself (fetching one page once under several index
   URLs, or counting a page's repeated embed once when numbering its angles, is index
   parsing, not a merge). The merge is per field: a category we can map beats one we
   can't, a higher-ranked source's beats a lower one's; the longest title wins (which
   is why the decode runs first) unless both copies carry a `name_rank`, when the
   better-ranked copy gives the title and the base → category exclusion → YouTube cams
   get their category from the Data API; scraped titles get location appended
   (`with_location`) → `CatalogueEntry`s with a stable id, swapped into the
   `LiveCatalogue`. The id (the playlist's `tvg-id` and `/stream/<id>`) is a copy's
   `models.stable_id` (source, page, angle), and a merged cam keeps the one it was
   last served under for as long as any of its copies is still there, the merge
   winner's own id first (`dedup.assign_ids`, through the store's `cam_alias` map of
   each copy's id to its cam's, written after each merge and keeping a gone copy's
   alias for `ALIAS_KEEP_SECONDS`, so the id outlasts every copy being away at once):
   otherwise the id would follow whichever copy wins the merge, and change
   every time that source's copy came or went. The guard, the source's log line and the merge all run on the
   scheduler thread, one finished refresh at a time, so they need no lock. So does the
   commit after each refresh: the source's raw outcome, status, guard state, refresh
   times and whole kept set go to the store (below) in one transaction, and a refresh
   cut short by a restart is simply lost. At startup the scheduler loads every stored
   source and merges at once, before the HTTP server starts, so the playlist and the
   `/stream/<id>` URLs players hold survive a restart; only due sources refresh, a set
   older than `catalogue.STALE_INTERVALS` × its interval (the same bound /health calls
   `overdue`), or stamped in the future, is dropped and that source starts as new, and a restored `status` keeps a
   `still dead` run going without a fresh transition WARNING. On a true cold start the
   playlist serves from the first finished refresh and grows as the others land.
2. **On-demand serve** (`serving.py` + `app.py` handler): the playlist holds stable
   `/stream/<id>` URLs. On play, `ResolveCache` resolves the upstream via the
   `Registry`→`Extractor`, and the HLS manifest is proxied — child manifests rewritten
   through `/stream/<id>/m?u=…&sig=…`. A ref in an `#EXT-X-` tag attribute takes the
   same rewrite as a ref on its own line — left relative, a player resolves it against
   `/stream/<id>` and 404s (e.g. viewsurf's fMP4 `#EXT-X-MAP` init segment). Which
   attributes count is `serving._URI_ATTRIBUTES`, taken from the reference attributes
   RFC 8216bis defines, not just those named `URI`; the attribute list is parsed, not
   searched, so free text in a quoted `NAME` can't pose as one.
   Segments go **direct to the CDN by default**,
   with two per-host exceptions (their tokens are IP-bound to the fetcher):
   `_DIRECT_PLAYBACK_HOSTS` (pixelcaster) get a **302 passthrough** so the player
   fetches the whole chain itself; `_PROXY_SEGMENT_HOSTS` (balticlivecam, enhd.es,
   skylinewebcams, earthcam, wetmet, iol.pt/beachcam, hdontap, ozolio, webcamera.pl,
   explore's MediaMTX edges)
   get their **segments relayed** through `/stream/<id>/s?u=…&sig=…`.
   That manifest/segment fetcher is ONE `Fetcher` shared by every viewer, so it is
   built `keep_cookies=False`: a cookie jar there would carry one viewer's upstream
   session onto every other fetch to that host (MediaMTX keys its HLS session on a
   cookie when it gets one, so a second cam on the same edge would 401 the first). On this
   path upstream session state must travel in the URLs, which the rewrite carries per viewer.
   **YouTube cams 302-redirect straight to googlevideo by default** (`PROXY_YOUTUBE`
   off): lower latency / less buffering on shallow live windows, but playback stops
   when the ~6h googlevideo token expires. `PROXY_YOUTUBE=true` proxies them like the
   rest (survives expiry via re-resolve), and proxied **DVR** playlists are trimmed to
   the live edge (`truncate_to_live_edge`) so we never relay the multi-MB rewind
   buffer (the manifest fetcher uses `MANIFEST_MAX_BYTES`, not the 8 MB default).
   Keep that trim even though the pinned player clients (below) usually answer with a
   short live-edge window rather than the full rewind buffer — the window size is the
   client's choice and the url still says `playlist_type/DVR`, so it is not a guarantee.
   The trim also runs on every other proxied manifest, and hdontap's DVR edges serve
   ~10h windows (~6000 segments) whatever YouTube does. It carries the `#EXT-X-KEY` /
   `#EXT-X-MAP` in force at the cut onto the first kept segment, since either tag
   governs every segment after it.
   **A cached resolve gone bad is resolved afresh, on every kind of cam.** A token
   lapses, a host moves, or (YouTube) a cached URL goes dud well before its token
   expires: its segments 403 while a fresh resolve of the same broadcast (same
   `id/<vid>.N`, so not a reconnect) plays. How the server finds out depends on the path:
   - **Proxied** (most non-YouTube cams): it fetches the manifest itself, so when
     `/stream`'s manifest fetch fails or is unplayable it resolves afresh once and
     tries again before refusing the player (`manifest failed, re-resolving` at INFO),
     unless the fresh resolve hands back the same URL. A child playlist that fails
     through `/m` marks the cached resolve (`ResolveCache.mark_failed`), so the
     player's next `/stream` gets a fresh one (`child playlist failed, re-resolving`).
   - **Redirected** (an mp4, a `_DIRECT_PLAYBACK_HOSTS` session, YouTube by default):
     the player fetches the upstream itself and the server never sees it fail. So
     `ResolveCache.record_redirect` reads a player back for the same `/stream/<id>`
     between `RETRY_MIN_GAP` and `RETRY_WINDOW` after the last redirect as a retry,
     and serves it a fresh resolve (`player retry, re-resolving` at INFO). The gap
     floor skips the start-up double-open players such as TiviMate and IPTV Player
     do; requests inside it don't restart it, so a fast retry loop still counts. A
     request whose `Range` starts part way into the file is a player carrying on an
     mp4, never a retry: a fresh resolve could hand it a different clip at that
     offset. A feratel clip ending inside the window does read as a retry, which is
     harmless: the fresh resolve is the next clip.

   Either way an entry refreshed within `RETRY_MIN_AGE` stands, so a dead upstream
   (not a dead URL) costs one resolve a window. Each failure claims its re-resolve
   (`ResolveCache.claim_reresolve`, `take_failure`, `record_redirect`), so failures
   seen together claim one between them, and anyone arriving during the fresh
   resolve waits for it. Failures that keep coming, of any kind, double the age
   floor per resolve, up to `RETRY_MAX_AGE`, until the cam goes quiet for a
   window: then fresh URLs are failing too (a leash, yt-dlp blocked, a dead
   variant), and re-resolving at the floor rate would only hammer the upstream. A failed fresh resolve keeps the old URL, since the "retry"
   may be a second viewer of a working cam. The cost of a false retry (a second
   viewer, zapping back) is a resolve's wait on channel open for everyone opening
   that cam meanwhile. What stays unseen: a proxied cam whose segments alone fail,
   since segments go straight to the CDN by default, holds its cached resolve until
   its TTL (with `PROXY_YOUTUBE=true`, a dud YouTube resolve is this case).

**`build_app()` in `app.py` is the wiring seam**, with its parts in the helpers beside it
(`_build_resolvers`, `_build_sources`). To extend:

- **Candidates are normalised at the extraction seam** (`extract_candidates`): a
  site-relative embed is resolved against its page (worldcams' `streams[]` array mixes
  absolute iframes with paths), and a still-image target is dropped outright — a JPEG
  "cam" can never be a stream, and counting it as `no-extractor` buries the hosts that
  genuinely need one. `_NEVER_A_STREAM_HOSTS` drops the same class of noise for
  analytics/consent iframes (googletagmanager) and the Waze traffic map that sit beside
  a page's real player, and a non-http(s) target (a consent placeholder's `about:blank`)
  goes the same way. That denylist is ONLY for hosts serving no video at all — an
  embed we simply can't play yet (ivideon, rtsp.me, angelcam) stays a `no-extractor`
  drop on purpose, so the report keeps listing real gaps rather than hiding them. The
  ladder's last-resort iframe fallback takes the page's first iframe that survives these
  checks (its `src` entity-decoded, as an HTML attribute), never simply its first
  iframe: CMS pages open `<body>` with GTM's `<noscript>` frame, and reading that one
  hides the player below it. A feratel embed, whatever its shape (`webtvfc.`,
  `//webtv.`, `design=`/`lg=` params), becomes the feratel source's own
  `webtv.feratel.com/webtv/?cam=<id>` (`base._canonical_target`, in the ladder and in
  every base scraper's page step, so camscape's JSON-built ones too), so every
  source's copy of a cam shares one liveness verdict.
- **Add a source** — implement the `Source` protocol (`sources/base.py`): a `name`,
  an `interval_hours` (6 unless the site's cost or churn says otherwise: hourly for a
  single-call feed, daily for a crawl of thousands of pages), and
  `discover() -> Iterable[Candidate]`. HTML scrapers subclass `HtmlScraperSource`
  (`sources/base.py`) and implement three hooks — `_page_urls()` (the cam detail-page
  URLs), `_page_meta(html, url)` (per-page `(category, ctx)`), and `_title_for(cand,
  url, category, ctx)` — the base owns the concurrent crawl + the extraction ladder.
  Override `_candidates(html, url)` too when a site's embeds aren't in the standard
  ladder (e.g. Skyline's Clappr token / a `videoId` JS var → a page or watch URL), or
  when the stream takes a second hop: a player page (camsecure) or a stream API
  (whatsupcams) is fetched inside `_candidates`. Override `_listed(cam)` when the
  index, not the page, gives a cam's category, name or place (skyline, cxtvlive,
  webcamera.pl): those hooks then say only what the page says. Each base worker runs one page's
  whole step (fetch, `_page_meta`, `_candidates`, titles), so a second hop is as
  concurrent as the first and the stream carries cams, not page bodies; the hooks
  therefore run on worker threads and must not mutate the source (per-refresh state is
  built in `_page_urls`). A stream on several pages is yielded once per page, and
  `dedupe()` merges the copies by the same rule it applies across sources; the base
  never drops them itself. **The page cache comes free from the base**
  (`sources/page_cache.py`): the index is read every refresh (windy's grid scan, too
  costly for that, is stored through `PageCache.listing`/`save_listing` and read again
  only when due), but a page is fetched
  only when it has no record (new, evicted, or listed with a `<lastmod>` newer than
  its record: return a `{url: lastmod}` dict from `_page_urls`, via
  `base.sitemap_lastmods`, when the index carries one) or its record is due (after a
  random 50-100% of the class's `max_age_days`), up to the class's `budget` (None =
  uncapped; `SOURCE_BUDGET` overrides it). Selection takes failed pages first, then
  those with no record, then the due and evicted, oldest record first. A record is
  what the PAGE said, its titled cams, never its body or a token: anything the index
  says (skyline's category, cxtvlive's geo) goes on in the `_listed` hook, which the
  base runs on every cam it yields, fetched or reused, so it is never frozen into a
  record. A change to what pages yield bumps the source's `record_version` (or the
  base's `RECORD_VERSION`): records from another version are due at once, serving until
  re-fetched, and a hook in `.claude/settings.json` reminds whoever edits a source. A
  page step's verdict is every fetch it made, noted per thread by
  `page_cache.StepFetch`, so a hop that fails counts against its page (a hop's 404/410
  is an answer, not a failure): a hook's fetches must stay on the step's thread. A
  failed fetch keeps the old record and is retried first; three in a row wait like a
  fresh record (a page with no record yet, a day). A 404/410 writes an empty record.
  An empty 200 is believed only while the site still shows cams, judged on telling
  answers (a page with cams, or one that had cams going empty for the first time): the
  refresh's own when it has 5, else the latest 5 across refreshes, else the last
  verdict. A page that had cams must answer empty twice;
  otherwise it counts as a failure and WARNs as a soft block, so a challenge page can't
  blank the records, a first crawl's included. Liveness acts on REUSED records only (a
  freshly fetched one stands: fetching it again finds the same targets): a
  `dead-manifest` or `resolve-failed` cam evicts its record (due at once, its cams
  kept until the re-fetch), unless 80% of the reused cams fail across at least 5 pages
  (a probe-side outage, WARNed); a page whose cams are
  all `yt-offline` is due within a day, since it may now embed a new broadcast. Only a
  real answer evicts: a fetch that got none (`fetch.NO_ANSWER`) is `unreachable`.
  Early stop counts the page's own fetch over the crawl's last 20, so a refresh after
  a blocked one judges the site on what it answers now; a WARNING on 5 refusals in a
  row counts across refreshes, since a small site never fetches 20. An index with any failed fetch adds pages but drops none,
  and one under half its last size drops nothing until it stays that small a second
  refresh. A failed store read crawls as if there were no records and writes none.
  Sources off the base stay uncached: the API-fed ones (explore,
  earthcam, shareju, livespotting, youtube-api) and
  wildlife-trusts, which names a cam by comparing several pages. Any other fetch map whose results are page bodies (a
  source's own `discover()`, or an index crawl in `_page_urls`) goes through
  `fetch.thread_imap` (an ordered stream with a bounded buffer), not `thread_map`,
  which holds every result until the last call finishes — a whole sitemap's pages at
  once, stacked across the sources building together. Maps with
  small results stay on `thread_map` (the docstrings say why).
  Add the instance to `active_sources` in `app._build_sources`, built with
  `_source_fetcher(name)` (and, on the base, `pages=_pages(name)`: a startup check
  raises if a scraper has no page records) — `impersonate=True` when the site's Cloudflare gate 403s
  `requests` on its TLS/HTTP2 fingerprint (see the security model). Set `Candidate.predisc_key` so
  dedup can merge it (`yt:<id>` for YouTube, `hls:<normalised>` for direct m3u8, the
  site's own cam id where its URLs vary — `feratel:`, `viewsurf:`, `hdontap:`, in
  `base.predisc_key` — and `None` = merged only with an identical `target_url`). A
  site's key comes only from a URL on that site (`on_host`), never from a URL that
  merely mentions or wraps one, and a YouTube key is the video the URL plays (its path,
  or `v=` on `/watch`): otherwise one URL could merge into another cam and take its
  place.
  A source that finds one cam in several places of differing authority sets
  `Candidate.name_rank` on each copy rather than merging them itself. A source never
  puts a token it fetched into `target_url`: a target outlives the refresh that found
  it, so a baked-in token lapses while the catalogue still holds the cam. A CDN that
  needs one gets an extractor that mints it at resolve time (beachcam's). Text a source
  reads out of a page (a title, a name, a category) goes through `base.decode_entities`
  as it is read, before any suffix
  strip or geo check compares it (`&#8211;` is not `–`, and `St. John&#39;s` misses
  its own geo and repeats it); each refresh runs every title through it again, for text
  a source passed straight through (Data API snippets, JSON feeds). It decodes only
  numeric references and exact `name;` entities, so a second pass leaves clean text
  like `Hot&notcold` alone (`html.unescape` stays for URLs read out of attributes).
  It also turns a lone surrogate (a JSON feed's `\ud800` escape) into U+FFFD, which
  neither the playlist's UTF-8 nor SQLite can encode.
  Add the site to the README *Sources* table and the module to DEVELOPMENT's
  project-structure tree in the same change.
- **Add an extractor** — implement the `Extractor` protocol (`extractors/base.py`):
  `resolve(target_url) -> Resolved(url, stream_type, ttl_seconds)`. Add it to the
  `_extractor_set` factory in `app._build_resolvers` AND a predicate to `build_registry`
  (startup validation raises if a rule names an extractor not in the dict) that matches
  the target's host with `hosts.on_host` (plus a path marker), never a substring. Every
  other check of which site a URL is on goes through `on_host` too. The one
  factory builds TWO sets: the build-time one (its fetcher is paced + stats-wired,
  because liveness re-fetches source sites en masse) and the serve-time one (unpaced
  — a build-inflicted cooldown must never stall a player's `/stream` resolve, which
  holds a `ResolveCache` per-entry lock). Never hand-maintain the sets separately.
  If the CDN's tokens are IP-bound, ALSO add its host to `_DIRECT_PLAYBACK_HOSTS`
  (passthrough) or `_PROXY_SEGMENT_HOSTS` (segment relay) in `serving.py`, or
  segments will 403. Three rules for the extractor body: raised error messages
  carry NO URL and no per-cam id (they feed the aggregated `resolve-failed` detail
  at INFO — a URL leaks paths/tokens, and a URL or id shatters one failure mode into
  per-cam buckets; liveness already logs the URL at DEBUG, and `ytdlp.py` strips the
  video/channel id yt-dlp puts in every error); `ttl_seconds` must sit
  BELOW the upstream token's real lifetime (`ResolveCache` serves the entry for
  ttl × 0.8, and `None` means ~8 min — a too-long TTL hands players a token that
  lapsed while nobody watched; short is cheap, a re-resolve is one fetch on the
  unpaced serve path); and if the page or CDN gates on `Referer`, add the host to
  `_REFERER_HOSTS` in `fetch.py` (a missing Referer can 403 — or worse, serve a
  decoy 200).
- **Category mapping** lives in `categories.py` (`_MAP`); YouTube categories come
  from the Data API (`videos.list` categoryId) and pass through, everything else
  maps to the unified taxonomy. `map_category` splits the two miss cases: a source
  that gave **no** category → "Other"; a source that gave one we **don't recognise** →
  **"Unmapped Category"** (a distinct group, visible in the player) + a once-per-process
  `WARNING` naming the raw value, so a missing mapping surfaces instead of hiding in
  "Other". Sources that pre-map slugs (`camscape`, `skyline`) pass an unknown slug
  through raw so it reaches that path, and **crawl their category index first** —
  camscape's `/showing/`, skyline's `/en/categories.html` — logging slugs absent from
  their slug map (worldcams/cxtvlive have no clean index, so they surface unmapped
  categories per-stream via `map_category`). A cam that still lands in **"Other"** (the
  source gave no category) gets a last-resort **title fallback** (`category_from_title`,
  applied in `catalogue._to_entry` **only** when the mapped category is "Other" — never
  over a real or "Unmapped" one): ordered keyword rules over the cam **name** (the part
  before the `with_location` " — geo" suffix, so a region in the geo can't false-trigger),
  first match wins (a species/"harbour" beats a generic "street"/"city"); failing that, a
  name carrying a `City, Region, Country`-style geo is a place view → **"Travel & Events"**.
  Keep `_TITLE_RULES` GENERAL (real category words, not one-off cam names) — an import-time
  guard raises if a rule names a category outside `ALL_CATEGORIES`. **Extending
  `_TITLE_RULES` is a first-class option, not a last resort**: when a source's own
  category straddles two of ours (tomarigi's 河川・道路 is half river gauges, half road
  junctions, plus a long tail of neither), leave it uncategorised and let the fallback
  decide per-cam — one blanket mapping would be wrong for a quarter of that source. The
  rules are NOT English-only (whole sources are Japanese), and non-Latin keywords have
  three requirements: **no `\b`** around them (Japanese is unspaced, so `\b国道\b` cannot
  match 国道17号 — the digit after 道 is a word char, so each rule alternates a
  boundary-free group beside its English `\b(...)\b` one); prefer **multi-character
  tokens**, because a lone kanji is usually also a place name (港 sits inside 空港 and
  港区); and where a lone kanji is unavoidable (川/湖/滝 — water cams are named for
  their river, lake or fall), guard it by **what follows** (旭川市/湖西市/滝沢市 run
  on into more name, a watercourse does not). `EXCLUDE_CATEGORIES` (config) post-filters the built catalogue
  by mapped category, across all sources. The full excludable set is
  `categories.ALL_CATEGORIES` — a test guards the README list matches.
- **Diagnostics come free** — failures aggregate at two seams, so a new source or
  extractor is diagnosable without extra work. Each source gets its **own `Fetcher`
  carrying its own `FetchStats`** (wired in `app._build_sources`' `_source_fetcher`; the keys must
  match `Source.name` and a startup check raises if they don't), and `catalogue`
  reports that source's fetch outcome on its own `kept / discovered` line. Per-source,
  NOT global: a fully blocked source makes very few requests (skyline: a dozen), so a global
  "top N failing hosts" view ranks it below healthy sources' routine dead-cam probes —
  the worse the outage, the better it hides. The second seam is the liveness probe,
  which returns a **reason** (`models.NO_EXTRACTOR` / `RESOLVE_FAILED` /
  `DEAD_MANIFEST` / `UNREACHABLE` / `YT_OFFLINE`, optionally `":<detail>"`) that `filter_source`
  counts. Log **hostnames** in aggregates; full URLs only via `serving.loggable()`,
  which keeps the query string at DEBUG only. At INFO it trims through
  `logging_redaction.trim_url`: the params that name a cam stay, on the site they
  name it on (`_ID_PARAMS` — YouTube's `v=`, feratel's `cam=`), and googlevideo's
  path, which carries our egress IP and the signature, is cut to route, video id and
  format (`itag/<n>`).
  The `resolve-failed:<detail>` strings have every URL they quote trimmed the same
  way, query and all (`trim_urls(..., keep_ids=False)`), before they reach the INFO
  aggregate, since an extractor error often quotes its target URL, token and all —
  and the shared resolver error messages (`app._resolver_get` / `_baltic_post`) carry the fetch
  outcome label but deliberately NO URL, so one failure mode aggregates as one detail
  bucket instead of thousands of URL-prefix ones. A third seam covers what
  the per-source stats can't see: the cross-source liveness fetchers (resolver +
  probe) carry their own named `FetchStats`, and the pacer counts per-host
  penalties/backoff — both drained on an hourly timer (`app._report_last_hour`) into
  one `last hour:` INFO line each, since no single build spans every source any more. The fourth
  seam is the serve path: every request it refuses or relays as an upstream error
  logs a WARNING naming the entry id, the `loggable()` target or upstream, and why —
  the resolve error (`logging_redaction.describe_error`, kept on the negative cache
  entry so each request it answers carries it: `ResolveCache.get` returns a
  `Lookup`), the fetch outcome label, the upstream segment status, or a bad
  signature (the signing key is per-process, so a restart produces a burst of them).
  A failed retry re-resolve, which still serves the cached URL, logs its error the
  same way. These lines fire per player request, and a failing cam repeats itself
  every few seconds per viewer, so `serving.RepeatLimiter` admits each (line, stream,
  reason) once a minute and the next one to log counts the repeats since. The id in
  `/m` and `/s` comes from the request path, checked only by the signature (which
  covers the id and the upstream URL together, so one cam's URL can't act on
  another), so a line echoes it only in the shape we issue, and the lines a
  client can trigger without a valid URL (bad signature, unknown id) share one key
  across all ids: made-up ids can't flood the log or grow the limiter. All of this
  detail is LOG-ONLY: `/health` stays a compact WHAT summary (per-source
  `kept`/`discovered`/`crashed`/`status` plus `last_refresh_at`/`last_refresh_seconds`/
  `interval_hours`, built by `app.source_status_for`; `overdue` = last refresh
  finished over 2× its interval ago, unhealthy like `dead`) plus the store's `store`
  (see *The store* below).
- **Add a config/env var** — parse it in `config.py` via the `_*_env` helpers, and
  ALWAYS validate: a bad/unparseable value must log a `WARNING` at startup and fall
  back to the default, never crash or silently misbehave (e.g. `_int_env` warns on a
  bad int, `_bool_env` on a non-`true`/`false`; `_warn_on_suspect_config` flags
  dubious-but-valid values). Document every new var in README + DEVELOPMENT +
  `.env.example`.

**Hard-won lessons (don't relearn these):**

- **Anything that changes the egress IP (a VPN, a new host, a proxy) can get a scraper
  blocked** (and kills the Data API's pooled connection: see the wedged-connection
  lesson below), and the block does not look like an error. Two properties make it easy to
  miss, which is why the per-source fetch/liveness aggregation above exists: a **total
  block produces very few requests** (a source that can't read its index never reaches
  its cam pages — skyline manages a dozen fetches), so anything ranking failures globally
  buries the worst outages; and a block **can return HTTP 200** (a challenge or consent
  page), so "0 failed" is not the same as "nothing wrong" — fetched-ok-but-extracted-
  nothing needs its own warning. A gradual decline rather than a cliff points at
  progressive challenge/rate-limiting rather than a hard IP ban. A hard ban can also
  answer nothing at all (camscape drops the connection): every fetch times out, which
  the source line flags as `no connection`, and only a fetch from another network
  tells it from an outage.
- **A Cloudflare `Just a moment...` 403 is not proof the page needs JavaScript.** It is
  also what a TLS/HTTP2 **fingerprint** gate serves to `requests`, whatever the headers.
  Before writing a source off, A/B the same URL from the same egress through curl_cffi
  (`impersonate="chrome"`): a 200 means a fingerprint gate, and `impersonate=True` on that
  source's Fetcher fixes it. A 403 through every profile means an interactive
  (Turnstile) challenge, which no client-side change gets past.
  A bot rule can also 403 one header: from a VPN egress, beachcam's CloudFront 403ed
  every plain-transport request offering `zstd`, whatever the User-Agent and with or
  without `br`, and answered 200 without it (while curl_cffi offering `zstd` got 200,
  so its TLS fingerprint likely counts too). requests offers `zstd` by default
  wherever Python can decode it, so the plain `Fetcher` pins `Accept-Encoding: gzip,
  deflate`. When a host 403s the `Fetcher`, A/B its headers one at a time from the same
  egress: the rule can depend on the egress and change over time.
- **A refresh can rate-limit itself off its own source.** A source's whole worker
  pool aims at ONE host, and the liveness phase then re-fetches the same site through
  the resolver at zero delay — the site sheds load (429/503) and every shed response
  is a cam silently missing from the playlist, with the resolver phase (not the polite
  scrape) as the bigger offender. Every build-side `Fetcher` therefore shares a
  reactive `fetch.HostPacer`: idle until a host sheds (a 429/503, or a connect that
  fails: dropped or refused, which is how feratel's player host blocks an IP; not a
  read timeout, a reset, TLS or a lookup, and not a failed connect once the host has
  answered since the last one, since a host failing some connects still serves the
  rest and slowing down never cures that),
  then per-host spacing plus a growing cooldown that gates the RETRY past the shedding
  window (that recovery is the whole mechanism — a retry that fires straight back into
  the burst just loses the cam twice), escalating to a fail-fast breaker (`host-backoff` outcome — on the SOURCE's
  log line for the scrape phase, on the cross-source `liveness` line for the
  resolver/probe phase) so a hard-blocked host costs minutes, not an unbounded
  build. Three scope rules that must survive refactors: serve-time fetchers stay
  UNPACED (a build-inflicted cooldown must not stall playback — hence the
  build/serve extractor-set split); `get_segment` is never
  paced; and yt-dlp/googleapiclient traffic doesn't pass through `Fetcher`, so the
  pacer doesn't cover it. A connect has its own short timeout (`fetch.CONNECT_TIMEOUT`)
  inside the read timeout, so a host dropping connects costs seconds a request, not
  the whole timeout, before the breaker opens. The resolver and probe fetchers serve
  every running refresh at once, so their connection pools are sized to
  `MAX_PARALLEL_SOURCES` × `SCRAPE_WORKERS`. Because a fetch that recovers on its gated
  retry records `ok`, the `pacing` penalty counters — not `http-503` counts — are the
  honest measure of how hard a host is shedding. The pacer holds nothing while a thread waits
  (sleep-only), which is why it may safely span the nested build pools.
- **An expired token usually answers 200, not 404 — with an EMPTY playlist.** Handed a
  lapsed or bogus token, a CDN commonly returns a well-formed HLS document listing
  nothing (skyline: `#EXTM3U` + `#EXT-X-ENDLIST`, zero segments, 109 bytes). Testing for
  the `#EXTM3U` header therefore reads a dead stream as live — the cam ships in the
  playlist and the player gets something it can never start. Every gate
  (`app.make_liveness_check`, `serving.serve_stream`, `serving.serve_child_manifest`)
  judges on CONTENT via `serving.is_playable_manifest`: a media playlist with
  `#EXTINF`, or a master playlist with `#EXT-X-STREAM-INF`. Accepting either matters —
  requiring segments alone would reject every master playlist, which is what most CDN
  top-level URLs return. But a live master says nothing about its variants: a
  webcamera.pl master keeps answering 200 while its chunklist 404s, a baltic one while
  its track 500s, and viewsurf's variants can answer a 15-byte `#EXT-X-ENDLIST`. So
  liveness also fetches the master's first variant (where a player starts) and drops
  the cam on an unplayable 200 or a 404/410/500 (`app._VARIANT_GONE`, via
  `Fetcher.get_with_outcome`) — and ONLY those. Any other failure keeps the cam: a 401
  there is usually our own probes evicting each other's MediaMTX session (see
  explore.org below), not a dead cam. This is
  the same failure shape as the rtsp.me stub that is dodged by skipping that host by
  URL; content-based detection catches the class rather than one domain at a time.
- **A regex over a fetched body must stay linear.** `re` holds the GIL for the whole
  match, so one page that sends a pattern into quadratic backtracking stalls the entire
  process, `/stream` playback included. The shapes that bite, and their fixes:
  - a span that can run past the next start before a required suffix
    (`https?://[^"\s]+\.m3u8`): match the whole run, then test it for the suffix
    (`base._URL_RUN`);
  - a tag's attribute class: exclude `<` as well as `>`; and a match keyed on an
    attribute (`rel="bookmark"`) finds it with a lazy lookahead inside the tag, then
    skips the tag possessively (`<(?=[^<>]*?rel="bookmark")[^<>]*+>`), since with
    `[^<>]*KEY[^<>]*` every repeat of the key in one unclosed tag rescans the rest;
  - an element body (`<title>(.*?)</title>`): stop it at the next opening or closing
    tag of that element (`(?:[^<]|<(?!/?script))*+`);
  - any repeat of more than one character at a time (a group, an alternation): make
    it possessive (`*+`), since a plain one keeps backtracking state per iteration
    and a big page runs out of memory, however fast the scan;
  - `.*$` without `re.M`: a trailing newline fails `$` from every start, so each
    rescans its line (`re.M`, or `re.S` on a URL);
  - a leading `\s*` before a suffix: `(?<!\s)`, so only a run's first space starts a
    match;
  - two adjacent quantifiers over the same characters (`\s*\.?\s*`, a lazy capture
    before `\s*`, a span either side of a keyword): keep one, test the keyword in a
    lookahead, `.strip()` the capture;
  - an alternation where one character fits two branches (`\\.|.`): exponential, so
    make the branches disjoint.

  `tests/regex_linearity_test.py` collects every regex in the package and times it on
  generated hostile inputs (and measures memory for a repeat that keeps state per
  iteration), so a new pattern is checked without anyone writing a test for it. It
  also fails if a regex is built inside a function, where the collector can't see it.
  It is a heuristic, not a proof: a shape its inputs don't produce gets through.
- **A wedged googleapiclient connection survives retries.** httplib2's `Http.request`
  evicts a pooled connection **only** on `socket.timeout` — a `BrokenPipeError` leaves
  the dead socket in `self.connections`, so every later call reuses it and fails
  instantly with no round trip, for the life of the client. `num_retries` on `.execute()`
  does NOT fix this: googleapiclient retries via `http.request()`, which pulls the same
  wedged connection back out of that dict. The Http object has to be **replaced** —
  hence `YoutubeApiSource` taking a client **factory** and calling `_drop_client()` on
  any failure (`build()` with `static_discovery=True` costs ~5 ms and no network). An
  idle pooled connection also dies whenever the egress changes (a VPN connecting) or a
  NAT forgets it, so the first call after one fails even on a client rebuilt since the
  last failure: a call that fails on the connection (an `OSError`) is retried once on
  the fresh client (`YoutubeApiSource._execute`), and an API error never is, since it
  reached YouTube and a retry only spends quota. A live check that still fails (or a
  day's quota gone) maps each video to None, never reads it as off air: a
  `yt-offline` verdict would make every such page record due within a day (all of
  tomarigi's) and drop the YouTube cams of a mixed source silently, below its
  empty-guard. The scheduler then serves the source's own last copies of those cams
  for one refresh (`catalogue._carry_unasked`; a cam it didn't hold before drops as
  `unreachable`), the risk of a broadcast ending meanwhile being the one every
  interval carries. Like the guard's, the carry is served but not counted: the log
  line, `status` and /health count what the refresh verified, so a failed check
  shows at once. A second failed check in a row drops them from the kept set too, so
  the guard can't serve them a third interval, and a crash between two failed checks
  doesn't reset the count. The count lives in memory, so a restart allows one more
  carry. A memory of answers
  across sources can't do this job: a source's checks are always more than its
  interval apart, since the next refresh starts an interval after the last one
  finished. Without a client no video is asked about. Note
  `videos.list` (1 unit) can succeed while `search.list` (100 units) fails, so "one
  YouTube call works" doesn't rule out quota.
- **Every env var the docs promise must be in `docker-compose.yml`'s `environment:`
  list**, or setting it in `.env` does nothing and silently falls back to the built-in
  default — `SEARCH_QUERY` and `EXCLUDE_CATEGORIES` were missing for months. Compose
  forwards `${VAR:-}` as an empty string when a var is absent, so `config._int_env`,
  `_bool_env` and `fetch.resolve_scrape_workers` all treat **blank as unset**, not as an
  invalid value to warn about. The one deliberate exception is `DATA_DIR`: compose reads
  it for the `/data` bind mount and the app never sees it (the DB path is hard-coded),
  so it stays out of `environment:`.

- Route ipcamlive **`player/player.php` URLs and bare `www.ipcamlive.com/<alias>` share
  pages** to the resolver; direct `s*.ipcamlive.com/.../stream.m3u8` (the majority) must
  fall through to `DirectHls`, so the alias predicate is anchored to the apex/www host.
  A share page carries neither `address`/`streamid` nor a link to the player (it builds
  the player client-side), so the resolver rewrites it to
  `g0.ipcamlive.com/player/player.php?alias=<alias>` rather than scraping it.
- Baltic's admin-ajax POST needs `Referer` = the **site origin** (`origin_of`), not
  the ajax URL — wrong Referer 403s silently.
- YouTube extraction needs the deno/yt-dlp-ejs stack (the n-challenge); the Dockerfile
  patches deno's ELF interpreter so it runs on the hardened Alpine runtime — leave it.
  When the solver can't handle a new YouTube player, yt-dlp drops every format whose
  n it couldn't solve, and **every** YouTube resolve fails `No video formats found!`:
  a 502 on play for every YouTube cam. The build barely shows it — YouTube liveness
  is the Data API, so those cams all ship; only airportwebcams, whose channel `/live`
  candidates are resolved at liveness, collapses. `yt-dlp -v` names the cause
  (`n challenge solving failed`), and the fix is a yt-dlp / yt-dlp-ejs bump
  (`.github/dependabot.yml` proposes those outside its cooldown). A client
  that skips the challenge (Android ones such as `android_vr`) still resolves, but
  that is no fix until it has passed the leash check below.
- Liveness is a **build-time** probe (the playlist must not list dead cams); the
  serve-time resolve is separate and fresh (tokens expire). Don't merge them.
- yt-dlp is forced to an **HLS** format (`-f b[protocol*=m3u8]`) — some live streams
  default to DASH (`.mpd`) which the HLS proxy can't serve; `serve_stream` rejects
  any non-`#EXTM3U` body (so DASH-only cams are dropped, not served broken). The
  player gets that ONE format with no ladder to step down, so `YOUTUBE_BITRATE_CAP`
  (on by default) first tries the best HLS at or under ~4.7 Mbps (`[tbr<=?4700]`). It is a
  bitrate cap, not an fps one: YouTube declares two ladders, and the lighter one's
  1080p30 (~4.6 Mbps) passes while a 1080p60 (~5.5 Mbps and up, which stuttered on a
  slower line) and the heavier ladder's 1080p30 (~5.4 Mbps) step down a level. A cam
  with nothing under the cap takes its best as before, and the cap covers every cam
  this extractor serves (twitch, dailymotion too). Each serve-time YouTube resolve
  logs `resolved <id> -> <trimmed url>` at INFO, whose `itag/<n>` says which format a
  player got; other resolves log it at DEBUG, since skyline's and others' short TTLs
  re-resolve every minute while a cam is watched.
- yt-dlp is also pinned to **muxed-capable player clients** (`--extractor-args
  youtube:player_client=mweb,web_embedded`). We hand the player ONE url, so the
  resolve needs YouTube's muxed live ladder (itags 91-96); a client serving
  video-only + audio-only formats fails every resolve with "Requested format is not
  available". The arg is namespaced to `youtube:` (`_configuration_arg` keys by
  extractor), so the twitch resolves sharing this extractor are untouched. A resolve
  returning **two** urls means a split format slipped through — raise, never pick a
  line, or the cam ships audio-only looking perfectly healthy. The pin exists to buy
  a muxed format, not because those clients are special: revisit it whenever yt-dlp
  changes its default clients.
- **A player client YouTube has leashed is invisible to us.** googlevideo keeps
  answering the manifest 200 while every segment 403s a short way into playback
  (measured ~40s in), so the Data API liveness, the manifest gate and the resolve all
  pass and the cam ships looking healthy — the 403 is a player-to-CDN exchange we are
  never party to, with `PROXY_YOUTUBE` either way. A serve-time segment probe would
  not catch it either: the segments are fine at t=0. Staying current with yt-dlp is
  the only defence, since upstream drops a leashed client from its defaults. "Plays
  for under a minute, then stops" across MANY YouTube cams at once is this, and the
  fix is a version bump, not a code change. ONE cam whose fresh resolve plays fine
  is the dud-cached-resolve case instead (serve phase above), which a player retry
  heals; under a leash a retry's fresh resolve only buys another short play, at a
  backed-off rate.
- YouTube's `eventType=live` search is capped at ~100 results via `pageToken` (it
  reports a huge `totalResults` but returns an empty page 3). `discover()` paginates
  by `publishedBefore` time-windows instead (walking back from the last item's
  `publishedAt`) to reach the deeper hundreds; `pageToken` silently caps you at ~100.
- Skyline's cam list is **`sitemap_en.xml`** (~6000 cam pages, many of them offline):
  cam pages are exactly `/en/webcam/<country>/<region>/<city>/<cam>.html`; the sitemap's
  shallower geo pages, per-cam `/timelapse.html` and weather pages are not cams. Don't
  enumerate via the geo (country → region → city) or category pages: both omit live
  cams, mostly "from the web" YouTube ones. Cam pages carry NO per-cam category — it
  lives only in which category page lists the cam, so `SkylineSource` reads the
  `/en/categories.html` index → each category page for `cam -> category` (unlisted ->
  "Other"; listed under several -> the first in the index's order, which is why the
  seasonal `christmas` page, listed first, maps to no category at all). Two embed types: own
  Clappr HLS (`source: "livee.m3u8?a=<token>"`, resolved at serve-time by
  `SkylineResolver` to `hd-auth.skylinewebcams.com`) and "from the web" YouTube
  (`videoId: "…"` → watch URL, dedups via `yt:`); an offline page's JSON-LD can still
  name a YouTube `embedUrl`, but it has no `videoId:` config. The player JS is
  hand-formatted and its quoting changes, so both patterns accept either quote and
  optional spacing — the token pattern lives once, in `extractors.skyline.stream_token`,
  shared by source and resolver. Names come from the page's JSON-LD **`BreadcrumbList`**
  (English geo, minus its "Live Cams" root), not the URL path (native: italia/espana).
  The Clappr token is **not** regenerated per page-load: the same page returns the same
  token string for at least tens of minutes. What lapses is its AUTHORISATION — left
  unused it stops working in ~1-2 minutes (measured: alive at 60s, dead by 150s across
  several cams), and re-fetching the page is what re-arms it. So serve-time must still
  re-resolve the page, its `Resolved.ttl_seconds` must stay under that lapse (60 → ~48s
  cached), and a discovery-time token is useless to the liveness phase minutes later —
  which is why liveness re-fetches every skyline cam page with its own HLS each
  refresh, whatever the page cache spared discovery, and that cost is not a bug to
  optimise away. The cache spares skyline's discovery fetches, not that one; its daily
  interval is the real lever.
- camscape aggregates from many providers. The cam list is the `webcam-sitemap*.xml`
  files named in `sitemap_index.xml`: they hold exactly the cams the category pages show
  as live, leaving out each page's "Gone quiet" box. The `/showing/` index is still
  fetched, only to log unmapped category slugs. On a cam page the
  `<script id="streams-data">` JSON is the source of truth (the rendered player shows
  only the active angle), one candidate per stream `url`. Most route to existing extractors (YouTube, ipcamlive, m3u8, feratel);
  plus a bespoke `earthcam` extractor (fetch page → grab its `.m3u8`; EarthCam 403s
  without a Referer, see `_REFERER_HOSTS` in `fetch.py`) and a twitch normalise
  (`player.twitch.tv/?channel=X` → `twitch.tv/X` → yt-dlp). ivideon (WebRTC), rtsp.me
  (server fetch gets only stub manifests, segments 404) + angelcam (auth) are
  unservable, dropped. Category + location come from the cam page's
  `class="where-link"` `/showing/<cat>` + `/location/<loc>` links, never a bare
  `/showing/` match: every page's nav links the seasonal category
  (`/showing/christmas/`), which would tag every cam with it.
  **camsecure embeds are resolved to their `.m3u8` during discovery**
  (`_camsecure_hls`, reusing `sources.camsecure`'s `player_iframe` /
  `hls_from_player`; a cam-page embed costs one extra hop to its player). Do this at
  DISCOVERY, not via a serve-time extractor: the m3u8 is the `predisc_key` both
  sources share, so resolving early is what lets dedup merge camscape's copy with
  the camsecure source's instead of shipping the cam twice — and the m3u8 is NOT
  derivable from the embed URL (`cityair1.html` → `cityair.m3u8`,
  `portland_harbour_webcam.html` → `weymouthsailing.m3u8`, sometimes a different
  camsecure host). Worth the hops because camscape sees white-label camsecure
  players for third parties that are absent from camsecure's own sitemap, so that
  source can never reach them. An embed that resolves to nothing keeps its original
  URL and stays a visible `no-extractor` drop.
- camscape/cxtvlive also embed **wetmet** widgets (`api.wetmet.net/widgets/stream/frame.php?uid=`);
  the frame's inline script assigns the master playlist to `var vurl`, so `WetmetResolver`
  just reads it. Wowza/Nimble signs it (`wmsAuthSign` + a `nimblesessionid` minted for
  whoever fetched the manifest) and both propagate into the segment URLs — a segment
  stripped of its query 404s — so `wetmet.net` is in `_PROXY_SEGMENT_HOSTS` and the
  `Resolved` carries a short TTL rather than being cached indefinitely.
- whatsupcams/worldcams embed **in2thebeach** cams as `in2thebeach.es/callbacks/camviewer_ext2.php?id=<n>`
  pages whose inline script starts the player with `loadWebcam('<m3u8>')`, so
  `In2thebeachResolver` reads it. The stream is open HLS (no token, cookie or Referer)
  but the id-to-stream mapping lives only on that page: the old direct
  `camserver*.in2thebeach.es/streams/` paths some pages still embed answer an HTML
  notice to switch to the camviewer, and drop as `dead-manifest`.
- Re-probed and still unservable, so their candidates are expected `no-extractor` drops:
  **ivideon** (`open.ivideon.com/embed/v3`, WebRTC — no HLS in the embed),
  **rtsp.me** (builds the stream URL in a JS bundle at runtime; a server fetch gets only
  stub manifests whose segments 404), **angelcam** (`v.angelcam.com/iframe`, JWT-gated),
  **video.nest.com** (exposes only `nexusapi…/get_image`, a still JPEG, not a stream),
  **console.rhombussystems.com** and **surfline** (403 without a Referer, 404 with).
- EarthCam is a source via its **mapsearch JSON API** (no HTML scrape): `get_locations_network`
  (its own cams) + the global-bbox `get_locations` (the whole map, incl partners). It's a
  meta-aggregator — ~4000 mapped cams across 2400+ one-off sites — so `EarthCamSource._routable`
  keeps only URLs that hit an existing extractor: EarthCam's own geographic pages (`/usa/`,
  `/world/` resolve; `/clients/`, `/top25/`, `myearthcam.com` roots don't) + partner YouTube /
  balticlivecam / ipcamlive / direct-HLS. The long tail (gov traffic cams = static JPEG, the
  one-off sites) is dropped. The API needs the `earthcam.com` Referer (`_REFERER_HOSTS`); the
  feed carries no content category → all "Other".
- CamSecure is a 2-hop scrape off its **sitemap** (`sitemap.xml`, ~800 URLs) → per-cam pages
  → the player iframe on `camsecure.co`/`.uk` (`httpswebcam/…`) whose video.js carries a
  direct `/HLS/<name>.m3u8` (open CDN, served by `DirectHls`; segments need no token/Referer).
  **A page is a cam iff it embeds that player iframe AND its player page has an HLS `<source>`
  — decided by the check, NOT the URL** (many cam pages have no "webcam" in the name; a URL
  filter silently dropped ~100). `_SKIP` only drops non-cams that *do* embed a demo player
  (homepage, demo index, product/widget pages). The player page is the second hop, fetched in
  `_candidates`. The player **page** serves a decoy without `Referer: camsecure.co.uk`,
  so `camsecure.co`/`.uk` are in `_REFERER_HOSTS`. A few cams embed third-party HLS — `rtsp.me` is skipped (its stub
  manifest passes liveness but segments 404). Titles come from the page `<title>` (boilerplate
  stripped, the "… from `<place>`" tail when it leads with boilerplate, the URL filename as a
  last resort). No category → "Other".
- explore.org is a source via its **`streams.json`** API (`d3ll4jl6s7s24a.cloudfront.net`,
  the `id_in` filter is ignored — one call returns all ~160). Keep `state == "live"` with a
  `.m3u8` `playlistUrl` (~120) — a direct HLS on explore's **MediaMTX** edges
  (`mediamtx-N.<region>.gcp.prod.explore.org:8888`), served by `DirectHls`. No token or
  Referer, but MediaMTX answers the first manifest fetch with a cookie-check 302 (to
  `?cookieCheck=1`) and then mints a session that every child playlist and segment must
  carry and that is **checked against the client IP** → `gcp.prod.explore.org` is in
  `_PROXY_SEGMENT_HOSTS`; it rides in the URL as `session=` only because the serve-time
  fetcher is cookieless (see the serve phase above). The edges behave as if they hold
  ONE HLS session per client IP: opening another evicts the earlier one, whose next
  child fetch answers 401 `authentication error`. Fetched one at a time every cam plays;
  two at once already 401s some, and a pause between master and child makes it far
  worse. That is why liveness never drops a cam on a 401 variant. The CloudFront
  hostname lives in the site's Next.js bundle: when the source drops to `dns-error`,
  grep the `/_next/static/chunks/*.js` of `explore.org/livecams` for `streams.json`.
  `streams.json` is complete: the site's own catalogue (`omega.explore.org/api/initial?
  contenttype=livecams` → camgroups → feeds, each feed's `get_livecam_info.json` carrying a
  `stream_id`) maps every online feed to exactly one `live` stream, and its offline/inactive
  feeds to `on_demand` or absent ones — no YouTube-only live cams exist outside the feed.
  We deliberately use the HLS, **not** YouTube: explore embeds each cam's YouTube from its
  **partner** channel, so there's no single channel to enumerate. Trade-off: cams also on
  YouTube can't dedup (the `hls:` key won't merge a `yt:` one) — accepted as a small,
  bounded overlap. No category in the feed → "Other".
- The Wildlife Trusts (blanket category **Animals**): two lists, unioned. The national
  `/webcams` index's featured **cards**, read structurally (a card's link is the cam page,
  or the YouTube video/channel itself, and its `card__title` is the name — the cam URLs
  share no naming pattern, so a URL keyword filter misses many), plus every regional
  trust's own **sitemap** (trusts from the `/wildlife-trusts` page's `itemprop="url"`
  links; `/sitemap.xml`, else the `robots.txt` `Sitemap:` line), filtered to cam-named
  paths and to the trust's own host, `www.` or not (trusts are listed either way). The
  sitemaps reach cam pages the index never links (Rutland's osprey cams, Essex's,
  Gloucestershire's). Most cams are seasonal, so off-season most candidates are
  `yt-offline` drops — normal. Besides the standard ladder, every `iframe`/`script` tag is
  scanned for a player URL, because the ladder reads at most one iframe, and only when
  it found no YouTube or HLS URL on the page first: **camstreamer** (a wrapped YouTube,
  resolved at discovery so it dedups on `yt:`), **camsecure** (→ its HLS via
  `sources.camsecure.hls_from_player`, the camscape approach), a channel's
  `embed/live_stream?channel=` (→ `/channel/<id>/live`), consent placeholders
  (`data-src-cmplz`), and each embed's `title`. Every trust page's chrome links the
  trust's YouTube channel, so a *linked* channel `/live` is the cam only on an index
  card's page with nothing else — elsewhere it is chrome, and when that channel is live
  it duplicates a cam already listed by video id. A cam reached from several places
  comes out once per place, its `name_rank` saying how well each names it (the page
  that embeds it, then a card, then a page that links it), and `dedupe()` takes the
  best; untitled YouTube embeds on a multi-cam page
  take the video's title from YouTube's oEmbed (the Derby blog embeds Rutland's and
  Holkham's cams). `angle_key` is the cam's key, never its position, so a stable id
  stays with its cam when a page's embeds change. **streamdays** (Essex badgers,
  Alderney gannets, Cumbria) is a tokened Wowza behind a refreshing privacy player — an
  expected `no-extractor` drop. The national site is fingerprint-gated (see the lesson
  above), so this source's Fetcher is `impersonate=True`; the trust sites are not
  gated. Plain `http://` to the national site is challenged regardless — keep it https.
- livespotting.tv (~135 DACH/Adriatic cams): hardcoded country pages list cam ids, each id's
  `player.livespotting.com/v2/livesource/<id>?type=hub` JSON carries a **stable, tokenless**
  `source` HLS on `cdn.livespotting.com` → `DirectHls`, `hls:` predisc key. The edge appends
  a per-request `?session=` to child playlists but segments work without it (viewer
  analytics, not auth). German names — the title-keyword fallback mostly misses them.
- livefromiceland.is (~32 cams): the site serves **no sitemap** (`robots.txt` still names
  a `wp-sitemap.xml` that 404s), so the index is the `webcam` post type's **WP REST
  collection** (`/wp-json/wp/v2/webcam?per_page=100`) — one call, well inside WP's
  per_page ceiling of 100. It carries the page url and title but NOT the player url, so
  the per-cam page fetch stays. Those cam pages' ipcamlive iframe is **LiteSpeed
  lazy-loaded** (`src="about:blank"`, real URL in `data-litespeed-src`), so the ladder's
  iframe rule can't be trusted — a one-regex `_candidates` override greps the
  `g0.ipcamlive.com/player/player.php?alias=` URL straight from the HTML.
- beachcam.meo.pt (~190 Portuguese cams, blanket category **Beaches** — the few
  lake/wake-park/city outliers beat ~190 Portuguese titles the English keyword fallback
  would dump in "Other"): the page's `data-video-url` m3u8 (video-auth1.iol.pt)
  answers **403 bare** — the JW player appends `?wmsAuthSign=<token>` from
  `services.iol.pt/matrix?userId=` (anonymous; a Wowza SecureToken that decodes to
  `validminutes=1440`, and one token plays every cam). The target and predisc key are
  the bare m3u8; `BeachcamResolver`, routed on that host, fetches the token at resolve
  time, holds it in-process for an hour and appends it, so a cam plays however long the
  catalogue has held it. The hour is the only bound on a token the CDN stops
  accepting, since a 403 manifest never reaches the resolver. A failed re-fetch keeps
  the token in hand until it is 23h old, retrying after a minute (a failure with no
  usable token is held a minute too, so a refresh's concurrent resolves don't each wait
  on a dead endpoint). `predisc_key` strips `wmsAuthSign`, so another source's tokened
  copy merges with the bare cam. Child/segment URLs carry a
  per-manifest-fetch Nimble session → `video-auth1.iol.pt` in `_PROXY_SEGMENT_HOSTS`. The
  ladder is bypassed (`_candidates` override) because every page footer links the site's
  YouTube channel, which the channel rule would emit as a bogus extra candidate per page.
- cxtvlive.com (~770 global cams): the index is `sitemap.php` **unioned with** the
  `data/cxl_mapa.php` JSON feed (the old `sitemap.xml` is gone — a `dns-error`/404 there
  is the tell). The feed is the fuller list and the only place the category and geo live:
  the cam pages render both client-side (the `cxp-tags` div is empty server-side, and the
  only `cameras/category/` links in the HTML are the site nav — reading those tags every
  cam "Beaches"). Per-cam category is the first content segment of the feed's `A · B`
  field (quality tags like `High Definition` skipped → the content category wins); geo is
  its `Country - Region - City`. The sitemap adds the few cams the feed omits (scraped
  without category/geo). Streams are heterogeneous — JSON-LD `embedUrl`
  (YouTube/ipcamlive/feratel), a `data-stream-url` direct HLS, or an off-site `cxp-ext`
  player — all handled by the standard ladder, with a `_candidates` override dropping the
  site's own YouTube channel link (the beachcam channel-chrome problem) whenever the page
  also carries a real embed. CF-fronted and **TLS-fingerprint-gated**: `requests`/`curl`
  with a browser UA get a `Just a moment` 403, and only a real-browser fingerprint
  (curl_cffi `impersonate`) gets 200 (verified same-egress on the index endpoints —
  requests/curl 403, curl_cffi 200; not IP reputation). The index move above is necessary
  but not sufficient — with the plain `Fetcher` discovery is a flat 403 and 0 cams — so the
  source is built with `impersonate=True` (`_source_fetcher("cxtvlive", impersonate=True)`
  in `app._build_sources`), fetching through the browser-fingerprint curl_cffi path shared with
  wildlife-trusts. The `HostPacer` (429/503 and failed connects only) does not back
  off on the 403, so a gated build just burns every fetch fast — a sudden `Nx http-403
  www.cxtvlive.com` on the source line is this gate, not a code fault.
  The index endpoints have also answered 200 during refreshes and parsed to no cams,
  while the same call by hand lists ~800; an index answer that lists nothing logs a
  WARNING with its size and first bytes, so the next one says what it was.
- resortcams.com (~100 US-Southeast cams): WP sitemap → pages with an **open** Wowza HLS
  (`stream.resortcams.com`) in static HTML; fully tokenless chain, plain `DirectHls`, no
  host-list entries. Pages with no static player yield nothing and drop.
- hdontap.com (~200 cams): sitemap → `/stream/<id>/<slug>/` pages, each id fetched once
  (one cam can carry two slugs), and `hdontap:<id>` is the merge key. A
  `<script id="player-data">` JSON blob marks a native-HLS cam: the candidate is the
  **page URL** and `HdontapResolver` re-reads the
  blob at serve time because the `streamSrc` HLS carries a per-page-fetch `t`/`e` token pair
  (~13h; BOTH params required — a URL clipped at the JSON-escaped `&` 403s, hence
  `json.loads`, never a regex over raw HTML). No blob → standard ladder (~25% are YouTube
  embeds). Token may be IP-bound → `hdontap.com` in `_PROXY_SEGMENT_HOSTS`.
- feratel.com (~1000 Alpine/European cams, blanket **Travel & Events**): the portal's
  `sitemap-0.xml` lists the `/en/webcams/<country>/<region>/<slug>-<cam id>` detail
  pages — the complete portal list (crawling every country/region page, the topic pages
  and FlyingCams reaches no cam it lacks). The page's OWN cam is the id its **URL** ends
  in, never read off the markup: the main player and the "nearby" carousel are both
  plain `src=` webtv iframes, and an Astro-props scan is unreliable — some pages carry
  no props blob for their own cam. `_LOC` admits only URLs ending in `-<id>`, and the
  page fetch is only for the `<title>` name. Candidates are the canonical
  `webtv.feratel.com/webtv/?cam=<id>` (metatag/og:video path). **feratel serves
  panorama-sweep MP4s, not streams**: ~35MB/1080p clips about a minute long
  (FlyingCams up to 4K), re-recorded every ~5-10 min per cam — an ended clip is
  NORMAL (players that reconnect to `/stream/<id>` replay/refresh it; measured: old
  clip URLs keep answering 206 after rotation, so mid-play rotation can't cut a viewer
  off). An offline or still-image-only cam (~1 in 5; the player shows feratel's error
  picture and "No current video available", and its archive mode `t=13` has no video
  either) has og:video **metas** but no content URL → clean resolve-failed drop.
  `predisc_key` is `feratel:<cam id>` (in `base.predisc_key`): the id is the identity
  across the webtv/webtvfc URL shapes third-party embeds carry, which is also why the
  registry predicate is `.feratel.com/webtv/` (webtvfc pages serve the same og:video; a
  `webtvfc` URL WITHOUT the portal's `pg=` param resolves to the per-clip GUID form —
  fine — while the `stsfc001…/streams/latest/` URLs in the portal's Astro props are
  not streams: they 301 back to the portal page, or 410).
- ozolio.com (~190 cams, mostly Hawaii): Yoast cameras-sitemap → `/explore/<CID>` pages;
  discovery scrapes only the `<title>` (the player is built client-side). `OzolioResolver`
  does the relay's 2-call session dance (`ses.api?cmd=init` → `cmd=open`); the gate is the
  **`document=` query param, not Referer/Origin headers** — plain resolver fetch works.
  Filter `media != "LIVE"` / non-`/hls-live/` sources: those are canned media-library loops
  ("ROLL"), not cameras. Init's `outputs` already carry `media` and `formats`, so a loop
  or a cam without `M3U8` (some serve only stills or MJPEG, and an open for M3U8 404s) is
  rejected before the open, naming why. An init 404 is a cam the relay no longer knows:
  the site's own player gets the same 404. Relay host rotates per open and the Wowza session is minted for
  whoever fetches the manifest (the wetmet shape) → short TTL (180s) + `ozolio.com` in
  `_PROXY_SEGMENT_HOSTS`.

- whatsupcams.com (~1450 Adriatic cams): Yoast `webcams-sitemap*.xml` → its `/en/` cam
  pages (the sitemaps list every cam again in six other languages, and the English set
  holds every cam the others do). A whatsupcams cam's page embeds
  `services.whatsupcams.com/wgt/<id>` (the snapshot thumbnails also carry ids but
  include the "nearby cams" strip's, so never anchor on those) → per-id
  `cdn-api/streams/<id>` JSON whose `hls.url` is a **stable, tokenless, open** m3u8
  (`DirectHls`, `hls:` key; no Referer/session anywhere — verified to the segment).
  The cdn-0NN host varies per cam, so the API call is the only id→URL mapping; the
  site's own player calls the same endpoint. A `404 No stream found` there is a retired
  cam, its page left up (about 1 page in 8). The tempting `/cdn-api/streams/` list
  endpoint returns a random sample — unusable. About a quarter of the pages carry
  another provider's player instead (mostly YouTube, then direct m3u8, ipcamlive,
  feratel): the standard ladder reads it from the player widget only (`_player`, up to
  the next Elementor widget), since the description below can link a YouTube channel or
  embed a promo that isn't the cam.
- viewsurf.com (~1000 French cams): the sitemap is the index AND the category seam
  (`/univers/<slug>/vue/<id>-…`; a cam repeats once per univers → fetched once per id,
  its first listing's univers its category; unknown slugs log once and pass through
  raw). The merge key is `viewsurf:<uuid>`, so another site's joada embed of the same
  cam, presentation params and all, merges with it. Target =
  the canonical joada embed (`platforms5.joada.net/embeded/embeded.html?uuid=…&type=…`,
  presentation params stripped); `ViewsurfResolver` GETs
  `platforms8/9.joada.net/api/videos/manifest/<uuid>` (the player rotates platforms6-12
  but several are dead/expired-cert) → open HLS, no token/Referer, but the delivery
  host is the API's per-call choice → resolve at serve time, moderate TTL. `type=vod`
  cams are ~60s clips re-encoded every few minutes (ENDLIST — plays then stops, the
  feratel/player-reconnect behaviour); "Panoramique HD" pages are photo cams and
  expected zero-candidate drops.
- webcamera.pl (~600 Polish cams): enumeration is the `/mapa` `MAP_MARKERS` JSON
  **unioned with** the five top-level `/kategoria,<slug>` listings — the map alone
  misses ~40% (most ski cams), and the listings carry the category (priority-ordered
  first-match-wins). The page's inline `"video_src"` is the HLS URL **ROT13-encoded**;
  decoded at discovery → `DirectHls`. Nimble mints a `nimblesessionid` per manifest
  fetch that must survive into segments (the wetmet shape) → `webcamera.pl` in
  `_PROXY_SEGMENT_HOSTS`. Playlist/PREMIUM compilation feeds are skipped (one shared
  rotating stream = dups; paywalled).
- airportwebcams.net (~700 pages): enumerate via the "by webcam speed" index's
  Streaming section (the full A-Z would add ~2000 still-image pages). Pages link each
  camera's **YouTube channel**, not a video id → one candidate per channel as
  `youtube.com/<channel>/live`, resolved to the current stream by yt-dlp; channels
  under the "Live streamers with regular broadcasts" heading are sometimes-live
  spotters, skipped unless the page has nothing else. A large
  `resolve-failed: channel is not currently live` share is NORMAL here (~40-60% kept),
  and each candidate costs a yt-dlp resolve — watch the yt-dlp bot-check bucket if
  build volume grows.
- its-i.com / Share-Ju (~475 Japanese cams): the ONE `/camera` index page carries a
  JSON-LD ItemList of every cam (name, YouTube embedUrl, page url, JP address, tags in
  the description) — one fetch covers the site; detail pages are JS-built and
  useless. `json.loads(strict=False)` (the blob has a literal newline in a string).
  Titles stay Japanese; the geo suffix is built by hand because `base._norm` strips
  non-ASCII, so `with_location_parts` would drop Japanese parts entirely. Tags map via
  `_TAG_CATEGORY` (guarded by a test against `categories._MAP`); town/scenic tags stay
  unmapped on purpose — the geo title suffix files those under Travel & Events.
- tomarigi.me (とまり木, ~5400 cams): a curated all-YouTube directory — Japanese-branded
  but ~70% international. The complete index is the `/world/spots/<region>` listings
  (paginated `/<n>`, Japan under `asia`): the sitemap names them, and each listing's
  links to its neighbours and the other regions are followed too, so a page the sitemap
  lags on still gets read. The walk stops at 2000 listings or 50,000
  cams, far above the site, with a WARNING, so listings that keep linking more pages
  can't run a refresh for ever. The other indexes — `/spots/<slug>`, `/spots/area/<pref>`
  (Japan only), `/world/country/<cc>` and the zh-tw/th mirrors — are all subsets.
  Scrape the listing's `href="/spot/<uuid>"` links, NOT its `ItemList` JSON-LD, which
  is truncated short of the links on the page. Both map views load from the site's
  `/api/`, which robots.txt disallows. The listings carry no YouTube id, so it costs one
  fetch per cam page — our second-heaviest source by request count. Each page's
  `VideoObject` JSON-LD carries the YouTube `embedUrl`, the name and the category, so
  there is nothing to extract from a player and every cam dedups on its `yt:` key;
  liveness rides the existing Data API batch. The names are YouTube's HTML-escaped
  titles, so the block is parsed as-is: decoding it first turns a `&quot;` into a bare
  quote that ends the JSON string, and the cam silently drops.
  The category is a Japanese word inside the LD **description** (`。<category>のライブ
  カメラを…`), not a tag or a URL segment. Sampled 20 at random: 20/20 live, all with a
  `startDate` inside 3 days — the site prunes ended cams, so a large `yt-offline` share
  would be a signal, not the norm. 河川・道路 (~25% of the corpus) is deliberately left
  uncategorised — see the title-fallback note above.
- windy.com (meta-aggregator, ramps to ~thousands): the **keyless internal API**
  (`node.windy.com/webcams/v2.0/list?nearby=<lat>,<lon>&radius=250`, limit 25, offset
  paginates; no key/UA/Referer needed anywhere) enumerates the ~65k-cam corpus via a
  ~350 km grid scan, but carries **no live flag** — a cam's live-ness is only visible
  on its stream page (`webcams.windy.com/webcams/stream/<id>`: ~170-byte stub = not
  live, else a static wrapper with ONE entity-encoded iframe = the original provider's
  embed, ~85% servable by existing extractors and dedup-keyed by the shared predisc
  rules). One refresh can't scan and probe 65k pages politely, so windy is on the page
  cache with the grid scan as its index: the scan is stored as `page` rows with each
  cam's `listed_title`, and read again only once `page_index.due_at` passes (outside
  the page budget); the stream pages are the pages, an off-air stub an empty record,
  fetched up to a 3000 budget per refresh (every 2h, so ~36k stream pages a day).
  Coverage RAMPS over the first days and carries across a restart; growing counts are
  normal, not an outage. A complete scan is due again in 7 days and drops the cams it
  no longer lists, in the same transaction that stamps it read. One that fell short (a
  failed list call, or more list calls than its ceiling allows: every grid point's first
  page is read regardless, and the WARNING says how many calls a complete scan needed)
  WARNs, adds its cams to the stored index and is due again in a day: a pacer breaker
  tripping mid-scan must not leave windy on a partial index for a week, nor a lasting
  shortfall rescan every refresh. A scan
  listing under half the stored index is short the same way until the second scan in
  a row, the cache's index-loss rule counted in scans (`page_index.shrunk_reads`, since
  the refreshes between scans reuse the index). A scan the store can't save is held
  in memory until due, so a failing store doesn't rescan the grid every refresh. The
  API is internal and unversioned: if windy gates it, the per-source stats/status seam
  is what will say so.

**The store** (`store.py`) is a SQLite file at the hard-coded `/data/webcam-aggregator.db`
holding only re-derivable data, so losing it costs a cold start, never correctness
(the one thing a cold start can't rebuild is which id a merged cam was served under,
so those may change once). The log is copied beside it, to a rotating
`/data/webcam-aggregator.log` (`app.log_to_file`, 10 MB × 5 kept), because a
recreated container loses its Docker log; the same lines as the container log
(stderr) at the same `LOG_LEVEL`. It doesn't depend on the store: it opens whenever
the file can, and a file that can't open logs a WARNING and leaves the container log
as the only one. A write that fails later logs one WARNING and one INFO when it
heals (`app._LogFile`), never the stdlib's traceback per line, which on a full disk
would bury the container log.
Rules that must survive refactors:

- `store` owns every connection, pragma and transaction; nothing else imports
  `sqlite3` (`tests/sqlite_owner_test.py` fails if one does). Other modules write SQL through its helpers: `Store.write(label, fn)` runs
  `fn` in one `BEGIN IMMEDIATE` transaction on the single write connection, behind a
  lock held for the whole transaction, and on a SQLite error rolls back, logs a WARNING
  and returns False so the caller carries on in memory (a value SQLite can't encode,
  such as a lone surrogate, counts as a SQLite error). A failed write marks the store
  `failing` (/health's `store`, which turns `healthy` false) until a write under the
  same key commits (a source's page writes and refresh save share its name), so one
  source's good saves can't hide another's failures; every
  later write is still attempted, so it heals with no restart. `Store.read` opens a fresh
  `query_only` connection per call. `autocommit=True` everywhere, never `False` (it
  makes `BEGIN IMMEDIATE` impossible, no-ops `foreign_keys=ON` and pins read
  snapshots).
- No transaction spans a network fetch: fetch, then write.
- Page records commit as each page is taken, index rows when the index is read and
  evictions after liveness, through a source's own `PageCache` handle (its rows only);
  none of it reaches the playlist until that source's refresh is accepted. Its writes
  are `quiet=True` and keyed by the source, as the refresh save is: a failing store
  logs the first page write's error and then one count per refresh, not a WARNING per
  page, and the source's next good refresh save clears its `failing`.
- Playback never reads it: `/stream` reads `LiveCatalogue` and `ResolveCache` only.
  The merge runs before the save, so a save that fails or raises can't hold it back.
- The schema is `store_migrations.MIGRATIONS`, append-only steps (step i is its i-th
  entry) against `PRAGMA user_version`, all run in one transaction at startup. Never
  edit a released step: a self-hoster's DB may sit at any earlier version. `store_test`
  builds every earlier version from the steps and upgrades it, so a new step is
  covered without a test.
- `open_store` never fails startup. A store it can't use logs a WARNING saying why and
  the app runs **storeless**: a throwaway temp-file DB, same code and pragmas,
  discarded at exit (`app.stop_on_sigterm` deletes it, since a killed process runs no
  finalisers, and each new storeless store sweeps up the directories of dead ones,
  told apart by an `flock` the kernel drops with its process, touching only real
  directories it owns, since the temp dir may be shared; not `:memory:`, which
  WAL can't share across connections). Storeless turns `healthy` false. The
  reasons: SQLite below 3.51.3 (its WAL-reset corruption bug); a directory or file the
  process can't write (the WARNING prints `chown` with the process's real uid:gid,
  says to mount a directory when nothing is mounted at /data, or names a read-only
  mount, where chown can't help); a
  `user_version` above `len(MIGRATIONS)`, a rolled-back image, whose file is left
  byte-identical so re-upgrading picks it back up; `journal_mode=WAL` not answering
  `wal` (SQLite keeps the old mode rather than raising); or any other open error.
- A **corrupt** DB is replaced, not run storeless: one that fails to open
  (`SQLITE_CORRUPT`/`SQLITE_NOTADB`) or whose `quick_check` returns anything but a
  lone `ok` (it reports damage as rows rather than raising) has its db, `-wal` and
  `-shm` renamed with a `.corrupt-<time>` suffix and a fresh store starts. The
  version and damage checks run on a **read-only** connection before the write one
  opens: a writer's close deletes the `-wal` and `-shm`, which are the evidence.

**Security model:** every outbound fetch is validated by `fetch._validate_ip`
(rejects non-http(s), and every IP that isn't publicly routable, and says which: an
`is_global` allowlist, IPv6 only within global unicast `2000::/3`, so the shared
100.64.0.0/10 space that tailnets and cloud metadata sit in is refused too),
an 8 MB cap (a redirect's body is never read: `fetch._Session` stops requests draining
it, uncapped), **per-hop redirect re-validation** in the `requests` `Fetcher`, and a
deadline on each whole exchange there (`fetch._Deadline`: the connect timeout plus four
read timeouts), since requests' read timeout bounds each read and a host dripping bytes
would otherwise hold a refresh slot or a serve thread for ever; proxied `/m` and `/s`
URLs are HMAC-signed with their stream id (`signing.py`) so only server-emitted URLs are fetched,
each under the cam it was issued for. A relayed `/s` body is served on our origin, so it
keeps the upstream's type only when no browser renders it as a page (audio, video, an
HLS playlist, MP4, WebVTT; anything else, HTML, SVG and any `+xml` included, goes as
`application/octet-stream`), with `nosniff`, and its `Content-Range` only when well
formed.
Titles and categories are scraped text, so `render_playlist` neutralises line breaks and
`"` before writing `#EXTINF` — a newline in a title would otherwise inject a playlist line.
**DNS-rebinding TOCTOU is now closed in-app** (no firewall needed): the `Fetcher`
resolves+validates the host once (`_validate_ip`) and then **pins the DNS
resolution to that validated IP** for the connect, via a thread-local `getaddrinfo`
override scoped by `_PinDNS` (the curl `--resolve` approach). urllib3 still connects
to the hostname, so SNI, the `Host` header, and certificate validation stay bound to
the original hostname (and `verify` stays on) while the socket goes to the pinned IP;
there's no second lookup between check and connect. While a pin is active the resolver
answers **only** for the pinned name and refuses every other lookup on that thread (IP
literals included): urllib3 does not always resolve the host `urlsplit` validated — it
IDNA-encodes, requests decodes `%xx`, and `http://a\@b/` dials `a` where `urlsplit`
reads `b` — so a miss must fail closed, not reach real DNS. A malformed port, or port
0, is refused as `bad-scheme` before any lookup. A Fetcher built
`impersonate=True` sends through **curl_cffi** (a browser's TLS/HTTP2 fingerprint) instead;
libcurl never calls `getaddrinfo`, so `_ImpersonatingSession` reads the same `_PinDNS` map
and hands it to libcurl as a **wildcard-host** `CURLOPT_RESOLVE` (`*:port:ip`) — never keyed
by host, because libcurl and `urlsplit` parse hosts differently (IDNA, `%2e`) and a missed
key lets libcurl do its own lookup — then refuses the response as `blocked-ip` if libcurl's
`primary_ip` isn't an IP that thread's session validated for that host (not just the
current pin: libcurl's connection/DNS caches can dial the host's earlier pin when
round-robin DNS moves it), ignores proxy env vars, and refuses any request with no pin. Redirects,
the byte cap, outcomes and pacing are the same Fetcher code on both transports, because
it returns plain `requests` responses/exceptions. (Pinning through a requests adapter +
urllib3 pool kwargs does not work: urllib3 2.x ignores `server_hostname` passed that
way, so SNI falls back to the IP, which Cloudflare 403s.) **Known residual** (mitigate by running
behind your own network controls): the **egress-proxy surface** — the proxy will sign
and fetch any *public* host that appears in an upstream manifest; durable fix = a
CDN-host allowlist on the rewritten `/m`/`/s` URLs.
The rejection **reason** (`bad-scheme`/`dns-error`/`blocked-ip`) comes from that one
lookup, never a second one — re-resolving to label a failure would be slow on the
dead-domain long tail and, on flaky or round-robin DNS, could report a genuine
unsafe-IP block as a transient `dns-error`, losing the only signal that says the guard
fired.
**Credentials must never reach the logs.** googleapiclient puts the developer key in
the request URI and `HttpError.__str__` (which IS its `__repr__`) prints that URI — so
`log.exception` on any Data API failure writes `YOUTUBE_API_KEY` to disk (a traceback
ends in `str(exc)`). Never `log.exception` a googleapiclient error, and never `%s` one raw:
log `type(exc).__name__` plus `logging_redaction.scrub(str(exc))`. `RedactingFilter`
(installed on each root **handler**, the container log's in `main()` and the log file's in
`log_to_file`, because a logger's filters only see records logged directly on it and
every module uses a child logger; a new handler needs its own) is the backstop,
not the primary defence — fix the call site too.

**Tests:** files are `*_test.py` (the `name-tests-test` hook rejects `test_*.py`).
`tests/repo_hygiene_test.py` guards what ships in a public repo: shipped source must
carry no dates, no named operator infrastructure (VPNs, uptime tooling, the edge
proxy), and nothing matching the real Google-API-key shape — state the hazard in a
comment, never the incident.
The suite is **fully offline** — no real-endpoint/live tests (sources, resolvers,
and the HTTP handler are exercised with injected fakes + real sockets on port 0).
The gate is `pre-commit` (which runs `pytest` + a coverage floor as a `files:`-gated
hook) plus the same checks in CI. The Python hooks (ruff, pytest,
basedpyright, vulture) run through `uv run --locked` from the project venv, so they
use the versions pinned in `uv.lock` and no venv activation is needed to commit.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues, driven with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles map to same-named labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one root `GLOSSARY.md` plus `docs/adr/`, both created lazily. See `docs/agents/domain.md`.

## Branching Workflow

For any new work (fixes, features, chores, etc.):

1. Pull latest main
2. Create new branch from main
3. Make changes and commit

A breaking change held for the next major branches from **`next`** instead, and its PR
targets `next`. CI runs there too, and every merge publishes a prerelease
(`vX.0.0-beta.N`, image tags `:vX.0.0-beta.N` and `:beta` only, never `:latest` or
`:vN`; `release.config.cjs` and `release.yml`). Keep `next` current by merging `main`
into it with a **merge commit**, never a squash or rebase: `next` must carry `main`'s
own commits, or every later sync conflicts on them. The `!` goes on the first breaking PR into
`next`, so its betas count towards the new major. The major ships when `next` is
**squash-merged** to `main` (which requires linear history) under a `feat(<scope>)!:`
title, with a body naming the breaking changes: that one commit is what semantic-release
and the changelog read, and the betas' GitHub notes keep the per-PR detail. Then
**delete `next`** and branch it afresh from `main` when the following major's work
starts. Never merge `main` back into it: the squash leaves `next`'s own commits outside
the release's history, so semantic-release counts their `!` again and publishes a bogus
`v(N+1).0.0-beta.1`.

**Merging a PR.** Squash with the title given explicitly: `gh pr merge <N> --squash
--subject "<PR title> (#<N>)"`, plus a `BREAKING CHANGE:` footer in `--body` for a
major. The repo's squash title setting takes a PR's lone commit title over the PR
title, so a `!` added only to the PR title is dropped and the release mis-versions. To
sync `main` into `next`, first wait for `main`'s release run to tag its latest commit
(an untagged fix or feat reaching `next` publishes a stray beta). Then open the PR from
a branch holding `main` plus one empty commit: `main`'s head is a `[skip ci]` release
commit, so a PR straight from `main` runs no checks and `next`'s required check never
reports.

A Claude Code `PreToolUse` hook in `.claude/settings.json` enforces this
by blocking `git commit` when the branch checked out where the commit runs (a worktree
included) is `main`, `master` or `next`.
The hook script lives at `.claude/hooks/block-commit-to-main.sh`.

`.claude/settings.json` also carries three **non-blocking** editing reminders: editing
`pyproject.toml` recalls the dependency-version rule (check latest, pin new,
never auto-bump existing); editing a `src/webcam_aggregator/*.py` module recalls to
add/update the matching `*_test.py`; editing a scraper in `sources/` recalls the
`record_version` bump (see the page cache under *Add a source*).

## Conventional Commit Format

Format: `type(scope): description`

### Commit Types

**Release types** (trigger version bumps):

- `feat` - New feature (minor version bump)
- `fix` - Bug fix (patch version bump)
- `perf` - Performance improvement (patch version bump)
- `revert` - Revert previous change (patch version bump)
- `refactor` - Code refactoring (patch version bump)

**Non-release types** (no version bump):

- `docs` - Documentation changes
- `style` - Code style/formatting
- `chore` - Maintenance tasks — **listed in the changelog** under *Maintenance*
  (the only visible non-release type; it is how dependabot's `chore(deps)` action
  bumps get recorded, since they ship in an image without cutting a release)
- `test` - Test changes
- `build` - Build system changes
- `ci` - CI/CD changes

### Valid Scopes

- `docker` - Dockerfile, docker-compose.yml
- `api` - YouTube API integration
- `playlist` - M3U8 playlist generation
- `scraper` - Stream extraction, yt-dlp, memory management
- `config` - Environment variables, configuration
- `deps` - Dependency updates
- `ci` - CI/CD workflows, automation
- `docs` - Documentation, README

## Dependency Version Research

When adding or updating versioned dependencies (Python packages, GitHub Actions, pre-commit hooks, Docker images, etc.):

1. Find the GitHub repo (WebSearch if URL unknown)
2. Get latest version using one of:
   - `gh release list --repo owner/repo --limit 5` (preferred when repo is known)
   - WebFetch on GitHub releases page (fallback)
3. If version cannot be verified from GitHub, stop and ask user to confirm

What keeps each pin current once it's in (`.github/dependabot.yml` unless noted):

| Pin | Updated by |
| --- | --- |
| `pyproject.toml` dependencies + `uv.lock` | Dependabot uv, daily (yt-dlp skips the cooldown), transitive pins included; the `dev` group, which holds every Python tool the hooks run, bumps as `chore(deps)` |
| workflow `uses:` | Dependabot github-actions |
| `.pre-commit-config.yaml` `rev:` | Dependabot pre-commit (it skips `repo: local` hooks, so a non-Python tool goes in its upstream hook repo; a Python one goes in the `dev` group and runs as a local `uv run` hook) |
| hadolint's `entry:` image tag | by hand, in that Dependabot PR: `check-hadolint-pin` fails it until the tag matches `rev:` |
| semantic-release + plugins | Dependabot npm on `tools/release/package.json` (not under `.github/`: Dependabot refuses npm changes there), which `release.yml` reads; majors by hand, with a semantic-release-action that runs the Node they need |
| deno and uv `FROM`s | Dependabot docker (deno majors held) |
| DHI python bases: same-tag patches | `base-images.yml` rebuild (see *Base Image Updates*) |
| DHI python bases, `.python-version`, compose, pyright, `requires-python`: version bumps | by hand, prompted by `base-images.yml`'s issue (see *Python Version Synchronization*) |

## Pre-commit Behavior

When pre-commit finds issues:

- **Never automatically fix them**
- Always present the issues to the user first
- Let the user decide whether to fix, ignore, or configure exceptions
- This includes: file permissions, line length violations, formatting issues, etc.

## Bash Script Best Practices

Always use modern bash syntax:

- Use `[[ ]]` instead of `[ ]` for test conditions
- Use `$(command)` instead of backticks
- Quote all variable expansions: `"$var"`
- Use `#!/bin/bash` shebang

## Documentation Rules

**Keep the docs in lockstep with the code — this is part of the change, not a
follow-up.** Whenever a change alters how the app actually works (architecture, the
catalogue→serve flow, sources/extractors, config or env vars, serving/CDN behaviour,
the security model, build/CI, or the "hard-won lessons"), update **`AGENTS.md` in the
same change** — it is the agent-facing source of truth, so a stale entry silently
misleads the next agent or contributor. Also update `README.md` (users),
`DEVELOPMENT.md` (contributors), and `.env.example` wherever they document the changed
behaviour. If a change touches something a doc covers and the doc isn't updated, the
change isn't finished.

When updating this file:

- **Never duplicate information** - check existing sections before adding new content
- **Reorganize instead of duplicating** - if information exists but is unclear, reorganize or clarify existing sections
- **Add only project-specific information** - valid scopes, project-specific tools, version constraints

## Code Quality Tools

Pre-commit hooks enforced:

- **ruff format** - Python code formatting (Black's style), including Python code blocks in Markdown
- **ruff check** - Python linting; settings and the reasons for every ignored rule in `pyproject.toml`'s `[tool.ruff]`. Reports only: `uv run ruff check --fix` applies the safe fixes
- **shellcheck** - Shell script validation (severity: warning)
- **markdownlint-cli2** - Markdown formatting (CHANGELOG.md excluded)
- **hadolint** - Dockerfile linting
- **conventional-pre-commit** - Commit message validation (strict mode with forced scopes)
- **check-python-version** - Custom validation that .python-version matches Dockerfile, docker-compose.yml, pyrightconfig.json, and pyproject.toml's `requires-python`, and that docker-compose.yml's images use the Dockerfile's Alpine release
- **uv-lock** - fails the commit when `uv.lock` no longer matches `pyproject.toml`
- **check-hadolint-pin** - hadolint's pinned `entry:` image tag must match its `rev:` (Dependabot bumps only the `rev:`)
- **basedpyright** - Python type checking (stricter pyright fork with pylance features)
- **pytest** - Full test suite + coverage floor (`--cov-fail-under`); runs when `src/`, `scripts/`, `tests/`, `pyproject.toml` or `uv.lock` change. Also runs in CI.
- **vulture** - Dead-code detection (unused functions/attributes/fields) on `src/` at confidence 60; catches what ruff/basedpyright miss (they only flag unused imports/locals). Framework-dispatched handler methods are ignored by name. Configured in `pyproject.toml`'s `[tool.vulture]`.

GitHub's security features, all free on a public repo, run beside those hooks:

- **CodeQL** (`codeql.yml`): Python and the workflow files themselves (the `actions`
  language), on pushes and PRs to `main` and `next` and weekly. It is a workflow file
  rather than GitHub's default setup so its actions are pinned and bumped like the rest.
  Alerts land in the Security tab, where Copilot Autofix proposes fixes for the
  languages it covers.
- **Dependency review** (`dependency-review.yml`): fails the check on a PR that adds a
  dependency with a known vulnerability (a red check, not a merge block: `main`
  requires no status checks).
- **Repo settings, not files:** Dependabot alerts and security updates (`dependabot.yml`
  only drives the scheduled version bumps), secret scanning with push protection, and
  private vulnerability reporting, which `SECURITY.md` points reporters to. They live
  only in the repo's settings, so `gh api` is how to check or restore them.
- **Image provenance:** `docker-build.yml` signs SLSA build provenance for every image it
  pushes (`actions/attest`). That needs `id-token` and `attestations` write, which every
  workflow calling `docker-build.yml` must grant its calling job: a reusable workflow can't hold more than its caller gives it, and the
  call fails at startup if it asks for more.

## Python Version Synchronization

This project enforces Python version consistency:

- `.python-version` - Source of truth (currently 3.15)
- `Dockerfile` - `ARG RUNTIME_IMAGE` default must use `dhi.io/python:{version}-alpine{alpine}`
- `docker-compose.yml` - `RUNTIME_IMAGE` build arg must use `python:{version}-alpine{alpine}`
  on the Dockerfile's Alpine release (its SQLite must meet the store's 3.51.3 floor,
  which is why it is Alpine)
- `pyrightconfig.json` - Must have `pythonVersion` matching .python-version
- `pyproject.toml` - `requires-python` must be `=={version}.*`
- Pre-commit hook validates synchronization automatically
- CI's uv installs the Python that .python-version names

**When updating Python version:**

1. Update `.python-version` file
2. Update `Dockerfile` `ARG RUNTIME_IMAGE` and `ARG BUILD_IMAGE` defaults to match
   (an alpine-only bump is just this step and the next)
3. Update `docker-compose.yml` `RUNTIME_IMAGE` and `BUILD_IMAGE` args to match
4. Update `pyrightconfig.json` pythonVersion to match
5. Update `pyproject.toml` `requires-python` to match, then run `uv lock` (the
   lock records it, and the `uv-lock` hook fails the commit until it does)
6. Pre-commit hook validates consistency
7. Test Docker build before committing

## Base Image Updates

How the daily refresh works is in DEVELOPMENT's *Base Image Updates*. The
invariants that are easy to break:

- **The image records what it was built from.** `docker-build.yml` stamps the bases'
  digests (`scripts/base_images.py label`, resolved *before* the build, so a base
  pushed mid-build costs an extra rebuild, never a missed one) and the revision it
  checked out. `base_images.py` owns that label's format for both writer and reader.
- **Release builds build their tag**, not the pushed commit: the refresh rebuilds
  when `:latest`'s revision isn't the latest release tag's commit. That same check
  heals a refresh that raced a release and pushed the older code. It is why the two
  workflows share no concurrency group: a queued run cancels the group's pending one,
  which could drop a release's build.
- **The rebuild checks out the release tag**, while the reusable workflow and its
  steps come from main, so the daily check runs main's workflow against the
  release's `scripts/base_images.py`. Change that script's commands only in a
  releasing commit (`fix`/`feat`): otherwise the check fails daily until the next
  release ships one that matches.
- **Every step that calls a registry runs `shell: bash`.** An unset `shell` is
  `bash -e` with no pipefail, so a failed lookup piped into the next command reads
  as empty output: no rebuild, or the newer-tags issue closed.
- **Dependabot only reads a `FROM` that names its image**, never one from an ARG,
  and matches a tag's suffix exactly (`-alpine3.N` never offers `-alpine3.N+1`). So
  deno's `FROM` is written out for Dependabot (majors held: a new deno major can
  break the yt-dlp-ejs solver, which the offline suite can't see), and the python
  bases stay behind ARGs (compose swaps them for local builds) with the newer-tags
  issue standing in for Dependabot.
