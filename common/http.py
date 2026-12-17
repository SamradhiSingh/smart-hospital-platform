"""Outbound calls: timeout on every call, retry with backoff for idempotent calls, circuit breaker per target,
correlation id + W3C trace context forwarded (httpx is auto-instrumented)."""
from __future__ import annotations

import asyncio
import time

import httpx

from common.auth import service_token
from common.config import service_url
from common.errors import AppError, DepTimeout, DepUnavailable
from common.logs import SERVICE, correlation_id, log
from common.telemetry import circuit_open, dependency_failures


class Breaker:
    def __init__(self, threshold: int = 5, cooldown: float = 15):
        self.fail, self.opened, self.threshold, self.cooldown = 0, 0.0, threshold, cooldown

    def allow(self) -> bool:
        return not self.opened or time.time() - self.opened > self.cooldown  # half-open after cooldown

    def ok(self):
        self.fail, self.opened = 0, 0.0

    def bad(self, target: str):
        self.fail += 1
        if self.fail >= self.threshold and not self.opened:
            self.opened = time.time()
            circuit_open.labels(SERVICE["name"], target).inc()
            log("circuit.open", level=30, target=target)


_breakers: dict[str, Breaker] = {}
_client = {"c": None}


def client() -> httpx.AsyncClient:
    if _client["c"] is None:
        _client["c"] = httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
    return _client["c"]


async def call(target: str, method: str, path: str, *, token: str | None = None, json=None, params=None,
               retries: int | None = None, timeout: float = 5.0) -> dict | list:
    """call('appointment', 'GET', '/v1/slots', token=user_token). Raises AppError with the downstream code."""
    br = _breakers.setdefault(target, Breaker())
    if not br.allow():
        dependency_failures.labels(SERVICE["name"], target, "CIRCUIT_OPEN").inc()
        raise DepUnavailable(f"{target} unavailable (circuit open)")
    idempotent = method in ("GET", "PUT", "DELETE")
    attempts = (retries if retries is not None else (3 if idempotent else 1))
    headers = {"authorization": f"Bearer {token or service_token()}", "x-correlation-id": correlation_id.get()}
    last: Exception | None = None
    for i in range(attempts):
        try:
            r = await client().request(method, service_url(target) + path, json=json, params=params, headers=headers, timeout=timeout)
            if r.status_code >= 500:
                raise DepUnavailable(f"{target} returned {r.status_code}")
            br.ok()
            data = r.json() if r.content else {}
            if r.status_code >= 400:
                err = (data or {}).get("error", {})
                raise AppError(err.get("message", f"{target} error"), code=err.get("code", "DEP_ERROR"), status=r.status_code)
            return data
        except AppError as e:
            if e.status < 500:
                raise
            last = e
        except httpx.TimeoutException as e:
            last = DepTimeout(f"{target} timed out")
        except httpx.HTTPError as e:
            last = DepUnavailable(f"{target} unreachable: {type(e).__name__}")
        br.bad(target)
        dependency_failures.labels(SERVICE["name"], target, getattr(last, "code", "DEP")).inc()
        if i < attempts - 1:
            await asyncio.sleep(0.2 * 2 ** i)
    log("dependency.failed", level=40, target=target, error_code=getattr(last, "code", "DEP_UNAVAILABLE"))
    raise last
