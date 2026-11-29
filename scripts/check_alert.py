"""Verify that an alert's LLM-written reasons are backed by stored facts and contain no trend claims.

    python scripts/check_alert.py            # checks the hot accounts the alert would list

Exit status 1 if any reason fails (so a sample alert can be gated on it).
"""

from __future__ import annotations

import sys

from cse.config import get_settings
from cse.db import make_engine, make_session_factory
from cse.repositories import AccountRepo, SnapshotRepo
from cse.scoring.factcheck import check_reasons
from cse.scoring.guards import mentions_trend
from cse.services.score import build_scoring_input


def main() -> int:
    factory = make_session_factory(make_engine(get_settings().database_url))
    bad, unsupported, total, llm_items, hot_items = 0, 0, 0, 0, 0
    with factory() as s:
        accounts = AccountRepo(s)
        by_id = {a.id: a for a in accounts.all()}
        hot = [sc for sc in accounts.latest_scores().values() if sc.tier == "hot"]
        hot.sort(key=lambda sc: -sc.score)
        for sc in hot[:15]:
            hot_items += 1
            acc = by_id[sc.account_id]
            history = SnapshotRepo(s).delta(acc.id) is not None
            if sc.scorer == "rules":
                checks = []  # deterministic: correct by construction
            else:
                llm_items += 1
                checks = check_reasons(list(sc.reasons or []), build_scoring_input(s, acc))
            for c in checks:
                total += 1
                if not c.supported:
                    bad += 1
                    unsupported += 1
                    print(f"UNSUPPORTED {acc.domain}: {c.reason} -> {c.problems}")
            for r in [*(sc.reasons or []), sc.next_action]:
                if not history and mentions_trend(r):
                    bad += 1
                    print(f"TREND WITHOUT HISTORY {acc.domain}: {r}")
    print(
        f"hot items={hot_items} (llm-written={llm_items}); llm reasons checked={total}, "
        f"supported={total - unsupported}; failures={bad}"
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
