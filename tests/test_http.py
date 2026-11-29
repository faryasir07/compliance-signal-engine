import asyncio

import httpx
import pytest
import respx

from cse.http import FetchError, PoliteClient, parse_retry_after


def make(**kw):
    sleeps: list[float] = []

    async def sleep(t: float) -> None:
        sleeps.append(t)

    kw.setdefault("min_interval", 0)
    return PoliteClient("ua-test", sleep=sleep, **kw), sleeps


def test_parse_retry_after():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("garbage") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


@respx.mock
def test_retries_5xx_with_backoff_then_succeeds():
    respx.get("https://h/x").side_effect = [
        httpx.Response(503),
        httpx.Response(502),
        httpx.Response(200, text="ok"),
    ]

    async def go():
        c, sleeps = make()
        r = await c.get("https://h/x")
        await c.aclose()
        return r, sleeps, c.stats

    r, sleeps, stats = asyncio.run(go())
    assert r.text == "ok" and len(sleeps) == 2 and stats["retries"] == 2
    assert 0.25 <= sleeps[0] <= 0.5 and 0.5 <= sleeps[1] <= 1.0  # exponential with jitter


@respx.mock
def test_429_honours_retry_after():
    respx.get("https://h/x").side_effect = [
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(200),
    ]

    async def go():
        c, sleeps = make()
        await c.get("https://h/x")
        return sleeps, c.stats

    sleeps, stats = asyncio.run(go())
    assert sleeps == [3.0] and stats["throttled_429"] == 1


@respx.mock
def test_gives_up_after_max_retries_and_returns_last_status():
    route = respx.get("https://h/x").mock(return_value=httpx.Response(500))

    async def go():
        c, _ = make(max_retries=2)
        return await c.get("https://h/x")

    assert asyncio.run(go()).status_code == 500
    assert route.call_count == 3


@respx.mock
def test_network_error_raises_structured_error():
    respx.get("https://h/x").mock(side_effect=httpx.ConnectError("nope"))

    async def go():
        c, _ = make(max_retries=1)
        await c.get("https://h/x")

    with pytest.raises(FetchError) as e:
        asyncio.run(go())
    assert e.value.kind == "network"


@respx.mock
def test_timeout_kind():
    respx.get("https://h/x").mock(side_effect=httpx.ReadTimeout("slow"))

    async def go():
        c, _ = make(max_retries=0)
        await c.get("https://h/x")

    with pytest.raises(FetchError) as e:
        asyncio.run(go())
    assert e.value.kind == "timeout"


@respx.mock
def test_get_checked_raises_on_404_without_retry():
    route = respx.get("https://h/x").mock(return_value=httpx.Response(404))

    async def go():
        c, _ = make()
        await c.get_checked("https://h/x")

    with pytest.raises(FetchError) as e:
        asyncio.run(go())
    assert e.value.status == 404 and route.call_count == 1


@respx.mock
def test_user_agent_is_sent():
    route = respx.get("https://h/x").mock(return_value=httpx.Response(200))
    asyncio.run(make()[0].get("https://h/x"))
    assert route.calls[0].request.headers["user-agent"] == "ua-test"


@respx.mock
def test_robots_disallow_blocks_and_allow_passes():
    respx.get("https://blocked.io/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /trust")
    )
    respx.get("https://open.io/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://open.io/trust").mock(return_value=httpx.Response(200))
    respx.get("https://down.io/robots.txt").mock(return_value=httpx.Response(500))

    async def go():
        c, _ = make(max_retries=0)
        with pytest.raises(FetchError):
            await c.get_if_allowed("https://blocked.io/trust")
        assert (await c.get_if_allowed("https://open.io/trust")).status_code == 200
        return await c.allowed_by_robots("https://down.io/trust")  # unknown => conservative

    assert asyncio.run(go()) is False


def test_per_host_pacing_uses_min_interval():
    async def go():
        c, sleeps = make(min_interval=0.5)
        for _ in range(3):
            await c._pace("h")
        return sleeps

    sleeps = asyncio.run(go())
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0] > 0


@respx.mock
def test_bounded_concurrency_per_host():
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(200)

    respx.get(host="h").mock(side_effect=handler)

    async def go():
        c, _ = make(concurrency_per_host=2)
        await asyncio.gather(*(c.get(f"https://h/{i}") for i in range(8)))

    asyncio.run(go())
    assert peak <= 2
