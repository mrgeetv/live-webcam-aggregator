---
paths:
  - "src/webcam_aggregator/sources/resortcams.py"
  - "tests/sources_resortcams_test.py"
---

# ResortCams

resortcams.com, ~100 US-Southeast cams. WP sitemap → pages with an **open** Wowza HLS
(`stream.resortcams.com`) in static HTML; a fully tokenless chain, plain `DirectHls`,
no host-list entries. Pages with no static player yield nothing and drop.
