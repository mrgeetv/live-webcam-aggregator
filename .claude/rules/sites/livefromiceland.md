---
paths:
  - "src/webcam_aggregator/sources/livefromiceland.py"
  - "tests/sources_livefromiceland_test.py"
---

# Live from Iceland

~32 cams. The site serves **no sitemap** (`robots.txt` still names a `wp-sitemap.xml`
that 404s), so the index is the `webcam` post type's **WP REST collection**
(`/wp-json/wp/v2/webcam?per_page=100`): one call, well inside WP's per_page ceiling of
100. It carries the page url and title but NOT the player url, so the per-cam page
fetch stays. Those cam pages' ipcamlive iframe is **LiteSpeed lazy-loaded**
(`src="about:blank"`, real URL in `data-litespeed-src`), so the ladder's iframe rule
can't be trusted: a one-regex `_candidates` override greps the
`g0.ipcamlive.com/player/player.php?alias=` URL straight from the HTML.
