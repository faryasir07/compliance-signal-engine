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


# --- redirects: robots.txt is re-checked on the FINAL host; SSRF guard on every hop -----------------
ROBOTS_ALLOW = "User-agent: *\nAllow: /\n"
ROBOTS_DENY = "User-agent: *\nDisallow: /\n"


def fetch(coro_fn):
    async def go():
        client, _ = make()
        async with client:
            return await coro_fn(client)

    return asyncio.run(go())


@respx.mock
def test_redirect_to_a_host_that_disallows_is_refused():
    respx.get("https://a.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_ALLOW)
    )
    respx.get("https://b.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_DENY)
    )
    hop = respx.get("https://a.example/trust").mock(
        return_value=httpx.Response(302, headers={"Location": "https://b.example/trust"})
    )
    final = respx.get("https://b.example/trust").mock(
        return_value=httpx.Response(200, text="trust")
    )
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.get_if_allowed("https://a.example/trust"))
    assert e.value.kind == "robots" and e.value.url == "https://b.example/trust"
    assert "redirect from https://a.example/trust" in e.value.detail
    assert hop.called and not final.called  # the disallowed page was never requested


@respx.mock
def test_redirect_to_a_disallowed_path_on_the_same_host_is_refused():
    respx.get("https://a.example/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
    )
    respx.get("https://a.example/trust").mock(
        return_value=httpx.Response(301, headers={"Location": "/private/login"})
    )
    final = respx.get("https://a.example/private/login").mock(return_value=httpx.Response(200))
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.get_if_allowed("https://a.example/trust"))
    assert e.value.kind == "robots" and not final.called


@respx.mock
def test_allowed_redirect_chain_is_followed_and_final_url_is_reported():
    respx.get("https://a.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_ALLOW)
    )
    respx.get("https://b.example/robots.txt").mock(
        return_value=httpx.Response(404)
    )  # none = allowed
    respx.get("https://a.example/trust").mock(
        return_value=httpx.Response(308, headers={"Location": "https://b.example/security"})
    )
    respx.get("https://b.example/security").mock(return_value=httpx.Response(200, text="ok"))
    resp = fetch(lambda c: c.get_if_allowed("https://a.example/trust"))
    assert resp.status_code == 200 and str(resp.url) == "https://b.example/security"


@respx.mock
def test_unreadable_robots_on_the_final_host_blocks_the_redirect():
    respx.get("https://a.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_ALLOW)
    )
    respx.get("https://b.example/robots.txt").mock(return_value=httpx.Response(503))
    respx.get("https://a.example/trust").mock(
        return_value=httpx.Response(302, headers={"Location": "https://b.example/"})
    )
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.get_if_allowed("https://a.example/trust"))
    assert e.value.kind == "robots"  # unknown is treated as off-limits, never as allowed


@respx.mock
def test_redirect_loops_are_cut_off():
    respx.get("https://a.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_ALLOW)
    )
    respx.get("https://a.example/x").mock(
        return_value=httpx.Response(302, headers={"Location": "https://a.example/x"})
    )
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.get_if_allowed("https://a.example/x"))
    assert e.value.kind == "redirects"


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/admin",
        "http://localhost:8000/ui/",
        "https://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "http://metadata.internal/",
        "http://printer.local/",
        "file:///etc/passwd",
        "ftp://example.com/",
        "https://user:pass@example.com/",
        "gopher://example.com/",
    ],
)
@respx.mock
def test_ssrf_targets_are_blocked_even_as_redirects(target):
    from cse.http import unsafe_target

    assert unsafe_target(target) is not None
    respx.get("https://a.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_ALLOW)
    )
    respx.get("https://a.example/trust").mock(
        return_value=httpx.Response(302, headers={"Location": target})
    )
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.get_if_allowed("https://a.example/trust"))
    assert e.value.kind == "blocked"


def test_public_targets_pass_the_guard():
    from cse.http import unsafe_target

    for ok in (
        "https://stripe.com/trust",
        "http://example.com/",
        "https://8.8.8.8/",
        "https://boards-api.greenhouse.io/v1",
    ):
        assert unsafe_target(ok) is None


def test_resolve_check_blocks_names_that_resolve_to_private_addresses():
    class Resolving(PoliteClient):
        async def _resolve(self, host: str) -> list[str]:
            return {
                "evil.example": ["10.1.2.3"],
                "mixed.example": ["93.184.216.34", "169.254.169.254"],
            }.get(host, ["93.184.216.34"])

    async def go():
        client = Resolving("ua", resolve_check=True, min_interval=0)
        async with client:
            for bad in ("evil.example", "mixed.example"):  # ANY private answer blocks the host
                with pytest.raises(FetchError) as e:
                    await client._check_target(f"https://{bad}/trust")
                assert e.value.kind == "blocked" and "non-public" in e.value.detail
            await client._check_target("https://good.example/trust")  # public address: fine
        off = Resolving("ua", resolve_check=False, min_interval=0)
        async with off:
            await off._check_target("https://evil.example/")  # the DNS check is opt-in

    asyncio.run(go())


@respx.mock
def test_enrichment_respects_robots_on_redirect_targets():
    from cse.enrichment import enrich_domain

    respx.get("https://acme.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_ALLOW)
    )
    respx.get("https://acme.example/.well-known/security.txt").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://acme.example/trust").mock(
        return_value=httpx.Response(302, headers={"Location": "https://thirdparty.example/trust"})
    )
    respx.get("https://acme.example/security").mock(return_value=httpx.Response(404))
    respx.get("https://thirdparty.example/robots.txt").mock(
        return_value=httpx.Response(200, text=ROBOTS_DENY)
    )
    page = respx.get("https://thirdparty.example/trust").mock(
        return_value=httpx.Response(200, text="x")
    )
    res = fetch(lambda c: enrich_domain(c, "acme.example"))
    assert not page.called
    assert res.has_trust_page is not True  # never "yes" from a page we were not allowed to read


# --- SSRF guard is the single choke point (review: ATS/Slack/HubSpot paths were unguarded) ----------
@respx.mock
def test_plain_get_checked_never_follows_a_redirect_into_the_internal_network():
    respx.get("https://boards.example/api").mock(
        return_value=httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )
    )
    meta = respx.get("http://169.254.169.254/latest/meta-data/").mock(
        return_value=httpx.Response(200, text="secret")
    )
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.get_checked("https://boards.example/api"))
    assert e.value.kind == "blocked" and not meta.called


@respx.mock
def test_posts_to_internal_targets_are_blocked_and_post_redirects_are_not_followed():
    internal = respx.post("http://127.0.0.1:9102/hook").mock(return_value=httpx.Response(200))
    with pytest.raises(FetchError) as e:
        fetch(lambda c: c.request("POST", "http://127.0.0.1:9102/hook", json={"x": 1}))
    assert e.value.kind == "blocked" and not internal.called
    respx.post("https://hooks.example/x").mock(
        return_value=httpx.Response(307, headers={"Location": "http://localhost/steal"})
    )
    steal = respx.post("http://localhost/steal").mock(return_value=httpx.Response(200))
    resp = fetch(lambda c: c.request("POST", "https://hooks.example/x", json={"secret": 1}))
    assert resp.status_code == 307 and not steal.called  # the body is never replayed elsewhere


@respx.mock
def test_request_returns_redirects_instead_of_following_them_silently():
    respx.get("https://a.example/x").mock(
        return_value=httpx.Response(302, headers={"Location": "/y"})
    )
    resp = fetch(lambda c: c.request("GET", "https://a.example/x"))
    assert resp.status_code == 302


@pytest.mark.parametrize(
    "host",
    [
        "2130706433",
        "127.1",
        "0x7f.1",
        "0x7f000001",
        "017700000001",
        "0",
        "0177.0.0.1",
        "1.1.1",
        "4294967295",
    ],
)
def test_legacy_numeric_host_spellings_are_blocked(host):
    from cse.http import unsafe_target

    assert unsafe_target(f"http://{host}/") is not None, host


def test_hosts_that_merely_start_with_digits_are_still_allowed():
    from cse.http import unsafe_target

    for ok in (
        "https://1password.com/",
        "https://123.example.com/",
        "https://7shifts.com/",
        "https://0x.co/",
    ):
        assert unsafe_target(ok) is None, ok


def test_resolve_check_fails_closed_and_caches_vetted_hosts():
    calls: list[str] = []

    class Resolving(PoliteClient):
        async def _resolve(self, host: str) -> list[str]:
            calls.append(host)
            return [] if host == "nxdomain.example" else ["93.184.216.34"]

    async def go():
        client = Resolving("ua", resolve_check=True, min_interval=0)
        async with client:
            with pytest.raises(FetchError) as e:
                await client._check_target("https://nxdomain.example/")
            assert e.value.kind == "blocked" and "fail closed" in e.value.detail
            for _ in range(3):
                await client._check_target("https://ok.example/a")
            await client._check_target("https://ok.example/b")

    asyncio.run(go())
    assert calls.count("ok.example") == 1  # vetted once per client, not once per request
