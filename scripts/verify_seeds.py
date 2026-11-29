"""One-off seed verification: for each candidate, probe public ATS board APIs and keep verified boards.
Only official job-board endpoints are used. Output: seeds/companies.csv"""

from __future__ import annotations

import asyncio
import csv
import re
import socket
import sys
from pathlib import Path
from xml.etree import ElementTree

import httpx

UA = "compliance-signal-engine/0.1 (seed verification; public job-board APIs only)"
ROOT = Path(__file__).resolve().parent.parent


def slugs(name: str, domain: str) -> list[str]:
    stem = domain.split(".")[0]
    base = re.sub(r"[^a-z0-9]+", "", name.lower())
    hy = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    out: list[str] = []
    for s in (stem, base, hy):
        if s and s not in out:
            out.append(s)
    return out


async def probe(client: httpx.AsyncClient, sem: asyncio.Semaphore, ats: str, slug: str) -> int:
    urls = {
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
        "lever": f"https://api.lever.co/v0/postings/{slug}?mode=json",
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
        "personio": f"https://{slug}.jobs.personio.de/xml",
    }
    async with sem:
        try:
            r = await client.get(urls[ats])
        except httpx.HTTPError:
            return 0
    if r.status_code != 200:
        return 0
    try:
        if ats == "greenhouse":
            return len(r.json().get("jobs", []))
        if ats == "lever":
            d = r.json()
            return len(d) if isinstance(d, list) else 0
        if ats == "ashby":
            return len(r.json().get("jobs", []))
        return len(ElementTree.fromstring(r.content).findall("position"))
    except Exception:
        return 0


async def main() -> None:
    rows = list(csv.DictReader((ROOT / "scripts/candidates.csv").open(encoding="utf-8-sig")))
    sem = asyncio.Semaphore(8)
    out: list[dict[str, str]] = []
    async with httpx.AsyncClient(
        timeout=15, headers={"User-Agent": UA}, follow_redirects=True
    ) as c:

        async def one(row: dict[str, str]) -> None:
            try:
                socket.gethostbyname(row["domain"])
            except OSError:
                return
            for slug in slugs(row["name"], row["domain"]):
                for ats in ("greenhouse", "lever", "ashby", "personio"):
                    n = await probe(c, sem, ats, slug)
                    if n > 0:
                        out.append({**row, "ats": ats, "board_token": slug, "jobs": str(n)})
                        return

        await asyncio.gather(*(one(r) for r in rows))
    out.sort(key=lambda r: r["name"].lower())
    dest = ROOT / (sys.argv[1] if len(sys.argv) > 1 else "scripts/verified_raw.csv")
    with dest.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f, fieldnames=["name", "domain", "country", "industry", "ats", "board_token", "jobs"]
        )
        w.writeheader()
        w.writerows(out)
    print(len(rows), "candidates ->", len(out), "verified")


if __name__ == "__main__":
    asyncio.run(main())
