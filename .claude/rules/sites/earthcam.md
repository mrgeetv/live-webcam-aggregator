---
paths:
  - "src/webcam_aggregator/**/earthcam.py"
  - "tests/*earthcam*_test.py"
---

# EarthCam

- **Source: the mapsearch JSON API** (no HTML scrape): `get_locations_network` (its own
  cams) plus the global-bbox `get_locations` (the whole map, partners included).
- It's a meta-aggregator: ~4000 mapped cams across 2400+ one-off sites. So
  `EarthCamSource._routable` keeps only URLs that hit an existing extractor: EarthCam's
  own geographic pages (`/usa/` and `/world/` resolve; `/clients/`, `/top25/` and
  `myearthcam.com` roots don't) plus partner YouTube, balticlivecam, ipcamlive and
  direct HLS. The long tail (gov traffic cams are static JPEGs, and the one-off sites)
  is dropped.
- The API and the cam pages need the `earthcam.com` Referer (`_REFERER_HOSTS`).
- The feed carries no content category, so every cam is "Other".
- The `earthcam` extractor fetches the page and grabs its `.m3u8`; segments are relayed
  (`earthcam` in `_PROXY_SEGMENT_HOSTS`).
