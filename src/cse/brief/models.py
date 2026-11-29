"""Data shapes for account briefs. Plain dataclasses: no I/O, no SQL."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Evidence:
    """One citable fact from stored data. `id` is what a claim cites ("E3")."""

    id: str
    kind: str  # framework | security_role | enterprise | enrichment | board | snapshot
    label: str  # framework name, role title, or short description
    snippet: str  # the text a quote must appear in
    url: str


@dataclass
class Claim:
    text: str
    cites: list[str]
    quote: str | None = None  # verbatim text that must appear in a cited snippet


@dataclass
class Brief:
    domain: str
    summary: str = ""
    claims: list[Claim] = field(default_factory=list)
    talk_track: list[Claim] = field(default_factory=list)
    writer: str = "deterministic"


@dataclass
class Verdict:
    claim: Claim
    problems: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class VerifiedBrief:
    brief: Brief
    evidence: list[Evidence]
    claims: list[Verdict]
    talk_track: list[Verdict]
    notes: list[str] = field(default_factory=list)

    @property
    def verified(self) -> int:
        return sum(v.ok for v in [*self.claims, *self.talk_track])

    @property
    def total(self) -> int:
        return len(self.claims) + len(self.talk_track)

    @property
    def dropped(self) -> list[Verdict]:
        return [v for v in [*self.claims, *self.talk_track] if not v.ok]
