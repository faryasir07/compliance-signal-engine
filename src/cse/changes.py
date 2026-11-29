"""Run-over-run change detection between two account snapshots (pure, no I/O).

Every statement `Delta.facts()` returns is derived from numbers present in the two snapshots, so
downstream alerts and LLM prompts can cite them without inventing trends.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

# A net open-role change only counts when it is both material and not noise.
MIN_ROLE_DELTA = 5
MIN_ROLE_PCT = 0.10
MIN_FRAMEWORK_GROWTH = 2


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass(frozen=True)
class State:
    taken_at: datetime
    job_count: int = 0
    security_titles: tuple[str, ...] = ()
    framework_counts: dict[str, int] = field(default_factory=dict)
    enterprise_mentions: int = 0
    has_security_txt: bool | None = None
    has_trust_page: bool | None = None


@dataclass(frozen=True)
class Delta:
    window_days: float
    jobs_prev: int
    jobs_cur: int
    new_security_titles: tuple[str, ...] = ()
    closed_security_titles: tuple[str, ...] = ()
    new_frameworks: tuple[str, ...] = ()
    framework_growth: dict[str, tuple[int, int]] = field(default_factory=dict)
    trust_page_appeared: bool = False
    security_txt_appeared: bool = False

    @property
    def roles_delta(self) -> int:
        return self.jobs_cur - self.jobs_prev

    @property
    def roles_change_significant(self) -> bool:
        d = abs(self.roles_delta)
        return d >= MIN_ROLE_DELTA and d / max(self.jobs_prev, 1) >= MIN_ROLE_PCT

    @property
    def significant(self) -> bool:
        return bool(
            self.roles_change_significant
            or self.new_security_titles
            or self.new_frameworks
            or self.framework_growth
            or self.trust_page_appeared
            or self.security_txt_appeared
        )

    def facts(self) -> list[str]:
        """Human-readable, number-backed statements of what changed (empty if nothing did)."""
        out: list[str] = []
        for t in self.new_security_titles[:3]:
            out.append(f"New security/compliance role since the last snapshot: '{t}'")
        for fw in self.new_frameworks:
            out.append(f"{fw} newly mentioned in job posts (not present in the last snapshot)")
        for fw, (a, b) in sorted(self.framework_growth.items()):
            out.append(f"{fw} mentions grew from {a} to {b} job posts")
        if self.roles_change_significant:
            out.append(
                f"Open roles {self.jobs_prev} -> {self.jobs_cur} "
                f"({self.roles_delta:+d}) over {self.window_days:.1f} days"
            )
        if self.trust_page_appeared:
            out.append("A public trust/security page appeared")
        if self.security_txt_appeared:
            out.append("A security.txt file appeared")
        for t in self.closed_security_titles[:2]:
            out.append(f"Security role no longer open: '{t}'")
        return out


def compute_delta(prev: State, cur: State) -> Delta:
    p_titles, c_titles = set(prev.security_titles), set(cur.security_titles)
    new_fw = tuple(
        sorted(
            fw
            for fw, n in cur.framework_counts.items()
            if n > 0 and not prev.framework_counts.get(fw)
        )
    )
    growth = {
        fw: (prev.framework_counts[fw], n)
        for fw, n in cur.framework_counts.items()
        if prev.framework_counts.get(fw, 0) > 0
        and n - prev.framework_counts[fw] >= MIN_FRAMEWORK_GROWTH
    }
    window = (_aware(cur.taken_at) - _aware(prev.taken_at)).total_seconds() / 86400
    return Delta(
        window_days=max(window, 0.0),
        jobs_prev=prev.job_count,
        jobs_cur=cur.job_count,
        new_security_titles=tuple(sorted(c_titles - p_titles)),
        closed_security_titles=tuple(sorted(p_titles - c_titles)),
        new_frameworks=new_fw,
        framework_growth=growth,
        # only False -> True counts; None means "unknown", not "absent"
        trust_page_appeared=prev.has_trust_page is False and cur.has_trust_page is True,
        security_txt_appeared=prev.has_security_txt is False and cur.has_security_txt is True,
    )
