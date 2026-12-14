# Development Guide

This guide covers local development setup for contributors and developers who want to build and test changes locally.

## Prerequisites

- Docker and Docker Compose
- [uv](https://docs.astral.sh/uv/) (dependencies, tests and the pre-commit hooks)

## Local Development Setup

### Clone and Configure

```bash
git clone https://github.com/mrgeetv/live-webcam-aggregator.git
cd live-webcam-aggregator

# Copy environment template
cp .env.example .env

# Edit .env and add your YouTube API key
```

### Using Docker Compose

Docker Compose is recommended for local development as it rebuilds from source:

```bash
# The store's directory, writable by the container's user (see README "Persistent
# data"). Without the chown, Docker creates it root-owned and the app runs storeless.
mkdir -p data && sudo chown 65532:65532 data

# Start the service
docker compose up -d

# View logs
docker compose logs -f

# Restart after code changes
docker compose down && docker compose up -d --build
```

**Playlist URL:** `http://localhost:23457/playlist.m3u8`

### Environment Variables

Configure these in your `.env` file or pass directly to docker-compose.

> **Adding a new var?** It must also be added to `docker-compose.yml`'s `environment:`
> list. Compose does **not** forward `.env` automatically — a var that's documented but
> not listed there is silently ignored, and the app falls back to its built-in default.
> Use the `${VAR:-}` form; blank is treated as unset, not as an invalid value.

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `DATA_DIR` | `./data` | **Compose only** (not in `environment:`): the host directory mounted at `/data` for the store and the log file |
| `EXCLUDE_CATEGORIES` | (none) | Comma-separated categories to drop across all sources (case-insensitive) |
| `LOG_LEVEL` | `INFO` | Logging verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `MAX_PARALLEL_SOURCES` | `4` | How many source refreshes (discover + liveness) run at once (min 1); total concurrency ≈ this × `SCRAPE_WORKERS` |
| `PROXY_YOUTUBE` | `false` | `true` proxies YouTube through the server (survives the ~6h token expiry, trims DVR to the live edge); `false` (default) redirects players direct to YouTube (lower latency, stops at token expiry; a player retrying a stream that failed gets a freshly resolved one) |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Base URL used in playlist and manifest links |
| `SCRAPE_WORKERS` | `min(16, cpu×4)` | Per-source concurrency for scraping + liveness; refreshes also run in parallel, so peak concurrency ≈ this × the number running at once. A host answering 429/503, or refusing connections, is backed off adaptively (see *Per-host pacing*), so the effective rate to that host can drop below what this implies |
| `SOURCE_BUDGET` | (none) | `name=pages,…` caps on a page-scraping source's fresh cam-page fetches per refresh (its `budget`, uncapped by default except windy's 3000); an unknown name, a source off the page cache, or a bad value warns and that source keeps its default |
| `SOURCE_INTERVAL_HOURS` | per source | `name=hours,…` overrides of each source's refresh interval (its `interval_hours`); an unknown name or bad value warns and that source keeps its default |
| `SEARCH_QUERY` | built-in webcam query | YouTube search terms (`\|`=OR, space=AND, `-`=exclude) |
| `YOUTUBE_API_KEY` | (required) | YouTube Data API v3 key |
| `YOUTUBE_BITRATE_CAP` | `true` | `true` makes yt-dlp prefer an HLS format of at most ~4.7 Mbps (a light 1080p30; a 1080p60 or a heavy ~5.4 Mbps 1080p30 steps down a level), falling back to the best HLS; `false` always takes the best. Covers every yt-dlp cam: YouTube, Twitch, Dailymotion |

### Using the Run Script

A helper script is provided for common operations:

```bash
# Build and run with cache
scripts/run.sh

# Build without cache (clean build)
scripts/run.sh --no-cache
```

## Docker Hardened Images (DHI)

This project uses [Docker Hardened Images](https://www.docker.com/blog/docker-hardened-images-for-every-developer/) in CI/production for enhanced security. DHI images are minimal, pre-hardened containers with reduced attack surface.

### Local Development

Local development uses standard Python images (no authentication required). The `docker-compose.yml` overrides the Dockerfile defaults to use `python:3.15-alpine3.24`, Alpine like the DHI images: the local image's SQLite must be at least 3.51.3, the store's floor, or the app runs storeless:

```bash
docker compose up -d
```

### CI/Production

CI builds use DHI images from `dhi.io`, requiring authentication. Repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` must be configured in GitHub.

### Image Variants

| Stage   | Image                                    | Purpose                                  |
|---------|------------------------------------------|------------------------------------------|
| Build   | `dhi.io/python:3.15-alpine3.24-sfw-dev`  | Has pip for installing dependencies      |
| Runtime | `dhi.io/python:3.15-alpine3.24`          | Minimal, no pip (reduced attack surface) |

The runtime stage takes its CA bundle (`/etc/ssl/certs/ca-certificates.crt`) from the build stage, because the runtime variant can lag the `-dev` one on `ca-certificates`.

### Base Image Updates

DHI republishes patched images under the same tag, which on its own never rebuilds
ours. `.github/workflows/base-images.yml` runs daily at 06:00 UTC (or by hand) and
rebuilds the **latest release tag** (not main's HEAD) when its published image was
built on other base digests or from another commit, re-pushing `latest`, `vX`,
`vX.Y` and `vX.Y.Z`; older releases' tags and prereleases (`:beta`) are never
rebuilt. It also keeps one issue open, *Newer DHI base image tags available*, while dhi.io carries a newer
python/alpine tag than the Dockerfile uses. It opens labelled `dependencies`,
`docker` and `ready-for-agent`; those bumps are manual (see *Bumping the Python
version* in `.claude/rules/dependencies.md`), and the issue closes itself once they land.
Dependabot bumps deno's version weekly, holding back majors, and the uv image the
build stage uses to export `uv.lock`.

## Pre-commit Hooks

This project uses pre-commit hooks for code quality. pre-commit is in the project's
dev dependencies; install the hooks before making changes:

```bash
uv sync
uv run pre-commit install
```

Hooks will run automatically on commit, checking:

- Python formatting and linting (ruff, configured in `pyproject.toml`)
- Shell script validation (shellcheck)
- Dockerfile linting (hadolint), and that its pinned image tag matches its `rev:`
- Markdown formatting (markdownlint)
- Conventional commit messages
- Type checking (basedpyright)
- **Tests + coverage (pytest)**: runs the full suite with a coverage floor when
  `src/`, `scripts/`, `tests/`, `pyproject.toml` or `uv.lock` change
- **Dead-code detection (vulture)**: flags unused functions/attributes on `src/`
- **Lockfile (uv-lock)**: `uv.lock` still matches `pyproject.toml`

> **Note:** the Python hooks run through `uv run --locked`, from the project's
> `.venv` with the versions in `uv.lock`, so no venv activation is needed to commit.
> The same checks run in CI on every pull request, so nothing merges without the
> tests passing.

To run hooks manually:

```bash
uv run pre-commit run --all-files
```

## Testing

The test suite is **fully offline** (no network or API key needed). `uv sync`
creates `.venv` with the runtime and dev dependencies from `uv.lock`, then:

```bash
uv run pytest                                                      # run the suite
uv run pytest --cov=webcam_aggregator --cov-report=term-missing    # with coverage
```

Dependencies live in `pyproject.toml` (runtime under `[project]`, test and lint
tooling in the `dev` group), pinned exactly, and resolved into `uv.lock`. Change one
with `uv add <pkg>==<version>` (`--dev` for tooling), which updates both files.

The suite runs in **parallel** via `pytest-xdist` (`-n auto`, one worker per CPU, so
it adapts to whatever box you're on); run `uv run pytest -n 0` to go serial (e.g. for `pdb`).

The same `pytest` + coverage floor runs as a pre-commit hook (when `src/`, `scripts/`,
`tests/`, `pyproject.toml` or `uv.lock` change) and in CI, so a failing test blocks the commit and
the merge. Test files are named `*_test.py` (enforced by the `name-tests-test` hook).

## Project Structure

```text
live-webcam-aggregator/
├── src/
│   └── webcam_aggregator/      # application package
│       ├── __main__.py         # Entry point (python -m webcam_aggregator)
│       ├── app.py              # App wiring, /health and the HTTP handler
│       ├── config.py           # Environment variable config
│       ├── models.py           # Data contracts and stream models
│       ├── fetch.py            # HTTP fetch: SSRF guard, per-host pacing, stats, browser-fingerprint transport
│       ├── hosts.py            # Host matching (`on_host`): the one check of which site a URL is on
│       ├── registry.py         # Extractor registry
│       ├── dedup.py            # Deduplication and field merge
│       ├── categories.py       # Category taxonomy mapping
│       ├── catalogue.py        # Refresh scheduler, liveness verdicts, empty-guard, merge
│       ├── cache.py            # Resolve cache (TTL, LRU, negative caching)
│       ├── serving.py          # Playlist render, manifest gate + manifest/segment proxy
│       ├── signing.py          # HMAC signing of proxied manifest/segment URLs
│       ├── store.py            # SQLite store: connections, transactions, migrations
│       ├── store_migrations.py # The store's schema, as append-only migration steps
│       ├── extractors/         # Stream URL extractors
│       │   ├── ytdlp.py        # yt-dlp extractor
│       │   ├── direct_hls.py   # Direct HLS link extractor
│       │   ├── metatag.py      # HTML meta-tag extractor
│       │   ├── baltic.py       # Baltic Live cam extractor
│       │   ├── beachcam.py     # MEO Beachcam extractor (bare m3u8 + minted iol.pt token)
│       │   ├── ipcamlive.py    # IPCamLive extractor
│       │   ├── earthcam.py     # EarthCam extractor (page -> HLS)
│       │   ├── hdontap.py      # HDOnTap extractor (cam page player-data -> tokened HLS)
│       │   ├── in2thebeach.py  # in2thebeach camviewer page -> open HLS
│       │   ├── ozolio.py       # Ozolio extractor (relay session API -> Wowza HLS)
│       │   ├── skyline.py      # SkylineWebcams extractor (cam page -> hd-auth HLS)
│       │   ├── viewsurf.py     # Viewsurf extractor (joada embed uuid -> HLS)
│       │   └── wetmet.py       # WetMet widget frame -> signed Wowza HLS
│       └── sources/            # Stream discovery sources
│           ├── base.py         # Source protocol, extraction ladder, the HtmlScraperSource crawl
│           ├── youtube_api.py  # YouTube Data API v3 source
│           ├── worldcams.py    # worldcams.tv scraper source
│           ├── cxtvlive.py     # CXTV Live scraper source
│           ├── airportwebcams.py  # airportwebcams.net -> YouTube channel-live cams
│           ├── beachcam.py     # MEO Beachcam scraper source (bare iol.pt HLS)
│           ├── camscape.py     # Camscape aggregator scraper source
│           ├── camsecure.py    # CamSecure scraper source (sitemap -> direct HLS)
│           ├── earthcam.py     # EarthCam mapsearch API source
│           ├── explore.py      # explore.org streams.json source (direct HLS)
│           ├── feratel.py      # feratel.com portal scraper source (webtv -> MP4)
│           ├── hdontap.py      # HDOnTap scraper source (sitemap -> page-URL targets)
│           ├── livefromiceland.py  # Live from Iceland scraper source (ipcamlive embeds)
│           ├── livespotting.py # livespotting.tv player-API source (direct HLS)
│           ├── ozolio.py       # Ozolio scraper source (sitemap -> explore-page targets)
│           ├── page_cache.py   # Discovery cache: page records, selection, budget, guards
│           ├── resortcams.py   # ResortCams scraper source (sitemap -> direct HLS)
│           ├── shareju.py      # Share-Ju (its-i.com) JSON-LD index -> Japanese YouTube lives
│           ├── skyline.py      # SkylineWebcams sitemap -> cam pages (own HLS / YouTube)
│           ├── tomarigi.py     # tomarigi.me region listings -> per-spot JSON-LD YouTube cams
│           ├── viewsurf.py     # Viewsurf scraper source (sitemap -> joada embeds)
│           ├── webcamerapl.py  # webcamera.pl scraper source (ROT13 config -> direct HLS)
│           ├── whatsupcams.py  # WhatsUpCams sitemap -> cdn-api direct HLS
│           ├── wildlife_trusts.py  # The Wildlife Trusts index + trust sitemaps -> cams
│           └── windy.py        # windy.com keyless API -> original providers' embeds
├── scripts/                    # Helper scripts
│   ├── run.sh                  # Docker build/run script
│   ├── base_images.py          # Base-digest label, rebuild check + newer DHI tags (base-images.yml)
│   ├── check_hadolint_pin.py   # pre-commit: hadolint's image tag matches its rev
│   └── check-python-version.sh
├── docs/agents/                # Agent-skill config: issue tracker, triage labels, domain docs
├── tools/release/              # semantic-release + plugins (lockfile) and run.mjs, which release.yml runs
├── .github/workflows/          # CI/CD pipelines
├── Dockerfile                  # Container definition
├── docker-compose.yml          # Development compose file
├── pyproject.toml              # Dependencies (runtime + dev group), ruff + vulture config
└── uv.lock                     # Locked dependency versions, every one hashed
```

## Port Configuration

- **Internal port:** 8000 (fixed; remap on the host side via the compose port mapping)
- **Docker Compose port:** 23457 (mapped from 8000)

The HTTP server serves `/playlist.m3u8`, `/health`, and `/stream/<id>`
(on-demand resolve + HLS manifest proxy) endpoints.

## Debugging

### Log Levels

Set `LOG_LEVEL` in your `.env` file to control logging verbosity:

```bash
# In .env file
LOG_LEVEL=DEBUG
```

Available levels: `DEBUG`, `INFO`, `WARNING`, `ERROR`

### Catalogue & resolve logging

**`INFO` is enough to diagnose a failing source** — `DEBUG` is for writing extractors,
not for incidents. Each source logs one line when its refresh ends, carrying the fetch
outcome and the drop breakdown:

```text
skyline: 1668 kept / 2566 discovered — dropped 898 (612x dead-manifest, 210x resolve-failed)
skyline: no extractor for 76 candidate(s) — top hosts: 40x rtsp.me, 20x ivideon.com
skyline: top resolve failures — 214x yt-dlp failed: ERROR: [youtube] Sign in to confirm you're not a bot
```

A source that comes back empty says **why**, at `WARNING`, in one of these shapes:

```text
skyline: 0 kept / 0 discovered — 12 fetched, 0 ok (12x http-403 www.skylinewebcams.com)
camscape: 0 kept / 0 discovered — 2 fetched, 0 ok (2x timeout www.camscape.com): no connection (an IP block, or the site down?)
skyline: 0 kept / 0 discovered — 12 fetched ok but extracted 0 URLs (site layout changed, or a soft block returning 200?)
cxtvlive: 0 kept / 0 discovered — 44 fetched, 42 failed: 42x http-403 www.cxtvlive.com; the 2 ok extracted 0 URLs (site layout changed, or a soft block returning 200?)
```

The second is a site that never answered: every fetch timed out or was refused at
the connection, which from one host looks the same whether the site dropped our IP or
is down; fetch it from another network to tell. The last two are what a pure failure
counter can't see: a Cloudflare/consent interstitial is an HTTP 200, so "0 failed"
would be true and completely misleading. They also cover a site redesign. cxtvlive,
whose index has come back empty during refreshes for no known reason, also says what
each index answer held when it listed no cams:

```text
cxtvlive: sitemap answered but listed no cams: 4922 bytes, starting '<!DOCTYPE html>...'
```

Fetch outcomes are counted **per source** (each source
has its own `Fetcher`), because a fully blocked source makes very few requests — skyline
manages a dozen — so a global "top failing hosts" view would rank it below healthy sources'
routine dead-cam probes. Outcome labels: `ok`, `http-<status>`, `timeout`, `conn-error`,
`dns-error`, `blocked-ip`, `bad-scheme`, `too-large`, `too-many-redirects`,
`redirect-no-location`, `unexpected-redirect`, `host-backoff` (refused without a
request — the host's backoff breaker is open, or the wait would exceed ~30s; see
*Per-host pacing* below). `timeout` also covers a fetch that outlived its whole-exchange
deadline (the connect timeout plus four read timeouts, 85s by default): a host sending
its answer a byte at a time.

Each source also carries a coarse `status` (`ok` / `degraded` / `dead`). A **change**
logs one line, so `grep WARNING` reads as an incident timeline rather than the same
line every refresh — and a source at zero warns on **every** refresh it stays there:

```text
skyline: ok -> dead (0 kept, was 1668)
skyline: still dead (0 kept / 0 discovered)
skyline: dead -> ok (1654 kept, was 0)
```

Liveness drop reasons are `no-extractor` (a gap in our coverage), `resolve-failed` (an
extractor ran and failed), `dead-manifest` (resolved, but the manifest, or a master
playlist's first variant, is dead, isn't HLS, or is an *empty* playlist — an expired
CDN token typically answers 200 with a well-formed HLS document listing no segments,
so content is checked, not the header; a variant that fails to fetch counts as dead
only on a 404, 410 or 500), `unreachable` (a fetch got no answer: a timeout, a
refused connection, DNS, the pacer's backoff, or a 429, 502, 503 or 504; it says
nothing about the cam) and `yt-offline` (the YouTube Data API says it isn't live).

A failed YouTube Data API live check (a dead connection after its one retry, or the
day's quota gone) logs `youtube live_ids failed` at `WARNING`. Its YouTube cams count
as `unreachable` on the source's line and in `/health`, so the failure shows at once,
but each source keeps serving the YouTube cams its last refresh held, for that one
refresh, and says so at `INFO`. A second failed check in a row stops serving them, at
`WARNING`. A spike across every source at once means a Data API problem, not a cam
problem. If the YouTube client can't be built at startup, no video is asked about and
every YouTube cam drops as `unreachable`.

```text
youtube live_ids failed; 5309 video(s) not asked about — HttpError: <HttpError 403 ...>
tomarigi: 0 kept / 5309 discovered — dropped 5309 (5309x unreachable)
tomarigi: the YouTube live check couldn't ask, so serving 5075 YouTube cam(s) from its last refresh
tomarigi: the YouTube live check couldn't ask 2 refreshes in a row; 5309 YouTube cam(s) drop as unreachable
```

The YouTube source vets its search hits before they become candidates
(`.claude/rules/youtube.md`), so its `discovered` count is hits that passed. What it
dropped is one `INFO` line per refresh, by reason (`topic`, `new`, `title`), and a
failed vetting lookup is a `WARNING` after which that page's hits go through unvetted:

```text
youtube: 82 of 640 search hits are not cams (40x new, 30x title, 12x topic)
youtube: couldn't vet 50 search hit(s) — HttpError: <HttpError 403 ...>
```

A Data API call that fails on its connection, as the pooled one does after the egress
changes, is retried once on a fresh client and says so at `INFO`
(`youtube: retrying on a fresh client after BrokenPipeError`); an API error is never
retried.

At `DEBUG` you additionally get per-request access logging (minus `/health`) and the
per-cam detail behind those counts: the specific target URLs with no extractor, each
failed resolve, and each dead manifest. `DEBUG` also stops CDN session tokens being
trimmed out of the serving warnings (see *Secrets in logs* below).

After every refresh the catalogue is re-merged from each source's latest kept cams,
logging `catalogue merged: <N> entries` at `INFO`.

At startup one `INFO` line says what the store restored and when each restored source
refreshes next (until then it serves its stored cams and logs nothing); a source whose
stored set is more than twice its interval old is not served and refreshes first:

```text
store: loaded explore (due now), skyline (due in 21.3h); over age, so starting as new: windy
```

A scraper whose refresh a restart cut short keeps the pages it had fetched, so its next
refresh's page-cache line (see *Page cache*) counts them as not due.

On a first start it says `store: nothing stored yet`.

A store the app can't use logs one `WARNING` saying why, and the app runs
storeless (nothing survives a restart; everything else works):

```text
store: can't use /data/webcam-aggregator.db: it isn't writable by this process (uid 65532, gid 65532: on the host, run `chown -R 65532:65532` on the directory mounted at /data, then restart); running storeless, so nothing learned survives a restart
store: can't use /data/webcam-aggregator.db: it was written by a newer release; left untouched; running storeless, so nothing learned survives a restart
store: can't use /data/webcam-aggregator.db: SQLite 3.46.1 is older than 3.51.3, which can corrupt a WAL database; running storeless, so nothing learned survives a restart
```

The others name a filesystem that won't do WAL, or any other open error. A corrupt
DB is not storeless: it is renamed aside with its `-wal` and `-shm` (a
`.corrupt-<time>` suffix, named in the `WARNING`) and a fresh store starts. A store
whose directory isn't a mount logs a `WARNING` that it lives in the container layer.

A save that fails at runtime (a full disk, an I/O error, a read-only remount) rolls
that refresh's transaction back and the refresh carries on in memory. Every save is
still attempted, so a failing store logs one `WARNING` per source refresh, naming the
SQLite error, and `/health` reports `store: failing` (which makes `healthy` false).
Each source stays failing until its own next save succeeds (another source saving
says nothing about it); once none is, both clear, with an `INFO` line and no restart:

```text
store: explore's refresh not saved, carrying on in memory — OperationalError (SQLITE_FULL): database or disk is full
store: writing again
```

A scraper's page records fail the same way, but only the first failure logs its own
`WARNING`; the rest are counted once per refresh:
`store: 1650 of skyline's page-record writes not saved, carrying on in memory`. They
share the source's failing state with its refresh save, so the next save that
succeeds clears both.

Live process memory (`rss_mb`), each source's **raw** last-refresh outcome
(`kept`/`discovered`/`crashed`/`status`) and refresh times
(`last_refresh_at`/`last_refresh_seconds`/`interval_hours`), a `healthy` rollup
(`ready` — every source has refreshed once — **and** no source crashed, returned 0
or is `overdue`, i.e. last refreshed over twice its interval ago, **and** the store
is `ok`, not `failing` or `storeless`), `unhealthy_sources` and `store` are exposed on
the `/health` endpoint. The payload is
deliberately WHAT-only — the per-host/per-reason detail above lives on the log
lines. The per-source counts stay raw even when the empty-guard is still serving a
failed source's kept set, so a failure surfaces immediately. See the
*Monitoring* section in the README for the payload shape and the state table.

### Page cache

A scraper fetches only the cam pages that are new, due (a record serves for 3.5–7
days), evicted (a reused record whose cam failed liveness as `dead-manifest` or
`resolve-failed`) or made by an older `record_version`; the rest serve from their
records. A reused page whose cams are all `yt-offline` is due again within a day. So
after the first refresh a source's `fetched` counts are a fraction of its page count,
and that's normal. Each refresh says where its pages went at `INFO` (pages over the
budget wait for a later refresh; an early stop, below, adds its count), and windy
says whether it rescanned its grid or reused the stored index:

```text
skyline: 6000 pages listed — 412 fetched, 5588 not due, 0 due but over budget
windy: stored index of 41230 cams; rescan due in 4.2 days
```

Guards stop a block emptying the records, each logging a `WARNING` on the source:

```text
skyline: 12 fetched pages came back empty while no page showed cams; a soft block? keeping their records
skyline: stopped fetching after 20 pages, most of the last 20 refused (18x http-403, 2x timeout; blocked?); 2400 pages not fetched serve their records, if any
skyline: the last 5 fresh fetches were all refused (blocked?)
skyline: index lists 300 pages, under half the 6000 it listed before; keeping the records of the pages it left out
skyline: index has listed under half its pages 2 refreshes in a row; dropping the records of the 5700 pages it left out
skyline: liveness would evict 900 of 1600 reused page records at once; a probe-side outage? keeping them
windy: grid scan had 3 failed list calls; dropping none, rescan in a day
windy: grid scan needed 14200 list calls, over its ceiling of 12000; dropping none, rescan in a day
windy: grid scan listed 900 cams, under half the 41230 stored; dropping none, rescan in a day
windy: grid scan listed under half its stored cams 2 scans in a row; dropping the 40330 cams it no longer lists
```

A failed page fetch keeps the page's old record and is retried first next refresh;
after three failures in a row it waits as a fresh record would (a day, for a page that
never had one). A failed extra hop (such as whatsupcams' stream API) counts the same,
except a 404 or 410, which says that embed is gone. A 404 or 410 on the page itself
empties its record at once; an empty 200 does only while other pages still show cams,
and a page that had cams must answer empty twice. An index that failed to fetch in
part drops no records.

### Playback failures

Every YouTube resolve on the serve path logs, at `INFO`, what the player is handed,
trimmed as in *Secrets in logs* (other cams' resolves log at `DEBUG`, since many
re-resolve every minute while watched). The `itag/<n>` names the format: 95 is
720p30, 96 is 1080p30, 300 is 720p60 and 301 is 1080p60 (see `YOUTUBE_BITRATE_CAP`):

```text
resolved 352558519e936196 -> https://manifest.googlevideo.com/api/manifest/hls_playlist/id/oT7SngrdgGE.1/itag/300
```

A cached resolve that goes bad is resolved afresh, on any cam, and says so at
`INFO`. A proxied cam's manifest failing at `/stream` is retried once on a fresh
resolve before the player is refused; a child playlist failing mid-play gets the
player's next open a fresh one; and a redirected cam (YouTube, an mp4, a passthrough
host), whose upstream the server never sees, gets one when its player comes back
within two minutes, unless it asked to carry on part way into a file. A cam resolved
in the last 30 seconds is not resolved again, so a dead upstream costs one resolve a
window, not one per player retry, and a cam that keeps failing waits twice as long
for each further one, up to 10 minutes, until it has been quiet for two:

```text
manifest failed, re-resolving: 1f0c2a9b3d4e5f60
child playlist failed, re-resolving: 1f0c2a9b3d4e5f60
player retry, re-resolving: 352558519e936196
```

A player request the server refuses, or answers with an upstream error, logs one
`WARNING` naming the stream id, the cam's target or the upstream URL (trimmed as in
*Secrets in logs*), and why:

```text
resolve failed: a6e644c9b47f215b -> https://www.youtube.com/watch?v=<id>: ValueError: yt-dlp failed: ERROR: [youtube] Private video
re-resolve failed, keeping the cached URL: a6e644c9b47f215b -> https://www.youtube.com/watch?v=<id>: ValueError: yt-dlp timed out after 60s
manifest fetch failed (http-403): 1f0c... -> https://cdn.example/live/playlist.m3u8
unplayable child manifest (no segments or variants): 1f0c... -> https://cdn.example/live/chunklist.m3u8
segment upstream http-403: 1f0c... -> https://cdn.example/live/seg_1042.ts
bad signature on a segment: 1f0c...
```

Each line logs at most once a minute per stream and reason; the next one after that
ends `(+N repeats since the last line)`. Bad signatures come in a burst after a
restart: the signing key is per-process, so the URLs players still hold stop
verifying until they reload the stream. An id the catalogue doesn't know logs
`unknown stream: <id>` at `INFO`. Those two need no valid URL to trigger, so they log
once a minute across all ids, and an id not shaped like ours shows as
`<malformed id>`.

### Every YouTube cam fails to play

If YouTube cams answer `502` on play while the scraped ones work, and the serve
warnings say `No video formats found!`, yt-dlp's n-challenge solver (deno plus
`yt-dlp-ejs`) can't handle YouTube's current player. The build-time counts barely
move: YouTube cams' liveness comes from the Data API, which never resolves them, so
only `airportwebcams` drops to near zero. Run `yt-dlp -v` on one cam inside the
container and look for `n challenge solving failed`. The fix is a `yt-dlp` (or
`yt-dlp-ejs`) bump. To try a candidate version in the container first, install it
to a scratch dir and put that dir **ahead of** the image's path
(`PYTHONPATH=/tmp/ytnew:/deps`): replacing `PYTHONPATH` outright drops `yt-dlp-ejs`,
and every resolve then fails the same way whatever the version. An Android
`player_client` still resolves, because those skip the challenge, but it is no fix
until it has passed the leash check below.

### YouTube cams that play briefly, then stop

Nothing in the logs will show this one — it is worth knowing by hand. If **many**
YouTube cams play for well under a minute and then die (`403` in the player, or
ExoPlayer's `UnrecognizedInputFormatException`), YouTube has leashed the player
client yt-dlp is using. googlevideo keeps answering the manifest `200` while every
segment `403`s, so the build-time liveness, the resolve and the manifest gate all
pass and the cams ship looking healthy. The 403 is a player-to-CDN exchange the
server is never part of, with `PROXY_YOUTUBE` on or off.

To confirm: resolve one cam by hand, then fetch a segment straight away and again a
minute later.

```bash
U=$(yt-dlp -q --no-warnings --extractor-args youtube:player_client=mweb,web_embedded \
  -f 'b[protocol*=m3u8]/b' -g -- "https://www.youtube.com/watch?v=<id>")
S=$(curl -s "$U" | grep -o 'https://[^ ]*' | sed -n '3p')
curl -sL -o /dev/null -w '%{http_code}\n' "$S"    # 200 now...
sleep 60
curl -sL -o /dev/null -w '%{http_code}\n' "$S"    # ...403 = leashed
```

Use `curl -sL`: some segments 302 to an `rr*.googlevideo.com` edge, and without
`-L` that reads as a failure. The fix is a `yt-dlp` bump — upstream drops a leashed
client from its defaults — plus a check that the pinned `player_client` in
`extractors/ytdlp.py` still offers a **muxed** format, since the resolve emits one
URL and cannot use split video-only/audio-only streams.

A **single** cam whose segments 403 from the start while a fresh resolve of it plays
is a different fault: a cached resolve gone dud. With `PROXY_YOUTUBE` off the server
re-resolves it when the player comes back within a couple of minutes (a
`player retry, re-resolving` line at `INFO`; see `ResolveCache.record_redirect`), so
re-selecting the cam fixes it. Under a leash that only buys another short play.

### Per-host pacing

Every build-side fetcher (the source scrapers, the liveness resolver, the manifest
probe) shares one reactive per-host pacer. It does nothing until a host answers
**429/503**, or stops taking connections (a connect that is refused or never
completes: connects time out after 5s, inside the 20s read timeout; a failed connect
counts only if the host has answered nothing since the last one, so one that drops
a few still serves the rest); from then on requests to that host are spaced (halving the rate per
consecutive shedding episode) and retries are gated past a growing cooldown window,
so a rate-limited fetch usually **succeeds on its retry** instead of firing straight
back into the burst and losing the cam. Sustained shedding escalates: once a wait
would exceed ~30s, requests fail fast with the `host-backoff` outcome rather than
queueing, and at the breaker threshold everything fails fast except one probe per
decay period — so a hard-blocked site costs a refresh minutes, not hours, at the
price of that source mostly sitting the refresh out (the empty-guard then serves its
kept set). A scrape-phase `host-backoff` appears on that source's own log
line; a resolver/probe one on the cross-source `liveness` line. Serve-time
fetchers (player manifest/segment traffic and on-play resolves) are deliberately
unpaced — a build-inflicted cooldown must never stall playback.

Each backoff episode logs at `DEBUG`; a breaker trip, or an oversized `Retry-After`
being honoured, logs a `WARNING`. The liveness fetchers and the pacer serve every
source's refreshes, so they summarise on an hourly timer instead: one aggregate line
per liveness fetcher with failures plus one for pacing, each covering the last hour:

```text
last hour: liveness resolver: 2518 fetched, 1 failed: 1x http-404 www.skylinewebcams.com
last hour: pacing: 39x www.skylinewebcams.com (310s backoff)
```

Because a recovered retry still counts as `ok` in the fetch outcomes (and a 503
whose retry was then refused records `host-backoff`, not `http-503`), the `pacing`
counters — not the `http-503` counts — are the honest measure of how much a host is
shedding: a rate-limited hour shows near-zero failed fetches but non-zero
`penalties`, exactly as above.

### Secrets in logs

`YOUTUBE_API_KEY` must never be logged, at any level. googleapiclient puts the developer
key in the request URI and `HttpError.__str__` prints that URI, so `log.exception` on a
Data API failure writes the key to disk (a traceback ends in `str(exc)`). Log
`type(exc).__name__` plus `logging_redaction.scrub(str(exc))` instead;
`RedactingFilter` on each root handler (the container log's and the log file's) is the
backstop, not the primary defence.

Third-party CDN tokens are treated differently: `serving.loggable()` trims resolved
upstream URLs to `scheme://host/path` at `INFO`, keeping only the query params that
name a cam, each on its own site (YouTube's `v=`, feratel's `cam=`, ipcamlive's
`alias=`, wetmet's `uid=`, viewsurf's `uuid=`, in2thebeach's `id=`); a googlevideo URL carries its token
and our egress IP in the path, so that is cut to the route, video id and format
(`itag/<n>`). At `DEBUG`
it keeps the full URL,
where the token is usually the thing you're debugging. The same rule covers the
aggregated `top resolve failures` details: any URL an extractor error quotes has its
query string stripped before the detail is counted.

A source category we have no mapping for logs a `WARNING` (once per distinct value) and
the cam lands in the `Unmapped Category` group rather than `Other`; camscape and skyline
also log an upfront per-source line listing the unmapped category slugs they crawled. Add
the mapping to `categories._MAP` (or the source's own slug map) to clear it.

A cam a source left **uncategorised** (would be `Other`) gets a title-keyword fallback
(`categories.category_from_title`): keywords in the cam name (`beach`, `harbour`, a
species, `ski`…) map to a category, and failing that a `City, Country`-style location in
the title makes it `Travel & Events`; only titles with no signal at all stay `Other`. It
never touches a cam that already has a real or `Unmapped` category.

Suspect config logs a `WARNING` at startup rather than failing silently: a non-numeric
`SCRAPE_WORKERS`/`MAX_PARALLEL_SOURCES`, a bad entry or unknown source name in
`SOURCE_INTERVAL_HOURS` or `SOURCE_BUDGET`, a non-`true`/`false` `PROXY_YOUTUBE` or
`YOUTUBE_BITRATE_CAP`, an
unknown `LOG_LEVEL`, a `localhost` `PUBLIC_BASE_URL` (unreachable by remote players),
an unknown name in `EXCLUDE_CATEGORIES`, or a `CATALOGUE_INTERVAL_HOURS` that is still
set (it no longer does anything).

Memory peaks **while big sources refresh together**: up to `MAX_PARALLEL_SOURCES`
refreshes run at once, each fetching + liveness-checking its site with
`SCRAPE_WORKERS` threads, and it settles back as they finish. A scraper's first
refresh (or one after its records were lost) fetches every page; later ones fetch only
the new and due pages, though each still holds its page records in memory while it
runs. That is the high-water
mark, not a leak — peak concurrency is ~`MAX_PARALLEL_SOURCES` × `SCRAPE_WORKERS`.
Lower `SCRAPE_WORKERS` to reduce that peak.

### Viewing Debug Logs

```bash
# Ensure LOG_LEVEL=DEBUG is set in .env, then restart
docker compose down && docker compose up -d

# View logs
docker compose logs -f
```

The same lines go to `webcam-aggregator.log` in the data directory (rotated at 10 MB,
five older files kept as `.log.1`–`.log.5`), which outlives a recreated container,
so the refreshes before the last `docker compose up --build` are still there:

```bash
tail -F data/webcam-aggregator.log    # -F: follows the name across a rotation
grep WARNING data/webcam-aggregator.log*
```

A `DEBUG` run's full upstream URLs, CDN tokens included, stay in that file until they
rotate out.

## Making Changes

1. Fork the repository on GitHub
2. Clone your fork locally
3. Create a feature branch from `main` (from `next` for a breaking change held for
   the next major, with the pull request targeting `next`)
4. Make your changes
5. Ensure pre-commit hooks pass
6. Test locally with Docker Compose
7. Push to your fork and submit a pull request

## Commit Messages

This project uses [Conventional Commits](https://www.conventionalcommits.org/). Format:

```text
type(scope): description
```

Types: `feat` and `fix`, `perf`, `revert`, `refactor` cut a release (minor and patch);
`docs`, `style`, `chore`, `test`, `build` and `ci` don't.

Scopes (the commit hook rejects any other): `docker`, `api`, `playlist`, `scraper`,
`config`, `deps`, `ci`, `docs`
