---
paths:
  - "src/webcam_aggregator/sources/camsecure.py"
  - "tests/sources_camsecure_test.py"
---

# CamSecure

- **A 2-hop scrape off its sitemap** (`sitemap.xml`, ~800 URLs) → per-cam pages → the
  player iframe on `camsecure.co`/`.uk` (`httpswebcam/…`), whose video.js carries a
  direct `/HLS/<name>.m3u8` (open CDN, served by `DirectHls`; segments need no token or
  Referer). The player page is the second hop, fetched in `_candidates`.
- **A page is a cam iff it embeds that player iframe AND its player page has an HLS
  `<source>`: decided by the check, NOT the URL.** Many cam pages have no "webcam" in
  the name; a URL filter silently dropped ~100. `_SKIP` only drops non-cams that *do*
  embed a demo player (homepage, demo index, product/widget pages).
- The player **page** serves a decoy without `Referer: camsecure.co.uk`, so
  `camsecure.co`/`.uk` are in `_REFERER_HOSTS`.
- A few cams embed third-party HLS; `rtsp.me` is skipped (its stub manifest passes
  liveness but segments 404).
- **Titles** come from the page `<title>` (boilerplate stripped, the "… from `<place>`"
  tail when it leads with boilerplate, the URL filename as a last resort). No
  category, so "Other".
- camscape and wildlife-trusts resolve camsecure embeds through this module's
  `player_iframe` / `hls_from_player`.
