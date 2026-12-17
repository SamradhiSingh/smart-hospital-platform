"""JWT validation + role and patient-scope checks inside every service (defence in depth, section 6).
Deny by default; 401/403 are counted, logged as access.denied and written to the audit trail."""
from __future__ import annotations

import time
from dataclasses import dataclass

import jwt
from fastapi import Depends, Request

from common.config import JWT_AUDIENCE, JWT_ISSUER, JWT_SECRET
from common.errors import AuthForbidden, AuthInvalid
from common.logs import SERVICE, log, patient_ref, user_role
from common.telemetry import access_denied, auth_failures

ROLES = ["patient", "receptionist", "doctor", "nurse", "lab_technician", "pharmacist", "billing_officer",
         "administrator", "sre", "service", "agent"]


@dataclass
class Caller:
    sub: str
    role: str
    patient_id: str | None = None
    on_behalf_of: str | None = None  # agents act for a user: they keep that user's role and scope
    token: str = ""


def issue_token(sub: str, role: str, patient_id: str | None = None, minutes: int = 30, **extra) -> str:
    now = int(time.time())
    claims = {"sub": sub, "role": role, "iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "iat": now, "exp": now + minutes * 60}
    if patient_id:
        claims["patient_id"] = patient_id
    claims.update(extra)
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256")


def service_token(name: str | None = None) -> str:
    """Short-lived token for service-to-service calls (role 'service'). On Azure: managed identity."""
    return issue_token(f"svc:{name or SERVICE['name']}", "service", minutes=5)


def decode(token: str) -> Caller:
    try:
        c = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience=JWT_AUDIENCE, issuer=JWT_ISSUER)
    except jwt.ExpiredSignatureError:
        auth_failures.labels("expired", SERVICE["name"]).inc()
        raise AuthInvalid("Token expired", code="AUTH_INVALID")
    except jwt.PyJWTError:
        auth_failures.labels("invalid", SERVICE["name"]).inc()
        raise AuthInvalid("Invalid token", code="AUTH_INVALID")
    return Caller(c["sub"], c["role"], c.get("patient_id"), c.get("on_behalf_of"), token)


def current_caller(request: Request) -> Caller:
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("bearer "):
        auth_failures.labels("missing", SERVICE["name"]).inc()
        log("access.denied", level=30, reason="missing_token", operation=f"{request.method} {request.url.path}")
        raise AuthInvalid("Missing bearer token")
    caller = decode(h.split(" ", 1)[1])
    user_role.set(caller.role)
    request.state.caller = caller
    return caller


def deny(caller: Caller, what: str, db=None, pid: str | None = None):
    access_denied.labels(caller.role, SERVICE["name"]).inc()
    log("access.denied", level=30, operation=what, patient_ref=patient_ref(pid))
    if db is not None:
        audit(db, caller, "denied", what, pid, outcome="forbidden")
    raise AuthForbidden(f"Role '{caller.role}' may not {what}")


def require_role(*roles: str):
    allowed = set(roles) | {"service"}

    def dep(request: Request, caller: Caller = Depends(current_caller)) -> Caller:
        if caller.role not in allowed:
            db = getattr(request.app.state, "db", None)
            deny(caller, f"{request.method} {request.url.path}", db)
        return caller

    return dep


def check_patient_scope(caller: Caller, pid: str, db=None) -> None:
    """A patient may only touch their own records."""
    if caller.role == "patient" and caller.patient_id != pid:
        deny(caller, "access another patient's record", db, pid)


def audit(db, caller: Caller, action: str, resource: str, pid: str | None = None, purpose: str = "care",
          outcome: str = "ok", source: str = "api") -> None:
    """Append-only audit record: who, role, what, when, why, from where (patient as pseudonymous ref)."""
    from common.logs import correlation_id
    from common.telemetry import audit_events, restricted_access

    db.exec("INSERT INTO audit (ts, actor, role, action, resource, patient_ref, purpose, outcome, source, correlation_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", time.time(), caller.sub, caller.role, action, resource, patient_ref(pid),
            purpose, outcome, source, correlation_id.get())
    audit_events.labels(SERVICE["name"]).inc()
    if outcome == "ok":
        restricted_access.labels(caller.role, SERVICE["name"], action).inc()
    log("audit", audit=True, action=action, resource=resource, patient_ref=patient_ref(pid), outcome=outcome)
