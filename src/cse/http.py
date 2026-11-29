"""Polite async HTTP client: timeouts, retries with exponential backoff + jitter, 429/Retry-After,
per-host rate limiting with bounded concurrency, and robots.txt awareness."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from email.utils import parsedate_to_datetime
from urllib import robotparser
from urllib.parse import urlsplit

import httpx

from cse.logging import get_logger

log = get_logger("http")

RETRY_STATUS = {429, 500, 502, 503, 504}


class FetchError(Exception):
    """Structured fetch failure. `kind` is one of: http_status, timeout, network, robots."""

    def __init__(self, url: str, kind: str, status: int | None = None, detail: str = "") -> None:
        self.url, self.kind, self.status, self.detail = url, kind, status, detail
        super().__init__(f"{kind} {status or ''} {url} {detail}".strip())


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
    ) -> None:
        h = {"User-Agent": user_agent, "Accept": "*/*", **(headers or {})}
        self._client = client or httpx.AsyncClient(
            timeout=timeout, headers=h, follow_redirects=True
        )
        self.user_agent = user_agent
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
        return random.uniform(cap / 2, cap)  # noqa: S311 - jitter, not crypto

    async def _pace(self, host: str) -> None:
        """Enforce a minimum interval between requests to the same host."""
        now = time.monotonic()
        slot = max(now, self._next_slot.get(host, 0.0))
        self._next_slot[host] = slot + self.min_interval
        if slot > now:
            await self._sleep(slot - now)

    async def request(self, method: str, url: str, **kw: object) -> httpx.Response:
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
                log.warning("http_retry", url=url, attempt=attempt + 1, wait=round(wait, 2))
                await self._sleep(wait)
        self.stats["failures"] += 1
        assert last is not None
        raise last

    async def get(self, url: str, **kw: object) -> httpx.Response:
        return await self.request("GET", url, **kw)

    async def get_checked(self, url: str, **kw: object) -> httpx.Response:
        """GET that raises FetchError on non-2xx."""
        resp = await self.get(url, **kw)
        if resp.status_code >= 400:
            self.stats["failures"] += 1
            raise FetchError(url, "http_status", resp.status_code)
        return resp

    async def allowed_by_robots(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            parser: robotparser.RobotFileParser | None = robotparser.RobotFileParser()
            try:
                resp = await self.get(f"{origin}/robots.txt")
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
        if not await self.allowed_by_robots(url):
            raise FetchError(url, "robots")
        return await self.get(url)
