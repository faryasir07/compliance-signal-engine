from __future__ import annotations

import asyncio
from collections import Counter

import httpx
import pytest

from cse.adapters import get_adapter
from cse.bench import FakeAts, board_for, make_fleet, render, run_scale_test
from cse.bench.fleet import stable_fraction
from cse.bench.runner import QueryCounter, fresh_database, peak_rss_mb, percentile
from cse.db import make_engine, upgrade_schema
from cse.enrichment import enrich_domain
from cse.http import FetchError, PoliteClient


async def _no_sleep(_: float) -> None:
    return None


def client_for(fake: FakeAts) -> PoliteClient:
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake.app), follow_redirects=True, timeout=10
    )
    return PoliteClient("bench-test", min_interval=0, sleep=_no_sleep, max_retries=2, client=http)


def test_fleet_is_deterministic_and_matches_the_real_ats_mix():
    a, b = make_fleet(2000, seed=7), make_fleet(2000, seed=7)
    assert a == b and a != make_fleet(2000, seed=8)
    assert len({c.domain for c in a}) == 2000 and len({c.board_token for c in a}) == 2000
    mix = Counter(c.ats for c in a)
    assert 0.40 < mix["greenhouse"] / 2000 < 0.54 and 0.38 < mix["ashby"] / 2000 < 0.50
    assert mix["personio"] > 0 and mix["lever"] > 0


def test_boards_are_stable_and_a_bumped_version_changes_them():
    assert board_for("co00001", 7, 0) == board_for("co00001", 7, 0)
    sizes = [len(board_for(f"co{i:05d}", 7)) for i in range(300)]
    assert min(sizes) >= 2 and max(sizes) <= 300 + 5 and 10 < sorted(sizes)[150] < 60
    base, bumped = board_for("co00003", 7, 0), board_for("co00003", 7, 1)
    assert len(bumped) == len(base) + 5


@pytest.mark.parametrize("ats", ["greenhouse", "lever", "ashby", "personio"])
def test_every_real_adapter_parses_the_fake_ats(ats):
    fleet = [c for c in make_fleet(400, seed=7) if c.ats == ats]
    company = fleet[0]
    fake = FakeAts(seed=7)

    async def go():
        async with client_for(fake) as client:
            return await get_adapter(ats).fetch(client, company.board_token or "")

    posts = asyncio.run(go())
    expected = board_for(company.board_token or "", 7)
    assert len(posts) == len(expected)
    assert [p.title for p in posts[:5]] == [j.title for j in expected[:5]]
    assert all(p.url.startswith("https://") and p.description for p in posts)


def test_enrichment_pages_follow_the_deterministic_flags():
    fake = FakeAts(seed=7)
    domains = [c.domain for c in make_fleet(60, seed=7)]

    async def go():
        async with client_for(fake) as client:
            return [await enrich_domain(client, d) for d in domains]

    results = asyncio.run(go())
    for domain, e in zip(domains, results, strict=True):
        assert e.has_security_txt is (stable_fraction("sec", 7, domain) < 0.30)
        assert e.has_trust_page is (stable_fraction("trust", 7, domain) < 0.25)


def test_fault_injection_errors_and_single_throttle_with_retry():
    broken = FakeAts(seed=1, error_rate=1.0)

    async def hit(fake: FakeAts):
        async with client_for(fake) as client:
            return await get_adapter("greenhouse").fetch(client, "co00001"), client.stats

    with pytest.raises(FetchError):
        asyncio.run(hit(broken))
    assert broken.hits["500"] >= 1
    throttled = FakeAts(seed=1, throttle_rate=1.0)
    posts, stats = asyncio.run(hit(throttled))
    assert posts and stats["throttled_429"] == 1 and throttled.hits["429"] == 1  # first try only


def test_bumping_a_board_changes_what_the_ats_serves():
    fake = FakeAts(seed=7)

    async def count():
        async with client_for(fake) as client:
            return len(await get_adapter("greenhouse").fetch(client, "co00007"))

    before = asyncio.run(count())
    fake.bump(["co00007"])
    assert asyncio.run(count()) == before + 5


def test_unsafe_bench_database_names_are_refused():
    with pytest.raises(ValueError, match="cse_bench"):
        fresh_database("postgresql+psycopg://cse:cse@localhost:5432/cse")
    with pytest.raises(ValueError, match="cse_bench"):
        fresh_database("postgresql+psycopg://cse:cse@localhost:5432/production")
    assert fresh_database("sqlite:///x.db") == "sqlite:///x.db"  # nothing to drop


def test_helpers():
    assert percentile([], 95) == 0.0 and percentile([5], 99) == 5
    assert percentile(list(range(1, 101)), 95) == 95
    rss = peak_rss_mb()
    assert rss is None or rss > 10


def test_query_counter_counts_statements(tmp_path):
    from sqlalchemy import text

    url = f"sqlite:///{tmp_path / 'q.db'}"
    upgrade_schema(url)
    engine = make_engine(url)
    counter = QueryCounter(engine)
    with engine.connect() as c:
        c.execute(text("SELECT 1"))
        c.execute(text("SELECT 2"))
    assert counter.count == 2


def test_end_to_end_scale_run_on_sqlite_and_report_rendering(tmp_path):
    report = run_scale_test(
        f"sqlite:///{tmp_path / 'bench.db'}",
        accounts=30,
        latency_ms=0,
        error_rate=0.0,
        throttle_rate=0.0,
        changed_fraction=0.10,
        queue_jobs=40,
        queue_workers=2,
        api_requests=40,
        api_concurrency=4,
    )
    stages = {s["name"]: s for s in report["stages"]}
    assert stages["collect (first)"]["counts"]["collected"] == 30
    assert stages["collect (first)"]["counts"]["failed"] == 0
    assert stages["score (rules, all)"]["counts"]["scored"] == 30
    assert stages["sync (LocalCRM)"]["counts"]["synced"] == 30
    assert stages["full run, nothing changed"]["status"] == "success"
    # idempotency at scale: nothing changed -> nothing re-scored; 10% of boards changed -> 3 re-scored
    assert stages["full run, 10% boards changed"]["rescored"] == 3
    assert stages["warehouse refresh"]["rows"] > 30
    assert report["queue"]["succeeded"] == 40 and report["queue"]["processed_more_than_once"] == 0
    assert (
        report["api"]["errors"] == {}
        and report["api"]["runs_rps"]
        and len(report["api"]["runs_rps"]) == 3
    )
    assert report["fake_ats_hits"]["board"] >= 90  # three collection passes over 30 boards
    md = render(report)
    for needle in (
        "## Pipeline stages",
        "## Queue",
        "## API under load",
        "collect (first)",
        "median",
    ):
        assert needle in md
