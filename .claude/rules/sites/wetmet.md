---
paths:
  - "src/webcam_aggregator/extractors/wetmet.py"
---

# WetMet widgets

camscape and cxtvlive embed **wetmet** widgets
(`api.wetmet.net/widgets/stream/frame.php?uid=`). The frame's inline script assigns the
master playlist to `var vurl`, so `WetmetResolver` just reads it. Wowza/Nimble signs it
(`wmsAuthSign` plus a `nimblesessionid` minted for whoever fetched the manifest) and
both propagate into the segment URLs; a segment stripped of its query 404s. So
`wetmet.net` is in `_PROXY_SEGMENT_HOSTS`, and the `Resolved` carries a short TTL
rather than being cached indefinitely.
