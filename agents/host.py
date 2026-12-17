"""Agent host: every agent is an A2A endpoint with its own agent card.
  GET  /a2a/<agent>/.well-known/agent-card.json      agent card (name, skills, autonomy, url)
  POST /a2a/<agent>                                   JSON-RPC 2.0 'message/send' with a data part {task}
Locally one process hosts all seven (AGENTS env can limit it); in Docker/Azure each agent runs as its own container
from the same image with AGENTS=<name>. The caller's bearer token is passed through so tools act as that user."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from agents.agents import AGENTS
from common.auth import decode
from common.config import env, service_url
from common.errors import AppError
from common.logs import user_role
from common.service import create_app

ENABLED = [a for a in env("AGENTS", ",".join(AGENTS)).split(",") if a in AGENTS]
r = APIRouter(tags=["a2a"])


def card(name: str) -> dict:
    a = AGENTS[name]
    return {"protocolVersion": "0.3.0", "name": f"{name}-agent", "description": a.description, "version": "1.0.0",
            "url": f"{service_url('agents')}/a2a/{name}", "preferredTransport": "JSONRPC",
            "capabilities": {"streaming": False}, "defaultInputModes": ["application/json"], "defaultOutputModes": ["application/json"],
            "skills": [{"id": s, "name": s.replace("_", " "), "description": a.description, "tags": [name]} for s in a.skills],
            "x-autonomy": a.autonomy, "x-tools": sorted(__import__("agents.guardrails", fromlist=["x"]).TOOL_ALLOW[name]),
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}}


@r.get("/a2a")
async def directory():
    return [card(n) for n in ENABLED]


@r.get("/a2a/{name}/.well-known/agent-card.json")
async def agent_card(name: str):
    if name not in ENABLED:
        return JSONResponse({"error": "unknown agent"}, 404)
    return card(name)


@r.post("/a2a/{name}")
async def send(name: str, request: Request):
    body = await request.json()
    rid = body.get("id")
    try:
        if name not in ENABLED:
            raise AppError("unknown agent", code="NOT_FOUND", status=404)
        if body.get("method") != "message/send":
            raise AppError("only message/send is supported", code="METHOD_NOT_FOUND", status=400)
        caller = decode(request.headers.get("authorization", "").split(" ", 1)[-1])
        user_role.set(caller.role)
        parts = body["params"]["message"]["parts"]
        task = next(p["data"] for p in parts if p.get("kind") == "data")
        result = await AGENTS[name].run(task, caller.token, caller.role)
        return {"jsonrpc": "2.0", "id": rid, "result": {"kind": "task", "id": str(uuid.uuid4()), "contextId": body["params"]["message"].get("contextId"),
                                                        "status": {"state": "completed"},
                                                        "artifacts": [{"artifactId": str(uuid.uuid4()), "parts": [{"kind": "data", "data": result}]}]}}
    except AppError as e:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": e.message, "data": {"error_code": e.code, "status": e.status}}}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"{type(e).__name__}", "data": {"error_code": "INTERNAL"}}}


app = create_app("agents", migrations=[], routers=[r])
