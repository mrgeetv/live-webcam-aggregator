---
paths:
  - "src/webcam_aggregator/extractors/in2thebeach.py"
---

# in2thebeach

whatsupcams and worldcams embed **in2thebeach** cams as
`in2thebeach.es/callbacks/camviewer_ext2.php?id=<n>` pages whose inline script starts
the player with `loadWebcam('<m3u8>')`, so `In2thebeachResolver` reads it. The stream
is open HLS (no token, cookie or Referer), but the id-to-stream mapping lives only on
that page: the old direct `camserver*.in2thebeach.es/streams/` paths some pages still
embed answer an HTML notice to switch to the camviewer, and drop as `dead-manifest`.
