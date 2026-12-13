---
paths:
  - "src/webcam_aggregator/extractors/ipcamlive.py"
  - "src/webcam_aggregator/registry.py"
---

# ipcamlive

Route ipcamlive **`player/player.php` URLs and bare `www.ipcamlive.com/<alias>` share
pages** to the resolver; direct `s*.ipcamlive.com/.../stream.m3u8` (the majority) must
fall through to `DirectHls`, so the alias predicate is anchored to the apex/www host. A
share page carries neither `address`/`streamid` nor a link to the player (it builds the
player client-side), so the resolver rewrites it to
`g0.ipcamlive.com/player/player.php?alias=<alias>` rather than scraping it.
