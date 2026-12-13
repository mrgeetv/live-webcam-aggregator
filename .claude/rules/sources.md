---
paths:
  - "src/webcam_aggregator/sources/**"
  - "tests/sources_*_test.py"
---

# Sources: discovery, the extraction ladder and the page cache

A site's own quirks are in `.claude/rules/sites/<site>.md`; read the one for the site
you are changing.

## Add a source

1. Implement the `Source` protocol (`sources/base.py`): a `name`, an `interval_hours`
   (6 unless the site's cost or churn says otherwise: hourly for a single-call feed,
   daily for a crawl of thousands of pages), and `discover() -> Iterable[Candidate]`.
2. HTML scrapers subclass `HtmlScraperSource` and implement three hooks: `_page_urls()`
   (the cam detail-page URLs), `_page_meta(html, url)` (per-page `(category, ctx)`)
   and `_title_for(cand, url, category, ctx)`. The base owns the concurrent crawl and
   the extraction ladder.
   - Override `_candidates(html, url)` too when a site's embeds aren't in the standard
     ladder (e.g. Skyline's Clappr token, or a `videoId` JS var → a page or watch URL),
     or when the stream takes a second hop: a player page (camsecure) or a stream API
     (whatsupcams) is fetched inside `_candidates`.
   - Override `_listed(cam)` when the index, not the page, gives a cam's category, name
     or place (skyline, cxtvlive, webcamera.pl): the page hooks then say only what the
     page says.
3. Set `Candidate.predisc_key` so dedup can merge it: `yt:<id>` for YouTube,
   `hls:<normalised>` for direct m3u8, the site's own cam id where its URLs vary
   (`feratel:`, `viewsurf:`, `hdontap:`, in `base.predisc_key`), and `None` to merge
   only with an identical `target_url`. A site's key comes only from a URL on that site
   (`on_host`), never from a URL that merely mentions or wraps one, and a YouTube key
   is the video the URL plays (its path, or `v=` on `/watch`): otherwise one URL could
   merge into another cam and take its place.
4. Add the instance to `active_sources` in `app._build_sources`, built with
   `_source_fetcher(name)` (and, on the base, `pages=_pages(name)`: a startup check
   raises if a scraper has no page records). Use `impersonate=True` when the site's
   Cloudflare gate 403s `requests` on its TLS/HTTP2 fingerprint (see
   `.claude/rules/fetch.md`).
5. Add the site to the README *Sources* table, the module to DEVELOPMENT's
   project-structure tree, and its notes to a new `.claude/rules/sites/<site>.md`.

## Rules every source keeps

- **Concurrency.** Each base worker runs one page's whole step (fetch, `_page_meta`,
  `_candidates`, titles), so a second hop is as concurrent as the first and the stream
  carries cams, not page bodies. The hooks therefore run on worker threads and keep the
  source read-only: per-refresh state is built in `_page_urls`.
- **Repeats.** A stream on several pages is yielded once per page, and `dedupe()`
  merges the copies by the same rule it applies across sources; the base never drops
  them itself. A source that finds one cam in several places of differing authority
  sets `Candidate.name_rank` on each copy rather than merging them itself.
- **No fetched tokens in `target_url`.** A target outlives the refresh that found it,
  so a baked-in token lapses while the catalogue still holds the cam. A CDN that needs
  one gets an extractor that mints it at resolve time (beachcam's).
- **Text decoding.** Text a source reads out of a page (a title, a name, a category)
  goes through `base.decode_entities` as it is read, before any suffix strip or geo
  check compares it (`&#8211;` is not `–`, and `St. John&#39;s` misses its own geo and
  repeats it). Each refresh runs every title through it again, for text a source passed
  straight through (Data API snippets, JSON feeds). It decodes only numeric references
  and exact `name;` entities, so a second pass leaves clean text like `Hot&notcold`
  alone (`html.unescape` stays for URLs read out of attributes). It also turns a lone
  surrogate (a JSON feed's `\ud800` escape) into U+FFFD, which neither the playlist's
  UTF-8 nor SQLite can encode.
- **Body-returning fetch maps** (a source's own `discover()`, or an index crawl in
  `_page_urls`) go through `fetch.thread_imap` (an ordered stream with a bounded
  buffer), not `thread_map`, which holds every result until the last call finishes: a
  whole sitemap's pages at once, stacked across the sources building together. Maps
  with small results stay on `thread_map` (the docstrings say why).

## Candidates are normalised at the extraction seam

`extract_candidates`:

- resolves a site-relative embed against its page (worldcams' `streams[]` array mixes
  absolute iframes with paths);
- drops a still-image target outright: a JPEG "cam" can never be a stream, and counting
  it as `no-extractor` buries the hosts that genuinely need one;
- drops `_NEVER_A_STREAM_HOSTS`, the same class of noise: analytics/consent iframes
  (googletagmanager) and the Waze traffic map beside a page's real player, plus any
  non-http(s) target (a consent placeholder's `about:blank`). That denylist is ONLY for
  hosts serving no video at all. An embed we simply can't play yet stays a
  `no-extractor` drop on purpose, so the report keeps listing real gaps.
- The ladder's last-resort iframe fallback takes the page's first iframe that survives
  these checks (its `src` entity-decoded, as an HTML attribute), never simply its first
  iframe: CMS pages open `<body>` with GTM's `<noscript>` frame, which would hide the
  player below it.
- A feratel embed, whatever its shape (`webtvfc.`, `//webtv.`, `design=`/`lg=`
  params), becomes the feratel source's own `webtv.feratel.com/webtv/?cam=<id>`
  (`base._canonical_target`, in the ladder and in every base scraper's page step, so
  camscape's JSON-built ones too), so every source's copy of a cam shares one liveness
  verdict.

Re-probed and still unservable, so their candidates are expected `no-extractor` drops:
**ivideon** (`open.ivideon.com/embed/v3`, WebRTC, no HLS in the embed), **rtsp.me**
(builds the stream URL in a JS bundle at runtime; a server fetch gets only stub
manifests whose segments 404), **angelcam** (`v.angelcam.com/iframe`, JWT-gated),
**video.nest.com** (exposes only `nexusapi…/get_image`, a still JPEG),
**console.rhombussystems.com** and **surfline** (403 without a Referer, 404 with),
**streamdays** (a tokened Wowza behind a refreshing privacy player).

## The page cache comes free from the base

`sources/page_cache.py`. A record is what the PAGE said, its titled cams, never its
body or a token.

- **What is fetched.** The index is read every refresh (windy's grid scan, too costly
  for that, is stored through `PageCache.listing`/`save_listing` and read again only
  when due). A page is fetched only when it has no record (new, evicted, or listed with
  a `<lastmod>` newer than its record: return a `{url: lastmod}` dict from
  `_page_urls`, via `base.sitemap_lastmods`, when the index carries one) or its record
  is due (after a random 50-100% of the class's `max_age_days`), up to the class's
  `budget` (None = uncapped; `SOURCE_BUDGET` overrides it). Selection takes failed
  pages first, then those with no record, then the due and evicted, oldest record
  first.
- **Index data stays out of records.** Anything the index says (skyline's category,
  cxtvlive's geo) goes on in the `_listed` hook, which the base runs on every cam it
  yields, fetched or reused, so it is never frozen into a record.
- **`record_version`.** A change to what pages yield bumps the source's
  `record_version` (or the base's `RECORD_VERSION`): records from another version are
  due at once, serving until re-fetched. A hook in `.claude/settings.json` reminds
  whoever edits a source.
- **A step's verdict is every fetch it made**, noted per thread by
  `page_cache.StepFetch`, so a hop that fails counts against its page (a hop's 404/410
  is an answer, not a failure). A hook's fetches therefore stay on the step's thread.
- **Failures.** A failed fetch keeps the old record and is retried first; three in a
  row wait like a fresh record (a page with no record yet, a day). A 404/410 writes an
  empty record.
- **Empty answers.** An empty 200 is believed only while the site still shows cams,
  judged on telling answers (a page with cams, or one that had cams going empty for the
  first time): the refresh's own when it has 5, else the latest 5 across refreshes,
  else the last verdict. A page that had cams must answer empty twice; otherwise it
  counts as a failure and WARNs as a soft block, so a challenge page can't blank the
  records, a first crawl's included.
- **Liveness acts on REUSED records only** (a freshly fetched one stands: fetching it
  again finds the same targets). A `dead-manifest` or `resolve-failed` cam evicts its
  record (due at once, its cams kept until the re-fetch), unless 80% of the reused cams
  fail across at least 5 pages (a probe-side outage, WARNed). A page whose cams are all
  `yt-offline` is due within a day, since it may now embed a new broadcast. Only a real
  answer evicts: a fetch that got none (`fetch.NO_ANSWER`) is `unreachable`.
- **Early stop** counts the page's own fetch over the crawl's last 20, so a refresh
  after a blocked one judges the site on what it answers now. A WARNING on 5 refusals
  in a row counts across refreshes, since a small site never fetches 20.
- **Index loss.** An index with any failed fetch adds pages but drops none, and one
  under half its last size drops nothing until it stays that small a second refresh.
- A failed store read crawls as if there were no records and writes none.

Sources off the base stay uncached: the API-fed ones (explore, earthcam, shareju,
livespotting, youtube-api) and wildlife-trusts, which names a cam by comparing several
pages.
