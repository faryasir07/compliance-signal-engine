"""Build the blind labelling sheet for the eval gold set (run once; output is committed).

Selection is stratified by the *current* tier, country and ATS, but the tier is used only to choose
and split rows: it never appears in `to_review.csv`; the stratum map is written outside the repo.

    python scripts/build_eval_sample.py --out evals --private <dir>
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
from collections import Counter
from pathlib import Path

from cse.config import get_settings
from cse.db import make_engine, make_session_factory
from cse.repositories import AccountRepo, SignalRepo

SEED = 20261130
SIZES = {"hot": 14, "warm": 12, "cold": 14}  # 40 total
HELD_OUT = {"hot": 5, "warm": 4, "cold": 6}  # 15 held out, 25 tuning


def ascii_text(s: str) -> str:
    s = s.replace("…", "...").replace("–", "-").replace("—", "-")
    s = s.replace("’", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"[^\x20-\x7e]", " ", s).strip()


def diverse_pick(rows: list, n: int, rng: random.Random) -> list:
    """Greedy: prefer rows that add a new country / ATS / industry, random tie-break."""
    pool = rows[:]
    rng.shuffle(pool)
    chosen: list = []
    seen: Counter[str] = Counter()
    while pool and len(chosen) < n:
        best = max(
            pool,
            key=lambda a: sum(
                1 for k in (f"c:{a.country}", f"a:{a.ats}", f"i:{a.industry}") if seen[k] == 0
            ),
        )
        pool.remove(best)
        chosen.append(best)
        for k in (f"c:{best.country}", f"a:{best.ats}", f"i:{best.industry}"):
            seen[k] += 1
    return chosen


def evidence(session, acc) -> tuple[str, str]:
    sigs = SignalRepo(session).for_account(acc.id)
    fw_posts: dict[str, set[str]] = {}
    for s in sigs:
        if s.type == "framework_mention" and s.framework:
            fw_posts.setdefault(s.framework, set()).add(s.evidence_url or "")
    sec = sorted({(s.snippet or "").strip() for s in sigs if s.type == "security_hiring"})
    ent = [s for s in sigs if s.type == "enterprise_language"]
    yn = {True: "yes", False: "no", None: "unknown"}
    parts = [
        f"{acc.country or '?'} / {acc.industry or '?'}; {acc.job_count} open roles.",
        "Frameworks (job posts mentioning): "
        + (
            ", ".join(f"{fw} ({len(u)})" for fw, u in sorted(fw_posts.items()))
            if fw_posts
            else "none"
        )
        + ".",
        "Security/compliance roles: " + ("; ".join(sec[:8]) if sec else "none") + ".",
        f"Postings with enterprise/procurement wording: {len(ent)}.",
        f"security.txt: {yn[acc.has_security_txt]}; trust page: {yn[acc.has_trust_page]}.",
    ]
    quotes, links = [], []
    fw_sigs = [s for s in sigs if s.type == "framework_mention"]
    seen_fw: set[str] = set()
    for s in sorted(fw_sigs, key=lambda x: (x.framework or "", x.id)):
        if (s.framework or "") in seen_fw:
            continue
        seen_fw.add(s.framework or "")
        quotes.append(f'[{s.framework}] "{ascii_text(s.snippet or "")[:170]}"')
        links.append(s.evidence_url or "")
        if len(quotes) >= 4:
            break
    if ent:
        quotes.append(f'[enterprise wording] "{ascii_text(ent[0].snippet or "")[:170]}"')
        links.append(ent[0].evidence_url or "")
    for s in sigs:
        if s.type == "security_hiring" and s.evidence_url and s.evidence_url not in links:
            links.append(s.evidence_url)
        if len(links) >= 6:
            break
    return ascii_text(" ".join(parts) + " Quotes: " + " | ".join(quotes)), "; ".join(
        dict.fromkeys(x for x in links if x)
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="evals")
    ap.add_argument(
        "--private", required=True, help="directory OUTSIDE the repo for the stratum map"
    )
    args = ap.parse_args()
    out, private = Path(args.out), Path(args.private)
    private.mkdir(parents=True, exist_ok=True)
    rng = random.Random(SEED)
    factory = make_session_factory(make_engine(get_settings().database_url))
    with factory() as s:
        accounts = {a.id: a for a in AccountRepo(s).all() if a.last_collected_at}
        tier_of = {
            aid: sc.tier for aid, sc in AccountRepo(s).latest_scores().items() if aid in accounts
        }
        chosen: dict[str, list] = {}
        for tier, n in SIZES.items():
            pool = sorted(
                (a for a in accounts.values() if tier_of.get(a.id) == tier), key=lambda a: a.id
            )
            chosen[tier] = diverse_pick(pool, n, rng)
        split: dict[str, str] = {}
        for tier, rows in chosen.items():
            rng.shuffle(rows)
            for i, a in enumerate(rows):
                split[a.domain] = "held_out" if i < HELD_OUT[tier] else "tuning"
        order = [a for rows in chosen.values() for a in rows]
        rng.shuffle(order)  # row order must not reveal the tier
        review = []
        for a in order:
            summary, links = evidence(s, a)
            review.append(
                {
                    "domain": a.domain,
                    "company": a.name,
                    "evidence_summary": summary,
                    "evidence_links": links,
                    "my_label": "",
                    "my_note": "",
                }
            )
    cols = ["domain", "company", "evidence_summary", "evidence_links", "my_label", "my_note"]
    with open(out / "to_review.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(review)
    with open(out / "split.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["domain", "split"])
        for r in review:
            w.writerow([r["domain"], split[r["domain"]]])
    (private / "strata.json").write_text(
        json.dumps({a.domain: tier_of[a.id] for a in order}, indent=1), encoding="utf-8"
    )
    print(f"rows={len(review)} seed={SEED} split={dict(Counter(split.values()))}")


if __name__ == "__main__":
    main()
