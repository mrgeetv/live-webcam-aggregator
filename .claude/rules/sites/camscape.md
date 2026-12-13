---
paths:
  - "src/webcam_aggregator/sources/camscape.py"
  - "tests/sources_camscape_test.py"
---

# camscape

camscape aggregates from many providers.

- **Cam list:** the `webcam-sitemap*.xml` files named in `sitemap_index.xml`. They hold
  exactly the cams the category pages show as live, leaving out each page's "Gone
  quiet" box. The `/showing/` index is still fetched, only to log unmapped category
  slugs.
- **Streams.** On a cam page the `<script id="streams-data">` JSON is the source of
  truth (the rendered player shows only the active angle): one candidate per stream
  `url`. Most route to existing extractors (YouTube, ipcamlive, m3u8, feratel), plus
  the bespoke `earthcam` extractor (fetch page → grab its `.m3u8`; EarthCam 403s
  without a Referer, see `_REFERER_HOSTS` in `fetch.py`) and a twitch normalise
  (`player.twitch.tv/?channel=X` → `twitch.tv/X` → yt-dlp). ivideon, rtsp.me and
  angelcam are unservable, dropped.
- **Category and location** come from the cam page's `class="where-link"`
  `/showing/<cat>` and `/location/<loc>` links, never a bare `/showing/` match: every
  page's nav links the seasonal category (`/showing/christmas/`), which would tag every
  cam with it.
- **camsecure embeds are resolved to their `.m3u8` during discovery**
  (`_camsecure_hls`, reusing `sources.camsecure`'s `player_iframe` /
  `hls_from_player`; a cam-page embed costs one extra hop to its player). This happens
  at DISCOVERY, not in a serve-time extractor: the m3u8 is the `predisc_key` both
  sources share, so resolving early is what lets dedup merge camscape's copy with the
  camsecure source's instead of shipping the cam twice, and the m3u8 is NOT derivable
  from the embed URL (`cityair1.html` → `cityair.m3u8`, `portland_harbour_webcam.html`
  → `weymouthsailing.m3u8`, sometimes a different camsecure host). Worth the hops
  because camscape sees white-label camsecure players for third parties that are
  absent from camsecure's own sitemap. An embed that resolves to nothing keeps its
  original URL and stays a visible `no-extractor` drop.
- A hard ban here answers nothing at all: camscape drops the connection, so every fetch
  times out (`no connection` on the source line).
