---
paths:
  - "src/webcam_aggregator/sources/cxtvlive.py"
  - "tests/sources_cxtvlive_test.py"
---

# CXTV Live

cxtvlive.com, ~770 global cams.

- **Index:** `sitemap.php` **unioned with** the `data/cxl_mapa.php` JSON feed. The old
  `sitemap.xml` is gone: a `dns-error`/404 there is the tell.
- **Category and geo live only in the feed**, the fuller list. The cam pages render both
  client-side (the `cxp-tags` div is empty server-side, and the only
  `cameras/category/` links in the HTML are the site nav, which would read every cam as
  "Beaches"). Per-cam category is the first content segment of the feed's `A · B` field
  (quality tags like `High Definition` skipped, so the content category wins); geo is
  its `Country - Region - City`. The sitemap adds the few cams the feed omits, scraped
  without category or geo.
- **Streams** are heterogeneous (JSON-LD `embedUrl` for YouTube/ipcamlive/feratel, a
  `data-stream-url` direct HLS, or an off-site `cxp-ext` player), all handled by the
  standard ladder, with a `_candidates` override dropping the site's own YouTube
  channel link (the beachcam channel-chrome problem) whenever the page also carries a
  real embed.
- **CF-fronted and TLS-fingerprint-gated.** `requests`/`curl` with a browser UA get a
  `Just a moment` 403, and only a real-browser fingerprint (curl_cffi `impersonate`)
  gets 200 (verified same-egress on the index endpoints: requests/curl 403, curl_cffi
  200; not IP reputation). With the plain `Fetcher` discovery is a flat 403 and 0 cams,
  so the source is built `_source_fetcher("cxtvlive", impersonate=True)` in
  `app._build_sources`. The `HostPacer` (429/503 and failed connects only) does not
  back off on the 403, so a gated build just burns every fetch fast: a sudden
  `Nx http-403 www.cxtvlive.com` on the source line is this gate, not a code fault.
- **Empty index answers.** The index endpoints have answered 200 during refreshes and
  parsed to no cams, while the same call by hand lists ~800. An index answer that lists
  nothing logs a WARNING with its size and first bytes, so the next one says what it
  was.
