---
paths:
  - "src/webcam_aggregator/**/ozolio.py"
  - "tests/*ozolio*_test.py"
---

# Ozolio

ozolio.com, ~190 cams, mostly Hawaii.

- Yoast cameras-sitemap → `/explore/<CID>` pages; discovery scrapes only the `<title>`
  (the player is built client-side).
- `OzolioResolver` does the relay's 2-call session dance (`ses.api?cmd=init` →
  `cmd=open`). The gate is the **`document=` query param, not Referer/Origin
  headers**: a plain resolver fetch works.
- Reject `media != "LIVE"` and non-`/hls-live/` sources: those are canned media-library
  loops ("ROLL"), not cameras. Init's `outputs` already carry `media` and `formats`, so
  a loop or a cam without `M3U8` (some serve only stills or MJPEG, and an open for M3U8
  404s) is rejected before the open, naming why.
- An init 404 is a cam the relay no longer knows: the site's own player gets the same
  404.
- The relay host rotates per open and the Wowza session is minted for whoever fetches
  the manifest (the wetmet shape) → a short TTL (180s) and `ozolio.com` in
  `_PROXY_SEGMENT_HOSTS`.
