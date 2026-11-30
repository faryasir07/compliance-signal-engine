import asyncio
import json

import httpx
import respx

from cse.config import Settings
from cse.crm import CRMRecord, HubSpotCRM, LocalCRM, build_crm
from tests.conftest import fast_client_factory

BASE = "https://api.hubapi.com"


def rec(i: int, ext: str | None = None) -> CRMRecord:
    return CRMRecord(i, f"c{i}.io", f"C{i}", "DE", "SaaS", 80, "hot", ["SOC 2"], "Call", ext)


def crm() -> HubSpotCRM:
    return HubSpotCRM(
        "tok", "ua", client=fast_client_factory(headers={"Authorization": "Bearer tok"})()
    )


def mock_props():
    respx.post(f"{BASE}/crm/v3/properties/companies").mock(return_value=httpx.Response(409))


def search_result(found: dict[str, str]):
    def handler(request):
        dom = json.loads(request.content)["filterGroups"][0]["filters"][0]["value"]
        return httpx.Response(200, json={"results": [{"id": found[dom]}] if dom in found else []})

    return handler


@respx.mock
def test_creates_missing_updates_existing_and_is_idempotent():
    mock_props()
    respx.post(f"{BASE}/crm/v3/objects/companies/search").mock(
        side_effect=search_result({"c1.io": "900"})
    )
    upd = respx.post(f"{BASE}/crm/v3/objects/companies/batch/update").mock(
        return_value=httpx.Response(200, json={})
    )
    cre = respx.post(f"{BASE}/crm/v3/objects/companies/batch/create").mock(
        return_value=httpx.Response(
            201, json={"results": [{"id": "501", "properties": {"domain": "c2.io"}}]}
        )
    )
    out = asyncio.run(crm().upsert([rec(1), rec(2)]))
    assert [(o.status, o.action, o.external_id) for o in out] == [
        ("synced", "updated", "900"),
        ("synced", "created", "501"),
    ]
    assert json.loads(upd.calls[0].request.content)["inputs"][0]["id"] == "900"
    created = json.loads(cre.calls[0].request.content)["inputs"][0]["properties"]
    assert (
        created["domain"] == "c2.io"
        and created["cse_score"] == "80"
        and created["cse_tier"] == "hot"
    )

    # second run: known external ids => no search, no create, only update (idempotent)
    cre.reset(), upd.reset()
    out2 = asyncio.run(crm().upsert([rec(1, "900"), rec(2, "501")]))
    assert (
        [o.action for o in out2] == ["updated", "updated"]
        and cre.call_count == 0
        and upd.call_count == 1
    )


@respx.mock
def test_429_is_retried_with_retry_after():
    mock_props()
    respx.post(f"{BASE}/crm/v3/objects/companies/batch/update").side_effect = [
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(200, json={}),
    ]
    out = asyncio.run(crm().upsert([rec(1, "900")]))
    assert out[0].status == "synced"


@respx.mock
def test_failures_are_isolated_per_batch_and_search():
    mock_props()
    respx.post(f"{BASE}/crm/v3/objects/companies/search").mock(return_value=httpx.Response(401))
    out = asyncio.run(crm().upsert([rec(1)]))
    assert out[0].status == "failed" and "401" in (out[0].error or "")

    respx.post(f"{BASE}/crm/v3/objects/companies/batch/update").mock(
        return_value=httpx.Response(400)
    )
    out = asyncio.run(crm().upsert([rec(1, "900")]))
    assert out[0].status == "failed"


@respx.mock
def test_batches_of_100():
    mock_props()
    route = respx.post(f"{BASE}/crm/v3/objects/companies/batch/update").mock(
        return_value=httpx.Response(200, json={})
    )
    out = asyncio.run(crm().upsert([rec(i, str(i)) for i in range(1, 251)]))
    assert route.call_count == 3 and all(o.status == "synced" for o in out)


def test_local_crm_and_factory():
    out = asyncio.run(LocalCRM().upsert([rec(5), rec(6, "local-6")]))
    assert [(o.external_id, o.action) for o in out] == [
        ("local-5", "created"),
        ("local-6", "updated"),
    ]
    assert build_crm(Settings(hubspot_token="")).name == "local"
    assert build_crm(Settings(hubspot_token="x")).name == "hubspot"


@respx.mock
def test_check_is_read_only_and_reports_missing_properties():
    respx.get(f"{BASE}/crm/v3/objects/companies").mock(return_value=httpx.Response(200, json={}))
    respx.get(f"{BASE}/crm/v3/properties/companies/cse_score").mock(
        return_value=httpx.Response(200)
    )
    for p in ("cse_tier", "cse_frameworks", "cse_next_action"):
        respx.get(f"{BASE}/crm/v3/properties/companies/{p}").mock(return_value=httpx.Response(404))
    out = asyncio.run(crm().check())
    assert out["read_companies"] == 200
    assert out["property_cse_score"] == "exists"
    assert out["property_cse_tier"] == "missing"
    assert not [c for c in respx.calls if c.request.method != "GET"]
