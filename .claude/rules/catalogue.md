---
paths:
  - "src/webcam_aggregator/catalogue.py"
  - "src/webcam_aggregator/dedup.py"
  - "src/webcam_aggregator/models.py"
  - "tests/catalogue_test.py"
  - "tests/dedup_test.py"
  - "tests/models_test.py"
---

# The refresh phase: discover, liveness, guard, merge

Each source refreshes (discover, then liveness) on its own interval:
`Source.interval_hours`, declared on the source class, unless `SOURCE_INTERVAL_HOURS`
overrides it (`app._intervals_for`).

## Scheduling

- One scheduler thread (`catalogue.Scheduler.run_forever`) starts due sources, most
  overdue first, on a pool of `MAX_PARALLEL_SOURCES` workers, so total build
  concurrency stays ~cap × `SCRAPE_WORKERS` no matter how many sources exist.
- A source is due once its interval has passed since its last refresh **finished**,
  and never runs two refreshes at once, so one that overruns its interval doesn't
  restart the moment it ends.
- A source that crashes is isolated: it reuses its kept set, the rest proceed.

## The pipeline, in order

1. `Source.discover()` yields `Candidate`s, every title passed once more through
   `base.decode_entities` as it leaves the source.
2. **Liveness.** YouTube via the Data API batch; everything else via a
   **fetch-verified probe**: `make_liveness_check` actually fetches the HLS manifest
   (and a master playlist's first variant) and drops dead/404 and DASH cams. A cam is
   probed **once per distinct `target_url` across sources**: `catalogue.VerdictTable`
   is one process-wide table whose verdicts answer for `VERDICT_TTL_SECONDS` (~30 min,
   in memory only), so two sources carrying the identical URL inside that window share
   one probe and the verdict counts in each's stats. The key is `target_url`, NOT
   `predisc_key`: the merge identity is lossy (strips tokens, collapses feratel URL
   shapes), so sharing a verdict across it would apply one URL's result to a
   different one.
3. **Per-source empty-guard**, run when the refresh ends: keeps the previous kept set
   if a source collapses ≥50%, and needs 2 bad refreshes to accept.
4. **Merge after every refresh**, over every source's latest kept set (below).
5. Category exclusion; YouTube cams get their category from the Data API; scraped
   titles get the location appended (`with_location`).
6. `CatalogueEntry`s with a stable id, swapped into the `LiveCatalogue`.

Liveness is a **build-time** probe (the playlist must not list dead cams); the
serve-time resolve is separate and fresh, because tokens expire. Keep them apart.

## Merge

`dedupe()` is the one place repeats merge, whether a stream is on several pages of one
source or found by several sources: one stream is a shared `predisc_key`, or with none
the identical `target_url`. No source drops a repeated stream itself (fetching one page
once under several index URLs, or counting a page's repeated embed once when numbering
its angles, is index parsing, not a merge).

The merge is per field: a category we can map beats one we can't, a higher-ranked
source's beats a lower one's; the longest title wins (which is why the decode runs
first) unless both copies carry a `name_rank`, when the better-ranked copy gives the
title and the base.

## Stable ids

The id (the playlist's `tvg-id` and `/stream/<id>`) is a copy's `models.stable_id`
(source, page, angle). A merged cam keeps the id it was last served under for as long
as any of its copies is still there, the merge winner's own id first
(`dedup.assign_ids`, through the store's `cam_alias` map of each copy's id to its
cam's, written after each merge and keeping a gone copy's alias for
`ALIAS_KEEP_SECONDS`, so the id outlasts every copy being away at once). Otherwise the
id would follow whichever copy wins the merge, and change every time that source's
copy came or went.

## Threading and persistence

- The guard, the source's log line and the merge all run on the scheduler thread, one
  finished refresh at a time, so they need no lock. So does the commit after each
  refresh: the source's raw outcome, status, guard state, refresh times and whole kept
  set go to the store in one transaction, and a refresh cut short by a restart is
  simply lost.
- At startup the scheduler loads every stored source and merges at once, before the
  HTTP server starts, so the playlist and the `/stream/<id>` URLs players hold survive
  a restart. Only due sources refresh. A set older than `catalogue.STALE_INTERVALS` ×
  its interval (the same bound /health calls `overdue`), or stamped in the future, is
  dropped and that source starts as new. A restored `status` keeps a `still dead` run
  going without a fresh transition WARNING.
- On a true cold start the playlist serves from the first finished refresh and grows
  as the others land.
