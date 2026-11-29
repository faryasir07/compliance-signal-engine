"""Domain normalisation and fuzzy de-duplication of company records."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from rapidfuzz import fuzz

_LEGAL = re.compile(
    r"\b(gmbh|ag|se|ltd|limited|inc|llc|bv|b\.v\.|sas|sa|ab|as|oy|plc|co|group|holding|kg)\b", re.I
)


def normalize_domain(value: str) -> str:
    v = value.strip().lower()
    if "//" not in v:
        v = "//" + v
    host = urlsplit(v).hostname or ""
    host = host.removeprefix("www.")
    return host.rstrip(".")


def normalize_name(name: str) -> str:
    n = _LEGAL.sub(" ", name.lower())
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


@dataclass(frozen=True)
class Company:
    name: str
    domain: str
    country: str | None = None
    industry: str | None = None
    ats: str | None = None
    board_token: str | None = None


def dedupe_companies(rows: Iterable[Company], name_threshold: float = 92.0) -> list[Company]:
    """Keep the first record per normalised domain, per (ats, board_token), and per fuzzy name
    (same country). Order-stable."""
    kept: list[Company] = []
    domains: set[str] = set()
    boards: set[tuple[str, str]] = set()
    for row in rows:
        dom = normalize_domain(row.domain)
        if not dom or dom in domains:
            continue
        board = (row.ats or "", row.board_token or "")
        if all(board) and board in boards:
            continue
        nn = normalize_name(row.name)
        if any(
            (k.country == row.country or not k.country or not row.country)
            and fuzz.token_set_ratio(nn, normalize_name(k.name)) >= name_threshold
            for k in kept
        ):
            continue
        domains.add(dom)
        if all(board):
            boards.add(board)
        kept.append(
            Company(row.name.strip(), dom, row.country, row.industry, row.ats, row.board_token)
        )
    return kept
