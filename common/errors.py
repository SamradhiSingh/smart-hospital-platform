"""Error taxonomy (section 7.9): typed errors with codes, one JSON error format with the correlation id."""
from __future__ import annotations

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from common.logs import correlation_id, log


class AppError(Exception):
    code, status = "INTERNAL", 500

    def __init__(self, message: str = "", *, code: str | None = None, status: int | None = None):
        super().__init__(message or self.code)
        self.message = message or self.code
        if code:
            self.code = code
        if status:
            self.status = status


class ValidationErr(AppError): code, status = "VALIDATION_ERROR", 422
class NotFound(AppError): code, status = "NOT_FOUND", 404
class Conflict(AppError): code, status = "DB_CONFLICT", 409
class AuthInvalid(AppError): code, status = "AUTH_INVALID", 401
class AuthForbidden(AppError): code, status = "AUTH_FORBIDDEN", 403
class DepTimeout(AppError): code, status = "DEP_TIMEOUT", 504
class DepUnavailable(AppError): code, status = "DEP_UNAVAILABLE", 503
class GuardrailBlocked(AppError): code, status = "GUARDRAIL_BLOCKED", 422
class ApprovalExpired(AppError): code, status = "APPROVAL_EXPIRED", 410
class ConfigError(AppError): code, status = "CONFIG_ERROR", 500


def body(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message, "correlation_id": correlation_id.get()}}


def install(app) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        from opentelemetry import trace

        trace.get_current_span().set_attribute("error_code", exc.code)
        log("request.error", level=30 if exc.status < 500 else 40, error_code=exc.code, status=exc.status,
            operation=f"{request.method} {request.url.path}")
        return JSONResponse(body(exc.code, exc.message), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        msg = "; ".join(f"{'.'.join(str(x) for x in e['loc'][1:])}: {e['msg']}" for e in exc.errors())
        return JSONResponse(body("VALIDATION_ERROR", msg), status_code=422)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log("request.exception", level=40, error_code="INTERNAL", exception=type(exc).__name__,
            operation=f"{request.method} {request.url.path}")
        return JSONResponse(body("INTERNAL", "Unexpected error"), status_code=500)
