---
paths:
  - "src/webcam_aggregator/categories.py"
  - "tests/categories_test.py"
---

# Category mapping

Mapping lives in `categories.py` (`_MAP`). YouTube categories come from the Data API
(`videos.list` categoryId) and pass through; everything else maps to the unified
taxonomy.

## The two miss cases

`map_category` splits them:

- a source that gave **no** category → "Other";
- a source that gave one we **don't recognise** → **"Unmapped Category"** (a distinct
  group, visible in the player) plus a once-per-process `WARNING` naming the raw value,
  so a missing mapping surfaces instead of hiding in "Other".

Sources that pre-map slugs (`camscape`, `skyline`) pass an unknown slug through raw so
it reaches that path, and **crawl their category index first** (camscape's
`/showing/`, skyline's `/en/categories.html`), logging slugs absent from their slug
map. worldcams and cxtvlive have no clean index, so they surface unmapped categories
per-stream via `map_category`.

## The title fallback

A cam that still lands in **"Other"** (the source gave no category) gets a last-resort
**title fallback** (`category_from_title`, applied in `catalogue._to_entry` **only**
when the mapped category is "Other", never over a real or "Unmapped" one):

- ordered keyword rules over the cam **name** (the part before the `with_location`
  " — geo" suffix, so a region in the geo can't false-trigger), first match wins (a
  species or "harbour" beats a generic "street" or "city");
- failing that, a name carrying a `City, Region, Country`-style geo is a place view →
  **"Travel & Events"**.

Keep `_TITLE_RULES` GENERAL: real category words, not one-off cam names. An
import-time guard raises if a rule names a category outside `ALL_CATEGORIES`.

**Extending `_TITLE_RULES` is a first-class option, not a last resort.** When a
source's own category straddles two of ours (tomarigi's 河川・道路 is half river
gauges, half road junctions, plus a long tail of neither), leave it uncategorised and
let the fallback decide per cam: one blanket mapping would be wrong for a quarter of
that source.

The rules are NOT English-only (whole sources are Japanese). Non-Latin keywords have
three requirements:

- **No `\b`** around them. Japanese is unspaced, so `\b国道\b` cannot match 国道17号
  (the digit after 道 is a word char); each rule alternates a boundary-free group
  beside its English `\b(...)\b` one.
- Prefer **multi-character tokens**, because a lone kanji is usually also a place name
  (港 sits inside 空港 and 港区).
- Where a lone kanji is unavoidable (川/湖/滝: water cams are named for their river,
  lake or fall), guard it by **what follows**: 旭川市/湖西市/滝沢市 run on into more
  name, a watercourse does not.

## Excluding categories

`EXCLUDE_CATEGORIES` (config) post-filters the built catalogue by mapped category,
across all sources. The full excludable set is `categories.ALL_CATEGORIES`; a test
guards that the README list matches.
