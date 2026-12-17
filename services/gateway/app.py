"""API gateway (local stand-in for Azure API Management): one public entry point. Routes /api/<service>/v1/...,
validates the JWT (except sign-in), rate-limits per client, limits request size, adds the correlation id and a
gateway.request span, and serves the simple web front end. On Azure, APIM does this (infra/apim-policy.xml)."""
from __future__ import annotations

import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from common import errors
from common.auth import decode
from common.config import env_int, service_url
from common.logs import correlation_id, log, setup_logging, user_role
from common.telemetry import auth_failures, http_duration_ms, http_requests, metrics_response, setup_telemetry, span

ROUTES = {"identity", "patient", "doctor_staff", "appointment", "emr", "lab", "pharmacy", "billing", "bed_ward", "notification", "orchestrator"}
PUBLIC = {("POST", "/api/identity/v1/auth/login"), ("POST", "/api/notification/v1/alerts/webhook")}
RATE = env_int("RATE_LIMIT_PER_MIN", 600)
MAX_BODY = 1_000_000

setup_logging("gateway")
app = FastAPI(title="smart-hospital-gateway", version="1.0.0")
setup_telemetry("gateway", app)
errors.install(app)
_hits: dict[str, deque] = defaultdict(deque)
_client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=2.0))
UI = Path(__file__).parent / "ui.html"


@app.get("/health")
async def health():
    return {"status": "ok", "service": "gateway"}


@app.get("/ready")
async def ready():
    return {"status": "ready"}


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return metrics_response()


@app.get("/", include_in_schema=False)
async def ui():
    return FileResponse(UI)


def _limited(key: str) -> bool:
    q, now = _hits[key], time.time()
    while q and now - q[0] > 60:
        q.popleft()
    q.append(now)
    return len(q) > RATE


@app.api_route("/api/{service}/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(service: str, path: str, request: Request):
    cid = request.headers.get("x-correlation-id") or f"c-{uuid.uuid4().hex[:8]}"
    correlation_id.set(cid)
    start, status, role = time.perf_counter(), 500, "anonymous"
    route = f"/api/{service}"
    try:
        with span("gateway.request", route=f"{service}/{path.split('/')[1] if '/' in path else path}") as s:
            if service not in ROUTES:
                status = 404
                return JSONResponse(errors.body("NOT_FOUND", "unknown API"), 404)
            client_ip = request.client.host if request.client else "unknown"
            if _limited(client_ip):
                status = 429
                log("gateway.rate_limited", level=30)
                return JSONResponse(errors.body("RATE_LIMITED", "Too many requests"), 429, headers={"retry-after": "60"})
            body = await request.body()
            if len(body) > MAX_BODY:
                status = 413
                return JSONResponse(errors.body("VALIDATION_ERROR", "Request too large"), 413)
            if (request.method, request.url.path) not in PUBLIC:
                h = request.headers.get("authorization", "")
                if not h.lower().startswith("bearer "):
                    status = 401
                    auth_failures.labels("missing", "gateway").inc()
                    log("access.denied", level=30, reason="missing_token", operation=f"{request.method} {route}")
                    return JSONResponse(errors.body("AUTH_INVALID", "Sign in first"), 401)
                try:
                    caller = decode(h.split(" ", 1)[1])
                    role = caller.role
                    user_role.set(role)
                except errors.AppError as e:
                    status = 401
                    log("access.denied", level=30, reason="invalid_token", operation=f"{request.method} {route}")
                    return JSONResponse(errors.body(e.code, e.message), 401)
            s.set_attribute("role", role)
            headers = {k: v for k, v in request.headers.items() if k.lower() in ("authorization", "content-type")}
            headers["x-correlation-id"] = cid
            try:
                resp = await _client.request(request.method, f"{service_url(service)}/{path}", params=request.query_params,
                                             content=body, headers=headers)
            except httpx.HTTPError:
                status = 503
                return JSONResponse(errors.body("DEP_UNAVAILABLE", f"{service} is unavailable"), 503)
            status = resp.status_code
            s.set_attribute("status", status)
            return Response(resp.content, status_code=resp.status_code, media_type=resp.headers.get("content-type"),
                            headers={"x-correlation-id": cid})
    finally:
        ms = (time.perf_counter() - start) * 1000
        http_requests.labels("gateway", route, request.method, str(status)).inc()
        http_duration_ms.labels("gateway", route, request.method).observe(ms)
        log("gateway.request", operation=f"{request.method} {route}/{path.split('/')[0] if path else ''}", status=status, duration_ms=round(ms, 1))
