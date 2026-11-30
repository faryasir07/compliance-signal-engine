import asyncio

import httpx
import pytest
import respx

from cse.adapters import get_adapter
from cse.enrichment import enrich_domain
from cse.http import FetchError
from tests.conftest import fast_client_factory


def fetch(ats: str, token: str):
    async def go():
        async with fast_client_factory()() as c:
            return await get_adapter(ats).fetch(c, token)

    return asyncio.run(go())


@respx.mock
def test_greenhouse():
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "title": "Security Engineer",
                        "absolute_url": "https://x/1",
                        "content": "&lt;p&gt;We run SOC 2&lt;/p&gt;",
                        "location": {"name": "Berlin"},
                        "departments": [{"name": "Security"}],
                        "first_published": "2026-01-02T10:00:00-05:00",
                    }
                ]
            },
        )
    )
    (p,) = fetch("greenhouse", "acme")
    assert p.description == "We run SOC 2" and p.location == "Berlin" and p.posted_at


@respx.mock
def test_lever_ashby_personio():
    respx.get("https://api.lever.co/v0/postings/lv").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "text": "CISO",
                    "hostedUrl": "https://l/1",
                    "descriptionPlain": "ISO 27001",
                    "categories": {"location": "Vienna", "team": "Sec"},
                    "createdAt": 1767225600000,
                }
            ],
        )
    )
    respx.get("https://api.ashbyhq.com/posting-api/job-board/ab").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "title": "GRC",
                        "jobUrl": "https://a/1",
                        "descriptionPlain": "TISAX",
                        "location": "Paris",
                        "department": "Sec",
                        "publishedAt": "2026-01-01T00:00:00.000+00:00",
                    },
                    {"title": "Hidden", "jobUrl": "https://a/2", "isListed": False},
                ]
            },
        )
    )
    xml = (
        b"<workzag-jobs><position><id>7</id><name>DPO</name><office>Munich</office>"
        b"<department>Legal</department><jobDescriptions><jobDescription><name>Tasks</name>"
        b"<value>&lt;p&gt;GDPR&lt;/p&gt;</value></jobDescription></jobDescriptions>"
        b"<createdAt>2026-01-01T00:00:00+00:00</createdAt></position></workzag-jobs>"
    )
    respx.get("https://pp.jobs.personio.de/xml").mock(return_value=httpx.Response(200, content=xml))
    (lv,) = fetch("lever", "lv")
    (a,) = fetch("ashby", "ab")
    (p,) = fetch("personio", "pp")
    assert (lv.title, lv.location, lv.posted_at is not None) == ("CISO", "Vienna", True)
    assert a.title == "GRC"  # unlisted postings are skipped
    assert p.url == "https://pp.jobs.personio.de/job/7" and "GDPR" in p.description


@respx.mock
def test_errors_are_structured():
    respx.get("https://boards-api.greenhouse.io/v1/boards/gone/jobs").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://bad.jobs.personio.de/xml").mock(
        return_value=httpx.Response(200, content=b"<not xml")
    )
    respx.get("https://api.lever.co/v0/postings/odd").mock(
        return_value=httpx.Response(200, json={"x": 1})
    )
    for ats, tok in (("greenhouse", "gone"), ("personio", "bad"), ("lever", "odd")):
        with pytest.raises(FetchError):
            fetch(ats, tok)
    with pytest.raises(ValueError):
        get_adapter("workday")


@respx.mock
def test_enrichment_security_txt_and_trust_page():
    respx.get("https://good.io/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://good.io/.well-known/security.txt").mock(
        return_value=httpx.Response(200, text="Contact: mailto:sec@good.io")
    )
    respx.get("https://good.io/trust").mock(return_value=httpx.Response(200, text="trust"))
    respx.get("https://bare.io/robots.txt").mock(return_value=httpx.Response(404))
    respx.get(host="bare.io").mock(return_value=httpx.Response(404))
    respx.get("https://nope.io/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /")
    )

    async def go(domain):
        async with fast_client_factory()() as c:
            return await enrich_domain(c, domain)

    good, bare, blocked = (asyncio.run(go(d)) for d in ("good.io", "bare.io", "nope.io"))
    assert (good.has_security_txt, good.has_trust_page, good.trust_url) == (
        True,
        True,
        "https://good.io/trust",
    )
    assert (bare.has_security_txt, bare.has_trust_page) == (False, False)
    assert (blocked.has_security_txt, blocked.has_trust_page) == (
        None,
        None,
    )  # robots => unknown, not "absent"


def test_personio_feed_with_entity_expansion_is_refused_not_expanded():
    import asyncio

    import httpx
    import respx

    from cse.adapters import get_adapter
    from cse.http import FetchError, PoliteClient

    bomb = (
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]>'
        "<workzag-jobs><position><id>1</id><name>&c;</name></position></workzag-jobs>"
    )

    async def go():
        async with PoliteClient("ua", min_interval=0) as client:
            return await get_adapter("personio").fetch(client, "evil")

    with respx.mock:
        respx.get("https://evil.jobs.personio.de/xml").mock(
            return_value=httpx.Response(200, text=bomb)
        )
        with pytest.raises(FetchError) as e:
            asyncio.run(go())
    assert "bad xml" in str(e.value)
