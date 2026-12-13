---
paths:
  - "src/webcam_aggregator/sources/explore.py"
  - "tests/sources_explore_test.py"
---

# explore.org

- **Source: `streams.json`** (`d3ll4jl6s7s24a.cloudfront.net`; the `id_in` filter is
  ignored, and one call returns all ~160). Keep `state == "live"` with a `.m3u8`
  `playlistUrl` (~120): a direct HLS on explore's **MediaMTX** edges
  (`mediamtx-N.<region>.gcp.prod.explore.org:8888`), served by `DirectHls`.
- **Sessions.** No token or Referer, but MediaMTX answers the first manifest fetch with
  a cookie-check 302 (to `?cookieCheck=1`) and then mints a session that every child
  playlist and segment must carry and that is **checked against the client IP**. So
  `gcp.prod.explore.org` is in `_PROXY_SEGMENT_HOSTS`; the session rides in the URL as
  `session=` only because the serve-time fetcher is cookieless.
- **One session per client IP.** The edges behave as if they hold ONE HLS session per
  client IP: opening another evicts the earlier one, whose next child fetch answers 401
  `authentication error`. Fetched one at a time every cam plays; two at once already
  401s some, and a pause between master and child makes it far worse. That is why
  liveness never drops a cam on a 401 variant.
- **When the source drops to `dns-error`:** the CloudFront hostname lives in the site's
  Next.js bundle; grep the `/_next/static/chunks/*.js` of `explore.org/livecams` for
  `streams.json`.
- **`streams.json` is complete.** The site's own catalogue
  (`omega.explore.org/api/initial?contenttype=livecams` → camgroups → feeds, each
  feed's `get_livecam_info.json` carrying a `stream_id`) maps every online feed to exactly one
  `live` stream, and its offline/inactive feeds to `on_demand` or absent ones. No
  YouTube-only live cams exist outside the feed.
- **HLS, not YouTube, on purpose:** explore embeds each cam's YouTube from its
  **partner** channel, so there's no single channel to enumerate. Trade-off: cams also
  on YouTube can't dedup (the `hls:` key won't merge a `yt:` one), accepted as a small,
  bounded overlap.
- No category in the feed, so "Other".
