---
paths:
  - "src/webcam_aggregator/**/hdontap.py"
  - "tests/*hdontap*_test.py"
---

# HDOnTap

hdontap.com, ~200 cams.

- Sitemap → `/stream/<id>/<slug>/` pages, each id fetched once (one cam can carry two
  slugs); `hdontap:<id>` is the merge key.
- A `<script id="player-data">` JSON blob marks a native-HLS cam: the candidate is the
  **page URL**, and `HdontapResolver` re-reads the blob at serve time, because the
  `streamSrc` HLS carries a per-page-fetch `t`/`e` token pair (~13h). BOTH params are
  required: a URL clipped at the JSON-escaped `&` 403s, hence `json.loads` on the
  blob rather than a regex over raw HTML.
- No blob → the standard ladder (~25% are YouTube embeds).
- The token may be IP-bound, so `hdontap.com` is in `_PROXY_SEGMENT_HOSTS`.
- Its DVR edges serve ~10h windows (~6000 segments), which the live-edge trim cuts.
