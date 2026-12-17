"""Identity and Access service: sign-in, short-lived signed JWTs with a role claim, roles, sign-in audit."""
from __future__ import annotations

import hashlib
import os
import time

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from common.auth import ROLES, Caller, audit, current_caller, issue_token
from common.config import TOKEN_MINUTES
from common.errors import AuthInvalid
from common.logs import log
from common.service import create_app
from common.telemetry import auth_failures
from data.synthetic import DOCTOR_USERS, PASSWORD, USERS

MIGRATIONS = ["""CREATE TABLE users (username TEXT PRIMARY KEY, pw_hash TEXT, salt TEXT, role TEXT, patient_id TEXT,
                  doctor_id TEXT, active INTEGER DEFAULT 1);"""]


def _hash(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


async def seed(db):
    if db.one("SELECT COUNT(*) n FROM users")["n"]:
        return
    for u, role, pid in USERS:
        salt = os.urandom(16).hex()
        db.exec("INSERT INTO users (username, pw_hash, salt, role, patient_id, doctor_id) VALUES (?,?,?,?,?,?)",
                u, _hash(PASSWORD, salt), salt, role, pid, DOCTOR_USERS.get(u))


router = APIRouter(prefix="/v1/auth", tags=["auth"])


class Login(BaseModel):
    username: str
    password: str


@router.post("/login")
async def login(body: Login, request: Request):
    db = request.app.state.db
    u = db.one("SELECT * FROM users WHERE username=? AND active=1", body.username)
    if not u or _hash(body.password, u["salt"]) != u["pw_hash"]:
        auth_failures.labels("bad_credentials", "identity").inc()
        log("auth.login_failed", level=30, reason="bad_credentials")
        audit(db, Caller(body.username[:40], "anonymous"), "login", "auth", outcome="failed")
        raise AuthInvalid("Wrong username or password")
    extra = {"doctor_id": u["doctor_id"]} if u["doctor_id"] else {}
    token = issue_token(u["username"], u["role"], u["patient_id"], TOKEN_MINUTES, **extra)
    audit(db, Caller(u["username"], u["role"]), "login", "auth")
    log("auth.login", user_role=u["role"])
    return {"access_token": token, "token_type": "bearer", "expires_in": TOKEN_MINUTES * 60, "role": u["role"],
            "patient_id": u["patient_id"], "doctor_id": u["doctor_id"]}


@router.get("/me")
async def me(caller: Caller = Depends(current_caller)):
    return {"sub": caller.sub, "role": caller.role, "patient_id": caller.patient_id}


roles = APIRouter(prefix="/v1", tags=["roles"])


@roles.get("/roles")
async def list_roles():
    return {"roles": [r for r in ROLES if r not in ("service", "agent")]}


app = create_app("identity", migrations=MIGRATIONS, routers=[router, roles], on_start=seed)
