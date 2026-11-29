"""Public-page enrichment: /.well-known/security.txt, /trust, /security (robots.txt respected)."""

from __future__ import annotations

from dataclasses import dataclass

from cse.http import FetchError, PoliteClient

TRUST_PATHS = ("/trust", "/security")


@dataclass(frozen=True)
class Enrichment:
    has_security_txt: bool | None  # None = could not determine (robots/network)
    has_trust_page: bool | None
    trust_url: str | None = None


async def _probe(client: PoliteClient, url: str) -> bool | None:
    try:
        resp = await client.get_if_allowed(url)
    except FetchError:
        return None
    # guard against soft-404s that redirect to the homepage or a login wall
    final = str(resp.url).lower()
    return resp.status_code == 200 and ("trust" in final or "security" in final)


async def enrich_domain(client: PoliteClient, domain: str) -> Enrichment:
    base = f"https://{domain}"
    sec: bool | None = None
    try:
        resp = await client.get_if_allowed(f"{base}/.well-known/security.txt")
        sec = resp.status_code == 200 and "contact:" in resp.text.lower()
    except FetchError:
        sec = None
    trust: bool | None = False
    trust_url: str | None = None
    unknown = 0
    for path in TRUST_PATHS:
        found = await _probe(client, base + path)
        if found:
            trust, trust_url = True, base + path
            break
        if found is None:
            unknown += 1
    if trust is False and unknown == len(TRUST_PATHS):
        trust = None
    return Enrichment(sec, trust, trust_url)
