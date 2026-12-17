"""Service template (Phase 3): every service = create_app(...). Gives it /health, /ready, /metrics, /v1 OpenAPI,
correlation-id middleware, RED metrics, error format, JSON logs, tracing, outbox relay and event consumer loops,
a failed-work list with re-drive, and an audit view for compliance roles."""
from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from common import errors
from common.auth import Caller, require_role
from common.db import DB
from common.events import background_loops, broker, update_broker_gauges
from common.logs import correlation_id, log, setup_logging, user_role
from common.telemetry import http_duration_ms, http_requests, metrics_response, setup_telemetry


def create_app(service: str, *, migrations: list[str], routers: list[APIRouter], handlers: dict | None = None,
               on_start=None, periodic=None, title: str | None = None) -> FastAPI:
    setup_logging(service)
    db = DB(service, migrations)
    stop = asyncio.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if on_start:
            await on_start(db)
        task = asyncio.create_task(background_loops(db, handlers or {}, stop, periodic))
        log("service.started")
        yield
        stop.set()
        await task

    app = FastAPI(title=title or f"{service}-service", version="1.0.0", lifespan=lifespan,
                  description=f"Smart Hospital {service} service (v1). Owns its own database.")
    app.state.db = db
    app.state.service = service
    setup_telemetry(service, app)
    errors.install(app)

    @app.middleware("http")
    async def correlation_and_red(request: Request, call_next):
        cid = request.headers.get("x-correlation-id") or f"c-{uuid.uuid4().hex[:8]}"
        correlation_id.set(cid)
        user_role.set("")
        start = time.perf_counter()
        status = 500
        try:
            resp = await call_next(request)
            status = resp.status_code
            resp.headers["x-correlation-id"] = cid
            return resp
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            if route not in ("/health", "/ready", "/metrics"):
                ms = (time.perf_counter() - start) * 1000
                http_requests.labels(service, route, request.method, str(status)).inc()
                http_duration_ms.labels(service, route, request.method).observe(ms)
                log("http.request", operation=f"{request.method} {route}", status=status, duration_ms=round(ms, 1))

    @app.get("/health", tags=["ops"])
    async def health():
        return {"status": "ok", "service": service}

    @app.get("/ready", tags=["ops"])
    async def ready():
        checks = {}
        try:
            checks["database"] = db.ping()
        except Exception:
            checks["database"] = False
        try:
            broker().stats()
            checks["broker"] = True
        except Exception:
            checks["broker"] = False
        ok = all(checks.values())
        return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503)

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        update_broker_gauges()
        return metrics_response()

    ops = APIRouter(prefix="/v1/ops", tags=["ops"])

    @ops.get("/failed-work")
    async def failed_work(caller: Caller = Depends(require_role("administrator", "sre"))):
        return db.all("SELECT id, kind, ref, error_code, detail, created_at, status FROM failed_work ORDER BY id DESC LIMIT 100")

    @ops.post("/failed-work/{item_id}/redrive")
    async def redrive(item_id: int, caller: Caller = Depends(require_role("administrator", "sre"))):
        row = db.one("SELECT * FROM failed_work WHERE id=?", item_id)
        if not row:
            raise errors.NotFound("no such item")
        b = broker()
        if row["kind"] == "dead_lettered_event" and hasattr(b, "dead_letters"):
            for d in b.dead_letters(service):
                if d["event_id"] == row["ref"] or str(d["id"]) == row["ref"]:
                    b.replay(d["id"])
        db.exec("UPDATE failed_work SET status='redriven' WHERE id=?", item_id)
        log("failed_work.redriven", kind=row["kind"])
        return {"ok": True}

    @ops.get("/audit")
    async def audit_view(limit: int = 100, caller: Caller = Depends(require_role("administrator"))):
        return db.all("SELECT ts, actor, role, action, resource, patient_ref, purpose, outcome, correlation_id FROM audit "
                      "ORDER BY id DESC LIMIT ?", min(limit, 500))

    app.include_router(ops)
    for r in routers:
        app.include_router(r)
    return app
