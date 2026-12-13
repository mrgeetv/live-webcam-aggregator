---
paths:
  - "src/webcam_aggregator/sources/feratel.py"
  - "src/webcam_aggregator/extractors/metatag.py"
  - "tests/sources_feratel_test.py"
---

# feratel

feratel.com, ~1000 Alpine/European cams, blanket **Travel & Events**.

- **Cam list:** the portal's `sitemap-0.xml` lists the
  `/en/webcams/<country>/<region>/<slug>-<cam id>` detail pages: the complete portal
  list (crawling every country/region page, the topic pages and FlyingCams reaches no
  cam it lacks).
- **The page's OWN cam is the id its URL ends in**, never read off the markup: the main
  player and the "nearby" carousel are both plain `src=` webtv iframes, and an
  Astro-props scan is unreliable (some pages carry no props blob for their own cam).
  `_LOC` admits only URLs ending in `-<id>`, and the page fetch is only for the
  `<title>` name.
- **Candidates** are the canonical `webtv.feratel.com/webtv/?cam=<id>` (metatag /
  og:video path).
- **feratel serves panorama-sweep MP4s, not streams:** ~35MB/1080p clips about a
  minute long (FlyingCams up to 4K), re-recorded every ~5-10 min per cam. An ended clip
  is NORMAL: players that reconnect to `/stream/<id>` replay or refresh it. Measured:
  old clip URLs keep answering 206 after rotation, so mid-play rotation can't cut a
  viewer off.
- An offline or still-image-only cam (~1 in 5; the player shows feratel's error picture
  and "No current video available", and its archive mode `t=13` has no video either)
  has og:video **metas** but no content URL → a clean `resolve-failed` drop.
- **`predisc_key` is `feratel:<cam id>`** (in `base.predisc_key`): the id is the
  identity across the webtv/webtvfc URL shapes third-party embeds carry, which is also
  why the registry predicate is `.feratel.com/webtv/`. webtvfc pages serve the same
  og:video; a `webtvfc` URL WITHOUT the portal's `pg=` param resolves to the per-clip
  GUID form, which is fine. The `stsfc001…/streams/latest/` URLs in the portal's Astro
  props are not streams: they 301 back to the portal page, or 410.
- Every other source's feratel embed is canonicalised to the same URL at the extraction
  seam (`.claude/rules/sources.md`).
- feratel's player host blocks an IP by dropping or refusing connects, which the pacer
  counts as shedding.
