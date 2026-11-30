"""Alert sinks: Markdown report (default) and Slack incoming webhook (SLACK_WEBHOOK_URL)."""

from __future__ import annotations

from pathlib import Path

from cse.alerts.base import AlertItem, AlertReport, AlertSink
from cse.config import Settings
from cse.http import FetchError, PoliteClient
from cse.logging import get_logger

log = get_logger("alerts")


def render_item(it: AlertItem, rank: int) -> str:
    where = " / ".join(x for x in (it.country, it.industry) if x)
    lines = [f"### {rank}. {it.name} (`{it.domain}`) - score {it.score} ({it.tier})"]
    if where:
        lines.append(
            f"*{where}*" + (f" · frameworks: {', '.join(it.frameworks)}" if it.frameworks else "")
        )
    lines.append("")
    if it.why_now:
        lines.append(f"**What changed** (vs the snapshot {it.window_days or 0:.1f} days earlier)")
        lines.extend(f"- {c}" for c in it.why_now[:4])
        lines.append("")
    lines.append("**Why call today**")
    lines.extend(f"- {r}" for r in it.reasons[:5])
    if it.evidence:
        lines.append("")
        lines.append("**Evidence**")
        lines.extend(f"- [{label}]({url})" for label, url in it.evidence[:3])
    lines += ["", f"**Next action:** {it.next_action}", ""]
    return "\n".join(lines)


def render_markdown(report: AlertReport) -> str:
    t = report.totals
    head = [
        f"# Hot accounts - {report.generated_at:%Y-%m-%d}",
        "",
        f"{f'Run #{report.run_id}: ' if report.run_id else ''}"
        f"{t.get('accounts', 0)} accounts scored, "
        f"{t.get('hot', 0)} hot, {t.get('warm', 0)} warm, {t.get('cold', 0)} cold.",
        "",
    ]
    if "with_history" in t:
        note = (
            f"Change history available for {t['with_history']} of {t.get('accounts', 0)} accounts"
        )
        if not t["with_history"]:
            note += " (first snapshot: changes appear from the next run)"
        head.insert(3, note + ".\n")
    if not report.items:
        head.append("_No hot accounts today._")
    body = [render_item(it, i) for i, it in enumerate(report.items, 1)]
    movers: list[str] = []
    if report.movers:
        movers = ["## Changed since the previous snapshot", ""]
        movers += [
            f"- **{name}** (`{domain}`): " + "; ".join(facts[:3])
            for name, domain, facts in report.movers
        ]
        movers.append("")
    return "\n".join(head + body + movers) + "\n"


class MarkdownReport:
    name = "markdown"

    def __init__(self, reports_dir: str) -> None:
        self.dir = Path(reports_dir)

    async def send_report(self, report: AlertReport) -> str | None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"alert-{report.generated_at:%Y-%m-%d}.md"
        path.write_text(render_markdown(report), encoding="utf-8")
        log.info("markdown_report_written", path=str(path), items=len(report.items))
        return str(path)

    async def send_failure(self, title: str, details: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "FAILURE.md").write_text(f"# {title}\n\n{details}\n", encoding="utf-8")


class SlackWebhook:
    name = "slack"

    def __init__(self, url: str, user_agent: str, client: PoliteClient | None = None) -> None:
        self.url = url
        self.client = client or PoliteClient(user_agent, max_retries=3, resolve_check=True)

    async def _post(self, payload: dict[str, object]) -> None:
        try:
            resp = await self.client.request("POST", self.url, json=payload)
        except FetchError as e:
            log.error("slack_post_failed", kind=e.kind, status=e.status)
            return
        if resp.status_code != 200:
            log.error("slack_post_failed", status=resp.status_code)

    async def send_report(self, report: AlertReport) -> str | None:
        t = report.totals
        blocks: list[dict[str, object]] = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"{len(report.items)} hot accounts today"},
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"Run #{report.run_id}: {t.get('accounts', 0)} scored · "
                        f"{t.get('hot', 0)} hot · {t.get('warm', 0)} warm",
                    }
                ],
            },
        ]
        for it in report.items[:10]:
            why = "\n".join(f"• {r}" for r in it.reasons[:3])
            link = f"\n<{it.evidence[0][1]}|{it.evidence[0][0]}>" if it.evidence else ""
            changed = "".join(f"\n:new: {c}" for c in it.why_now[:2])
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*{it.name}* (`{it.domain}`) - *{it.score}*{changed}\n"
                        f"{why}{link}\n_Next:_ {it.next_action}",
                    },
                }
            )
        await self._post({"text": f"{len(report.items)} hot accounts today", "blocks": blocks})
        return "slack"

    async def send_failure(self, title: str, details: str) -> None:
        await self._post({"text": f":rotating_light: *{title}*\n{details[:2500]}"})


def build_sinks(settings: Settings) -> list[AlertSink]:
    sinks: list[AlertSink] = [MarkdownReport(settings.reports_dir)]
    if settings.slack_webhook_url:
        sinks.append(SlackWebhook(settings.slack_webhook_url, settings.user_agent))
    return sinks
