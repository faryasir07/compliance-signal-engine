"""Alert models and sink interface."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol


@dataclass
class AlertItem:
    domain: str
    name: str
    country: str | None
    industry: str | None
    score: int
    tier: str
    frameworks: list[str]
    reasons: list[str]
    next_action: str
    evidence: list[tuple[str, str]] = field(default_factory=list)  # (label, url)
    scorer: str = ""
    why_now: list[str] = field(default_factory=list)  # run-over-run changes, number-backed
    window_days: float | None = None


@dataclass
class AlertReport:
    run_id: int | None
    items: list[AlertItem]
    totals: dict[str, int]
    movers: list[tuple[str, str, list[str]]] = field(default_factory=list)  # (name, domain, facts)
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class AlertSink(Protocol):
    name: str

    async def send_report(self, report: AlertReport) -> str | None: ...

    async def send_failure(self, title: str, details: str) -> None: ...
