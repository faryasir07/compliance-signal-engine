import asyncio
import json

import httpx
import respx

from cse.alerts import (
    AlertItem,
    AlertReport,
    MarkdownReport,
    SlackWebhook,
    build_sinks,
    render_markdown,
)
from cse.config import Settings
from cse.models import Run
from cse.services.alerting import alert_on_failure, failure_reason
from tests.conftest import fast_client_factory

ITEM = AlertItem(
    "acme.io",
    "Acme",
    "DE",
    "Fintech",
    91,
    "hot",
    ["SOC 2"],
    ["+20 mentions SOC 2", "+15 hiring CISO"],
    "Call this week",
    [('SOC 2: "audit"', "https://jobs/1")],
)
REPORT = AlertReport(7, [ITEM], {"accounts": 10, "hot": 1, "warm": 3, "cold": 6})


def test_markdown_contains_why_and_evidence(tmp_path):
    md = render_markdown(REPORT)
    assert "Why call today" in md and "https://jobs/1" in md and "Call this week" in md
    path = asyncio.run(MarkdownReport(str(tmp_path)).send_report(REPORT))
    assert path and (tmp_path / path.split("\\")[-1].split("/")[-1]).exists()
    assert "No hot accounts" in render_markdown(AlertReport(1, [], {}))


@respx.mock
def test_slack_sink_posts_blocks_and_failures():
    route = respx.post("https://hooks.slack.test/x").mock(
        return_value=httpx.Response(200, text="ok")
    )
    sink = SlackWebhook("https://hooks.slack.test/x", "ua", client=fast_client_factory()())
    asyncio.run(sink.send_report(REPORT))
    body = json.loads(route.calls[0].request.content)
    assert "1 hot accounts" in body["text"] and any("Acme" in str(b) for b in body["blocks"])
    asyncio.run(sink.send_failure("run failed", "details"))
    assert "run failed" in json.loads(route.calls[1].request.content)["text"]


@respx.mock
def test_slack_errors_never_raise():
    respx.post("https://hooks.slack.test/x").mock(return_value=httpx.Response(400))
    sink = SlackWebhook("https://hooks.slack.test/x", "ua", client=fast_client_factory()())
    asyncio.run(sink.send_report(REPORT))  # logged, not raised


def test_build_sinks_enables_slack_only_with_url(tmp_path):
    assert [s.name for s in build_sinks(Settings(reports_dir=str(tmp_path)))] == ["markdown"]
    names = [
        s.name
        for s in build_sinks(Settings(reports_dir=str(tmp_path), slack_webhook_url="https://h"))
    ]
    assert names == ["markdown", "slack"]


def test_failure_reason_for_failed_run_and_high_error_rate():
    assert "failed" in failure_reason(Run(id=1, status="failed", errors=["boom"], counts={}), 0.25)
    assert "error rate" in failure_reason(
        Run(id=2, status="partial", errors=[], counts={"collected": 6, "failed": 4}), 0.25
    )
    assert (
        failure_reason(
            Run(id=3, status="success", errors=[], counts={"collected": 9, "failed": 1}), 0.25
        )
        is None
    )


def test_alert_on_failure_dispatches_to_all_sinks(tmp_path):
    seen: list[str] = []

    class Sink:
        name = "t"

        async def send_report(self, r):
            return None

        async def send_failure(self, title, details):
            seen.append(title)

    class Broken(Sink):
        async def send_failure(self, title, details):
            raise RuntimeError("x")

    run = Run(id=9, status="failed", errors=["db down"], counts={})
    assert alert_on_failure(run, [Broken(), Sink()], 0.25) is True and "db down" in seen[0]
    assert (
        alert_on_failure(Run(id=1, status="success", errors=[], counts={}), [Sink()], 0.25) is False
    )
