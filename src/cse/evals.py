"""Evaluation harness: score gold-set accounts and compare predicted tiers with gold labels."""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from cse.repositories import AccountRepo, FeedbackRepo
from cse.scoring.base import ScoringInput
from cse.services.score import build_scoring_input

LABELS = ("cold", "warm", "hot")  # ordinal
SPLITS = ("tuning", "held_out", "feedback")


@dataclass(frozen=True)
class GoldRow:
    domain: str
    split: str  # tuning | held_out
    label: str
    source: str = ""
    rationale: str = ""


def load_gold(path: str | Path) -> list[GoldRow]:
    with open(path, encoding="utf-8", newline="") as f:
        rows = [
            GoldRow(
                r["domain"].strip().lower(),
                r["split"].strip(),
                r["gold_label"].strip().lower(),
                r.get("label_source", ""),
                r.get("rationale", ""),
            )
            for r in csv.DictReader(f)
        ]
    bad = [r for r in rows if r.label not in LABELS or r.split not in SPLITS]
    if bad:
        raise ValueError(f"invalid gold rows: {[(r.domain, r.label, r.split) for r in bad][:3]}")
    return rows


def feedback_rows(session: Session) -> list[GoldRow]:
    """Latest reviewer verdict per account, as gold rows (the first human labels in the project)."""
    by_id = {a.id: a for a in AccountRepo(session).all()}
    return [
        GoldRow(by_id[f.account_id].domain, "feedback", f.label, "human-feedback", f.note)
        for f in sorted(FeedbackRepo(session).latest_by_account().values(), key=lambda f: f.id)
        if f.account_id in by_id
    ]


def gold_inputs(session: Session, rows: Iterable[GoldRow]) -> dict[str, ScoringInput]:
    accounts = AccountRepo(session)
    out: dict[str, ScoringInput] = {}
    for r in rows:
        acc = accounts.get_by_domain(r.domain)
        if acc is not None:
            out[r.domain] = build_scoring_input(session, acc)
    return out


# --- metrics -----------------------------------------------------------------------------------
def prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def cohen_kappa(a: list[str], b: list[str], weighted: bool = False) -> float:
    """Cohen's kappa between two label lists (linear weights when `weighted`)."""
    n = len(a)
    if n == 0 or n != len(b):
        raise ValueError("label lists must be the same non-zero length")
    idx = {lab: i for i, lab in enumerate(LABELS)}
    k = len(LABELS)
    obs = [[0.0] * k for _ in range(k)]
    for x, y in zip(a, b, strict=True):
        obs[idx[x]][idx[y]] += 1 / n
    ra = [sum(row) for row in obs]
    cb = [sum(obs[i][j] for i in range(k)) for j in range(k)]
    w = [
        [(abs(i - j) / (k - 1) if weighted else float(i != j)) for j in range(k)] for i in range(k)
    ]
    d_obs = sum(w[i][j] * obs[i][j] for i in range(k) for j in range(k))
    d_exp = sum(w[i][j] * ra[i] * cb[j] for i in range(k) for j in range(k))
    return 1.0 if d_exp == 0 else 1 - d_obs / d_exp


def evaluate(gold: list[str], pred: list[str]) -> dict[str, object]:
    n = len(gold)
    conf = {g: {p: 0 for p in LABELS} for g in LABELS}
    for g, p in zip(gold, pred, strict=True):
        conf[g][p] += 1
    per: dict[str, dict[str, float]] = {}
    for lab in LABELS:
        tp = conf[lab][lab]
        fp = sum(conf[g][lab] for g in LABELS if g != lab)
        fn = sum(conf[lab][p] for p in LABELS if p != lab)
        p_, r_, f_ = prf(tp, fp, fn)
        per[lab] = {"precision": p_, "recall": r_, "f1": f_, "support": tp + fn}
    # "call this week" decision: hot vs not hot
    return {
        "n": n,
        "accuracy": sum(conf[x][x] for x in LABELS) / n if n else 0.0,
        "macro_f1": sum(per[x]["f1"] for x in LABELS) / len(LABELS),
        "per_class": per,
        "confusion": conf,  # conf[gold][pred]
        "kappa": cohen_kappa(gold, pred) if n else 0.0,
        "kappa_weighted": cohen_kappa(gold, pred, weighted=True) if n else 0.0,
        "pred_distribution": dict(Counter(pred)),
        "gold_distribution": dict(Counter(gold)),
    }


def evaluate_scorer(
    rows: list[GoldRow],
    inputs: dict[str, ScoringInput],
    predict: Callable[[ScoringInput], str],
    split: str | None = None,
) -> dict[str, object]:
    sel = [r for r in rows if r.domain in inputs and (split is None or r.split == split)]
    return evaluate([r.label for r in sel], [predict(inputs[r.domain]) for r in sel])


def fmt_pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def summary_line(m: dict[str, object]) -> str:
    per = m["per_class"]
    if not isinstance(per, dict):
        raise TypeError("per_class must be a mapping")
    h = per["hot"]
    return (
        f"n={m['n']} acc={fmt_pct(float(m['accuracy'])):>4} macroF1={float(m['macro_f1']):.2f} "  # type: ignore[arg-type]
        f"hot P/R/F1={h['precision']:.2f}/{h['recall']:.2f}/{h['f1']:.2f} "
        f"kappa_w={float(m['kappa_weighted']):.2f}"  # type: ignore[arg-type]
    )
