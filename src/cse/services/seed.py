"""Load seeds/companies.csv into accounts (dedup + idempotent upsert)."""

from __future__ import annotations

import csv
from pathlib import Path

from sqlalchemy.orm import Session

from cse.dedup import Company, dedupe_companies
from cse.repositories import AccountRepo


def read_seed_file(path: Path) -> list[Company]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [
            Company(
                name=r["name"],
                domain=r["domain"],
                country=(r.get("country") or "").upper() or None,
                industry=r.get("industry") or None,
                ats=(r.get("ats") or "").lower() or None,
                board_token=r.get("board_token") or None,
            )
            for r in csv.DictReader(f)
        ]


def load_seed(session: Session, path: Path) -> dict[str, int]:
    rows = read_seed_file(path)
    unique = dedupe_companies(rows)
    repo = AccountRepo(session)
    created = sum(1 for c in unique if repo.upsert_company(c)[1])
    return {
        "rows": len(rows),
        "duplicates_dropped": len(rows) - len(unique),
        "created": created,
        "updated": len(unique) - created,
    }
