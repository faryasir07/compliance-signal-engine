"""Server-rendered dashboard (Jinja2 + HTMX). No JavaScript of ours; HTMX is vendored and pinned."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.templating import Jinja2Templates

from cse import auth, metrics
from cse.auth import ApiKeyRepo
from cse.brief.render import safe_url
from cse.jobs import JobQueue
from cse.models import Score
from cse.repositories import (
    FEEDBACK_LABELS,
    NOTE_MAX,
    AccountRepo,
    ContactRepo,
    FeedbackRepo,
    RunRepo,
    ScoreRepo,
    SignalRepo,
    SnapshotRepo,
)
from cse.scoring.guards import strip_trend_reasons
from cse.services.brief import AccountNotFound, generate_brief
from cse.web import security

WEB_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
PAGE = 25
TIERS = ("hot", "warm", "cold")


def _dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else ""


templates.env.filters["safe_url"] = lambda u: safe_url(u or "") or ""
templates.env.filters["dt"] = _dt
templates.env.globals["tiers"] = TIERS


def get_session(request: Request) -> Iterator[Session]:
    s = request.app.state.session_factory()
    try:
        yield s
    finally:
        s.close()


SessionDep = Annotated[Session, Depends(get_session)]
router = APIRouter(prefix="/ui", tags=["ui"], include_in_schema=False)


def render(request: Request, name: str, status: int = 200, **ctx: Any) -> HTMLResponse:
    token, fresh = security.csrf_token_for(request, auth.csrf_key(request.app.state.settings))
    principal = getattr(request.state, "principal", None)
    response = templates.TemplateResponse(
        request, name, {"csrf_token": token, "principal": principal, **ctx}, status_code=status
    )
    response.headers.append("Vary", "HX-Request")
    if fresh:
        security.set_csrf_cookie(response, token, request)
    return response


def _is_htmx(request: Request) -> bool:
    """A fragment request (a Back-button history miss also sends HX-Request but needs the page)."""
    return (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    )


async def _read_capped(request: Request, limit: int = 4096) -> bytes | None:
    """Request body, or None if it exceeds `limit`; never buffers more than limit + one chunk."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            return None
    return bytes(buf)


def _refused(request: Request, message: str, status: int, **headers: str) -> HTMLResponse:
    """Error fragment that needs no account lookup (so guards run before anything is revealed)."""
    response = render(request, "_msg.html", status=status, message=message)
    for k, v in headers.items():
        response.headers[k.replace("_", "-")] = v
    return response


# --- pages -------------------------------------------------------------------------------------
@router.get("", include_in_schema=False)
def ui_root() -> RedirectResponse:
    return RedirectResponse("/ui/", status_code=307)


@router.get("/", response_class=HTMLResponse)
def overview(request: Request, s: SessionDep) -> HTMLResponse:
    accounts, snaps = AccountRepo(s), SnapshotRepo(s)
    latest = accounts.latest_scores()
    counts = Counter(sc.tier for sc in latest.values())
    rows, _ = accounts.list_with_scores(tier="hot", limit=15)
    deltas = snaps.deltas(a.id for a, _ in rows)
    hot = []
    for a, sc in rows:
        d = deltas.get(a.id)
        hot.append({"account": a, "score": sc, "why_now": d.facts()[:2] if d else []})
    fb = FeedbackRepo(s)
    return render(
        request,
        "overview.html",
        counts={t: counts.get(t, 0) for t in TIERS},
        total=len(latest),
        hot=hot,
        runs=RunRepo(s).list(3),
        queue=JobQueue(s).stats(),
        feedback=fb.summary(),
        reviewed=set(fb.latest_by_account()),
        page="overview",
    )


@router.get("/accounts", response_class=HTMLResponse)
def account_list(
    request: Request,
    s: SessionDep,
    tier: Annotated[str | None, Query(pattern="^(hot|warm|cold)$")] = None,
    country: Annotated[str | None, Query(max_length=2)] = None,
    industry: Annotated[str | None, Query(max_length=40)] = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> HTMLResponse:
    rows, total = AccountRepo(s).list_with_scores(
        tier=tier or None,
        country=(country or "").upper() or None,
        industry=industry or None,
        q=q or None,
        limit=PAGE,
        offset=offset,
    )
    reviewed = FeedbackRepo(s).latest_by_account()
    base = {
        k: v
        for k, v in {"tier": tier, "country": country, "industry": industry, "q": q}.items()
        if v
    }
    prev_qs = urlencode({**base, "offset": max(0, offset - PAGE)}) if offset > 0 else None
    next_qs = urlencode({**base, "offset": offset + PAGE}) if offset + PAGE < total else None
    ctx: dict[str, Any] = {
        "prev_qs": prev_qs,
        "next_qs": next_qs,
        "rows": rows,
        "total": total,
        "offset": offset,
        "page_size": PAGE,
        "filters": {
            "tier": tier or "",
            "country": country or "",
            "industry": industry or "",
            "q": q or "",
        },
        "reviewed": reviewed,
        "page": "accounts",
    }
    return render(request, "_table.html" if _is_htmx(request) else "accounts.html", **ctx)


def _detail_context(s: Session, domain: str) -> dict[str, Any]:
    acc = AccountRepo(s).get_by_domain(domain.strip().lower())
    if acc is None:
        raise AccountNotFound(domain)
    score = ScoreRepo(s).latest(acc.id)
    delta = SnapshotRepo(s).delta(acc.id)
    signals = SignalRepo(s).for_account(acc.id)
    vb, _ = generate_brief(s, acc.domain)
    urls = {e.id: e.url for e in vb.evidence}
    return {
        "acc": acc,
        "score": score,
        "reasons": strip_trend_reasons(list(score.reasons or []), delta is not None)
        if score
        else [],
        "why_now": delta.facts() if delta else [],
        "frameworks": Counter(
            g.framework for g in signals if g.type == "framework_mention" and g.framework
        ),
        "roles": sorted({(g.snippet or "") for g in signals if g.type == "security_hiring"}),
        "evidence": [g for g in signals if g.type == "framework_mention"][:8],
        "committee": ContactRepo(s).for_account(acc.id),
        "brief": vb,
        "brief_claims": [v for v in vb.claims if v.ok],
        "brief_talk": [v for v in vb.talk_track if v.ok],
        "cite_urls": urls,
        "history": FeedbackRepo(s).for_account(acc.id, 5),
        "page": "accounts",
    }


@router.get("/accounts/{domain}", response_class=HTMLResponse)
def account_detail(domain: str, request: Request, s: SessionDep) -> HTMLResponse:
    try:
        ctx = _detail_context(s, domain)
    except AccountNotFound:
        return render(request, "not_found.html", status=404, domain=domain[:80], page="accounts")
    return render(request, "account.html", **ctx)


@router.get("/runs", response_class=HTMLResponse)
def runs(request: Request, s: SessionDep) -> HTMLResponse:
    return render(
        request,
        "runs.html",
        runs=RunRepo(s).list(20),
        queue=JobQueue(s).stats(),
        dead=JobQueue(s).dead(10),
        page="runs",
    )


@router.get("/feedback", response_class=HTMLResponse)
def feedback_page(request: Request, s: SessionDep) -> HTMLResponse:
    repo = FeedbackRepo(s)
    latest = repo.latest_by_account()
    by_id = {a.id: a for a in AccountRepo(s).all() if a.id in latest}
    recent = sorted(latest.values(), key=lambda f: -f.id)[:50]
    return render(
        request,
        "feedback.html",
        summary=repo.summary(),
        recent=[(by_id[f.account_id], f) for f in recent if f.account_id in by_id],
        page="feedback",
    )


# --- feedback (the only write) ------------------------------------------------------------------
def _widget(
    request: Request,
    s: Session,
    acc: Any,
    message: str = "",
    saved: bool = False,
    status: int = 200,
):
    return render(
        request,
        "_feedback.html",
        status=status,
        acc=acc,
        score=ScoreRepo(s).latest(acc.id),
        history=FeedbackRepo(s).for_account(acc.id, 3),
        message=message,
        saved=saved,
        note_max=NOTE_MAX,
    )


@router.post("/accounts/{domain}/feedback", response_class=HTMLResponse)
async def post_feedback(domain: str, request: Request, s: SessionDep) -> HTMLResponse:
    # guards first: nothing about accounts is revealed to a request that fails them
    secret = auth.csrf_key(request.app.state.settings)
    if not security.same_origin(request) or not security.csrf_ok(request, secret):
        return _refused(
            request, "Request rejected (CSRF check). The page will reload.", 403, HX_Refresh="true"
        )
    client = request.client.host if request.client else "unknown"
    wait = request.app.state.feedback_limiter.check(client)
    if wait is not None:
        return _refused(request, f"Too many verdicts; retry in {int(wait) + 1}s.", 429)
    body = await _read_capped(request)
    if body is None:
        return _refused(request, "Request too large.", 413)
    acc = AccountRepo(s).get_by_domain(domain.strip().lower())
    if acc is None:
        return render(request, "not_found.html", status=404, domain=domain[:80], page="accounts")
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items() if v}
    label = form.get("label", "")
    if label not in FEEDBACK_LABELS:
        return _widget(request, s, acc, "Choose hot, warm or cold.", status=422)
    # the verdict is recorded against the score the reviewer was shown, not whatever is newest now
    sid = form.get("score_id", "")
    shown = None
    if sid:
        shown = s.get(Score, int(sid)) if sid.isdigit() and len(sid) < 12 else None
        if shown is None or shown.account_id != acc.id:
            return _widget(
                request, s, acc, "That score no longer applies. Reload the page.", status=422
            )
    else:
        shown = ScoreRepo(s).latest(acc.id)
    principal = getattr(request.state, "principal", None)
    row = FeedbackRepo(s).add(
        acc.id, label, form.get("note", ""), shown, api_key_id=getattr(principal, "key_id", None)
    )
    s.commit()
    metrics.FEEDBACK.labels(row.label).inc()
    return _widget(request, s, acc, saved=True)


# --- sign in / out --------------------------------------------------------------------------------
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/ui/") -> HTMLResponse:
    return render(request, "login.html", next=auth.safe_next(next), page="login")


@router.post("/login", response_class=HTMLResponse)
async def login(request: Request, s: SessionDep) -> HTMLResponse:
    settings = request.app.state.settings
    if not security.same_origin(request) or not security.csrf_ok(request, auth.csrf_key(settings)):
        return _refused(request, "Request rejected (CSRF check). Reload the page.", 403)
    client = request.client.host if request.client else "unknown"
    wait = request.app.state.login_limiter.check(client)
    if wait is not None:
        metrics.AUTH.labels("rate_limited").inc()
        return _refused(request, f"Too many attempts; retry in {int(wait) + 1}s.", 429)
    body = await _read_capped(request, 2048)
    if body is None:
        return _refused(request, "Request too large.", 413)
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items() if v}
    principal, _ = ApiKeyRepo(s).authenticate(form.get("key", "").strip())
    s.commit()
    if principal is None or not principal.allows("read"):
        metrics.AUTH.labels("login_failed").inc()
        return _refused(request, "That key is invalid, expired or cannot open the dashboard.", 401)
    metrics.AUTH.labels("login_ok").inc()
    response = HTMLResponse(status_code=204)
    response.headers["HX-Redirect"] = auth.safe_next(form.get("next"))
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.make_session(
            auth.session_key(settings), principal.key_id or 0, settings.session_hours
        ),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/ui",
        max_age=settings.session_hours * 3600,
    )
    security.set_csrf_cookie(
        response, security.new_token(auth.csrf_key(settings)), request
    )  # rotate
    return response


@router.post("/logout", response_class=HTMLResponse)
async def logout(request: Request) -> HTMLResponse:
    settings = request.app.state.settings
    if not security.same_origin(request) or not security.csrf_ok(request, auth.csrf_key(settings)):
        return _refused(request, "Request rejected (CSRF check).", 403)
    response = HTMLResponse(status_code=204)
    response.headers["HX-Redirect"] = "/ui/login"
    response.delete_cookie(auth.SESSION_COOKIE, path="/ui")
    response.delete_cookie(security.CSRF_COOKIE, path="/ui")
    return response
