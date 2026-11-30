"""Privacy helpers shared by the webhook and the brief generator: no emails or phone numbers."""

from __future__ import annotations

import re

EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
# "jane at acme dot com", "jane (at) acme [dot] com": both an "at" and a "dot" word are required
OBFUSCATED_EMAIL = re.compile(
    r"\b[\w.+\-]+\s*(?:\(at\)|\[at\]|\bat\b)\s*[\w\-]+\s*(?:\(dot\)|\[dot\]|\bdot\b)\s*[a-z]{2,}\b",
    re.I,
)
PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().\-]{7,}\d")


def redact(text: str) -> str:
    return PHONE.sub("[phone]", OBFUSCATED_EMAIL.sub("[email]", EMAIL.sub("[email]", text)))


def has_pii(text: str) -> bool:
    return bool(EMAIL.search(text) or OBFUSCATED_EMAIL.search(text) or PHONE.search(text))
