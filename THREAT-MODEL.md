# Threat model: Live Webcam Aggregator
<!-- threat-model-format: 1 -->

## System

A self-hosted Python service, shipped as a container image, that scrapes webcam sites
and APIs, checks which cams are live, and serves one M3U playlist plus an on-demand
HLS proxy (`/stream/<id>`, `/stream/<id>/m`, `/stream/<id>/s`) and `/health`. One
operator runs one instance for their own players: single-tenant, no accounts, no
authentication in the app. It sits behind whatever front door the operator chooses
(reverse proxy, tunnel, port mapping). `tests/`, `scripts/` and `tools/` do not ship
in the image; `.github/workflows/` builds and publishes it.

## Principals

- P1 Player client: anyone the operator's front door lets reach the HTTP port.
  Controls: request path, `u=`/`sig=` query values, the stream id, the `Range` header,
  request timing and volume. Trusted for: nothing; reading the playlist and playing
  the cams it lists is intended.
- P2 Upstream content: every site, API, CDN and DNS server the service fetches from
  (scraped pages, JSON feeds, manifests, redirects, embed URLs, titles, categories),
  including any host named inside that content. Controls: response bodies, headers,
  status, redirect targets, sizes, timing, and the DNS answers for their names.
  Trusted for: nothing.
- P3 Pull-request author: anyone opening a PR on the public repository. Controls: the
  code and workflow files in their branch. Trusted for: nothing until a maintainer
  merges.
- P4 Operator: sets the environment (`.env`, compose), the `/data` mount and the
  network around the container. Trusted for: everything.

## Assets

- A1 The container's network position: private, loopback, link-local and cloud
  metadata addresses reachable from it.
- A2 `YOUTUBE_API_KEY` and its daily quota.
- A3 Availability of the single process: playback shares it with every refresh, and a
  regex holds the GIL for its whole match.
- A4 Integrity of the playlist and manifests players load: which entries, URLs and
  attributes they contain.
- A5 The egress IP's reputation and bandwidth: abuse gets the IP blocked by the
  sources it scrapes.
- A6 The host filesystem beyond `/data` and the process's own temp directories.
- A7 The published image and its provenance.

## Wanted

- W1 A P1 request or P2 content makes the service connect to a non-public address or
  use a non-http(s) scheme, on either transport. Where: S1, S2. Why: A1. (assumed)
- W2 A P1 request makes `/m` or `/s` fetch a URL the service never signed, or act on
  one cam's URL under another cam's id. Where: S1. Why: the signature is the only
  control on those routes. (assumed)
- W3 `YOUTUBE_API_KEY` or another credential reaching a log line, `/health`, the
  playlist or a response. Where: S4, S1. Why: A2. (assumed)
- W4 P2 text that injects lines, attributes or URLs into the playlist or a rewritten
  manifest. Where: S1, S3. Why: A4. (assumed)
- W5 One P1 request or one P2 response that stalls or exhausts the process:
  super-linear regex, an unbounded read, unbounded memory or threads. Where: S1, S2,
  S3. Why: A3. (assumed)
- W6 P2 content that reaches the yt-dlp or deno command line as an option, or any
  other process or file path. Where: S3. Why: code execution. (assumed)
- W7 The storeless cleanup or the store removing or writing files it does not own.
  Where: S5. Why: A6. (assumed)
- W8 A P3 pull request that gets a write token, a secret or a publish step. Where:
  S6. Why: A7. (assumed)

## Not wanted

- N1 The proxy signing and fetching any *public* host that an upstream manifest names
  (the egress-proxy surface). Reason: accepted known residual; the fix is a CDN-host
  allowlist. Source: `AGENTS.md` *Security model*.
- N2 The HTTP endpoints having no authentication, and anyone who reaches them using
  the playlist and proxy. Reason: by design; access control is the operator's front
  door. Source: `README.md` *Exposing it* and *Security note*.
- N3 Operational detail on `/health`. Reason: the operator keeps it off the internet.
  Source: `README.md` *Endpoints*.
- N4 Full upstream URLs and CDN tokens in logs at `LOG_LEVEL=DEBUG`. Reason: intended
  for debugging. Source: `DEVELOPMENT.md` *Secrets in logs*.
- N5 Effects that need P4's own configuration (environment values, the `/data`
  contents, the network). Reason: trusted principal.
- N6 A burst of bad-signature 403s after a restart. Reason: the signing key is
  per-process by design. Source: `signing.py`.

## Validation

- V1 A finding names the principal (P1 request or P2 response), the entry point, and
  each call on the path to the sink, with file and symbol.
- V2 An SSRF finding shows the URL, redirect chain or DNS answer that gets past
  `fetch._validate_ip` and the pin, and says which transport (`requests` or curl_cffi).
- V3 A denial of service counts when one request or one fetched body causes it, not
  sustained volume from many clients. (assumed)
- V4 Check with the offline suite: `uv run pytest` (injected fakes, real sockets on
  port 0, no live endpoints). A regex finding gives an input in the style of
  `tests/regex_linearity_test.py`.

## Surfaces

### S1 HTTP serve path

- paths: `src/webcam_aggregator/app.py`, `src/webcam_aggregator/serving.py`,
  `src/webcam_aggregator/signing.py`, `src/webcam_aggregator/cache.py`
- reached by: P1, P2 (manifest and segment content)
- input: request path and query; upstream manifests and segments relayed back
- invariants:
  - I1 `/m` and `/s` fetch an upstream only after the signature verifies for that
    stream id and URL. Enforced: `serving.py` `serve_child_manifest`,
    `serve_segment`.
  - I2 The signature covers the id and the URL, length-prefixed, with a per-process
    random key and a constant-time compare. Enforced: `signing.py` `sign`, `verify`.
  - I3 `/stream/<id>` acts only on a catalogue entry's own target, never a URL from
    the request. Enforced: `serving.py` `serve_stream` (catalogue snapshot lookup).
  - I4 Every reference a rewritten manifest hands a player, on its own line or in a
    tag attribute, is signed under the same id. Enforced: `serving.py`
    `rewrite_manifest`, `_URI_ATTRIBUTES`.
  - I5 Titles and categories lose control characters and `"` before they reach an
    `#EXTINF` line. Enforced: `serving.py` `_m3u_text`, `render_playlist`.
  - I6 Log lines a client can trigger without a valid signature share one limiter
    key and echo an id only in the shape the service issues. Enforced: `serving.py`
    `_shown`, `RepeatLimiter`.
  - I21 A body `/s` relays goes out as audio, video or `application/octet-stream`,
    with `nosniff`, so nothing upstream renders as a document on the service's
    origin. Enforced: `serving.py` `serve_segment`, `app.py` `_segment`.
- sinks: outbound fetch through S2, the playlist and manifest bodies, log lines

### S2 Outbound fetch

- paths: `src/webcam_aggregator/fetch.py`, `src/webcam_aggregator/hosts.py`
- reached by: P1 (through S1), P2
- input: URLs from catalogue entries, signed `u=` values, redirects, DNS answers
- invariants:
  - I7 Every fetch resolves the host once, refuses non-http(s) schemes and
    non-public IPs, and connects only to that validated IP. Enforced: `fetch.py`
    `_validate_ip`, `_PinDNS`.
  - I8 Redirects are followed hop by hop, each hop validated like the first.
    Enforced: `fetch.py` `Fetcher`.
  - I9 The curl_cffi transport pins with a wildcard-host resolve, ignores proxy
    environment variables, refuses a request with no pin, and refuses a response whose
    `primary_ip` the thread did not validate. Enforced: `fetch.py`
    `_ImpersonatingSession`.
  - I10 Every body is read under a byte cap. Enforced: `fetch.py` `MAX_BYTES`,
    `MANIFEST_MAX_BYTES`, `SEGMENT_MAX_BYTES`.
  - I11 Which site a URL is on is decided by host, never by substring. Enforced:
    `hosts.py` `on_host`.
  - I22 Every exchange ends within a fixed time, headers and body together, however
    slowly the upstream sends. Enforced: `fetch.py` `_Deadline` (requests), the
    curl_cffi transfer timeout.
- sinks: sockets to arbitrary hosts, response bodies handed to S3 and S1

### S3 Scraping, extraction and the catalogue

- paths: `src/webcam_aggregator/sources/**`, `src/webcam_aggregator/extractors/**`,
  `src/webcam_aggregator/registry.py`, `src/webcam_aggregator/catalogue.py`,
  `src/webcam_aggregator/dedup.py`, `src/webcam_aggregator/categories.py`,
  `src/webcam_aggregator/models.py`
- reached by: P2
- input: HTML, JSON, XML sitemaps, manifests, titles, categories, embed URLs
- invariants:
  - I12 Every regex in the package stays linear on hostile input and is compiled at
    module level. Enforced: `tests/regex_linearity_test.py`.
  - I13 yt-dlp runs from an argument list with `--` before the target, no shell.
    Enforced: `extractors/ytdlp.py`.
  - I14 Extractor error messages carry no URL or per-cam id, and quoted URLs are
    trimmed before the INFO aggregate. Enforced: `logging_redaction.py` `trim_urls`.
- sinks: subprocess argv, catalogue entries (S1 playlist), store rows (S5), log lines

### S4 Logging

- paths: `src/webcam_aggregator/logging_redaction.py`,
  `src/webcam_aggregator/sources/youtube_api.py`
- reached by: P2 (error text, URLs), P4
- input: exception text, upstream URLs
- invariants:
  - I15 Data API errors are logged as type name plus scrubbed text, never through
    `log.exception`, and every root handler carries the redacting filter. Enforced:
    `logging_redaction.py` `scrub`, `RedactingFilter`; `app.py` `log_to_file`.
  - I16 Upstream URLs at INFO keep only the params that name a cam. Enforced:
    `serving.py` `loggable`; `logging_redaction.py` `trim_url`.
- sinks: container log, `/data/webcam-aggregator.log`

### S5 Store and files

- paths: `src/webcam_aggregator/store.py`, `src/webcam_aggregator/store_migrations.py`,
  `src/webcam_aggregator/sources/page_cache.py`
- reached by: P2 (stored text), P4 (`/data`)
- input: scraped text written as rows; the files under `/data`; the shared temp dir
- invariants:
  - I17 Only `store` opens SQLite connections. Enforced: `tests/sqlite_owner_test.py`.
  - I18 The storeless sweep removes only real directories owned by this uid whose
    `flock` it can take. Enforced: `store.py` `_sweep_storeless`.
- sinks: SQLite file, renamed corrupt files, temp-dir deletion

### S6 Build and release

- paths: `.github/workflows/**`, `Dockerfile`, `scripts/**`, `tools/release/**`,
  `release.config.cjs`
- reached by: P3
- input: PR branches, Dependabot bumps
- invariants:
  - I19 No workflow runs on `pull_request_target` or `workflow_run`, and each sets
    explicit `permissions`. Enforced: `.github/workflows/*.yml`.
  - I20 Every `uses:` is pinned to a commit SHA. Enforced: `.github/workflows/*.yml`.
- sinks: the published image, release tags, repository writes

## Global invariants

- G1 Shipped source carries nothing shaped like a Google API key. Enforced:
  `tests/repo_hygiene_test.py`; GitHub secret scanning with push protection.
- G2 Serve-time fetchers are never paced by build-time backoff. Enforced: `app.py`
  `_build_resolvers` (separate build and serve extractor sets).
