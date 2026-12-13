---
paths:
  - "src/webcam_aggregator/sources/shareju.py"
  - "tests/sources_shareju_test.py"
---

# Share-Ju (its-i.com)

~475 Japanese cams.

- The ONE `/camera` index page carries a JSON-LD ItemList of every cam (name, YouTube
  embedUrl, page url, JP address, tags in the description): one fetch covers the site.
  Detail pages are JS-built and useless.
- `json.loads(strict=False)`: the blob has a literal newline in a string.
- Titles stay Japanese. The geo suffix is built by hand because `base._norm` strips
  non-ASCII, so `with_location_parts` would drop Japanese parts entirely.
- Tags map via `_TAG_CATEGORY` (guarded by a test against `categories._MAP`);
  town/scenic tags stay unmapped on purpose, and the geo title suffix files those under
  Travel & Events.
