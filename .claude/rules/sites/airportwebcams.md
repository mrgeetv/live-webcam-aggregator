---
paths:
  - "src/webcam_aggregator/sources/airportwebcams.py"
  - "tests/sources_airportwebcams_test.py"
---

# airportwebcams.net

~700 pages.

- Enumerate via the "by webcam speed" index's Streaming section; the full A-Z would add
  ~2000 still-image pages.
- Pages link each camera's **YouTube channel**, not a video id → one candidate per
  channel as `youtube.com/<channel>/live`, resolved to the current stream by yt-dlp.
- Channels under the "Live streamers with regular broadcasts" heading are sometimes-live
  spotters, skipped unless the page has nothing else.
- A large `resolve-failed: channel is not currently live` share is NORMAL here (~40-60%
  kept), and each candidate costs a yt-dlp resolve: watch the yt-dlp bot-check bucket
  if build volume grows.
- Being resolved at liveness, this is the one source that collapses when yt-dlp's
  n-challenge solver breaks (`.claude/rules/youtube.md`).
