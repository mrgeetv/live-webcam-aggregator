---
paths:
  - "src/webcam_aggregator/sources/windy.py"
  - "tests/sources_windy_test.py"
---

# windy.com

A meta-aggregator that ramps to ~thousands of cams.

- **Enumeration:** the **keyless internal API**
  (`node.windy.com/webcams/v2.0/list?nearby=<lat>,<lon>&radius=250`, limit 25, offset
  paginates; no key, UA or Referer needed anywhere) covers the ~65k-cam corpus via a
  ~350 km grid scan, but carries **no live flag**.
- **Live-ness** is only visible on a cam's stream page
  (`webcams.windy.com/webcams/stream/<id>`): a ~170-byte stub means not live; otherwise
  a static wrapper with ONE entity-encoded iframe, the original provider's embed (~85%
  servable by existing extractors and dedup-keyed by the shared predisc rules).
- **Page cache.** One refresh can't scan and probe 65k pages politely, so windy is on
  the page cache with the grid scan as its index. The scan is stored as `page` rows
  with each cam's `listed_title`, and read again only once `page_index.due_at` passes
  (outside the page budget). The stream pages are the pages, an off-air stub an empty
  record, fetched up to a 3000 budget per refresh (every 2h, so ~36k stream pages a
  day). Coverage RAMPS over the first days and carries across a restart: growing
  counts are normal, not an outage.
- **Rescans.** A complete scan is due again in 7 days and drops the cams it no longer
  lists, in the same transaction that stamps it read. One that fell short (a failed
  list call, or more list calls than its ceiling allows; every grid point's first page
  is read regardless, and the WARNING says how many calls a complete scan needed) WARNs,
  adds its cams to the stored index and is due again in a day: a pacer breaker tripping
  mid-scan must not leave windy on a partial index for a week, nor a lasting shortfall
  rescan every refresh.
- A scan listing under half the stored index is short the same way until the second
  scan in a row: the cache's index-loss rule counted in scans
  (`page_index.shrunk_reads`, since the refreshes between scans reuse the index).
- A scan the store can't save is held in memory until due, so a failing store doesn't
  rescan the grid every refresh.
- The API is internal and unversioned: if windy gates it, the per-source stats/status
  seam is what will say so.
