"""Greenhouse, Lever, Ashby and Personio adapters (official public job-board endpoints only)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from xml.etree.ElementTree import ParseError  # nosec B405 - parsing goes through defusedxml

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeElementTree

from cse.adapters.base import JobPost, SourceAdapter, html_to_text
from cse.http import FetchError, PoliteClient


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _from_ms(value: Any) -> datetime | None:
    if isinstance(value, int | float) and value > 0:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    return None


class GreenhouseAdapter:
    name = "greenhouse"

    def board_url(self, token: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"

    async def fetch(self, client: PoliteClient, token: str) -> list[JobPost]:
        data = (await client.get_checked(self.board_url(token))).json()
        return [
            JobPost(
                title=j.get("title", ""),
                url=j.get("absolute_url", ""),
                description=html_to_text(j.get("content", "")),
                location=(j.get("location") or {}).get("name", ""),
                department=", ".join(d.get("name", "") for d in j.get("departments", []) or []),
                posted_at=_parse_iso(j.get("first_published") or j.get("updated_at")),
            )
            for j in data.get("jobs", [])
        ]


class LeverAdapter:
    name = "lever"

    def board_url(self, token: str) -> str:
        return f"https://api.lever.co/v0/postings/{token}?mode=json"

    async def fetch(self, client: PoliteClient, token: str) -> list[JobPost]:
        data = (await client.get_checked(self.board_url(token))).json()
        if not isinstance(data, list):
            raise FetchError(self.board_url(token), "http_status", detail="unexpected payload")
        return [
            JobPost(
                title=j.get("text", ""),
                url=j.get("hostedUrl", ""),
                description=j.get("descriptionPlain") or html_to_text(j.get("description", "")),
                location=(j.get("categories") or {}).get("location", "") or "",
                department=(j.get("categories") or {}).get("team", "") or "",
                posted_at=_from_ms(j.get("createdAt")),
            )
            for j in data
        ]


class AshbyAdapter:
    name = "ashby"

    def board_url(self, token: str) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{token}"

    async def fetch(self, client: PoliteClient, token: str) -> list[JobPost]:
        data = (await client.get_checked(self.board_url(token))).json()
        return [
            JobPost(
                title=j.get("title", ""),
                url=j.get("jobUrl", ""),
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
                location=j.get("location", "") or "",
                department=j.get("department", "") or j.get("team", "") or "",
                posted_at=_parse_iso(j.get("publishedAt")),
            )
            for j in data.get("jobs", [])
            if j.get("isListed", True)
        ]


class PersonioAdapter:
    name = "personio"

    def board_url(self, token: str) -> str:
        return f"https://{token}.jobs.personio.de/xml"

    async def fetch(self, client: PoliteClient, token: str) -> list[JobPost]:
        resp = await client.get_checked(self.board_url(token))
        try:
            # untrusted feed: defusedxml refuses entity expansion (billion laughs) and DTD tricks
            root = SafeElementTree.fromstring(resp.content)
        except (ParseError, DefusedXmlException) as e:
            raise FetchError(self.board_url(token), "http_status", detail=f"bad xml: {e}") from e
        posts: list[JobPost] = []
        for p in root.findall("position"):
            parts = [
                f"{jd.findtext('name') or ''} {html_to_text(jd.findtext('value') or '')}"
                for jd in p.findall("./jobDescriptions/jobDescription")
            ]
            pid = p.findtext("id") or ""
            posts.append(
                JobPost(
                    title=p.findtext("name") or "",
                    url=f"https://{token}.jobs.personio.de/job/{pid}",
                    description=" ".join(parts),
                    location=p.findtext("office") or "",
                    department=p.findtext("department") or "",
                    posted_at=_parse_iso(p.findtext("createdAt")),
                )
            )
        return posts


ADAPTERS: dict[str, SourceAdapter] = {
    a.name: a for a in (GreenhouseAdapter(), LeverAdapter(), AshbyAdapter(), PersonioAdapter())
}


def get_adapter(ats: str) -> SourceAdapter:
    try:
        return ADAPTERS[ats]
    except KeyError as e:
        raise ValueError(f"unsupported ATS: {ats}") from e
