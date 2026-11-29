"""Privacy helpers shared by the webhook and the brief generator: no emails or phone numbers."""

from __future__ import annotations

import re

EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().\-]{7,}\d")


def redact(text: str) -> str:
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text))


def has_pii(text: str) -> bool:
    return bool(EMAIL.search(text) or PHONE.search(text))
