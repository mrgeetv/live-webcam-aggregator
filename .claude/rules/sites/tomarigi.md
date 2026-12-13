---
paths:
  - "src/webcam_aggregator/sources/tomarigi.py"
  - "tests/sources_tomarigi_test.py"
---

# tomarigi.me (とまり木)

~5400 cams: a curated all-YouTube directory, Japanese-branded but ~70% international.

- **Index:** the `/world/spots/<region>` listings (paginated `/<n>`, Japan under
  `asia`) are the complete one. The sitemap names them, and each listing's links to its
  neighbours and the other regions are followed too, so a page the sitemap lags on
  still gets read. The walk stops at 2000 listings or 50,000 cams, far above the site,
  with a WARNING, so listings that keep linking more pages can't run a refresh for
  ever.
- The other indexes (`/spots/<slug>`, `/spots/area/<pref>` (Japan only),
  `/world/country/<cc>` and the zh-tw/th mirrors) are all subsets.
- Scrape the listing's `href="/spot/<uuid>"` links, NOT its `ItemList` JSON-LD, which
  is truncated short of the links on the page. Both map views load from the site's
  `/api/`, which robots.txt disallows.
- The listings carry no YouTube id, so it costs one fetch per cam page: our
  second-heaviest source by request count. Each page's `VideoObject` JSON-LD carries
  the YouTube `embedUrl`, the name and the category, so there is nothing to extract
  from a player and every cam dedups on its `yt:` key; liveness rides the Data API
  batch.
- The names are YouTube's HTML-escaped titles, so the block is parsed as-is: decoding
  it first turns a `&quot;` into a bare quote that ends the JSON string, and the cam
  silently drops.
- **Category** is a Japanese word inside the LD **description**
  (`。<category>のライブカメラを…`), not a tag or a URL segment. 河川・道路 (~25% of the
  corpus) is deliberately left uncategorised, for the title fallback
  (`.claude/rules/categories.md`).
- Sampled 20 at random: 20/20 live, all with a `startDate` inside 3 days. The site
  prunes ended cams, so a large `yt-offline` share would be a signal, not the norm.
