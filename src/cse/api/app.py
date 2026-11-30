"""FastAPI application factory, middleware and routes."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from cse import __version__, metrics
from cse.api import schemas
from cse.api.authn import AuthMiddleware
from cse.api.errors import ApiError, install_handlers
from cse.api.ratelimit import RateLimiter
from cse.config import Settings, get_settings
from cse.db import make_engine, make_session_factory
from cse.jobs import JobQueue
from cse.logging import bind_request, clear_context, get_logger, new_id
from cse.repositories import (
    AccountRepo,
    ContactRepo,
    RunRepo,
    ScoreRepo,
    SignalRepo,
    SnapshotRepo,
)
from cse.services.brief import AccountNotFound, generate_brief
from cse.services.leads import InboundLeadIn, process_lead
from cse.services.pipeline import Deps, create_run, execute_run
from cse.web import router as web_router
from cse.web.routes import WEB_DIR
from cse.web.security import UiHeadersMiddleware

log = get_logger("api")


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        rid = request.headers.get("X-Request-ID") or new_id()
        request.state.request_id = rid
        bind_request(rid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            clear_context()
        response.headers["X-Request-ID"] = rid
        route = getattr(request.scope.get("route"), "path", None) or "unmatched"
        if route != "/metrics":
            elapsed = time.perf_counter() - start
            metrics.HTTP_REQUESTS.labels(
                request.method, route, f"{response.status_code // 100}xx"
            ).inc()
            metrics.HTTP_DURATION.labels(route).observe(elapsed)
        log.info(
            "request",
            request_id=rid,
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            ms=round((time.perf_counter() - start) * 1000, 1),
        )
        return response


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def get_session(request: Request) -> Iterator[Session]:
    s = request.app.state.session_factory()
    try:
        yield s
    finally:
        s.close()


SessionDep = Annotated[Session, Depends(get_session)]


def create_app(
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
    deps_factory: Callable[[], Deps] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    factory = session_factory or make_session_factory(make_engine(settings.database_url))
    limiter = RateLimiter(settings.webhook_rate_limit, settings.webhook_rate_window)

    app = FastAPI(
        title="Compliance Signal Engine",
        version=__version__,
        description="Internal API: accounts, scores, runs and the inbound-lead webhook.",
    )
    app.add_middleware(AuthMiddleware)  # inside RequestId: denials carry an X-Request-ID
    app.add_middleware(RequestIdMiddleware)
    install_handlers(app)
    hosts = [h.strip() for h in settings.allowed_hosts.split(",") if h.strip()]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts or ["localhost"])
    if settings.ui_enabled:
        app.add_middleware(UiHeadersMiddleware)
        app.include_router(web_router)
        app.mount("/ui/static", StaticFiles(directory=str(WEB_DIR / "static")), name="ui-static")
    app.state.settings, app.state.session_factory = settings, factory
    # per-app (not module-global) so apps and tests never share counters
    app.state.feedback_limiter = RateLimiter(30, 60)  # verdicts per minute per client
    app.state.login_limiter = RateLimiter(5, 60)  # sign-in attempts per minute per client
    metrics.register_db_state(factory)

    def to_account_out(acc, score) -> schemas.AccountOut:
        out = schemas.AccountOut.model_validate(acc)
        out.score = schemas.ScoreOut.model_validate(score) if score else None
        return out

    @app.get("/health", tags=["ops"])
    def health(response: Response) -> dict[str, str]:
        try:
            with factory() as s:
                s.execute(text("SELECT 1"))
            return {"status": "ok", "db": "ok", "version": __version__}
        except Exception as e:
            log.error("health_db_failed", error=str(e))
            response.status_code = 503
            return {"status": "degraded", "db": "error", "version": __version__}

    @app.get("/accounts", response_model=schemas.AccountPage, tags=["accounts"])
    def list_accounts(
        s: SessionDep,
        tier: Annotated[str | None, Query(pattern="^(hot|warm|cold)$")] = None,
        country: str | None = None,
        industry: str | None = None,
        framework: str | None = None,
        min_score: Annotated[int | None, Query(ge=0, le=100)] = None,
        q: str | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> schemas.AccountPage:
        rows, total = AccountRepo(s).list_with_scores(
            tier=tier,
            country=country,
            industry=industry,
            framework=framework,
            min_score=min_score,
            q=q,
            limit=limit,
            offset=offset,
        )
        return schemas.AccountPage(
            items=[to_account_out(a, sc) for a, sc in rows], total=total, limit=limit, offset=offset
        )

    @app.get("/accounts/{domain}", response_model=schemas.AccountDetail, tags=["accounts"])
    def get_account(domain: str, s: SessionDep) -> schemas.AccountDetail:
        acc = AccountRepo(s).get_by_domain(domain)
        if not acc:
            raise ApiError(404, "not_found", f"account {domain} not found")
        sc = ScoreRepo(s).latest(acc.id)
        base = to_account_out(acc, sc)
        return schemas.AccountDetail(
            **base.model_dump(),
            signals=[
                schemas.SignalOut.model_validate(x) for x in SignalRepo(s).for_account(acc.id)[:100]
            ],
            roles=[
                schemas.ContactOut.model_validate(c) for c in ContactRepo(s).for_account(acc.id)
            ],
        )

    @app.get("/accounts/{domain}/changes", tags=["accounts"])
    def account_changes(domain: str, s: SessionDep) -> dict[str, object]:
        """Run-over-run changes. `history` is false until two snapshots exist (no trend claims)."""
        acc = AccountRepo(s).get_by_domain(domain)
        if not acc:
            raise ApiError(404, "not_found", f"account {domain} not found")
        snaps = SnapshotRepo(s)
        delta = snaps.delta(acc.id)
        return {
            "domain": acc.domain,
            "snapshots": snaps.count(acc.id),
            "history": delta is not None,
            "window_days": None if delta is None else round(delta.window_days, 2),
            "significant": bool(delta and delta.significant),
            "facts": delta.facts() if delta else [],
        }

    @app.get("/accounts/{domain}/brief", tags=["accounts"])
    def account_brief(domain: str, s: SessionDep) -> dict[str, object]:
        """Account brief (deterministic writer); each claim cites stored evidence, verified."""
        try:
            vb, md = generate_brief(s, domain.strip().lower())
        except AccountNotFound:
            raise ApiError(404, "not_found", f"account {domain} not found") from None
        return {
            "domain": vb.brief.domain,
            "writer": vb.brief.writer,
            "claims_verified": vb.verified,
            "claims_total": vb.total,
            "markdown": md,
        }

    @app.get("/runs", response_model=list[schemas.RunOut], tags=["runs"])
    def list_runs(s: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 20):
        return RunRepo(s).list(limit)

    @app.get("/runs/latest", response_model=schemas.RunOut, tags=["runs"])
    def latest_run(s: SessionDep):
        run = RunRepo(s).latest()
        if not run:
            raise ApiError(404, "not_found", "no runs yet")
        return run

    @app.post("/runs", response_model=schemas.RunStarted, status_code=202, tags=["runs"])
    def start_run(
        bg: BackgroundTasks, s: SessionDep, limit: int | None = Query(default=None, ge=1)
    ):
        latest = RunRepo(s).latest()
        if latest and latest.status == "running":
            raise ApiError(409, "run_in_progress", f"run #{latest.id} is still running")
        run_id = create_run(factory)
        deps = deps_factory() if deps_factory else Deps.from_settings(settings)
        bg.add_task(execute_run, factory, deps, run_id, limit=limit)
        return schemas.RunStarted(run_id=run_id)

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics() -> Response:
        return Response(metrics.render(), media_type=metrics.CONTENT_TYPE)

    @app.get("/queue", tags=["queue"])
    def queue_stats(s: SessionDep) -> dict[str, object]:
        """Queue depth, oldest waiting job and dead-letter count."""
        return JobQueue(s).stats()

    @app.get("/queue/dead", tags=["queue"])
    def dead_letters(s: SessionDep) -> list[dict[str, object]]:
        return [
            {"id": j.id, "kind": j.kind, "attempts": j.attempts, "error": j.last_error}
            for j in JobQueue(s).dead()
        ]

    @app.post("/webhooks/inbound-lead", response_model=schemas.LeadDecisionOut, tags=["webhooks"])
    async def inbound_lead(request: Request, s: SessionDep) -> schemas.LeadDecisionOut:
        client = request.client.host if request.client else "unknown"
        wait = limiter.check(client)
        if wait is not None:
            metrics.WEBHOOK_REJECTED.labels("rate_limited").inc()
            raise ApiError(
                429, "rate_limited", "too many requests", {"Retry-After": str(int(wait))}
            )
        body = await request.body()
        if not verify_signature(
            settings.webhook_secret, body, request.headers.get("X-Signature-256")
        ):
            metrics.WEBHOOK_REJECTED.labels("invalid_signature").inc()
            raise ApiError(401, "invalid_signature", "signature missing or invalid")
        try:
            lead = InboundLeadIn.model_validate_json(body)
        except ValidationError as e:
            metrics.WEBHOOK_REJECTED.labels("invalid_payload").inc()
            raise HTTPException(
                422, [{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]
            ) from e
        decision = process_lead(s, lead)
        s.commit()
        metrics.WEBHOOK_LEADS.labels(decision.tier).inc()
        log.info(
            "inbound_lead",
            lead_id=decision.lead_id,
            tier=decision.tier,
            routed_to=decision.routed_to,
        )
        return schemas.LeadDecisionOut(
            lead_id=decision.lead_id,
            matched_account=decision.matched_domain,
            score=decision.score,
            tier=decision.tier,
            routed_to=decision.routed_to,
            priority=decision.priority,
            sla_hours=decision.sla_hours,
            reasons=decision.reasons,
        )

    return app
