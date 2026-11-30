from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from cse import metrics
from cse.api.app import create_app
from cse.db import session_scope
from cse.jobs import JobQueue, Worker
from cse.models import Run, Score, utcnow
from cse.repositories import AccountRepo
from cse.scoring import RulesScorer, ScorerChain, ScoreResult, ScoringInput
from cse.services.brief import generate_brief
from tests.test_brief import populate


def val(name: str, **labels: str) -> float:
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


class Delta:
    """Counter delta across a block (the registry is process-global)."""

    def __init__(self, name: str, **labels: str) -> None:
        self.name, self.labels = name, labels

    def __enter__(self) -> Delta:
        self.before = val(self.name, **self.labels)
        return self

    def __exit__(self, *exc: object) -> None:
        self.value = val(self.name, **self.labels) - self.before


def test_metrics_endpoint_exposes_text_format_and_build_info(settings, factory):
    client = TestClient(create_app(settings, factory))
    r = client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    body = r.text
    assert "# TYPE cse_http_requests_total counter" in body
    assert 'cse_build_info{version="' in body
    assert "cse_db_up 1.0" in body and 'cse_jobs{status="dead"} 0.0' in body
    assert '"/metrics"' not in body  # scraping itself is not counted as traffic


def test_http_metrics_use_route_templates_not_raw_paths(settings, seeded):
    client = TestClient(create_app(settings, seeded))
    with Delta(
        "cse_http_requests_total", method="GET", route="/accounts/{domain}", status="2xx"
    ) as ok:
        client.get("/accounts/acme.example")
        client.get("/accounts/beta.example")
    with Delta(
        "cse_http_requests_total", method="GET", route="/accounts/{domain}", status="4xx"
    ) as miss:
        client.get("/accounts/nope.example")
    with Delta("cse_http_requests_total", method="GET", route="unmatched", status="4xx") as unk:
        client.get("/totally/unknown/path/123")
    assert (ok.value, miss.value, unk.value) == (2, 1, 1)
    body = client.get("/metrics").text
    assert "acme.example" not in body and "/totally/unknown" not in body  # bounded cardinality
    assert val("cse_http_request_duration_seconds_count", route="/accounts/{domain}") >= 3


def test_webhook_metrics(settings, seeded):
    import hashlib
    import hmac
    import json

    client = TestClient(create_app(settings, seeded))
    body = json.dumps({"company_domain": "acme.example", "country": "DE", "role": "CISO"}).encode()
    sig = "sha256=" + hmac.new(settings.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    with Delta("cse_webhook_rejected_total", reason="invalid_signature") as bad:
        assert (
            client.post(
                "/webhooks/inbound-lead", content=body, headers={"X-Signature-256": "sha256=0"}
            ).status_code
            == 401
        )
    with Delta("cse_webhook_rejected_total", reason="invalid_payload") as inv:
        junk = b"{}"
        jsig = (
            "sha256=" + hmac.new(settings.webhook_secret.encode(), junk, hashlib.sha256).hexdigest()
        )
        assert (
            client.post(
                "/webhooks/inbound-lead", content=junk, headers={"X-Signature-256": jsig}
            ).status_code
            == 422
        )
    total = sum(val("cse_webhook_leads_total", tier=t) for t in ("hot", "warm", "cold"))
    assert (
        client.post(
            "/webhooks/inbound-lead", content=body, headers={"X-Signature-256": sig}
        ).status_code
        == 200
    )
    assert sum(val("cse_webhook_leads_total", tier=t) for t in ("hot", "warm", "cold")) == total + 1
    assert (bad.value, inv.value) == (1, 1)


def _inp() -> ScoringInput:
    return ScoringInput(domain="a.io", name="A", framework_counts={"SOC 2": 2}, job_count=10)


class FakeLLM:
    def __init__(self, name: str, reasons: list[str] | Exception) -> None:
        self.name, self.reasons = name, reasons

    def score(self, inp: ScoringInput) -> ScoreResult:
        if isinstance(self.reasons, Exception):
            raise self.reasons
        return ScoreResult(
            score=80, tier="hot", frameworks=[], reasons=self.reasons, next_action="Call."
        )


def test_scorer_chain_metrics_cover_every_outcome():
    from cse.scoring.base import ScorerError

    with (
        Delta("cse_scorer_calls_total", scorer="llm_a", outcome="error") as err,
        Delta("cse_scorer_calls_total", scorer="llm_b", outcome="no_supported_reason") as nosup,
        Delta("cse_scorer_calls_total", scorer="llm_c", outcome="guard_rejected") as guard,
        Delta("cse_scorer_calls_total", scorer="llm_d", outcome="ok") as ok,
        Delta("cse_llm_reasons_total", result="supported") as sup,
        Delta("cse_llm_reasons_total", result="unsupported") as uns,
        Delta("cse_scorer_duration_seconds_count", scorer="rules") as rules_calls,
    ):
        for fake in (
            FakeLLM("llm_a", ScorerError("down")),
            FakeLLM("llm_b", ["Market tailwinds are strong"]),
            FakeLLM("llm_c", ["High hiring velocity", "Rapid growth"]),
            FakeLLM("llm_d", ["SOC 2 (2) appears", "TISAX is coming"]),
        ):
            ScorerChain([fake, RulesScorer()]).score(_inp())  # type: ignore[list-item]
    assert (err.value, nosup.value, guard.value, ok.value) == (1, 1, 1, 1)
    # fact-check results: llm_d kept 1 and dropped 1; llm_b dropped its only reason (-> fallback);
    # llm_c was stopped by the trend guard before any fact-check, so it adds nothing here
    assert sup.value == 1 and uns.value == 2
    assert rules_calls.value == 3  # llm_a, llm_b and llm_c fell back to rules; llm_d did not


def test_pipeline_run_metrics_fold_counts():
    with (
        Delta("cse_runs_total", status="partial") as runs,
        Delta("cse_collect_accounts_total", result="failed") as failed,
        Delta("cse_signals_total", change="removed_stale") as stale,
        Delta("cse_upstream_http_total", kind="throttled_429") as r429,
        Delta("cse_crm_sync_total", result="skipped") as skipped,
        Delta("cse_alerts_total", kind="failure") as alerts,
    ):
        metrics.observe_run(
            "partial",
            12.0,
            {
                "collected": 90,
                "failed": 10,
                "stale_signals_removed": 7,
                "http_throttled_429": 4,
                "sync_skipped_unchanged": 90,
                "failure_alert_sent": True,
            },
        )
    assert (runs.value, failed.value, stale.value, r429.value, skipped.value, alerts.value) == (
        1,
        10,
        7,
        4,
        90,
        1,
    )


def test_worker_job_metrics(factory):
    with session_scope(factory) as s:
        q = JobQueue(s)
        q.enqueue("ok_kind")
        q.enqueue("bad_kind", max_attempts=1)
        q.enqueue("retry_kind", max_attempts=3)
    handlers = {"ok_kind": lambda p: {}, "bad_kind": lambda p: 1 / 0, "retry_kind": lambda p: 1 / 0}
    w = Worker(factory, handlers, worker_id="w", lease_seconds=60, poll_interval=0.01)
    with (
        Delta("cse_jobs_finished_total", kind="ok_kind", status="succeeded") as a,
        Delta("cse_jobs_finished_total", kind="bad_kind", status="dead") as b,
        Delta("cse_jobs_finished_total", kind="retry_kind", status="retry") as c,
    ):
        while w.run_once():
            pass
    assert (a.value, b.value, c.value) == (1, 1, 1)
    assert val("cse_job_duration_seconds_count", kind="ok_kind") >= 1


def test_brief_claim_metrics(seeded):
    populate(seeded)
    with Delta("cse_brief_claims_total", writer="deterministic", result="verified") as v:
        with session_scope(seeded) as s:
            vb, _ = generate_brief(s, "acme.example")
    assert v.value == vb.verified > 0


def test_db_state_gauges_reflect_the_database(settings, seeded):
    with session_scope(seeded) as s:
        accounts = {a.domain: a for a in AccountRepo(s).all()}
        for acc, tier, score in (
            (accounts["acme.example"], "hot", 90),
            (accounts["beta.example"], "cold", 5),
        ):
            s.add(
                Score(
                    account_id=acc.id,
                    score=score,
                    tier=tier,
                    frameworks=[],
                    reasons=["r"],
                    next_action="n",
                    scorer="rules",
                    input_hash="h",
                )
            )
        q = JobQueue(s)
        q.enqueue("x", run_after=utcnow() - timedelta(seconds=120))
        dead, _ = q.enqueue("y", max_attempts=1)
        s.flush()
        s.add(
            Run(
                kind="pipeline",
                status="success",
                finished_at=utcnow(),
                counts={"collected": 8, "failed": 2},
            )
        )
    collector = metrics.DbStateCollector(seeded, ttl=0)
    got = {
        (m.name, tuple(sorted(sm.labels.items()))): sm.value
        for m in collector.collect()
        for sm in m.samples
    }
    assert (
        got[("cse_accounts", (("tier", "hot"),))] == 1
        and got[("cse_accounts", (("tier", "cold"),))] == 1
    )
    assert got[("cse_accounts_total", ())] == 2
    assert got[("cse_jobs", (("status", "queued"),))] == 2
    assert got[("cse_jobs_oldest_queued_age_seconds", ())] >= 100
    assert got[("cse_last_run_collect_error_ratio", ())] == pytest.approx(0.2)
    assert got[("cse_last_successful_run_timestamp_seconds", ())] > 0
    assert got[("cse_db_up", ())] == 1
    assert dead is not None


def test_db_failure_degrades_to_db_up_zero_instead_of_failing_the_scrape():
    class Boom:
        def __call__(self):
            raise RuntimeError("db down")

    collector = metrics.DbStateCollector(Boom(), ttl=0)  # type: ignore[arg-type]
    samples = [(m.name, sm.value) for m in collector.collect() for sm in m.samples]
    assert samples == [("cse_db_up", 0)]


def test_collector_caches_between_scrapes(seeded):
    calls = {"n": 0}
    real = seeded

    def counting():
        calls["n"] += 1
        return real()

    collector = metrics.DbStateCollector(counting, ttl=60)  # type: ignore[arg-type]
    list(collector.collect())
    list(collector.collect())
    assert calls["n"] == 1


def test_register_db_state_is_idempotent(seeded):
    metrics.register_db_state(seeded)
    metrics.register_db_state(seeded)
    names = [m.name for m in metrics.REGISTRY.collect() if m.name == "cse_db_up"]
    assert names == ["cse_db_up"]
