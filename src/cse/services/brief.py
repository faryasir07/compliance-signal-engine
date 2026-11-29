"""Account brief service: evidence index -> writer -> citation verifier -> Markdown."""

from __future__ import annotations

from sqlalchemy.orm import Session

from cse import metrics
from cse.brief.evidence import build_evidence
from cse.brief.models import VerifiedBrief
from cse.brief.render import render_markdown
from cse.brief.verifier import verify_brief
from cse.brief.writers import BriefWriter, DeterministicWriter
from cse.logging import get_logger
from cse.repositories import AccountRepo, ContactRepo, ScoreRepo
from cse.scoring.base import ScorerError
from cse.services.score import build_scoring_input

log = get_logger("brief")
MIN_VERIFIED = 2


class AccountNotFound(LookupError):
    pass


def generate_brief(
    session: Session, domain: str, writer: BriefWriter | None = None
) -> tuple[VerifiedBrief, str]:
    """Returns the verified brief and its Markdown. A non-deterministic writer that fails, or whose
    output keeps fewer than MIN_VERIFIED claims, is replaced by the deterministic writer."""
    acc = AccountRepo(session).get_by_domain(domain)
    if acc is None:
        raise AccountNotFound(domain)
    inp = build_scoring_input(session, acc)
    evidence = build_evidence(session, acc)
    notes: list[str] = []
    vb: VerifiedBrief | None = None
    if writer is not None and writer.name != "deterministic":
        try:
            vb = verify_brief(writer.write(inp, evidence), evidence, inp)
            if sum(v.ok for v in vb.claims) < MIN_VERIFIED:
                notes.append(
                    f"{writer.name} draft kept only {sum(v.ok for v in vb.claims)} verified claims "
                    f"(minimum {MIN_VERIFIED}); used the deterministic writer instead."
                )
                vb = None
        except ScorerError as e:
            notes.append(f"{writer.name} failed ({e}); used the deterministic writer.")
            log.warning("brief_writer_failed", writer=writer.name, domain=acc.domain, error=str(e))
    if vb is None:
        vb = verify_brief(DeterministicWriter().write(inp, evidence), evidence, inp)
    vb.notes = notes
    score = ScoreRepo(session).latest(acc.id)
    roles = [(c.role, c.persona) for c in ContactRepo(session).for_account(acc.id)]
    md = render_markdown(
        vb,
        name=acc.name,
        meta=" / ".join(x for x in (acc.country, acc.industry) if x) or "n/a",
        score_line=f"score {score.score} ({score.tier}, {score.scorer})"
        if score
        else "not scored yet",
        next_action=score.next_action if score else "n/a",
        roles=roles,
    )
    for v in [*vb.claims, *vb.talk_track]:
        metrics.BRIEF_CLAIMS.labels(vb.brief.writer, "verified" if v.ok else "dropped").inc()
    return vb, md
