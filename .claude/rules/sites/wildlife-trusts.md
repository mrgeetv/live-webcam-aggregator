---
paths:
  - "src/webcam_aggregator/sources/wildlife_trusts.py"
  - "tests/sources_wildlife_trusts_test.py"
---

# The Wildlife Trusts

Blanket category **Animals**. Two lists, unioned:

- the national `/webcams` index's featured **cards**, read structurally (a card's link
  is the cam page, or the YouTube video/channel itself, and its `card__title` is the
  name; the cam URLs share no naming pattern, so a URL keyword filter misses many);
- every regional trust's own **sitemap** (trusts from the `/wildlife-trusts` page's
  `itemprop="url"` links; `/sitemap.xml`, else the `robots.txt` `Sitemap:` line),
  filtered to cam-named paths and to the trust's own host, `www.` or not (trusts are
  listed either way). The sitemaps reach cam pages the index never links (Rutland's
  osprey cams, Essex's, Gloucestershire's).

Most cams are seasonal, so off-season most candidates are `yt-offline` drops: normal.

**Players.** Besides the standard ladder, every `iframe`/`script` tag is scanned for a
player URL, because the ladder reads at most one iframe, and only when it found no
YouTube or HLS URL on the page first:

- **camstreamer** (a wrapped YouTube, resolved at discovery so it dedups on `yt:`);
- **camsecure** (→ its HLS via `sources.camsecure.hls_from_player`, the camscape
  approach);
- a channel's `embed/live_stream?channel=` (→ `/channel/<id>/live`);
- consent placeholders (`data-src-cmplz`);
- each embed's `title`.

**Channel chrome.** Every trust page's chrome links the trust's YouTube channel, so a
*linked* channel `/live` is the cam only on an index card's page with nothing else.
Elsewhere it is chrome, and when that channel is live it duplicates a cam already
listed by video id.

**Naming.** A cam reached from several places comes out once per place, its `name_rank`
saying how well each names it (the page that embeds it, then a card, then a page that
links it), and `dedupe()` takes the best. Untitled YouTube embeds on a multi-cam page
take the video's title from YouTube's oEmbed (the Derby blog embeds Rutland's and
Holkham's cams). `angle_key` is the cam's key, never its position, so a stable id stays
with its cam when a page's embeds change.

**streamdays** (Essex badgers, Alderney gannets, Cumbria) is a tokened Wowza behind a
refreshing privacy player: an expected `no-extractor` drop.

**Transport.** The national site is fingerprint-gated (see `.claude/rules/fetch.md`),
so this source's Fetcher is `impersonate=True`; the trust sites are not gated. Plain
`http://` to the national site is challenged regardless, so keep it https.

It stays off the page cache, since it names a cam by comparing several pages.
