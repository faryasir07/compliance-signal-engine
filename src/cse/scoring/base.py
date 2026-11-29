"""Scoring contracts shared by every provider in the fallback chain."""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Protocol

from pydantic import BaseModel, Field, field_validator

Tier = Literal["hot", "warm", "cold"]
HOT, WARM = 70, 40


def tier_for(score: int, hot: int = HOT, warm: int = WARM) -> Tier:
    return "hot" if score >= hot else "warm" if score >= warm else "cold"


class ScoringInput(BaseModel):
    """Compact, deterministic feature view of an account. Hash of this decides re-scoring."""

    domain: str
    name: str
    country: str | None = None
    industry: str | None = None
    job_count: int = 0
    has_security_txt: bool | None = None
    has_trust_page: bool | None = None
    framework_counts: dict[str, int] = Field(default_factory=dict)
    security_hiring_titles: list[str] = Field(default_factory=list)
    enterprise_mentions: int = 0
    velocity: int = 0  # open-role bucket

    def input_hash(self) -> str:
        blob = json.dumps(self.model_dump(), sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()


class ScoreResult(BaseModel):
    score: int = Field(ge=0, le=100)
    tier: Tier
    frameworks: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(min_length=1)
    next_action: str = Field(min_length=1)

    @field_validator("frameworks", "reasons")
    @classmethod
    def _strip(cls, v: list[str]) -> list[str]:
        return [s.strip() for s in v if s and s.strip()]


class ScorerError(Exception):
    pass


class Scorer(Protocol):
    name: str

    def score(self, inp: ScoringInput) -> ScoreResult: ...
