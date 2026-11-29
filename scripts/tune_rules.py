"""Tune the rules scorer using the TUNING split labels only (held-out labels are never used here).

Objective: macro-F1 on the tuning labels, subject to a label-free sanity constraint (10-20% of all
accounts end up hot, i.e. the list stays useful for a sales team). Ties within EPS of the best F1 are
resolved toward the configuration closest to the principled defaults (fewest changes), which is the
least overfit choice with only ~25 labels.

    python scripts/tune_rules.py --gold evals/gold.csv --out evals/tuning_log.json
"""

from __future__ import annotations

import argparse
import itertools
import json
from collections import Counter

from cse.config import get_settings
from cse.db import make_engine, make_session_factory
from cse.evals import evaluate_scorer, gold_inputs, load_gold
from cse.repositories import AccountRepo
from cse.scoring.base import HOT, WARM, ScoringInput
from cse.scoring.rules import WEIGHTS, RulesScorer
from cse.services.score import build_scoring_input

EPS = 0.02
HOT_RATE = (0.10, 0.20)

GRID: dict[str, list[int]] = {
    "hot": [60, 65, 70, 75, 80, 85],
    "warm": [30, 35, 40, 45, 50],
    "framework_GDPR": [2, 4, 8],
    "programme_bonus": [0, 10, 15, 20],
    "grc_role_bonus": [0, 10],
    "enterprise_language": [0, 5, 10],
    "security_first_role": [8, 12, 15],
    "large_org_roles": [0, 300],
    "hot_gate": [0, 1],
    "volume": [0, 1],  # 0: no volume points, 1: defaults (5/10)
}
DEFAULTS = {**{k: WEIGHTS[k] for k in GRID if k in WEIGHTS}, "hot": HOT, "warm": WARM, "volume": 1}


VOLUME_POINTS = {
    0: (0, 0),
    1: (5, 10),
}  # (volume_25, volume_100); explicit, never "whatever the default is"


def build(cfg: dict[str, int]) -> RulesScorer:
    w = {k: v for k, v in cfg.items() if k in WEIGHTS}
    w["volume_25"], w["volume_100"] = VOLUME_POINTS[cfg["volume"]]
    return RulesScorer(w, hot=cfg["hot"], warm=cfg["warm"])


def distance(cfg: dict[str, int]) -> int:
    return sum(cfg[k] != DEFAULTS[k] for k in GRID)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", default="evals/gold.csv")
    ap.add_argument("--out", default="evals/tuning_log.json")
    ap.add_argument("--eval-held-out", action="store_true")
    args = ap.parse_args()
    rows = load_gold(args.gold)
    factory = make_session_factory(make_engine(get_settings().database_url))
    with factory() as s:
        inputs = gold_inputs(s, rows)
        everyone: list[ScoringInput] = [
            build_scoring_input(s, a) for a in AccountRepo(s).all() if a.last_collected_at
        ]
    tuning = [r for r in rows if r.split == "tuning"]
    keys = list(GRID)
    scored: list[tuple[float, float, dict[str, int]]] = []
    for combo in itertools.product(*GRID.values()):
        cfg = dict(zip(keys, combo, strict=True))
        if cfg["warm"] >= cfg["hot"]:
            continue
        sc = build(cfg)
        m = evaluate_scorer(tuning, inputs, lambda i, sc=sc: sc.score(i).tier)
        scored.append((float(m["macro_f1"]), float(m["accuracy"]), cfg))  # type: ignore[arg-type]
    scored.sort(key=lambda t: -t[0])

    # Exact search: walk configs from best tuning F1 down and stop once nothing can still land
    # within EPS of the best feasible one (no truncation of the sorted list).
    feasible: list[tuple[float, float, dict[str, int], float]] = []
    best_f1 = -1.0
    for f1, acc, cfg in scored:
        if f1 < best_f1 - EPS:
            break
        sc = build(cfg)
        rate = sum(sc.score(i).tier == "hot" for i in everyone) / len(everyone)
        if HOT_RATE[0] <= rate <= HOT_RATE[1]:
            feasible.append((f1, acc, cfg, rate))
            best_f1 = max(best_f1, f1)
    plateau = [x for x in feasible if x[0] >= best_f1 - EPS]
    plateau.sort(key=lambda x: (distance(x[2]), -x[0], -x[1]))
    f1, acc, chosen, rate = plateau[0]

    sc = build(chosen)
    tun = evaluate_scorer(rows, inputs, lambda i: sc.score(i).tier, "tuning")
    log = {
        "grid_size": len(scored),
        "feasible_examined": len(feasible),
        "best_tuning_macro_f1_feasible": best_f1,
        "plateau_size": len(plateau),
        "chosen": chosen,
        "chosen_tuning": tun,
        "chosen_hot_rate_all": rate,
        "all_tiers": dict(Counter(sc.score(i).tier for i in everyone)),
        "plateau_top10": [{"cfg": c, "macro_f1": a, "hot_rate": r} for a, _, c, r in plateau[:10]],
    }
    if args.eval_held_out:  # off by default: the held-out split is read by the report script
        log["chosen_held_out"] = evaluate_scorer(
            rows, inputs, lambda i: sc.score(i).tier, "held_out"
        )
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(log, f, indent=1)
    print(f"grid={len(scored)} plateau={len(plateau)} chosen={chosen}")
    print(
        f"tuning macroF1={tun['macro_f1']:.3f} acc={tun['accuracy']:.2f}; hot rate (all)={rate:.0%}"
    )


if __name__ == "__main__":
    main()
