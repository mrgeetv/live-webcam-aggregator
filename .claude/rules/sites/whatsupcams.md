---
paths:
  - "src/webcam_aggregator/sources/whatsupcams.py"
  - "tests/sources_whatsupcams_test.py"
---

# WhatsUpCams

whatsupcams.com, ~1450 Adriatic cams.

- **Cam list:** Yoast `webcams-sitemap*.xml` → its `/en/` cam pages. The sitemaps list
  every cam again in six other languages, and the English set holds every cam the
  others do.
- **Own cams.** A whatsupcams cam's page embeds `services.whatsupcams.com/wgt/<id>`.
  The snapshot thumbnails also carry ids but include the "nearby cams" strip's, so
  anchor on the widget only. Each id's `cdn-api/streams/<id>` JSON has an `hls.url`
  that is a **stable, tokenless, open** m3u8 (`DirectHls`, `hls:` key; no Referer or
  session anywhere, verified to the segment). The cdn-0NN host varies per cam, so the
  API call is the only id→URL mapping; the site's own player calls the same endpoint.
- A `404 No stream found` there is a retired cam whose page is left up (about 1 page in
  8).
- The tempting `/cdn-api/streams/` list endpoint returns a random sample: unusable.
- **Other providers.** About a quarter of the pages carry another provider's player
  instead (mostly YouTube, then direct m3u8, ipcamlive, feratel, in2thebeach). The
  standard ladder reads it from the player widget only (`_player`, up to the next
  Elementor widget), since the description below can link a YouTube channel or embed a
  promo that isn't the cam.
