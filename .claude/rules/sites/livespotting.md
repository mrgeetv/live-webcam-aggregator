---
paths:
  - "src/webcam_aggregator/sources/livespotting.py"
  - "tests/sources_livespotting_test.py"
---

# livespotting.tv

~135 DACH/Adriatic cams. Hardcoded country pages list cam ids; each id's
`player.livespotting.com/v2/livesource/<id>?type=hub` JSON carries a **stable,
tokenless** `source` HLS on `cdn.livespotting.com` → `DirectHls`, `hls:` predisc key.
The edge appends a per-request `?session=` to child playlists, but segments work
without it (viewer analytics, not auth). Names are German, so the title-keyword
fallback mostly misses them.
