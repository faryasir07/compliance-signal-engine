"""SourceAdapter protocol: one adapter per public ATS job-board API."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from cse.http import PoliteClient

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def html_to_text(raw: str) -> str:
    """Greenhouse returns entity-escaped HTML; unescape (twice for safety), strip tags."""
    text = html.unescape(raw or "")
    text = _TAG.sub(" ", html.unescape(text) if "&lt;" in text else text)
    return _WS.sub(" ", html.unescape(text)).strip()


@dataclass(frozen=True)
class JobPost:
    title: str
    url: str
    description: str = ""
    location: str = ""
    department: str = ""
    posted_at: datetime | None = None


class SourceAdapter(Protocol):
    name: str

    def board_url(self, token: str) -> str: ...

    async def fetch(self, client: PoliteClient, token: str) -> list[JobPost]: ...
