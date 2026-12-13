---
paths:
  - "src/webcam_aggregator/**/skyline.py"
  - "tests/*skyline*_test.py"
---

# SkylineWebcams

- **Cam list: `sitemap_en.xml`** (~6000 cam pages, many of them offline). Cam pages are
  exactly `/en/webcam/<country>/<region>/<city>/<cam>.html`; the sitemap's shallower
  geo pages, per-cam `/timelapse.html` and weather pages are not cams. Enumerating via
  the geo (country → region → city) or category pages misses live cams, mostly "from
  the web" YouTube ones.
- **Category.** Cam pages carry NO per-cam category: it lives only in which category
  page lists the cam, so `SkylineSource` reads the `/en/categories.html` index → each
  category page for `cam -> category` (unlisted → "Other"; listed under several → the
  first in the index's order, which is why the seasonal `christmas` page, listed first,
  maps to no category at all).
- **Two embed types:** own Clappr HLS (`source: "livee.m3u8?a=<token>"`, resolved at
  serve time by `SkylineResolver` to `hd-auth.skylinewebcams.com`) and "from the web"
  YouTube (`videoId: "…"` → watch URL, dedups via `yt:`). An offline page's JSON-LD can
  still name a YouTube `embedUrl`, but it has no `videoId:` config.
- The player JS is hand-formatted and its quoting changes, so both patterns accept
  either quote and optional spacing. The token pattern lives once, in
  `extractors.skyline.stream_token`, shared by source and resolver.
- **Names** come from the page's JSON-LD **`BreadcrumbList`** (English geo, minus its
  "Live Cams" root), not the URL path (native: italia/espana).
- **The token.** The Clappr token is **not** regenerated per page load: the same page
  returns the same token string for at least tens of minutes. What lapses is its
  AUTHORISATION: left unused it stops working in ~1-2 minutes (measured: alive at 60s,
  dead by 150s across several cams), and re-fetching the page is what re-arms it. So:
  - serve time must still re-resolve the page, and its `Resolved.ttl_seconds` stays
    under that lapse (60 → ~48s cached);
  - a discovery-time token is useless to the liveness phase minutes later, which is why
    liveness re-fetches every skyline cam page with its own HLS each refresh, whatever
    the page cache spared discovery. That cost is the price of a working probe; the
    cache spares skyline's discovery fetches, and its daily interval is the real lever.
- Segments are relayed (`skylinewebcams` in `_PROXY_SEGMENT_HOSTS`).
