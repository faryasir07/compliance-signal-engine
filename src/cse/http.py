"""Polite async HTTP client: timeouts, retries with exponential backoff + jitter, 429/Retry-After,
per-host rate limiting with bounded concurrency, and robots.txt awareness."""

from __future__ import annotations

import asyncio
import ipaddress
import random
import re
import socket
import time
from collections.abc import Awaitable, Callable
from email.utils import parsedate_to_datetime
from urllib import robotparser
from urllib.parse import urljoin, urlsplit

import httpx

from cse.logging import get_logger

log = get_logger("http")

RETRY_STATUS = {429, 500, 502, 503, 504}
REDIRECT_STATUS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_NUMERIC_HOST = re.compile(r"(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+))*")


def unsafe_target(url: str) -> str | None:
    """Reason a URL must never be fetched (SSRF guard), or None if it is acceptable.

    Only http(s) to a real host name or a public IP literal. Loopback, private, link-local
    (cloud metadata 169.254.169.254), multicast and reserved addresses are refused, as are
    internal-looking names. This applies to every redirect target, not just the first URL.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return f"scheme {parts.scheme or '(none)'!r} is not allowed"
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return "no host"
    if parts.username or parts.password:
        return "credentials in URL"
    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        return f"internal host name {host!r}"
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        # legacy IPv4 spellings (2130706433, 127.1, 0x7f.1, 017700000001) are valid to the
        # network stack but not to `ipaddress`: never treat an all-numeric host as a name
        if _NUMERIC_HOST.fullmatch(host):
            return f"non-canonical numeric host {host!r}"
        return None  # a DNS name; see PoliteClient(resolve_check=True) for resolved addresses
    if not ip.is_global or ip.is_multicast:
        return f"non-public address {ip}"
    return None


_SECRETISH = re.compile(r"^[A-Za-z0-9_\-]{20,}$")


def redact_url(url: str) -> str:
    """URL safe to log or put in an error message: no query string, no credentials, and any long
    token-like path segment masked (a Slack webhook URL *is* the secret)."""
    parts = urlsplit(url)
    path = "/".join("***" if _SECRETISH.match(seg) else seg for seg in parts.path.split("/"))
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{path}" if parts.scheme else path


class FetchError(Exception):
    """Fetch failure. `kind`: http_status, timeout, network, robots, blocked or redirects."""

    def __init__(self, url: str, kind: str, status: int | None = None, detail: str = "") -> None:
        self.url, self.kind, self.status, self.detail = url, kind, status, detail
        super().__init__(f"{kind} {status or ''} {redact_url(url)} {detail}".strip())


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            return max(0.0, dt.timestamp() - time.time())
        except (TypeError, ValueError):
            return None


class PoliteClient:
    def __init__(
        self,
        user_agent: str,
        *,
        timeout: float = 20.0,
        max_retries: int = 4,
        concurrency_per_host: int = 4,
        min_interval: float = 0.1,
        base_backoff: float = 0.5,
        max_backoff: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        headers: dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        resolve_check: bool = False,
    ) -> None:
        h = {"User-Agent": user_agent, "Accept": "*/*", **(headers or {})}
        self._client = client or httpx.AsyncClient(
            timeout=timeout, headers=h, follow_redirects=True
        )
        self.user_agent = user_agent
        # production: also refuse names that RESOLVE to private/loopback/link-local addresses
        self.resolve_check = resolve_check
        self._vetted: set[str] = set()
        self.max_retries = max_retries
        self.concurrency = concurrency_per_host
        self.min_interval = min_interval
        self.base_backoff, self.max_backoff = base_backoff, max_backoff
        self._sleep = sleep
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._next_slot: dict[str, float] = {}
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self.stats = {"requests": 0, "retries": 0, "throttled_429": 0, "failures": 0}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> PoliteClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _backoff(self, attempt: int) -> float:
        cap = min(self.max_backoff, self.base_backoff * (2**attempt))
        return random.uniform(cap / 2, cap)  # noqa: S311  # nosec B311 - jitter, not crypto

    async def _pace(self, host: str) -> None:
        """Enforce a minimum interval between requests to the same host."""
        now = time.monotonic()
        slot = max(now, self._next_slot.get(host, 0.0))
        self._next_slot[host] = slot + self.min_interval
        if slot > now:
            await self._sleep(slot - now)

    async def request(self, method: str, url: str, **kw: object) -> httpx.Response:
        """One vetted hop with retries. Never follows redirects itself (use `get`, which does so
        hop by hop), and always runs the SSRF guard first, whatever the caller."""
        await self._check_target(url)
        kw.setdefault("follow_redirects", False)
        host = urlsplit(url).netloc
        sem = self._sems.setdefault(host, asyncio.Semaphore(self.concurrency))
        last: FetchError | None = None
        for attempt in range(self.max_retries + 1):
            delay: float | None = None
            async with sem:
                await self._pace(host)
                self.stats["requests"] += 1
                try:
                    resp = await self._client.request(method, url, **kw)  # type: ignore[arg-type]
                except httpx.TimeoutException as e:
                    last = FetchError(url, "timeout", detail=type(e).__name__)
                except httpx.HTTPError as e:
                    last = FetchError(url, "network", detail=type(e).__name__)
                else:
                    if resp.status_code not in RETRY_STATUS:
                        return resp
                    last = FetchError(url, "http_status", resp.status_code)
                    if resp.status_code == 429:
                        self.stats["throttled_429"] += 1
                    delay = parse_retry_after(resp.headers.get("Retry-After"))
                    if attempt == self.max_retries:
                        return resp  # let caller see final retryable status
            if attempt < self.max_retries:
                self.stats["retries"] += 1
                wait = min(delay, self.max_backoff) if delay is not None else self._backoff(attempt)
                log.warning(
                    "http_retry", url=redact_url(url), attempt=attempt + 1, wait=round(wait, 2)
                )
                await self._sleep(wait)
        self.stats["failures"] += 1
        raise last if last is not None else FetchError(url, "network", detail="no attempt made")

    async def get(self, url: str, **kw: object) -> httpx.Response:
        return await self._get_following(url, robots=False, **kw)

    async def get_checked(self, url: str, **kw: object) -> httpx.Response:
        """GET that raises FetchError on non-2xx."""
        resp = await self.get(url, **kw)
        if resp.status_code >= 400:
            self.stats["failures"] += 1
            raise FetchError(url, "http_status", resp.status_code)
        return resp

    async def _resolve(self, host: str) -> list[str]:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, None, type=socket.SOCK_STREAM
            )
        except OSError:
            return []  # unresolvable: the request itself fails as an ordinary network error
        return [str(info[4][0]) for info in infos]

    async def _check_target(self, url: str) -> None:
        reason = unsafe_target(url)
        host = urlsplit(url).hostname or ""
        if reason is None and self.resolve_check and host not in self._vetted:
            addresses = await self._resolve(host)
            if not addresses:
                reason = f"{host} did not resolve (refused: fail closed)"
            for addr in addresses:
                ip = ipaddress.ip_address(addr)
                if not ip.is_global or ip.is_multicast:
                    reason = f"{host} resolves to non-public address {ip}"
                    break
            if reason is None:
                self._vetted.add(host)  # vetted once per client; a rebinding window remains
        if reason:
            log.warning("fetch_blocked", url=redact_url(url), reason=reason)
            raise FetchError(url, "blocked", detail=reason)

    async def _get_following(self, url: str, *, robots: bool, **kw: object) -> httpx.Response:
        """GET with redirects followed by hand, so EVERY hop is vetted before it is requested:
        SSRF guard, and (when `robots`) robots.txt of the hop's own host and path."""
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await self._check_target(current)
            if robots and not await self.allowed_by_robots(current):
                raise FetchError(
                    current, "robots", detail="" if current == url else f"redirect from {url}"
                )
            resp = await self.request("GET", current, **kw)
            location = resp.headers.get("location")
            if resp.status_code in REDIRECT_STATUS and location:
                current = urljoin(current, location)
                continue
            return resp
        raise FetchError(url, "redirects", detail=f"more than {MAX_REDIRECTS} redirects")

    async def allowed_by_robots(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            parser: robotparser.RobotFileParser | None = robotparser.RobotFileParser()
            try:
                # robots.txt may redirect (RFC 9309 allows up to 5 hops); targets are still vetted
                resp = await self._get_following(f"{origin}/robots.txt", robots=False)
                if resp.status_code == 200:
                    parser.parse(resp.text.splitlines())  # type: ignore[union-attr]
                elif 400 <= resp.status_code < 500:
                    parser.parse([])  # type: ignore[union-attr]  # no robots.txt => allowed
                else:
                    parser = None  # server error => be conservative
            except FetchError:
                parser = None
            self._robots[origin] = parser
        parser = self._robots[origin]
        if parser is None:
            return False
        return parser.can_fetch(self.user_agent, url)

    async def get_if_allowed(self, url: str) -> httpx.Response:
        """robots.txt-respecting GET. Redirects are followed manually and re-checked on the FINAL
        host: a trust page that redirects to another domain must obey that domain's rules."""
        return await self._get_following(url, robots=True)
