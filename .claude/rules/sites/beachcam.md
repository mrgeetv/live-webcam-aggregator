---
paths:
  - "src/webcam_aggregator/**/beachcam.py"
  - "tests/*beachcam*_test.py"
---

# MEO Beachcam

beachcam.meo.pt, ~190 Portuguese cams. Blanket category **Beaches**: the few
lake/wake-park/city outliers beat ~190 Portuguese titles the English keyword fallback
would dump in "Other".

- **The token.** The page's `data-video-url` m3u8 (video-auth1.iol.pt) answers **403
  bare**: the JW player appends `?wmsAuthSign=<token>` from
  `services.iol.pt/matrix?userId=` (anonymous; a Wowza SecureToken that decodes to
  `validminutes=1440`, and one token plays every cam).
- The target and predisc key are the bare m3u8. `BeachcamResolver`, routed on that
  host, fetches the token at resolve time, holds it in-process for an hour and appends
  it, so a cam plays however long the catalogue has held it. The hour is the only
  bound on a token the CDN stops accepting, since a 403 manifest never reaches the
  resolver.
- A failed re-fetch keeps the token in hand until it is 23h old, retrying after a
  minute (a failure with no usable token is held a minute too, so a refresh's
  concurrent resolves don't each wait on a dead endpoint).
- `predisc_key` strips `wmsAuthSign`, so another source's tokened copy merges with the
  bare cam.
- Child and segment URLs carry a per-manifest-fetch Nimble session, so
  `video-auth1.iol.pt` is in `_PROXY_SEGMENT_HOSTS`.
- The ladder is bypassed (`_candidates` override) because every page footer links the
  site's YouTube channel, which the channel rule would emit as a bogus extra candidate
  per page.
- From a VPN egress its CloudFront 403ed requests offering `zstd` (see
  `.claude/rules/fetch.md`).
