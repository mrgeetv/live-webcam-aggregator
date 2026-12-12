"""HTTP fetch: SSRF guard, per-host pacing, stats and browser-fingerprint transport."""

from __future__ import annotations

import contextlib
import io
import ipaddress
import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http import HTTPStatus
from http.cookiejar import DefaultCookiePolicy
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, final, override
from urllib.parse import urlencode, urljoin, urlsplit

import requests
from curl_cffi import CurlError
from curl_cffi import requests as curl_requests
from curl_cffi.const import CurlECode, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NameResolutionError, NewConnectionError

from webcam_aggregator.hosts import on_host

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from urllib3.response import HTTPResponse

log = logging.getLogger("webcam-aggregator.fetch")

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

MAX_BYTES = 8 * 1024 * 1024  # 8 MB ceiling for any fetched document
MANIFEST_MAX_BYTES = (
    32 * 1024 * 1024
)  # 32 MB — DVR HLS playlists carry a huge back-catalogue
SEGMENT_MAX_BYTES = 16 * 1024 * 1024  # 16 MB ceiling for a proxied media segment
SEGMENT_TIMEOUT = 20.0
_MAX_REDIRECTS = 5


def resolve_scrape_workers() -> int:
    """Return the concurrency for scraping and liveness.

    The work is I/O-bound (network waits), so the ceiling is politeness to the target
    host, not local cores. Override with the SCRAPE_WORKERS env var (e.g. raise it on a
    small box where the build is slow).
    """
    default = min(16, (os.cpu_count() or 2) * 4)
    raw = os.environ.get("SCRAPE_WORKERS")
    # Blank means unset (docker-compose forwards `${SCRAPE_WORKERS:-}` as ""), not bad.
    if raw is None or not raw.strip():
        return default
    try:
        v = int(raw)
    except ValueError:
        log.warning("invalid SCRAPE_WORKERS=%r — using default %d", raw, default)
        return default
    if v <= 0:
        log.warning("SCRAPE_WORKERS=%d is not positive — using default %d", v, default)
        return default
    return v


SCRAPE_WORKERS = resolve_scrape_workers()


def thread_map[T, R](
    fn: Callable[[T], R], items: list[T], *, workers: int = SCRAPE_WORKERS
) -> list[R]:
    """Map fn over items concurrently, preserving order.

    Every item is submitted at once, so one slow call never holds the rest back — right
    for small results. A map whose results are page bodies goes through `thread_imap`
    instead, or the whole batch sits in memory until the last fetch lands. Empty in →
    empty out.
    """
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as ex:
        return list(ex.map(fn, items))


def thread_imap[T, R](
    fn: Callable[[T], R], items: list[T], *, workers: int = SCRAPE_WORKERS
) -> Iterator[R]:
    """Map fn over items concurrently, yielding results in input order as taken.

    About 4 × workers calls are running or waiting to be taken, so a caller parsing page
    bodies holds a bounded number of them rather than every page of a large sitemap; the
    slack keeps the other workers busy past one slow fetch at the head of the queue.
    Order is kept because it matters downstream: dedup keeps the first of a source's
    duplicates, and that page fixes the cam's stable id.
    """
    if not items:
        return
    n = max(1, min(workers, len(items)))
    with ThreadPoolExecutor(max_workers=n) as ex:
        yield from ex.map(fn, items, buffersize=4 * n)


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")


def _ip_is_unsafe(ip_str: str) -> bool:
    """Refuse every address that isn't publicly routable.

    An allowlist (`is_global`, and IPv6 only in global unicast) rather than a list of
    private kinds, which misses the shared space (100.64.0.0/10) that tailnets and
    cloud metadata sit in.
    """
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:
            return _ip_is_unsafe(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
        if ip not in _GLOBAL_UNICAST:  # ipaddress counts much unassigned space global
            return True
    return not ip.is_global or ip.is_multicast


# Fetch outcome labels. Every failure gets one, so a source that comes back empty can
# say WHY on its own log line instead of vanishing into a silent None.
OK = "ok"
BAD_SCHEME = "bad-scheme"
DNS_ERROR = "dns-error"
BLOCKED_IP = "blocked-ip"
TIMEOUT = "timeout"
CONN_ERROR = "conn-error"
TOO_LARGE = "too-large"
TOO_MANY_REDIRECTS = "too-many-redirects"
REDIRECT_NO_LOCATION = "redirect-no-location"
UNEXPECTED_REDIRECT = "unexpected-redirect"
HOST_BACKOFF = "host-backoff"  # refused by the HostPacer: host is shedding load
# Outcomes where the upstream gave no answer about the URL: it is unreachable or
# shedding load, which says nothing about what the URL serves.
NO_ANSWER = frozenset(
    {
        DNS_ERROR,
        TIMEOUT,
        CONN_ERROR,
        HOST_BACKOFF,
        "http-429",
        "http-502",
        "http-503",
        "http-504",
    }
)


def _validate_ip(url: str) -> tuple[str | None, str]:
    """Resolve the URL's host once, validate every IP, and say why a URL is rejected.

    Returns (ip, "ok"), or (None, reason) where reason is one of bad-scheme /
    dns-error / blocked-ip.

    This is the SSRF check AND the source of truth for the connection IP: the caller
    pins the connection to the returned IP so there is no second DNS lookup between
    validation and connect (closing the DNS-rebinding TOCTOU window). Returning the
    first IP (rather than re-resolving) is what makes validate-then-pin atomic.

    The reason comes from THIS lookup, never a second one. Re-resolving to label the
    failure would not just be slow on the dead-domain long tail — on flaky or
    round-robin DNS it could report a genuine unsafe-IP block as a transient
    "dns-error", quietly downgrading the only signal that says the guard fired.
    """
    host = _fetchable_host(url)
    if host is None:
        return None, BAD_SCHEME
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return None, DNS_ERROR
    ips = [str(info[4][0]) for info in infos]  # sockaddr[0] is the IP literal
    if any(_ip_is_unsafe(ip) for ip in ips):
        return None, BLOCKED_IP  # any unsafe IP poisons the whole host — refuse
    if not ips:
        return None, DNS_ERROR  # resolved to nothing at all
    return ips[0], OK


def _fetchable_host(url: str) -> str | None:
    """Return the host of an http(s) URL with a usable port, else None."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        port = parts.port  # raises on a malformed or out-of-range port
    except ValueError:
        return None
    # libcurl and urlsplit disagree on what :0 means
    return None if port == 0 else parts.hostname


# --- validate-then-pin DNS (the "curl --resolve" approach) -------------------
# We let urllib3 connect to the HOSTNAME normally, so SNI, the Host header, and
# certificate validation are all done against the hostname exactly as usual; we
# only override the *resolution* of that hostname to the IP we already validated.
# There is no second DNS lookup between the safety check and the connect, which is
# what closes the rebinding TOCTOU.
#
# Pinning via a requests adapter + urllib3 pool kwargs does not work: urllib3 2.x
# ignores `server_hostname` passed that way, so SNI falls back to the IP (and
# Cloudflare 403s that). Pinning the resolver keeps SNI/Host/cert correct.
#
# While a pin is active the resolver answers ONLY for the pinned name and refuses
# every other lookup on that thread, IP literals included. urllib3 does not resolve
# exactly the host urlsplit validated: it IDNA-encodes `bücher` to `xn--bcher-kva`,
# requests decodes `%61` to `a`, and `http://a\@b/` dials `a` where urlsplit reads
# `b`. A pin keyed by urlsplit's host would miss those and let the lookup reach real
# DNS; refusing the miss fails closed instead.
_pin = threading.local()
_real_getaddrinfo = socket.getaddrinfo


def _pin_key(host: str) -> str:
    return host.lower().rstrip(".")  # urllib3 strips a trailing dot before resolving


# socket.getaddrinfo's return type.
_AddrInfo = list[
    tuple[
        socket.AddressFamily,
        socket.SocketKind,
        int,
        str,
        tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
    ]
]


# A drop-in for socket.getaddrinfo, so it takes the same parameters under the same
# names: callers pass them positionally or by keyword, `type` included.
def _pinning_getaddrinfo(  # noqa: PLR0917
    host: bytes | str | None,
    port: bytes | str | int | None,
    family: int = 0,
    type: int = 0,  # noqa: A002
    proto: int = 0,
    flags: int = 0,
) -> _AddrInfo:
    pinned: dict[str, str] | None = getattr(_pin, "map", None)
    if pinned:
        key = _pin_key(host.decode() if isinstance(host, bytes) else str(host))
        if key not in pinned:
            raise socket.gaierror(socket.EAI_NONAME, "lookup outside the active pin")
        host = pinned[key]  # resolve the pre-validated IP literal, not the hostname
    return _real_getaddrinfo(host, port, family, type, proto, flags)


# Process-wide but transparent: with no active pin it's a straight passthrough, and
# pins are thread-local + scoped to a single request (see `_PinDNS`).
socket.getaddrinfo = _pinning_getaddrinfo


class _PinDNS:
    """Pin `host` -> `ip` for getaddrinfo on this thread within the with-block.

    The pin holds for the duration of the with-block, so the connection dials the
    validated IP while urllib3 still does SNI/Host/cert against the hostname.
    Thread-local, so concurrent fetches from thread_map workers and the HTTP server
    never see each other's pins.
    """

    _host: str
    _ip: str

    def __init__(self, host: str, ip: str) -> None:
        self._host = host
        self._ip = ip

    def __enter__(self) -> None:
        m: dict[str, str] | None = getattr(_pin, "map", None)
        if m is None:
            m = {}
            _pin.map = m
        m[_pin_key(self._host)] = self._ip

    def __exit__(self, *_exc: object) -> None:
        m: dict[str, str] | None = getattr(_pin, "map", None)
        if m is not None:
            m.pop(_pin_key(self._host), None)


# --- whole-exchange deadline ----------------------------------------------------
# requests' read timeout bounds each socket read, so a host dripping a byte inside
# every read timeout would hold a fetch for ever, headers or body. Each request names
# its connection to the deadline open on its thread, which shuts the socket once the
# exchange outlives it. It names the socket as it starts reading the response, since
# the connection drops its own reference when the response is read until close.
# curl_cffi bounds the whole transfer itself.
_EXCHANGE_READS = 4  # read timeouts a whole exchange may take, after its connect
_exchange = threading.local()


class _Deadline:
    """Refuse the requests exchange on this thread as a timeout past `seconds`."""

    _seconds: float
    _host: str
    _sock: socket.socket | None
    _expired: bool
    _lock: threading.Lock
    _timer: threading.Timer

    def __init__(self, read_timeout: float, host: str) -> None:
        self._seconds = CONNECT_TIMEOUT + _EXCHANGE_READS * read_timeout
        self._host = host
        self._sock = None
        self._expired = False
        self._lock = threading.Lock()
        self._timer = threading.Timer(self._seconds, self._expire)
        self._timer.daemon = True

    def track(self, sock: socket.socket | None) -> None:
        with self._lock:
            self._sock = sock

    def _expire(self) -> None:
        with self._lock:
            self._expired = True
            if self._sock is not None:
                with contextlib.suppress(OSError):
                    # the plain socket's shutdown, under TLS too: it wakes a read
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)

    def __enter__(self) -> Self:
        _exchange.deadline = self
        self._timer.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._timer.cancel()
        _exchange.deadline = None
        with self._lock:
            self._sock = None
            expired = self._expired
        if expired:  # whatever the read made of the shut socket, even a clean EOF
            raise _FetchError(TIMEOUT, host=self._host)


def _track(sock: socket.socket | None) -> None:
    deadline: _Deadline | None = getattr(_exchange, "deadline", None)
    if deadline is not None:
        deadline.track(sock)


class _TrackedHTTPConnection(HTTPConnection):
    @override
    def getresponse(self) -> HTTPResponse:
        _track(self.sock)
        return super().getresponse()


class _TrackedHTTPSConnection(HTTPSConnection):
    @override
    def getresponse(self) -> HTTPResponse:
        _track(self.sock)
        return super().getresponse()


# urllib3 types ConnectionCls as its connection protocols, which its own classes
# don't satisfy under pyright
@final
class _TrackedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _TrackedHTTPConnection  # pyright: ignore[reportAssignmentType]


@final
class _TrackedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _TrackedHTTPSConnection  # pyright: ignore[reportAssignmentType]


class _Session(requests.Session):
    """A Session that never reads a redirect's body.

    Fetcher follows redirects itself, but requests still drains a redirect's body,
    uncapped, to build `Response.next`, even with `allow_redirects=False`.
    """

    @override
    def get_redirect_target(self, resp: requests.Response) -> str | None:
        return None


class _DeadlineAdapter(HTTPAdapter):
    """An HTTPAdapter whose connections name themselves to `_Deadline`."""

    @override
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _TrackedHTTPPool,
            "https": _TrackedHTTPSPool,
        }


# --- browser-fingerprint transport ---------------------------------------------
# Some Cloudflare-fronted sites answer python-requests with a 403 "Just a moment"
# page however the headers look, because the gate is the TLS/HTTP2 fingerprint. A
# Fetcher built with impersonate=True sends through curl_cffi with a real browser's
# fingerprint instead. curl_cffi cannot help with a Turnstile (interactive) challenge.
_IMPERSONATE_PROFILE = "chrome"  # curl_cffi's alias for its newest Chrome profile


class _ImpersonatingSession:
    """The slice of `requests.Session` that Fetcher uses, sent through curl_cffi.

    libcurl resolves names itself and never calls socket.getaddrinfo, so the
    `_PinDNS` patch cannot reach it. Instead this reads the same thread-local pin map
    `_PinDNS` writes and hands the IP to libcurl as a wildcard-host CURLOPT_RESOLVE
    (`*:port:ip`), so the connection dials the validated IP while SNI, Host and the
    certificate check stay on the hostname. Wildcard, not keyed by host: libcurl
    parses URLs differently from urlsplit (it IDNA-encodes `bücher` to `xn--bcher-kva`,
    decodes `%2e` to a dot), and a host key that missed would let libcurl look the
    name up itself — exactly the DNS-rebinding window the pin closes. The entry still
    keys on the port, so libcurl's own report of the IP it dialled is checked after
    the transfer: it must be an IP this thread's session validated for that host, or
    the response is refused as blocked-ip. (Not only the current pin: libcurl's
    connection and DNS caches can dial the host's earlier pin when round-robin DNS
    moves it, and an IP once validated is still safe.) A request with no pin is
    refused before anything is sent. (libcurl may still send an HTTPS-record DNS
    query for the name; what it dials is the pinned IP regardless.) Proxy environment
    variables are ignored: a proxy would be dialled instead of the pinned IP.

    Responses come back as plain `requests.Response` objects, and transport failures
    as requests exceptions, so Fetcher's redirect, cap, pacing and outcome logic is the
    same code on both transports. The body is buffered up to `limit` bytes plus the
    chunk that crossed it; the transfer is then aborted and the caller's own byte-cap
    loop sees the overflow and refuses it. Two differences remain: `timeout` bounds
    the whole transfer rather than each read (a (connect, read) pair: connect, then
    the two together), and the cookie jar is per thread.
    """

    _limit: int
    _keep_cookies: bool
    _local: threading.local

    def __init__(self, limit: int, *, keep_cookies: bool) -> None:
        self._limit = limit
        self._keep_cookies = keep_cookies
        # One curl_cffi Session per thread: the pin travels in the session's
        # curl_options, which must not be shared between concurrent requests.
        self._local = threading.local()

    def _session(self) -> curl_requests.Session[curl_requests.Response]:
        s: curl_requests.Session[curl_requests.Response] | None = getattr(
            self._local, "session", None
        )
        if s is None:
            s = curl_requests.Session(impersonate=_IMPERSONATE_PROFILE, trust_env=False)
            self._local.session = s
            self._local.validated = {}
        return s

    def get(
        self,
        url: str,
        *,
        timeout: float | tuple[float, float],
        stream: bool = True,
        allow_redirects: bool = False,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        del stream  # the body is always buffered, under the cap `_send` enforces
        return self._send(
            "GET",
            url,
            timeout=timeout,
            headers=headers or {},
            data=None,
            allow_redirects=allow_redirects,
        )

    def post(
        self,
        url: str,
        *,
        data: bytes,
        headers: dict[str, str],
        timeout: float | tuple[float, float],
        stream: bool = True,
        allow_redirects: bool = False,
    ) -> requests.Response:
        del stream  # as in get()
        return self._send(
            "POST",
            url,
            timeout=timeout,
            headers=headers,
            data=data,
            allow_redirects=allow_redirects,
        )

    def _send(
        self,
        method: Literal["GET", "POST"],
        url: str,
        *,
        timeout: float | tuple[float, float],
        headers: dict[str, str],
        data: bytes | None,
        allow_redirects: bool,
    ) -> requests.Response:
        if allow_redirects:
            # Every hop must pass through Fetcher's validate-and-pin loop.
            msg = "redirects are followed by Fetcher, hop by hop"
            raise ValueError(msg)
        parts = urlsplit(url)
        host = parts.hostname or ""
        ip = (getattr(_pin, "map", None) or {}).get(_pin_key(host))
        if ip is None:
            msg = "refusing an unpinned host: libcurl would resolve it"
            raise RuntimeError(msg)
        # _validate_ip has already refused a malformed port and port 0.
        port = (
            parts.port
            if parts.port is not None
            else 443
            if parts.scheme == "https"
            else 80
        )
        addr = f"[{ip}]" if ":" in ip else ip
        session = self._session()
        validated: dict[str, set[str]] = self._local.validated
        validated.setdefault(host, set()).add(str(ipaddress.ip_address(ip)))
        # Replaced per request; the session is this thread's alone, so the next
        # request cannot see a stale pin.
        session.curl_options.clear()
        session.curl_options.update({CurlOpt.RESOLVE: [f"*:{port}:{addr}"]})

        chunks: list[bytes] = []
        size = 0

        def sink(chunk: bytes) -> int:
            nonlocal size
            size += len(chunk)
            chunks.append(chunk)
            return CURL_WRITEFUNC_ERROR if size > self._limit else len(chunk)

        try:
            resp = session.request(
                method,
                url,
                data=data,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
                content_callback=sink,
                discard_cookies=not self._keep_cookies,
            )
        except CurlError as exc:
            aborted: curl_requests.Response | None = getattr(exc, "response", None)
            if size <= self._limit or aborted is None:
                raise _as_requests_error(exc, method, url) from exc
            resp = aborted  # aborted by the sink: hand back the overflow
        if _canonical_ip(resp.primary_ip) not in validated[host]:
            raise _FetchError(BLOCKED_IP, host=host)
        out = requests.Response()
        out.status_code = resp.status_code
        out.reason = resp.reason
        out.url = url
        out.headers = CaseInsensitiveDict(
            {k: v for k, v in resp.headers.items() if v is not None}
        )
        out.raw = io.BytesIO(b"".join(chunks))
        return out


def _canonical_ip(value: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return ""  # no connection was reported: nothing proves the pin held


def _as_requests_error(
    exc: CurlError, method: str, url: str
) -> requests.RequestException:
    """Map a curl_cffi failure onto the requests exception `_classify` labels.

    libcurl reports a connect timeout and a transfer timeout alike (code 28, raised
    as Timeout), so only the message tells them apart.
    """
    request = requests.Request(method, url)
    msg = str(exc)
    if isinstance(exc, curl_requests.exceptions.Timeout):
        if "Connection timed out" in msg:
            return requests.ConnectTimeout(msg, request=request)
        return requests.Timeout(msg, request=request)
    if exc.code == CurlECode.COULDNT_CONNECT:
        return _ConnectRefused(msg, request=request)
    return requests.ConnectionError(msg, request=request)


class FetcherProtocol(Protocol):
    """What a source or resolver needs to fetch a page body."""

    def get(self, url: str, timeout: float = ..., /) -> str | None:
        """Fetch `url` and return its body as text, or None on failure."""


class FetcherPostProtocol(Protocol):
    """What a resolver needs to POST a form and learn the outcome."""

    def post_with_outcome(
        self,
        url: str,
        data: dict[str, str],
        /,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = ...,
    ) -> tuple[str | None, str]:
        """POST `data` as a form; return the body (None on failure) and its outcome."""
        ...


# Hosts that gate on a Referer: EarthCam's CDN 403s the manifest/segments without it;
# CamSecure's player pages (camsecure.co/.uk) serve a decoy page without it, hiding the
# HLS <source>.
_REFERER_HOSTS: dict[str, str] = {
    "earthcam.com": "https://www.earthcam.com/",
    "camsecure.co": "https://www.camsecure.co.uk/",
    "camsecure.uk": "https://www.camsecure.co.uk/",
}


def _referer_for(url: str) -> dict[str, str]:
    for h, ref in _REFERER_HOSTS.items():
        if on_host(url, h):
            return {"Referer": ref}
    return {}


class _FetchError(Exception):
    """A classified, non-retryable failure.

    It is a blocked IP, an oversized body or a broken redirect chain. Distinct from
    requests' exceptions because retrying cannot change the verdict. Carries the failing
    HOP's host, which on a redirect is not the host the caller asked for.
    """

    reason: str
    host: str

    def __init__(self, reason: str, host: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.host = host


def _refuse_redirect(resp: requests.Response, host: str) -> None:
    """Close and refuse a redirect where the request must not get one."""
    if resp.is_redirect or resp.is_permanent_redirect:
        resp.close()
        raise _FetchError(UNEXPECTED_REDIRECT, host=host)


def _read_capped(
    resp: requests.Response, cap: int, host: str, chunk_size: int = 8192
) -> bytes:
    """Read a streamed body, refusing it as too large once it passes `cap` bytes."""
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size):
        total += len(chunk)
        if total > cap:
            resp.close()
            raise _FetchError(TOO_LARGE, host=host)
        chunks.append(chunk)
    return b"".join(chunks)


class FetchStats:
    """Thread-safe (host, outcome) -> count.

    One instance PER SOURCE (see app._build_sources). A single shared counter could not
    say WHICH source's fetches failed, and a process-global one would also be polluted
    by serve-time player traffic between refreshes — so the one line that is supposed
    to explain an empty source would be reporting hosts its refresh never touched.
    """

    _counts: dict[tuple[str, str], int]
    _lock: threading.Lock
    _max_hosts: int

    def __init__(self, max_hosts: int = 500) -> None:
        """Track at most `max_hosts` hosts; further ones fold into "other"."""
        self._counts = {}
        self._lock = threading.Lock()
        # Host keys come from scraped third-party HTML, so their cardinality is not
        # ours to trust. Past the cap, fold into one "other" bucket rather than growing
        # without bound between drains.
        self._max_hosts = max_hosts

    def record(self, host: str, outcome: str) -> None:
        """Count one `outcome` for `host`."""
        with self._lock:
            key = (host or "?", outcome)
            if key not in self._counts and len(self._counts) >= self._max_hosts:
                key = ("other", outcome)
            self._counts[key] = self._counts.get(key, 0) + 1

    def drain(self) -> dict[str, dict[str, int]]:
        """Snapshot and clear, as {host: {outcome: count}}."""
        with self._lock:
            counts = self._counts
            self._counts = {}
        out: dict[str, dict[str, int]] = {}
        for (host, outcome), n in counts.items():
            out.setdefault(host, {})[outcome] = n
        return out


# --- reactive per-host pacing -------------------------------------------------
# A catalogue build aims a whole thread pool at one host (a scraper's pages, and the
# liveness resolver's second pass, all live on that source's domain), and a host that
# starts shedding load (429/503, or dropping connects) turns that into a burst of
# self-inflicted failures — each a cam silently missing from the playlist. The pacer
# is the feedback loop: invisible until a host actually sheds, then it spaces
# requests and gates retries past the shedding window so they succeed instead of
# re-entering the burst.

_PACE_INTERVAL = 0.125  # spacing after one strike (8 req/s), doubling per strike
_PACE_INTERVAL_CAP = 4.0
_PACE_COOLDOWN = 2.0  # gate after a penalty, doubling per strike
_PACE_COOLDOWN_CAP = 60.0
_PACE_RETRY_AFTER_CAP = 300.0  # honour an explicit Retry-After up to this long
_PACE_DECAY = 30.0  # ungated quiet seconds that shed one strike
_PACE_BREAK_AT = 8  # strikes at which acquire() fails fast (one probe per period)
_PACE_MAX_WAIT = 30.0  # never queue a request longer than this — refuse instead
_PACE_MAX_HOSTS = 1024  # host names come from scraped HTML — bound them
_SHEDDING_STATUSES = (429, 503)  # the responses that mean "you, specifically: slower"
_SHEDDING_OUTCOMES = tuple(f"http-{c}" for c in _SHEDDING_STATUSES)
# A host that stops taking connections (dropped connects, refused ones) is shedding
# too, just silently: a failed connect strikes the pacer like a 429, so its breaker
# trips instead of every worker waiting out the timeout per request. Nothing else
# counts: not a read timeout or a mid-body reset (one dead stream says nothing about
# the host's others), not TLS, and not a name lookup, which our own DNS pin refuses
# without a packet sent.


class _ConnectRefused(requests.ConnectionError):
    """curl_cffi's failed connect, which requests would report as NewConnectionError."""


def _connect_failed(exc: requests.RequestException) -> bool:
    if isinstance(exc, (requests.ConnectTimeout, _ConnectRefused)):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(reason, NewConnectionError) and not isinstance(
        reason, NameResolutionError
    )


# Seconds to connect, separate from the read timeout: a dropped connect costs this,
# not the whole timeout.
CONNECT_TIMEOUT = 5.0


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a seconds-form Retry-After header.

    The HTTP-date form is deliberately ignored: it is rare on the hosts we meet, and a
    misparsed date is worse than letting the adaptive ladder find the window itself.
    """
    if not value:
        return None
    try:
        secs = float(value.strip())
    except ValueError:
        return None
    return secs if secs > 0 else None


@dataclass
class _HostPace:
    strikes: int = 0
    gen: int = 0  # window generation: one escalation per burst, not per failure
    cooldown_until: float = 0.0
    next_allowed: float = 0.0  # the next reserved send slot while throttled
    quiet_since: float = 0.0  # decay anchor: quiet time accrues from here
    penalties: int = 0
    backoff_seconds: float = 0.0  # thread-seconds slept behind this host's gate
    answered: bool = False  # a response came since the last failed connect


class HostPacer:
    """Reactive per-host politeness, shared by every build-side Fetcher.

    Purely sleep-based: a waiting thread holds nothing, so an exception path cannot
    leak capacity and no deadlock is possible even though the pacer spans nested
    thread pools. A host that has never been penalised is a dict miss — zero
    overhead and zero state until it answers 429/503 or fails to connect.

    On a penalty the host gets a cooldown window (doubling per strike, capped) and
    subsequent requests are spaced (interval doubling per strike). A send slot is
    reserved AT OR AFTER the window end, so queued waiters release one interval
    apart instead of all firing the moment the window expires — the release burst
    is what re-trips a limiter, and slot spacing removes it without jitter. Strikes
    shed one per _PACE_DECAY of UNGATED quiet — never during a window, or a long
    window would decay its own strikes and the ladder could never reach the
    breaker. At _PACE_BREAK_AT strikes, or when a request would queue longer than
    _PACE_MAX_WAIT, acquire() refuses instead of waiting: the bulk of a
    hard-blocked source fails fast while one
    probe per decay period keeps testing for recovery.
    """

    _clock: Callable[[], float]
    _sleep: Callable[[float], None]
    _lock: threading.Lock
    _hosts: dict[str, _HostPace]

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Set the `clock` and `sleep` functions the pacer uses."""
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._hosts = {}

    @staticmethod
    def _interval(strikes: int) -> float:
        return min(_PACE_INTERVAL * 2 ** (strikes - 1), _PACE_INTERVAL_CAP)

    @staticmethod
    def _window(strikes: int) -> float:
        return min(_PACE_COOLDOWN * 2 ** (strikes - 1), _PACE_COOLDOWN_CAP)

    @staticmethod
    def _decay(s: _HostPace, now: float) -> None:
        # The anchor advances by whole periods (not to `now`): jumping it to `now`
        # would discard the remainder and silently slow every subsequent decay.
        if s.strikes and now > s.quiet_since:
            shed = int((now - s.quiet_since) / _PACE_DECAY)
            if shed:
                s.strikes = max(0, s.strikes - shed)
                s.quiet_since += shed * _PACE_DECAY
                if s.strikes == 0:
                    # A stale reservation must not poison the next episode.
                    s.next_allowed = 0.0

    @staticmethod
    def _rollback(s: _HostPace, my_slot: float | None, my_end: float) -> None:
        # Give back a reservation that will never be used — but only when we are
        # still the LAST reservation (nobody queued behind us). A refused request
        # that left its slot behind would build a phantom queue: one long window
        # can strand a whole pool's reservations, refuse the wave behind them off
        # the phantom depth, and fail-fast the source with no breaker and no
        # warning. Rolling back only-if-last keeps the common case exact without
        # tracking a queue.
        if my_slot is not None and s.next_allowed == my_end:
            s.next_allowed = my_slot

    def acquire(self, host: str) -> int | None:
        """Block until a request to `host` may start; None means refuse.

        Returns the generation stamp to hand back to penalise(), or None to refuse (fail
        fast): the breaker is open, or the wait would exceed _PACE_MAX_WAIT. That bound
        is per WAIT, not per call — successive new windows can extend a caller — but
        sustained shedding escalates to the breaker, which is what bounds the total.
        """
        my_slot: float | None = None
        my_end = 0.0
        while True:
            with self._lock:
                s = self._hosts.get(host)
                if s is None:
                    return 0  # never penalised: gen 0 matches a fresh entry's gen
                now = self._clock()
                self._decay(s, now)
                if s.strikes == 0:
                    return s.gen
                if s.strikes >= _PACE_BREAK_AT:
                    self._rollback(s, my_slot, my_end)
                    # Breaker open: fail fast, except one probe per decay period —
                    # without the probe, recovery could only be discovered by the
                    # NEXT build. next_allowed doubles as the probe spacer here
                    # (the normal queue is empty while everything is refused; a
                    # still-live pre-breaker reservation just delays the first
                    # probe by one interval, which is harmless).
                    if now >= s.cooldown_until and now >= s.next_allowed:
                        s.next_allowed = now + _PACE_DECAY
                        return s.gen
                    return None
                if my_slot is None or s.cooldown_until > my_slot:
                    # Reserve a send slot AT OR AFTER the window end, so waiters
                    # release one interval apart instead of bursting at expiry.
                    # Re-reserve only when a NEW window has invalidated our slot
                    # (rolling the stale one back if we were last); refusing
                    # happens WITHOUT reserving, which is what bounds the queue —
                    # a refused request must not push next_allowed further out.
                    self._rollback(s, my_slot, my_end)
                    slot = max(now, s.next_allowed, s.cooldown_until)
                    if slot - now > _PACE_MAX_WAIT:
                        return None
                    my_slot = slot
                    my_end = slot + self._interval(s.strikes)
                    s.next_allowed = my_end
                if now >= my_slot:
                    # The gen stamp is read HERE, at the final gate pass — stamped
                    # any earlier, a request that waited through a window would
                    # carry a stale gen and its failure could never escalate.
                    return s.gen
                wait = my_slot - now
                # Charged at decision time; a wait later invalidated by a new
                # window slightly overstates. Diagnostics, not billing.
                s.backoff_seconds += wait
            self._sleep(wait)

    def answered(self, host: str) -> None:
        """Record that `host` answered a request, any status (a host we track only)."""
        if host in self._hosts:
            with self._lock:
                s = self._hosts.get(host)
                if s is not None:
                    s.answered = True

    def penalise(
        self,
        host: str,
        gen: int,
        retry_after: float | None = None,
        *,
        silent: bool = False,
    ) -> tuple[int, float, bool]:
        """Record a 429/503 from `host`, or a failed connect (`silent`).

        A failed connect counts only when nothing from the host succeeded since the
        last one: a host failing some connects (one bad address of several, a stall)
        still serves the rest, and slowing down never cures that, so it must not
        climb the ladder to refusal. Returns (strikes, window_seconds, escalated)
        for the caller to log OUTSIDE the pacer's lock.
        """
        with self._lock:
            now = self._clock()
            s = self._hosts.get(host)
            if silent and s is not None and s.answered:
                s.answered = False
                return (s.strikes, 0.0, False)
            if s is None:
                if len(self._hosts) >= _PACE_MAX_HOSTS:
                    self._prune(now)
                if len(self._hosts) >= _PACE_MAX_HOSTS:
                    return (0, 0.0, False)  # absurd cardinality: stop tracking
                s = self._hosts[host] = _HostPace()
            self._decay(s, now)
            s.penalties += 1
            escalated = gen == s.gen
            if escalated:
                # First failure of a new burst. A straggler from an earlier burst
                # (stale gen) refreshes the window below but never escalates: its
                # failure is evidence about conditions at its START, and that
                # burst has already been counted. Capped just past the breaker so
                # failing probes pin the breaker open without inflating the
                # recovery time (decay is linear in strikes).
                s.strikes = min(s.strikes + 1, _PACE_BREAK_AT + 1)
                s.gen += 1
            elif s.strikes == 0:
                # A stale-gen failure landing on a fresh (or fully decayed) entry
                # still proves the host shed recently — without a strike, the
                # window set below would be ignored by acquire's fast path.
                s.strikes = 1
            window = self._window(max(s.strikes, 1))
            if retry_after is not None and retry_after > window:
                # An explicit "come back later" is respected up to the cap; it
                # never trips the breaker by itself (one stray edge node must not
                # kill the host for the whole build) — repeats climb the ladder.
                window = min(retry_after, _PACE_RETRY_AFTER_CAP)
            s.cooldown_until = max(s.cooldown_until, now + window)
            # Quiet time starts when the window ENDS — never let a window decay
            # its own strikes, or the breaker becomes unreachable.
            s.quiet_since = s.cooldown_until
            return (s.strikes, window, escalated)

    def _prune(self, now: float) -> None:
        # Called with the lock held, only when a new host would exceed the cap.
        # Frees hosts that recovered AND had their counters drained — so between
        # drains it may free nothing; the cap (stop tracking new hosts) is the
        # real bound, and drain() is what reclaims each period.
        for host, s in list(self._hosts.items()):
            self._decay(s, now)
            if s.strikes == 0 and not s.penalties and not s.backoff_seconds:
                del self._hosts[host]

    def drain(self) -> dict[str, dict[str, float]]:
        """Snapshot and reset the per-host counters.

        Returns them as {host: {"penalties": n, "backoff_seconds": s}} (backoff is
        thread-seconds slept behind the gate). Fully-recovered entries are dropped,
        which is what bounds the map across drains.
        """
        out: dict[str, dict[str, float]] = {}
        with self._lock:
            now = self._clock()
            for host, s in list(self._hosts.items()):
                self._decay(s, now)
                if s.penalties or s.backoff_seconds:
                    out[host] = {
                        "penalties": s.penalties,
                        "backoff_seconds": round(s.backoff_seconds, 1),
                    }
                    s.penalties = 0
                    s.backoff_seconds = 0.0
                if s.strikes == 0:
                    del self._hosts[host]
        return out


def _classify(exc: BaseException) -> str:
    """Map a requests exception to a stable outcome label.

    Order matters: ConnectTimeout subclasses BOTH Timeout and ConnectionError, and
    "timeout" is the more useful diagnosis, so Timeout is checked first.
    """
    if isinstance(exc, requests.Timeout):
        return TIMEOUT
    if isinstance(exc, requests.TooManyRedirects):
        return TOO_MANY_REDIRECTS
    if isinstance(exc, requests.HTTPError):
        resp = exc.response
        if resp is not None:
            return f"http-{resp.status_code}"
    return CONN_ERROR


class Fetcher:
    """HTTP fetcher with an SSRF guard, retries, per-host pacing and outcome stats."""

    _session: requests.Session | _ImpersonatingSession
    _delay: float
    _retries: int
    _byte_cap: int
    _stats: FetchStats
    _pacer: HostPacer | None
    _retry_only_shedding: bool

    def __init__(
        self,
        *,
        delay: float = 1.0,
        retries: int = 3,
        byte_cap: int = MAX_BYTES,
        stats: FetchStats | None = None,
        pacer: HostPacer | None = None,
        retry_only_shedding: bool = False,
        keep_cookies: bool = True,
        impersonate: bool = False,
        pool_size: int = SCRAPE_WORKERS,
    ) -> None:
        """Configure politeness, retries, size cap, stats, pacing, cookies, transport.

        `delay` is the politeness sleep around each request, `retries` the attempts per
        fetch and `byte_cap` the body size limit. `stats` records outcomes; `pacer`
        spaces hosts that shed load (None = unpaced). `retry_only_shedding` limits
        retries to 429/503. `keep_cookies=False` drops cookies, and `impersonate` sends
        through a browser's TLS/HTTP2 fingerprint. `pool_size` is the connections kept
        per host: the most threads that fetch through this Fetcher at once.
        """
        self._delay = delay
        self._retries = retries
        self._byte_cap = byte_cap
        self._stats = stats if stats is not None else FetchStats()
        # None = unpaced (the serve-time fetchers: a build-inflicted cooldown must
        # never stall a player request). retry_only_shedding restricts retries to
        # 429/503 — the probe fetcher's dead-cam long tail (404s, timeouts) must
        # cost one attempt, while a shedding host earns the post-cooldown retry.
        self._pacer = pacer
        self._retry_only_shedding = retry_only_shedding
        # keep_cookies=False on the serve-time fetcher: its jar would span every
        # viewer and every cam, so a cookie an upstream sets for one stream (MediaMTX
        # keys its HLS session on one) would ride along on another's fetches.
        if impersonate:
            # The browser profile brings its own User-Agent; ours would contradict it.
            self._session = _ImpersonatingSession(
                max(byte_cap, MAX_BYTES, SEGMENT_MAX_BYTES), keep_cookies=keep_cookies
            )
            return
        session = _Session()
        session.headers["User-Agent"] = UA
        # Not requests' default, which offers zstd where Python can decode it: a
        # CloudFront bot rule 403s that from a plain client.
        session.headers["Accept-Encoding"] = "gzip, deflate"
        if not keep_cookies:
            session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        # Size the connection pool to the threads sharing this Fetcher, so concurrent
        # fetches to one host reuse connections instead of churning (urllib3
        # "Connection pool is full").
        adapter = _DeadlineAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        self._session = session

    def get(self, url: str, timeout: float = 20.0) -> str | None:
        """Fetch `url` and return its body as text, or None on failure."""
        return self.get_with_outcome(url, timeout)[0]

    def get_with_outcome(
        self, url: str, timeout: float = 20.0
    ) -> tuple[str | None, str]:
        """Return `get`'s result plus the outcome label it recorded.

        The label is `ok`, `http-404`, `timeout`…, for a caller that must tell a missing
        resource from a refused one.
        """
        host = urlsplit(url).hostname or "?"
        outcome = CONN_ERROR
        for attempt in range(self._retries):
            try:
                body = self._fetch_following(url, timeout)
            except _FetchError as exc:
                outcome = exc.reason
                host = exc.host or host  # the failing HOP, not the original URL
                # The politeness delay applies to failures too: without it, a bot wall
                # serving redirect loops gets unthrottled requests from every worker,
                # the fastest way to earn a hard block.
                # EXCEPT a pacer refusal: no request was made, and a source failing
                # fast makes thousands of them — delaying each would burn minutes of
                # pool time being polite about requests that never happened.
                if exc.reason != HOST_BACKOFF:
                    time.sleep(self._delay)
                break  # retrying cannot change this verdict
            except requests.RequestException as exc:
                outcome = _classify(exc)
                # Attribute a mid-redirect-chain failure to the hop that failed, not
                # the URL the caller asked for. _FetchError carries its hop above;
                # requests' exceptions carry the failing response/request instead.
                hop = getattr(exc.response, "url", None) or getattr(
                    exc.request, "url", None
                )
                if hop:
                    host = urlsplit(hop).hostname or host
                time.sleep(self._delay)
                if attempt == self._retries - 1:
                    break
                if self._retry_only_shedding and outcome not in _SHEDDING_OUTCOMES:
                    break  # a dead cam costs one attempt; only shedding earns more
                time.sleep(2**attempt)
            else:
                time.sleep(self._delay)
                self._stats.record(host, OK)
                return body, OK
        self._stats.record(host, outcome)
        return None, outcome

    def _fetch_following(self, url: str, timeout: float) -> str:
        # Follow redirects manually so EVERY hop is re-resolved, re-validated, and
        # re-pinned by _validate_ip. requests' own redirect following would
        # skip the guard and let an upstream 302 us at an internal host (SSRF).
        current = url
        for _hop in range(_MAX_REDIRECTS):
            host = urlsplit(current).hostname or ""
            # Pace BEFORE the DNS check: a request may queue behind a cooldown for
            # seconds, and a resolution done first would be stale by the connect.
            gen = 0
            if self._pacer is not None:
                acquired = self._pacer.acquire(host)
                if acquired is None:
                    raise _FetchError(HOST_BACKOFF, host=host)
                gen = acquired
            ip, reason = _validate_ip(current)
            if ip is None:
                raise _FetchError(reason, host=host)
            # Fresh per-call session pinned to the validated IP (thread-safe).
            with _PinDNS(host, ip), _Deadline(timeout, host):
                with self._strike_failed_connect(host, gen):
                    resp = self._session.get(
                        current,
                        timeout=(CONNECT_TIMEOUT, timeout),
                        stream=True,
                        allow_redirects=False,
                        headers=_referer_for(current),
                    )
                if resp.is_redirect or resp.is_permanent_redirect:
                    location = resp.headers.get("Location")
                    resp.close()
                    if not location:
                        raise _FetchError(REDIRECT_NO_LOCATION, host=host)
                    current = urljoin(current, location)
                    continue
                if resp.status_code >= HTTPStatus.BAD_REQUEST:
                    # Streamed response: close before raising, or the pooled
                    # connection is only returned by GC — a shedding episode would
                    # leak one per failure against a fixed-size pool.
                    resp.close()
                    self._penalise_if_shedding(resp, host, gen)
                resp.raise_for_status()
                return _read_capped(resp, self._byte_cap, host).decode(
                    "utf-8", "replace"
                )
        raise _FetchError(TOO_MANY_REDIRECTS, host=urlsplit(current).hostname or "")

    def _penalise_if_shedding(
        self, resp: requests.Response, host: str, gen: int
    ) -> None:
        """Feed a 429/503 back to the pacer and log outside its lock.

        The WARNINGs fire once per breaker trip / oversized Retry-After, not per refused
        request — refusals themselves are counted as host-backoff outcomes in the stats.
        """
        if resp.status_code not in _SHEDDING_STATUSES:
            return
        self._strike(
            host,
            gen,
            _retry_after_seconds(resp.headers.get("Retry-After")),
            f"http-{resp.status_code}",
        )

    @contextlib.contextmanager
    def _strike_failed_connect(self, host: str, gen: int) -> Generator[None]:
        """Strike `host` when the request in this block fails to connect.

        Any response, an error status or a redirect included, proves the host takes
        connections, which is all a failed connect is weighed against.
        """
        try:
            yield
        except requests.RequestException as exc:
            if _connect_failed(exc):
                self._strike(host, gen, None, "connect failed", silent=True)
            raise
        if self._pacer is not None:
            self._pacer.answered(host)

    def _strike(
        self,
        host: str,
        gen: int,
        retry_after: float | None,
        why: str,
        *,
        silent: bool = False,
    ) -> None:
        """Penalise `host` in the pacer, if any, and log outside its lock."""
        if self._pacer is None:
            return
        strikes, window, escalated = self._pacer.penalise(
            host, gen, retry_after, silent=silent
        )
        if not window:
            return  # a failed connect the host's answers since outweigh
        if escalated and strikes == _PACE_BREAK_AT:
            # == not >=: failing breaker probes sit at the cap (BREAK_AT + 1) and
            # would otherwise re-log this for the whole outage. Only the 7 -> 8
            # transition — the trip itself — warns; a re-trip after decay warns
            # again, so a long outage reads as a timeline, not a firehose.
            log.warning(
                "%s: %d consecutive shedding windows — failing fast (host-backoff)",
                host,
                strikes,
            )
        elif escalated and window > _PACE_COOLDOWN_CAP:
            # Only an explicit Retry-After can exceed the ladder's cap; honouring
            # it means refusing this host for minutes, which deserves a WARNING —
            # behaviourally a breaker trip, just an obedient one. `escalated`
            # keeps the burst's stragglers from each re-warning.
            log.warning(
                "%s: Retry-After %.0fs — refusing the host until it passes",
                host,
                window,
            )
        else:
            log.debug("%s: %s — backing off %.1fs", host, why, window)

    def get_segment(
        self, url: str, range_header: str | None = None
    ) -> tuple[tuple[int, str, str | None, bytes] | None, str]:
        """Fetch a media segment as bytes, relaying status and Range.

        Returns the (status, content type, Content-Range, body) result, or None on
        failure, plus the outcome label, as `get_with_outcome` returns them. An upstream
        error status is a result, relayed to the player as-is, not a failure.
        """
        ip, reason = _validate_ip(url)
        if ip is None:
            return None, reason
        host = urlsplit(url).hostname or ""
        headers = {"Range": range_header} if range_header else {}
        headers.update(_referer_for(url))
        try:
            with _PinDNS(host, ip), _Deadline(SEGMENT_TIMEOUT, host):
                resp = self._session.get(
                    url,
                    headers=headers,
                    timeout=(CONNECT_TIMEOUT, SEGMENT_TIMEOUT),
                    stream=True,
                    allow_redirects=False,
                )
                # signed segment URLs shouldn't redirect
                _refuse_redirect(resp, host)
                body = _read_capped(resp, SEGMENT_MAX_BYTES, host, chunk_size=65536)
                return (
                    resp.status_code,
                    resp.headers.get("Content-Type", "video/mp2t"),
                    resp.headers.get("Content-Range"),
                    body,
                ), OK
        except _FetchError as exc:
            return None, exc.reason
        except requests.RequestException as exc:
            return None, _classify(exc)

    def post_with_outcome(
        self,
        url: str,
        data: dict[str, str],
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
    ) -> tuple[str | None, str]:
        """Make a form POST; return the body (None on failure) and its outcome label.

        The result has the same shape as `get_with_outcome`'s.
        """
        host = urlsplit(url).hostname or ""
        body = urlencode(data).encode()
        # Sending pre-encoded bytes means requests won't auto-set the form Content-Type,
        # and servers (e.g. WordPress admin-ajax) then 400 — can't parse $_POST. Set it
        # ourselves; a caller can still override via `headers`.
        post_headers = {"Content-Type": "application/x-www-form-urlencoded"}
        post_headers.update(headers or {})
        outcome = CONN_ERROR
        for attempt in range(self._retries):
            gen = 0
            if self._pacer is not None:
                acquired = self._pacer.acquire(host)
                if acquired is None:
                    outcome = HOST_BACKOFF
                    break
                gen = acquired
            # Validate AFTER the acquire, like get(): a request can queue behind a
            # cooldown for seconds, and a resolution done first would be stale.
            ip, reason = _validate_ip(url)
            if ip is None:
                outcome = reason
                break
            try:
                with (
                    _PinDNS(host, ip),
                    _Deadline(timeout, host),
                    self._strike_failed_connect(host, gen),
                ):
                    resp = self._session.post(
                        url,
                        data=body,
                        headers=post_headers,
                        timeout=(CONNECT_TIMEOUT, timeout),
                        stream=True,
                        allow_redirects=False,
                    )
                    # admin-ajax POSTs shouldn't redirect
                    _refuse_redirect(resp, host)
                    if resp.status_code >= HTTPStatus.BAD_REQUEST:
                        resp.close()  # streamed: release the pooled connection
                        self._penalise_if_shedding(resp, host, gen)
                    resp.raise_for_status()
                    raw = _read_capped(resp, MAX_BYTES, host)
                    self._stats.record(host, OK)
                    # Politeness delay after the body, like get(): sleeping
                    # mid-response would hold the connection through the sleep.
                    time.sleep(self._delay)
                    return raw.decode("utf-8", "replace"), OK
            except _FetchError as exc:
                outcome = exc.reason
                time.sleep(self._delay)  # failures pay the politeness delay too
                break  # retrying cannot change this verdict
            except requests.RequestException as exc:
                outcome = _classify(exc)
                time.sleep(self._delay)
                if attempt == self._retries - 1:
                    break
                if self._retry_only_shedding and outcome not in _SHEDDING_OUTCOMES:
                    break  # same contract as get(): the flag is Fetcher-wide
                time.sleep(2**attempt)
        self._stats.record(host, outcome)
        return None, outcome
