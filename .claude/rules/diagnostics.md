---
paths:
  - "src/webcam_aggregator/app.py"
  - "src/webcam_aggregator/catalogue.py"
  - "src/webcam_aggregator/fetch.py"
  - "src/webcam_aggregator/serving.py"
  - "src/webcam_aggregator/logging_redaction.py"
  - "src/webcam_aggregator/sources/base.py"
  - "src/webcam_aggregator/sources/youtube_api.py"
  - "tests/logging_redaction_test.py"
---

# Diagnostics and logging

Failures aggregate at four seams, so a new source or extractor is diagnosable with no
extra work. DEVELOPMENT.md (*Catalogue & resolve logging*) shows what each line looks
like.

## Why blocks hide, and what that means for the seams

Anything that changes the egress IP (a VPN, a new host, a proxy) can get a scraper
blocked (and kills the Data API's pooled connection: see
`.claude/rules/youtube.md`), and the block does not look like an error:

- A **total block produces very few requests**: a source that can't read its index
  never reaches its cam pages (skyline manages a dozen fetches), so anything ranking
  failures globally buries the worst outages.
- A block **can return HTTP 200** (a challenge or consent page), so "0 failed" is not
  the same as "nothing wrong": fetched-ok-but-extracted-nothing needs its own warning.
- A gradual decline rather than a cliff points at progressive challenge/rate-limiting
  rather than a hard IP ban.
- A hard ban can also answer nothing at all (camscape drops the connection): every
  fetch times out, which the source line flags as `no connection`, and only a fetch
  from another network tells it from an outage.

## The four seams

1. **Per-source fetch stats.** Each source gets its **own `Fetcher` carrying its own
   `FetchStats`** (wired in `app._build_sources`' `_source_fetcher`; the keys must
   match `Source.name`, and a startup check raises if they don't), and `catalogue`
   reports that source's fetch outcome on its own `kept / discovered` line. Per-source,
   NOT global, for the reasons above.
2. **Liveness reasons.** The probe returns a **reason** (`models.NO_EXTRACTOR` /
   `RESOLVE_FAILED` / `DEAD_MANIFEST` / `UNREACHABLE` / `YT_OFFLINE`, optionally
   `":<detail>"`) that `filter_source` counts.
3. **Cross-source fetchers and the pacer.** The liveness fetchers (resolver and probe)
   carry their own named `FetchStats`, and the pacer counts per-host penalties and
   backoff. Both are drained on an hourly timer (`app._report_last_hour`) into one
   `last hour:` INFO line each, since no single build spans every source.
4. **The serve path.** Every request it refuses or relays as an upstream error logs a
   WARNING naming the entry id, the `loggable()` target or upstream, and why: the
   resolve error (`logging_redaction.describe_error`, kept on the negative cache entry
   so each request it answers carries it: `ResolveCache.get` returns a `Lookup`), the
   fetch outcome label, the upstream segment status, or a bad signature (the signing
   key is per-process, so a restart produces a burst of them). A failed retry
   re-resolve, which still serves the cached URL, logs its error the same way.
   - These lines fire per player request, and a failing cam repeats itself every few
     seconds per viewer, so `serving.RepeatLimiter` admits each (line, stream, reason)
     once a minute and the next one to log counts the repeats since.
   - The id in `/m` and `/s` comes from the request path, checked only by the signature
     (which covers the id and the upstream URL together, so one cam's URL can't act on
     another), so a line echoes it only in the shape we issue. The lines a client can
     trigger without a valid URL (bad signature, unknown id) share one key across all
     ids: made-up ids can't flood the log or grow the limiter.

All of this detail is LOG-ONLY. `/health` stays a compact WHAT summary: per-source
`kept`/`discovered`/`crashed`/`status` plus `last_refresh_at`/`last_refresh_seconds`/
`interval_hours`, built by `app.source_status_for` (`overdue` = last refresh finished
over 2× its interval ago, unhealthy like `dead`), plus the store's `store`.

## URLs in logs

- Log **hostnames** in aggregates; full URLs only via `serving.loggable()`, which keeps
  the query string at DEBUG only. At INFO it trims through
  `logging_redaction.trim_url`: the params that name a cam stay, on the site they name
  it on (`_ID_PARAMS`: YouTube's `v=`, feratel's `cam=`), and googlevideo's path, which
  carries our egress IP and the signature, is cut to route, video id and format
  (`itag/<n>`).
- The `resolve-failed:<detail>` strings have every URL they quote trimmed the same way,
  query and all (`trim_urls(..., keep_ids=False)`), before they reach the INFO
  aggregate, since an extractor error often quotes its target URL, token and all.
- The shared resolver error messages (`app._resolver_get` / `_baltic_post`) carry the
  fetch outcome label but deliberately NO URL, so one failure mode aggregates as one
  detail bucket instead of thousands of URL-prefix ones.

## Credentials never reach the logs

googleapiclient puts the developer key in the request URI, and `HttpError.__str__`
(which IS its `__repr__`) prints that URI, so `log.exception` on any Data API failure
writes `YOUTUBE_API_KEY` to disk (a traceback ends in `str(exc)`). Log a
googleapiclient error as `type(exc).__name__` plus
`logging_redaction.scrub(str(exc))`: never `log.exception` it, never `%s` it raw.

`RedactingFilter` is the backstop, not the primary defence: fix the call site too. It
is installed on each root **handler** (the container log's in `main()`, the log file's
in `log_to_file`), because a logger's filters only see records logged directly on it
and every module uses a child logger; a new handler needs its own.

## The log file

The log is copied to a rotating `/data/webcam-aggregator.log` (`app.log_to_file`,
10 MB × 5 kept), because a recreated container loses its Docker log: the same lines as
the container log (stderr) at the same `LOG_LEVEL`. It doesn't depend on the store: it
opens whenever the file can, and a file that can't open logs a WARNING and leaves the
container log as the only one. A write that fails later logs one WARNING and one INFO
when it heals (`app._LogFile`), never the stdlib's traceback per line, which on a full
disk would bury the container log.
