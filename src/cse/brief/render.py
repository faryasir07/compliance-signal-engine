"""Render a verified brief as Markdown. Only verified claims appear in the body.

Everything that originates in job-post text or model output is treated as untrusted: whitespace is
collapsed, Markdown/HTML control characters are neutralised, and only http(s) URLs become links.
"""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from cse.brief.models import Verdict, VerifiedBrief

_MD = re.compile(r"([\\`*_{}\[\]<>#|~!])")


def clean(text: str, limit: int = 600) -> str:
    """One line of inert text: collapsed whitespace, control characters escaped."""
    flat = re.sub(r"\s+", " ", text).strip()[:limit]
    return _MD.sub(r"\\\1", flat)


def code(text: str, limit: int = 300) -> str:
    """Inline code span that cannot be broken out of."""
    return "`" + re.sub(r"\s+", " ", text).strip()[:limit].replace("`", "'") + "`"


def safe_url(url: str) -> str | None:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return quote(url.strip(), safe=":/?#[]@!$&'*+,;=%-._~").replace("(", "%28").replace(")", "%29")


def _cites(v: Verdict, urls: dict[str, str]) -> str:
    links = []
    for c in v.claim.cites:
        u = safe_url(urls.get(c, ""))
        if u:
            links.append(f"[{clean(c, 12)}]({u})")
    return " ".join(links)


def render_markdown(
    vb: VerifiedBrief,
    *,
    name: str,
    meta: str,
    score_line: str,
    next_action: str,
    roles: list[tuple[str, str]],
) -> str:
    urls = {e.id: e.url for e in vb.evidence}
    ok_claims = [v for v in vb.claims if v.ok]
    ok_talk = [v for v in vb.talk_track if v.ok]
    out = [
        f"# Account brief: {clean(name, 120)} ({code(vb.brief.domain, 120)})",
        "",
        f"*{clean(meta, 120)}* · {clean(score_line, 120)}",
        "",
        f"**Citation check:** {vb.verified} of {vb.total} drafted claims verified against "
        f"stored evidence; {len(vb.dropped)} dropped. Writer: {code(vb.brief.writer, 40)}.",
        "",
        "## What the public evidence shows",
        "",
    ]
    out += [f"- {clean(v.claim.text)} {_cites(v, urls)}" for v in ok_claims] or [
        "- _No claim could be verified._"
    ]
    out += ["", "## Talk track", ""]
    out += [f"- {clean(v.claim.text)} {_cites(v, urls)}" for v in ok_talk] or [
        "- _No verified talk-track line._"
    ]
    out += ["", f"**Suggested next action (from the scorer):** {clean(next_action)}", ""]
    out += ["## Likely buying committee (inferred roles, not evidence; no individuals)", ""]
    out += [f"- {clean(role, 80)} ({clean(persona, 40)})" for role, persona in roles] or [
        "- _none inferred_"
    ]
    out += ["", "## Evidence index", ""]
    for e in vb.evidence:
        u = safe_url(e.url)
        out.append(
            f"- **{clean(e.id, 12)}** {clean(e.kind, 30)}: {clean(e.label, 160)} - "
            + (f"<{u}>" if u else "_(no safe link)_")
        )
    if vb.dropped:
        out += ["", "## Dropped claims (failed verification, not part of the brief)", ""]
        out += [f"- {code(v.claim.text)} - {clean('; '.join(v.problems), 400)}" for v in vb.dropped]
    if vb.notes:
        out += ["", "## Notes", ""] + [f"- {clean(n)}" for n in vb.notes]
    return "\n".join(out) + "\n"
