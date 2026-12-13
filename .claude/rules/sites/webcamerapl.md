---
paths:
  - "src/webcam_aggregator/sources/webcamerapl.py"
  - "tests/sources_webcamerapl_test.py"
---

# webcamera.pl

~600 Polish cams.

- **Enumeration:** the `/mapa` `MAP_MARKERS` JSON **unioned with** the five top-level
  `/kategoria,<slug>` listings. The map alone misses ~40% (most ski cams), and the
  listings carry the category (priority-ordered, first match wins).
- The page's inline `"video_src"` is the HLS URL **ROT13-encoded**, decoded at
  discovery → `DirectHls`.
- Nimble mints a `nimblesessionid` per manifest fetch that must survive into segments
  (the wetmet shape), so `webcamera.pl` is in `_PROXY_SEGMENT_HOSTS`.
- Playlist/PREMIUM compilation feeds are skipped: one shared rotating stream means
  dups, and they're paywalled.
- A master can keep answering 200 while its chunklist 404s, which the variant probe
  catches.
