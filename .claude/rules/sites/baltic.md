---
paths:
  - "src/webcam_aggregator/extractors/baltic.py"
---

# Baltic Live Cam

Baltic's admin-ajax POST needs `Referer` = the **site origin** (`origin_of`), not the
ajax URL: a wrong Referer 403s silently. Segments are relayed (`balticlivecam` in
`_PROXY_SEGMENT_HOSTS`).
