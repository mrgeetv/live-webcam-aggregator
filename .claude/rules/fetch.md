---
paths:
  - "src/webcam_aggregator/fetch.py"
  - "src/webcam_aggregator/hosts.py"
  - "tests/fetch_test.py"
  - "tests/host_pacer_test.py"
  - "tests/hosts_test.py"
---

# Outbound fetches: the SSRF guard, transports and pacing

## The SSRF guard

Every outbound fetch is validated by `fetch._validate_ip`. It rejects non-http(s) and
every IP that isn't publicly routable, and says which: an `is_global` allowlist, IPv6
only within global unicast `2000::/3`, so the shared 100.64.0.0/10 space that tailnets
and cloud metadata sit in is refused too. Around it:

- an 8 MB cap (a redirect's body is never read: `fetch._Session` stops requests
  draining it, uncapped);
- **per-hop redirect re-validation** in the `requests` `Fetcher`;
- a deadline on each whole exchange there (`fetch._Deadline`: the connect timeout plus
  four read timeouts), since requests' read timeout bounds each read and a host
  dripping bytes would otherwise hold a refresh slot or a serve thread for ever.

## DNS pinning closes the rebinding TOCTOU

The `Fetcher` resolves and validates the host once (`_validate_ip`), then **pins the
DNS resolution to that validated IP** for the connect, via a thread-local
`getaddrinfo` override scoped by `_PinDNS` (the curl `--resolve` approach). urllib3
still connects to the hostname, so SNI, the `Host` header and certificate validation
stay bound to the original hostname (and `verify` stays on) while the socket goes to
the pinned IP; there's no second lookup between check and connect.

- While a pin is active the resolver answers **only** for the pinned name and refuses
  every other lookup on that thread, IP literals included. urllib3 does not always
  resolve the host `urlsplit` validated (it IDNA-encodes, requests decodes `%xx`, and
  `http://a\@b/` dials `a` where `urlsplit` reads `b`), so a miss fails closed instead
  of reaching real DNS.
- A malformed port, or port 0, is refused as `bad-scheme` before any lookup.
- Pinning through a requests adapter and urllib3 pool kwargs does not work: urllib3 2.x
  ignores `server_hostname` passed that way, so SNI falls back to the IP, which
  Cloudflare 403s.

The rejection **reason** (`bad-scheme`/`dns-error`/`blocked-ip`) comes from that one
lookup, never a second one. Re-resolving to label a failure would be slow on the
dead-domain long tail and, on flaky or round-robin DNS, could report a genuine
unsafe-IP block as a transient `dns-error`, losing the only signal that says the guard
fired.

## The browser-fingerprint transport

A Fetcher built `impersonate=True` sends through **curl_cffi** (a browser's TLS/HTTP2
fingerprint). libcurl never calls `getaddrinfo`, so `_ImpersonatingSession` reads the
same `_PinDNS` map and hands it to libcurl as a **wildcard-host** `CURLOPT_RESOLVE`
(`*:port:ip`), never keyed by host, because libcurl and `urlsplit` parse hosts
differently (IDNA, `%2e`) and a missed key lets libcurl do its own lookup. It then
refuses the response as `blocked-ip` if libcurl's `primary_ip` isn't an IP that
thread's session validated for that host (not just the current pin: libcurl's
connection and DNS caches can dial the host's earlier pin when round-robin DNS moves
it), ignores proxy env vars, and refuses any request with no pin. Redirects, the byte
cap, outcomes and pacing are the same Fetcher code on both transports, because it
returns plain `requests` responses and exceptions.

**A Cloudflare `Just a moment...` 403 is not proof the page needs JavaScript.** It is
also what a TLS/HTTP2 **fingerprint** gate serves to `requests`, whatever the headers.
Before writing a source off, A/B the same URL from the same egress through curl_cffi
(`impersonate="chrome"`): a 200 means a fingerprint gate, and `impersonate=True` on
that source's Fetcher fixes it. A 403 through every profile means an interactive
(Turnstile) challenge, which no client-side change gets past.

## Headers

A bot rule can 403 one header. From a VPN egress, beachcam's CloudFront 403ed every
plain-transport request offering `zstd`, whatever the User-Agent and with or without
`br`, and answered 200 without it (while curl_cffi offering `zstd` got 200, so its TLS
fingerprint likely counts too). requests offers `zstd` by default wherever Python can
decode it, so the plain `Fetcher` pins `Accept-Encoding: gzip, deflate`. When a host
403s the `Fetcher`, A/B its headers one at a time from the same egress: the rule can
depend on the egress and change over time.

## Per-host pacing

A refresh can rate-limit itself off its own source. A source's whole worker pool aims
at ONE host, and the liveness phase then re-fetches the same site through the resolver
at zero delay: the site sheds load (429/503), and every shed response is a cam silently
missing from the playlist, with the resolver phase (not the polite scrape) as the
bigger offender.

Every build-side `Fetcher` therefore shares a reactive `fetch.HostPacer`:

- **Idle until a host sheds**: a 429/503, or a connect that fails (dropped or refused,
  which is how feratel's player host blocks an IP). Not a read timeout, a reset, TLS or
  a lookup, and not a failed connect once the host has answered since the last one,
  since a host failing some connects still serves the rest and slowing down never
  cures that.
- **Then** per-host spacing plus a growing cooldown that gates the RETRY past the
  shedding window. That recovery is the whole mechanism: a retry that fires straight
  back into the burst just loses the cam twice.
- **Escalating** to a fail-fast breaker (`host-backoff` outcome: on the SOURCE's log
  line for the scrape phase, on the cross-source `liveness` line for the
  resolver/probe phase), so a hard-blocked host costs minutes, not an unbounded build.

Scope rules that must survive refactors:

- Serve-time fetchers stay UNPACED (a build-inflicted cooldown must not stall
  playback; hence the build/serve extractor-set split in `.claude/rules/extractors.md`).
- `get_segment` is never paced.
- yt-dlp and googleapiclient traffic doesn't pass through `Fetcher`, so the pacer
  doesn't cover it.

Other properties:

- A connect has its own short timeout (`fetch.CONNECT_TIMEOUT`) inside the read
  timeout, so a host dropping connects costs seconds a request, not the whole timeout,
  before the breaker opens.
- The resolver and probe fetchers serve every running refresh at once, so their
  connection pools are sized to `MAX_PARALLEL_SOURCES` × `SCRAPE_WORKERS`.
- A fetch that recovers on its gated retry records `ok`, so the `pacing` penalty
  counters, not `http-503` counts, are the honest measure of how hard a host is
  shedding.
- The pacer holds nothing while a thread waits (sleep-only), which is why it may safely
  span the nested build pools.
