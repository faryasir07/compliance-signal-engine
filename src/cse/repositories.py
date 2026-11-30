"""Repository layer: all SQL lives here; services and API never touch the ORM query API directly."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cse.changes import Delta, State, compute_delta
from cse.dedup import Company, normalize_domain
from cse.extraction import SignalCandidate, content_hash
from cse.models import (
    Account,
    AccountSnapshot,
    Contact,
    CrmSync,
    Feedback,
    InboundLead,
    Run,
    Score,
    Signal,
    utcnow,
)
from cse.privacy import redact
from cse.scoring.base import ScoreResult


class AccountRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def upsert_company(self, c: Company) -> tuple[Account, bool]:
        dom = normalize_domain(c.domain)
        acc = self.s.scalar(select(Account).where(Account.domain == dom))
        created = acc is None
        if acc is None:
            acc = Account(domain=dom, name=c.name)
            self.s.add(acc)
        acc.name, acc.country, acc.industry = c.name, c.country, c.industry
        acc.ats, acc.board_token = c.ats, c.board_token
        self.s.flush()
        return acc, created

    def get_by_domain(self, domain: str) -> Account | None:
        return self.s.scalar(select(Account).where(Account.domain == normalize_domain(domain)))

    def all(self) -> Sequence[Account]:
        return self.s.scalars(select(Account).order_by(Account.id)).all()

    def count(self) -> int:
        return self.s.scalar(select(func.count(Account.id))) or 0

    def latest_scores(self, scorer: str | None = None) -> dict[int, Score]:
        sub = select(func.max(Score.id)).group_by(Score.account_id)
        if scorer:
            sub = sub.where(Score.scorer == scorer)
        return {sc.account_id: sc for sc in self.s.scalars(select(Score).where(Score.id.in_(sub)))}

    def list_with_scores(
        self,
        *,
        tier: str | None = None,
        country: str | None = None,
        industry: str | None = None,
        framework: str | None = None,
        min_score: int | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[tuple[Account, Score | None]], int]:
        latest_id = (
            select(func.max(Score.id))
            .where(Score.account_id == Account.id)
            .correlate(Account)
            .scalar_subquery()
        )
        stmt = select(Account, Score).outerjoin(Score, Score.id == latest_id)
        if tier:
            stmt = stmt.where(Score.tier == tier)
        if country:
            stmt = stmt.where(Account.country == country.upper())
        if industry:
            stmt = stmt.where(func.lower(Account.industry) == industry.lower())
        if min_score is not None:
            stmt = stmt.where(Score.score >= min_score)
        if q:
            stmt = stmt.where(Account.name.ilike(f"%{q}%") | Account.domain.ilike(f"%{q}%"))
        if framework:
            stmt = stmt.where(
                select(Signal.id)
                .where(Signal.account_id == Account.id, Signal.framework == framework)
                .correlate(Account)
                .exists()
            )
        total = self.s.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
        stmt = (
            stmt.order_by(Score.score.desc().nulls_last(), Account.name).limit(limit).offset(offset)
        )
        rows: list[tuple[Account, Score | None]] = [(a, sc) for a, sc in self.s.execute(stmt).all()]
        return rows, total


class SignalRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add_new(self, account_id: int, cands: Sequence[SignalCandidate]) -> int:
        """Idempotent: signals are keyed by content_hash; re-runs insert nothing new."""
        hashed = {content_hash(account_id, c): c for c in cands}
        if not hashed:
            return 0
        existing = set(
            self.s.scalars(select(Signal.content_hash).where(Signal.content_hash.in_(hashed)))
        )
        new = [(h, c) for h, c in hashed.items() if h not in existing]
        for h, c in new:
            self.s.add(
                Signal(
                    account_id=account_id,
                    type=c.type,
                    framework=c.framework,
                    evidence_url=c.evidence_url[:1024],
                    snippet=c.snippet[:1000],
                    content_hash=h,
                )
            )
        self.s.flush()
        return len(new)

    def replace_current(self, account_id: int, cands: Sequence[SignalCandidate]) -> tuple[int, int]:
        """Make stored signals match the live board: add new ones, drop ones no longer present.

        Stale signals (closed jobs, or evidence from an older extractor) would otherwise keep
        inflating scores forever; history lives in `account_snapshots`.
        Returns (added, removed).
        """
        added = self.add_new(account_id, cands)
        current = {content_hash(account_id, c) for c in cands}
        stale = self.s.scalars(
            select(Signal).where(
                Signal.account_id == account_id, Signal.content_hash.not_in(current)
            )
            if current
            else select(Signal).where(Signal.account_id == account_id)
        ).all()
        for sig in stale:
            self.s.delete(sig)
        self.s.flush()
        return added, len(stale)

    def for_accounts(self, account_ids: Iterable[int]) -> dict[int, list[Signal]]:
        """All signals for many accounts in a few queries (avoids one query per account)."""
        ids = list(account_ids)
        out: dict[int, list[Signal]] = {i: [] for i in ids}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            for sig in self.s.scalars(
                select(Signal)
                .where(Signal.account_id.in_(chunk))
                .order_by(Signal.account_id, Signal.detected_at.desc())
            ):
                out[sig.account_id].append(sig)
        return out

    def for_account(self, account_id: int) -> Sequence[Signal]:
        return self.s.scalars(
            select(Signal)
            .where(Signal.account_id == account_id)
            .order_by(Signal.detected_at.desc())
        ).all()


class ContactRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def upsert_roles(self, account_id: int, roles: Sequence[tuple[str, str]]) -> int:
        have = {
            c.role: c
            for c in self.s.scalars(select(Contact).where(Contact.account_id == account_id))
        }
        added = 0
        for role, persona in roles:
            if role in have:
                have[role].persona = persona
            else:
                self.s.add(Contact(account_id=account_id, role=role, persona=persona))
                added += 1
        self.s.flush()
        return added

    def for_account(self, account_id: int) -> Sequence[Contact]:
        return self.s.scalars(select(Contact).where(Contact.account_id == account_id)).all()


class ScoreRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def latest(self, account_id: int) -> Score | None:
        return self.s.scalar(
            select(Score).where(Score.account_id == account_id).order_by(Score.id.desc()).limit(1)
        )

    def add(self, account_id: int, res: ScoreResult, scorer: str, input_hash: str) -> Score:
        row = Score(
            account_id=account_id,
            score=res.score,
            tier=res.tier,
            frameworks=res.frameworks,
            reasons=res.reasons,
            next_action=res.next_action,
            scorer=scorer,
            input_hash=input_hash,
        )
        self.s.add(row)
        self.s.flush()
        return row


class CrmSyncRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def for_target(self, target: str) -> dict[int, CrmSync]:
        return {
            r.account_id: r for r in self.s.scalars(select(CrmSync).where(CrmSync.target == target))
        }

    def get(self, account_id: int, target: str) -> CrmSync | None:
        return self.s.scalar(
            select(CrmSync).where(CrmSync.account_id == account_id, CrmSync.target == target)
        )

    def record(
        self,
        account_id: int,
        target: str,
        status: str,
        external_id: str | None,
        score_id: int | None,
        error: str | None = None,
        existing: CrmSync | None = None,
    ) -> CrmSync:
        row = (
            existing
            or self.get(account_id, target)
            or CrmSync(account_id=account_id, target=target, status=status)
        )
        row.status, row.error = status, error
        if external_id:
            row.external_id = external_id
        if status == "synced":
            row.last_synced_at, row.synced_score_id = utcnow(), score_id
        self.s.add(row)
        self.s.flush()
        return row


class RunRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def start(self, kind: str) -> Run:
        run = Run(kind=kind, status="running")
        self.s.add(run)
        self.s.flush()
        return run

    def finish(self, run: Run, status: str, counts: dict[str, Any], errors: list[str]) -> Run:
        run.status, run.counts, run.errors = status, counts, errors[:200]
        run.finished_at = utcnow()
        self.s.flush()
        return run

    def get(self, run_id: int) -> Run | None:
        return self.s.get(Run, run_id)

    def list(self, limit: int = 20) -> Sequence[Run]:
        return self.s.scalars(select(Run).order_by(Run.id.desc()).limit(limit)).all()

    def latest(self) -> Run | None:
        return self.s.scalar(select(Run).order_by(Run.id.desc()).limit(1))


class LeadRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(
        self,
        payload: dict[str, Any],
        account_id: int | None,
        score: int,
        routed_to: str,
        at: datetime | None = None,
    ) -> InboundLead:
        row = InboundLead(payload=payload, account_id=account_id, score=score, routed_to=routed_to)
        if at:
            row.created_at = at
        self.s.add(row)
        self.s.flush()
        return row


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class SnapshotRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def latest_two(self, account_id: int) -> list[AccountSnapshot]:
        """Newest first. Fewer than two rows means there is no history to diff against."""
        return list(
            self.s.scalars(
                select(AccountSnapshot)
                .where(AccountSnapshot.account_id == account_id)
                .order_by(AccountSnapshot.taken_at.desc(), AccountSnapshot.id.desc())
                .limit(2)
            )
        )

    def deltas(self, account_ids: Iterable[int]) -> dict[int, Delta | None]:
        """Change between each account's two newest snapshots, using one window query per chunk."""
        ids = list(account_ids)
        out: dict[int, Delta | None] = {i: None for i in ids}
        snap = AccountSnapshot
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rn = (
                func.row_number()
                .over(
                    partition_by=snap.account_id,
                    order_by=(snap.taken_at.desc(), snap.id.desc()),
                )
                .label("rn")
            )
            ranked = select(snap.id.label("sid"), rn).where(snap.account_id.in_(chunk)).subquery()
            rows = self.s.scalars(
                select(snap)
                .join(ranked, snap.id == ranked.c.sid)
                .where(ranked.c.rn <= 2)
                .order_by(snap.account_id, snap.taken_at.desc(), snap.id.desc())
            ).all()
            newest_two: dict[int, list[AccountSnapshot]] = {}
            for row in rows:
                newest_two.setdefault(row.account_id, []).append(row)
            for acc_id, pair in newest_two.items():
                if len(pair) == 2:
                    out[acc_id] = compute_delta(self.to_state(pair[1]), self.to_state(pair[0]))
        return out

    def count(self, account_id: int) -> int:
        return (
            self.s.scalar(
                select(func.count(AccountSnapshot.id)).where(
                    AccountSnapshot.account_id == account_id
                )
            )
            or 0
        )

    def add_if_due(
        self, account_id: int, state: State, min_interval: float, now: datetime | None = None
    ) -> bool:
        """Insert a snapshot unless the previous one is younger than `min_interval` seconds.

        The guard keeps immediate re-runs idempotent and stops two runs minutes apart from
        producing a meaningless "window".
        """
        now = now or utcnow()
        last = self.latest_two(account_id)
        if last and (now - _utc(last[0].taken_at)).total_seconds() < min_interval:
            return False
        self.s.add(
            AccountSnapshot(
                account_id=account_id,
                taken_at=now,
                job_count=state.job_count,
                security_titles=list(state.security_titles),
                framework_counts=dict(state.framework_counts),
                enterprise_mentions=state.enterprise_mentions,
                has_security_txt=state.has_security_txt,
                has_trust_page=state.has_trust_page,
            )
        )
        self.s.flush()
        return True

    @staticmethod
    def to_state(row: AccountSnapshot) -> State:
        return State(
            taken_at=row.taken_at,
            job_count=row.job_count,
            security_titles=tuple(row.security_titles or ()),
            framework_counts={k: int(v) for k, v in (row.framework_counts or {}).items()},
            enterprise_mentions=row.enterprise_mentions,
            has_security_txt=row.has_security_txt,
            has_trust_page=row.has_trust_page,
        )

    def delta(self, account_id: int) -> Delta | None:
        """Change between the two newest snapshots; None when there is no history yet."""
        rows = self.latest_two(account_id)
        if len(rows) < 2:
            return None
        return compute_delta(self.to_state(rows[1]), self.to_state(rows[0]))


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")  # NUL breaks Postgres text; newlines are collapsed
FEEDBACK_LABELS = ("hot", "warm", "cold")
NOTE_MAX = 240


class FeedbackRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(
        self,
        account_id: int,
        label: str,
        note: str = "",
        score: Score | None = None,
        source: str = "ui",
        api_key_id: int | None = None,
    ) -> Feedback:
        if label not in FEEDBACK_LABELS:
            raise ValueError(f"label must be one of {FEEDBACK_LABELS}")
        row = Feedback(
            account_id=account_id,
            label=label,
            note=redact(" ".join(_CONTROL.sub(" ", note).split()))[:NOTE_MAX],  # one line, redacted
            score_id=score.id if score else None,
            tier_at_time=score.tier if score else None,
            scorer=score.scorer if score else None,
            source=source,
            api_key_id=api_key_id,
        )
        self.s.add(row)
        self.s.flush()
        return row

    def latest_by_account(self) -> dict[int, Feedback]:
        newest = select(func.max(Feedback.id)).group_by(Feedback.account_id)
        return {
            f.account_id: f for f in self.s.scalars(select(Feedback).where(Feedback.id.in_(newest)))
        }

    def for_account(self, account_id: int, limit: int = 5) -> Sequence[Feedback]:
        return self.s.scalars(
            select(Feedback)
            .where(Feedback.account_id == account_id)
            .order_by(Feedback.id.desc())
            .limit(limit)
        ).all()

    def summary(self) -> dict[str, Any]:
        """Latest verdict per account compared with the tier the reviewer was shown."""
        latest = list(self.latest_by_account().values())
        judged = [f for f in latest if f.tier_at_time]
        by_label = {k: sum(f.label == k for f in latest) for k in FEEDBACK_LABELS}
        agree = sum(f.label == f.tier_at_time for f in judged)
        return {
            "accounts": len(latest),
            "by_label": by_label,
            "agreement": round(agree / len(judged), 3) if judged else None,
            "agree": agree,
            "judged": len(judged),
        }
