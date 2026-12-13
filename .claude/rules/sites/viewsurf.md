---
paths:
  - "src/webcam_aggregator/**/viewsurf.py"
  - "tests/*viewsurf*_test.py"
---

# Viewsurf

viewsurf.com, ~1000 French cams.

- **The sitemap is the index AND the category seam** (`/univers/<slug>/vue/<id>-…`). A
  cam repeats once per univers, so it's fetched once per id, and its first listing's
  univers is its category; unknown slugs log once and pass through raw.
- **The merge key is `viewsurf:<uuid>`**, so another site's joada embed of the same
  cam, presentation params and all, merges with it.
- **Target:** the canonical joada embed
  (`platforms5.joada.net/embeded/embeded.html?uuid=…&type=…`, presentation params
  stripped).
- `ViewsurfResolver` GETs `platforms8/9.joada.net/api/videos/manifest/<uuid>` (the
  player rotates platforms6-12, but several are dead or have expired certs) → open HLS,
  no token or Referer. The delivery host is the API's per-call choice, so it resolves
  at serve time with a moderate TTL.
- `type=vod` cams are ~60s clips re-encoded every few minutes (ENDLIST: plays then
  stops, the feratel player-reconnect behaviour).
- "Panoramique HD" pages are photo cams and expected zero-candidate drops.
- Its fMP4 streams carry an `#EXT-X-MAP` init segment, and variants can answer a
  15-byte `#EXT-X-ENDLIST` (see `.claude/rules/serving.md`).
