"""Build the evidence index for an account from STORED data only (signals, enrichment, snapshots)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from cse.brief.models import Evidence
from cse.models import Account
from cse.privacy import redact
from cse.repositories import SignalRepo, SnapshotRepo

MAX_PER_FRAMEWORK = 3


def build_evidence(session: Session, acc: Account) -> list[Evidence]:
    signals = SignalRepo(session).for_account(acc.id)
    out: list[Evidence] = []

    def add(kind: str, label: str, snippet: str, url: str) -> None:
        out.append(Evidence(f"E{len(out) + 1}", kind, redact(label), redact(snippet), url))

    per_fw: dict[str, int] = {}
    for s in sorted(
        (x for x in signals if x.type == "framework_mention" and x.framework),
        key=lambda x: (x.framework or "", x.id),
    ):
        fw = s.framework or ""
        if per_fw.get(fw, 0) < MAX_PER_FRAMEWORK and s.evidence_url:
            per_fw[fw] = per_fw.get(fw, 0) + 1
            add("framework", fw, s.snippet or "", s.evidence_url)
    seen_titles: set[str] = set()
    for s in sorted(
        (x for x in signals if x.type == "security_hiring"), key=lambda x: x.snippet or ""
    ):
        title = (s.snippet or "").strip()
        if title and title not in seen_titles and s.evidence_url:
            seen_titles.add(title)
            add("security_role", title, title, s.evidence_url)
    for s in [x for x in signals if x.type == "enterprise_language"][:2]:
        if s.evidence_url:
            add("enterprise", "buyer-side diligence wording", s.snippet or "", s.evidence_url)

    board = acc.source_url or f"https://{acc.domain}"
    add("board", "public job board", f"{acc.job_count or 0} open public roles", board)
    for label, flag, path in (
        ("trust page", acc.has_trust_page, "/trust"),
        ("security.txt", acc.has_security_txt, "/.well-known/security.txt"),
    ):
        if flag is not None:
            add(
                "enrichment",
                label,
                f"{label}: {'present' if flag else 'not found'}",
                f"https://{acc.domain}{path}",
            )
    delta = SnapshotRepo(session).delta(acc.id)
    if delta is not None:
        for fact in delta.facts():
            add("snapshot", "change since previous snapshot", fact, board)
    return out
