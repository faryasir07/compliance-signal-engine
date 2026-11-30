"""In-process fake of the four ATS APIs plus public trust pages, with fault injection.

Used through `httpx.ASGITransport`, so the real PoliteClient (retries, Retry-After, robots.txt),
adapters, HTML-to-text and extraction all run; only the socket is skipped.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape  # nosec B406 - escaping only, nothing is parsed

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from cse.bench.fleet import board_for, stable_fraction

NOW = datetime(2026, 11, 1, tzinfo=UTC)


class FakeAts:
    def __init__(
        self,
        seed: int = 7,
        latency_ms: float = 0.0,
        error_rate: float = 0.0,
        throttle_rate: float = 0.0,
    ) -> None:
        self.seed, self.latency = seed, latency_ms / 1000
        self.error_rate, self.throttle_rate = error_rate, throttle_rate
        self.versions: dict[str, int] = {}
        self._throttled: set[str] = set()
        self.hits = {"board": 0, "enrich": 0, "429": 0, "500": 0}
        self.app = Starlette(
            routes=[
                Route("/v1/boards/{token}/jobs", self.greenhouse),
                Route("/v0/postings/{token}", self.lever),
                Route("/posting-api/job-board/{token}", self.ashby),
                Route("/xml", self.personio),
                Route("/robots.txt", self.robots),
                Route("/.well-known/security.txt", self.security_txt),
                Route("/trust", self.trust),
                Route("/security", self.not_found),
            ]
        )

    def bump(self, tokens: list[str]) -> None:
        """Simulate changed boards (extra roles, one more security role)."""
        for t in tokens:
            self.versions[t] = self.versions.get(t, 0) + 1

    # -- fault injection ---------------------------------------------------------------------------
    async def _gate(self, token: str) -> Response | None:
        self.hits["board"] += 1
        if self.latency:
            await asyncio.sleep(self.latency)
        if stable_fraction("err", self.seed, token) < self.error_rate:
            self.hits["500"] += 1
            return Response(status_code=500)
        if (
            stable_fraction("thr", self.seed, token) < self.throttle_rate
            and token not in self._throttled
        ):
            self._throttled.add(token)  # throttle the first attempt only; a retry succeeds
            self.hits["429"] += 1
            return Response(status_code=429, headers={"Retry-After": "0"})
        return None

    def _jobs(self, token: str):
        return board_for(token, self.seed, self.versions.get(token, 0))

    # -- ATS endpoints -----------------------------------------------------------------------------
    async def greenhouse(self, request: Request) -> Response:
        token = request.path_params["token"]
        if (blocked := await self._gate(token)) is not None:
            return blocked
        jobs = [
            {
                "title": j.title,
                "absolute_url": f"https://boards.example/{token}/{j.index}",
                "content": escape(j.description),
                "location": {"name": j.location},
                "departments": [{"name": j.department}],
                "first_published": (NOW - timedelta(days=j.index % 90)).isoformat(),
            }
            for j in self._jobs(token)
        ]
        return JSONResponse({"jobs": jobs})

    async def lever(self, request: Request) -> Response:
        token = request.path_params["token"]
        if (blocked := await self._gate(token)) is not None:
            return blocked
        return JSONResponse(
            [
                {
                    "text": j.title,
                    "hostedUrl": f"https://jobs.example/{token}/{j.index}",
                    "descriptionPlain": j.description,
                    "categories": {"location": j.location, "team": j.department},
                    "createdAt": int((NOW - timedelta(days=j.index % 90)).timestamp() * 1000),
                }
                for j in self._jobs(token)
            ]
        )

    async def ashby(self, request: Request) -> Response:
        token = request.path_params["token"]
        if (blocked := await self._gate(token)) is not None:
            return blocked
        return JSONResponse(
            {
                "jobs": [
                    {
                        "title": j.title,
                        "jobUrl": f"https://jobs.example/{token}/{j.index}",
                        "descriptionPlain": j.description,
                        "location": j.location,
                        "department": j.department,
                        "publishedAt": (NOW - timedelta(days=j.index % 90)).isoformat(),
                        "isListed": True,
                    }
                    for j in self._jobs(token)
                ]
            }
        )

    async def personio(self, request: Request) -> Response:
        token = (request.url.hostname or "").split(".")[0]
        if (blocked := await self._gate(token)) is not None:
            return blocked
        rows = "".join(
            f"<position><id>{j.index}</id><name>{escape(j.title)}</name><office>{j.location}</office>"
            f"<department>{j.department}</department>"
            f"<createdAt>{(NOW - timedelta(days=j.index % 90)).isoformat()}</createdAt>"
            f"<jobDescriptions><jobDescription><name>About</name>"
            f"<value>{escape(j.description)}</value></jobDescription></jobDescriptions></position>"
            for j in self._jobs(token)
        )
        return Response(f"<workzag-jobs>{rows}</workzag-jobs>", media_type="application/xml")

    # -- public company pages (enrichment) ---------------------------------------------------------
    async def robots(self, request: Request) -> Response:
        self.hits["enrich"] += 1
        return PlainTextResponse("User-agent: *\nAllow: /\n")

    async def security_txt(self, request: Request) -> Response:
        self.hits["enrich"] += 1
        if stable_fraction("sec", self.seed, request.url.hostname) < 0.30:
            return PlainTextResponse("Contact: mailto:security@example.invalid\n")
        return Response(status_code=404)

    async def trust(self, request: Request) -> Response:
        self.hits["enrich"] += 1
        if stable_fraction("trust", self.seed, request.url.hostname) < 0.25:
            return PlainTextResponse("Trust center")
        return Response(status_code=404)

    async def not_found(self, request: Request) -> Response:
        self.hits["enrich"] += 1
        return Response(status_code=404)
