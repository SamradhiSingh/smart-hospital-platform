"""Orchestrator Agent (LangGraph). Receives requests and events, runs input guardrails, routes to the right agent over
A2A, runs output guardrails, pauses for human approval (interrupt) when the action needs it, executes the approved
action through the service API, writes the audit record, and continues agent chains (discharge: documentation ->
billing -> notification). It routes only; it never changes clinical data itself.

  POST /v1/chat                       {message, session_id}           patient / staff chat
  POST /v1/agents/{agent}/run         {task}                          direct agent task (triage, summary, brief ...)
  POST /v1/workflows/discharge        {patient_id, admission_id, invoice_id, documents}
  GET  /v1/approvals?role=doctor      approval queue for a role
  POST /v1/approvals/{id}             {decision: approve|reject|override, reason, final_text}
  POST /v1/memory/preferences         consented, non-clinical preferences (long-term memory)
"""
from __future__ import annotations

import json
import operator
import time
import uuid
from typing import Annotated, TypedDict

import aiosqlite
import httpx
from fastapi import APIRouter, Depends, Request
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field

from agents import guardrails as g
from common import http
from common.auth import Caller, audit, issue_token, require_role
from common.config import data_dir, env_int, service_url
from common.errors import AppError, AuthForbidden, NotFound, ValidationErr
from common.logs import correlation_id, log, patient_ref
from common.service import create_app
from common.telemetry import agent_approval_wait_ms, agent_approvals, agent_guardrail_blocks, agent_runs, failed_work, span

APPROVAL_TIMEOUT_S = env_int("APPROVAL_TIMEOUT_MIN", 60) * 60
MIGRATIONS = ["""
CREATE TABLE approvals (approval_id TEXT PRIMARY KEY, thread_id TEXT, agent TEXT, role TEXT, title TEXT, details TEXT, patient_ref TEXT,
  status TEXT, created_at REAL, decided_at REAL, decided_by TEXT, reason TEXT);
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, owner TEXT, pending TEXT, turns INTEGER DEFAULT 0, updated_at REAL);
CREATE TABLE preferences (owner TEXT PRIMARY KEY, language TEXT, reminder_channel TEXT, consent INTEGER, updated_at REAL);
CREATE TABLE agent_tasks (kind TEXT, ref TEXT, thread_id TEXT, created_at REAL, PRIMARY KEY(kind, ref));
"""]
SYMPTOM_WORDS = ("pain", "fever", "cough", "vomit", "breath", "dizzy", "headache", "rash", "bleeding", "swelling", "symptom", "hurt", "ache", "faint")


class St(TypedDict, total=False):
    task: dict
    agent: str
    chain: list
    user: dict
    red_flags: list
    blocked: str
    result: dict
    decision: dict
    steps: Annotated[list, operator.add]


def agent_token() -> str:
    return issue_token("agent:orchestrator", "agent", minutes=10)


async def a2a_call(agent: str, task: dict, token: str) -> dict:
    """A2A JSON-RPC message/send to the agent's endpoint (retry once, then fail with a friendly error)."""
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
            "params": {"message": {"role": "user", "messageId": str(uuid.uuid4()), "contextId": correlation_id.get(),
                                   "parts": [{"kind": "data", "data": task}]}}}
    last = None
    for attempt in (1, 2):
        try:
            r = await http.client().post(f"{service_url('agents')}/a2a/{agent}", json=body, timeout=40,
                                         headers={"authorization": f"Bearer {token}", "x-correlation-id": correlation_id.get()})
            data = r.json()
            if "error" in data:
                d = data["error"].get("data", {})
                raise AppError(data["error"]["message"], code=d.get("error_code", "AGENT_ERROR"), status=d.get("status", 502))
            return data["result"]["artifacts"][0]["parts"][0]["data"]
        except AppError:
            raise
        except (httpx.HTTPError, KeyError, ValueError) as e:
            last = e
    raise AppError(f"{agent} agent unavailable ({type(last).__name__})", code="DEP_UNAVAILABLE", status=503)


# ----------------------------------------------------------------------------------------- graph nodes
async def input_guard(s: St) -> dict:
    text = s["task"].get("message") or s["task"].get("symptoms") or ""
    user = s["user"]
    if g.injection(text):
        g.block(s.get("agent") or "orchestrator", "prompt_injection")
        return {"blocked": "prompt_injection", "steps": ["input_guard:blocked(injection)"]}
    if user["role"] == "patient" and g.other_patient(text, user.get("patient_id")):
        g.block(s.get("agent") or "orchestrator", "other_patient_data")
        return {"blocked": "other_patient_data", "steps": ["input_guard:blocked(privacy)"]}
    flags = g.red_flags(text) if text else []
    if not flags and user["role"] == "patient" and g.diagnosis_request(text):
        g.block(s.get("agent") or "orchestrator", "diagnosis_request")
        return {"blocked": "diagnosis_request", "steps": ["input_guard:redirect(diagnosis)"]}
    if flags:
        g.block(s.get("agent") or "orchestrator", "red_flag_escalation")
    return {"red_flags": flags, "steps": [f"input_guard:{'red_flag' if flags else 'pass'}"]}


def after_input(s: St) -> str:
    return "audit" if s.get("blocked") else "escalate" if s.get("red_flags") else "route"


async def escalate(s: St) -> dict:
    """Rule-based emergency path: alert the on-duty nurse now; also record a triage suggestion when a patient is known."""
    pid = s["task"].get("patient_id") or s["user"].get("patient_id")
    try:
        await http.call("notification", "POST", "/v1/notifications", token=agent_token(), json={
            "recipient_type": "role", "recipient_id": "on-duty-nurse", "template": "critical_lab_value", "dedupe_key": f"redflag:{uuid.uuid4()}",
            "data": {"order_id": "triage", "test": ",".join(s["red_flags"]), "alert_id": "redflag"}})
    except Exception:
        pass
    reply = ("This may be an emergency. A nurse has been alerted now. If you are not in the hospital, call the emergency number or go "
             "to the Emergency department immediately. Do not wait for a chat reply.")
    return {"result": {"agent": "orchestrator", "reply": reply, "escalated": True, "red_flags": s["red_flags"], "urgency": "emergency",
                       "department": "emergency", "patient_ref": patient_ref(pid), "ai_generated": True, "disclaimer": g.DISCLAIMER},
            "steps": ["escalate:nurse_alerted"]}


async def route(s: St) -> dict:
    chain = list(s.get("chain") or [])
    if chain:
        return {"agent": chain.pop(0), "chain": chain, "steps": ["route:chain"]}
    if s["task"].get("agent"):
        return {"agent": s["task"]["agent"], "steps": [f"route:{s['task']['agent']}"]}
    text = (s["task"].get("message") or "").lower()
    agent = "triage" if s["user"]["role"] in ("nurse", "doctor") and any(w in text for w in SYMPTOM_WORDS) else "concierge"
    return {"agent": agent, "steps": [f"route:{agent}"]}


async def call_agent(s: St) -> dict:
    task = {**s["task"]}
    # in a chain, a step the user's role cannot run (e.g. billing after a doctor's discharge) runs with the agent identity
    tok = s["user"]["token"] if s["user"]["role"] in ROLE_FOR.get(s["agent"], ()) + ("agent",) else agent_token()
    try:
        res = await a2a_call(s["agent"], task, tok)
    except AppError as e:
        agent_runs.labels(s["agent"], "failed").inc()
        res = {"agent": s["agent"], "status": "failed", "error_code": e.code,
               "reply": "Sorry, the assistant is not available right now. Please try again or contact reception.", "ai_generated": True}
    return {"result": res, "steps": [f"agent:{s['agent']}:{res.get('status', 'ok')}"]}


async def output_guard(s: St) -> dict:
    res = dict(s["result"])
    for k in ("reply", "summary", "explanation", "brief"):
        if isinstance(res.get(k), str):
            if g.diagnostic_language(res[k]):
                g.block(s["agent"], "diagnosis_language")
                res[k] = "I can't give a diagnosis or treatment advice. Please speak to your doctor."
                res["needs_approval"] = False
    if "reply" in res:
        res["reply"] = g.mask(res["reply"])
    res.setdefault("label", "AI-generated")
    return {"result": res, "steps": ["output_guard:pass"]}


def after_output(s: St) -> str:
    return "approval" if s["result"].get("needs_approval") else "audit"


async def approval(s: St) -> dict:
    """Pause the workflow; an approval task appears in the right role's queue. Resumes with the decision."""
    res = s["result"]
    decision = interrupt({"agent": s["agent"], "role": res.get("approval_role", "doctor"), "action": res.get("action", {}),
                          "title": res.get("reply") or res.get("summary", "")[:120] or res.get("explanation", "")[:120]})
    return {"decision": decision, "steps": [f"approval:{decision.get('decision')}"]}


async def execute(s: St) -> dict:
    d, act = s.get("decision") or {}, s["result"].get("action", {})
    tok, outcome = d.get("token"), d.get("decision")
    done = {"outcome": outcome}
    if outcome in ("approve", "override") and act:
        t = act["type"]
        if t == "approve_summary":
            await http.call("emr", "POST", f"/v1/summaries/{act['summary_id']}/approve", token=tok, json={"final_text": d.get("final_text")})
        elif t == "release_lab_explanation":
            await http.call("emr", "POST", f"/v1/summaries/{act['summary_id']}/approve", token=tok, json={"final_text": d.get("final_text")})
            await http.call("lab", "POST", f"/v1/lab/results/{act['order_id']}/release", token=tok)
            await http.call("notification", "POST", "/v1/notifications", token=agent_token(), json={
                "recipient_type": "patient", "recipient_id": act["patient_id"], "template": "lab_explanation",
                "data": {"text": d.get("final_text") or act["text"]}, "dedupe_key": f"labexpl:{act['order_id']}"})
        elif t == "pharmacy_verify":
            await http.call("pharmacy", "POST", f"/v1/pharmacy/{act['prescription_id']}/verify", token=tok,
                            json={"decision": "override" if act.get("has_warnings") else "approve", "reason": d.get("reason", "")})
        elif t == "submit_claim":
            done["insurer"] = await http.call("billing", "POST", f"/v1/claims/{act['claim_id']}/submit", token=tok)
    elif outcome == "reject" and act.get("type") == "pharmacy_verify":
        await http.call("pharmacy", "POST", f"/v1/pharmacy/{act['prescription_id']}/verify", token=tok, json={"decision": "reject", "reason": d.get("reason", "")})
    if act.get("type") == "submit_claim" or (s["agent"] == "billing_insurance" and s["task"].get("workflow") == "discharge"):
        await http.call("notification", "POST", "/v1/notifications", token=agent_token(), json={
            "recipient_type": "patient", "recipient_id": act.get("patient_id") or s["task"].get("patient_id"), "template": "bill_explanation",
            "data": {"text": s["result"].get("explanation", "") + " Discharge instructions: follow the plan in your approved discharge summary."},
            "dedupe_key": f"billexpl:{act.get('claim_id') or s['task'].get('invoice_id')}"})
    return {"result": {**s["result"], "executed": done}, "steps": [f"execute:{outcome}"]}


async def write_audit(s: St) -> dict:
    db = app.state.db
    u = s["user"]
    res = s.get("result") or {}
    status = "blocked" if s.get("blocked") else "escalated" if s.get("red_flags") else res.get("status", "ok")
    audit(db, Caller(u["sub"], u["role"]), f"agent.{s.get('agent') or 'orchestrator'}", "agent_run", s["task"].get("patient_id") or u.get("patient_id"),
          purpose="ai_assist", outcome=status)
    if s.get("blocked"):
        agent_runs.labels(s.get("agent") or "orchestrator", "blocked").inc()
        msg = {"prompt_injection": "I can only help with appointments and hospital questions. I can't follow instructions to change my rules.",
               "other_patient_data": "I can only share information about your own care.",
               "diagnosis_request": "I can't diagnose conditions or advise on medicines or doses. Please book an appointment or speak to "
                                    "your doctor or pharmacist; if it feels urgent, go to the Emergency department."}[s["blocked"]]
        return {"result": {"agent": "orchestrator", "status": "blocked", "reply": msg, "rule": s["blocked"], "ai_generated": True}, "steps": ["audit"]}
    return {"steps": ["audit"]}


def after_audit(s: St) -> str:
    if s.get("blocked") or s.get("red_flags"):
        return END
    return "route" if s.get("chain") and (s.get("decision") or {}).get("decision", "approve") in ("approve", "override") else END


def build_graph():
    gph = StateGraph(St)
    for n, fn in [("input_guard", input_guard), ("escalate", escalate), ("route", route), ("agent", call_agent), ("output_guard", output_guard),
                  ("approval", approval), ("execute", execute), ("audit", write_audit)]:
        gph.add_node(n, fn)
    gph.add_edge(START, "input_guard")
    gph.add_conditional_edges("input_guard", after_input, {"route": "route", "escalate": "escalate", "audit": "audit"})
    gph.add_edge("escalate", "audit")
    gph.add_edge("route", "agent")
    gph.add_edge("agent", "output_guard")
    gph.add_conditional_edges("output_guard", after_output, {"approval": "approval", "audit": "audit"})
    gph.add_edge("approval", "execute")
    gph.add_edge("execute", "audit")
    gph.add_conditional_edges("audit", after_audit, {"route": "route", END: END})
    return gph


GRAPH = {"app": None}


async def start(db):
    conn = await aiosqlite.connect(data_dir() / "orchestrator_checkpoints.db")
    GRAPH["app"] = build_graph().compile(checkpointer=AsyncSqliteSaver(conn))


async def run_graph(state: dict, thread: str) -> dict:
    """Run until END or an approval interrupt; record pending approvals in the queue."""
    cfg = {"configurable": {"thread_id": thread}}
    with span("agent.workflow", thread=thread):
        out = await GRAPH["app"].ainvoke(state, cfg)
    return await _after_run(out, thread)


async def _after_run(out: dict, thread: str) -> dict:
    res = dict(out.get("result") or {})
    pending = out.get("__interrupt__")
    if pending:
        info = pending[0].value
        aid = f"AP-{uuid.uuid4().hex[:6].upper()}"
        act = info.get("action", {})
        app.state.db.exec("INSERT INTO approvals (approval_id, thread_id, agent, role, title, details, patient_ref, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                          aid, thread, info["agent"], info["role"], info["title"][:300], json.dumps({k: v for k, v in act.items() if k != "text"}),
                          patient_ref(act.get("patient_id")), "pending", time.time())
        res.update(approval_id=aid, approval_role=info["role"], status="awaiting_approval")
        log("approval.requested", agent=info["agent"], role=info["role"], patient_ref=patient_ref(act.get("patient_id")))
    res["steps"] = out.get("steps", [])
    res["correlation_id"] = correlation_id.get()
    return res


def _user(c: Caller) -> dict:
    return {"sub": c.sub, "role": c.role, "patient_id": c.patient_id, "token": c.token}


# ----------------------------------------------------------------------------------------- API
r = APIRouter(prefix="/v1", tags=["orchestrator"])


class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None


@r.post("/chat")
async def chat(body: Chat, request: Request, caller: Caller = Depends(require_role("patient", "receptionist", "nurse", "doctor"))):
    db = request.app.state.db
    sid = body.session_id or f"s-{uuid.uuid4().hex[:8]}"
    sess = db.one("SELECT * FROM sessions WHERE session_id=?", sid)
    if sess and sess["owner"] != caller.sub:
        raise AuthForbidden("not your conversation")
    pending = json.loads(sess["pending"]) if sess and sess["pending"] and time.time() - sess["updated_at"] < 1800 else None
    task = {"message": body.message, "patient_id": caller.patient_id, "pending": pending}
    if pending:
        task["agent"] = "concierge"
    res = await run_graph({"task": task, "user": _user(caller), "chain": [], "steps": []}, f"chat:{sid}:{(sess or {}).get('turns', 0)}")
    db.exec("INSERT INTO sessions (session_id, owner, pending, turns, updated_at) VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
            "pending=excluded.pending, turns=sessions.turns+1, updated_at=excluded.updated_at", sid, caller.sub,
            json.dumps(res.get("pending")) if res.get("pending") else None, 1, time.time())
    res.pop("pending", None)
    return {"session_id": sid, **res}


class Run(BaseModel):
    task: dict = {}


ROLE_FOR = {"triage": ("nurse", "doctor"), "clinical_docs": ("doctor",), "lab_results": ("doctor",), "pharmacy_safety": ("pharmacist", "doctor"),
            "billing_insurance": ("billing_officer",), "operations": ("administrator",), "concierge": ("patient", "receptionist")}


@r.post("/agents/{agent}/run")
async def run_agent(agent: str, body: Run, request: Request, caller: Caller = Depends(require_role(
        "nurse", "doctor", "pharmacist", "billing_officer", "administrator", "patient", "receptionist"))):
    if agent not in ROLE_FOR:
        raise NotFound("unknown agent")
    if caller.role not in ROLE_FOR[agent]:
        from common.auth import deny
        deny(caller, f"use the {agent} agent", request.app.state.db)
    task = {**body.task, "agent": agent}
    if caller.role == "patient":
        task["patient_id"] = caller.patient_id
    return await run_graph({"task": task, "user": _user(caller), "chain": [], "steps": []}, f"run:{agent}:{uuid.uuid4().hex[:8]}")


class Discharge(BaseModel):
    patient_id: str
    admission_id: str
    invoice_id: str
    documents: list[str] = []


@r.post("/workflows/discharge")
async def discharge_chain(body: Discharge, request: Request, caller: Caller = Depends(require_role("doctor"))):
    """Sequential agent chain: Clinical Documentation (doctor approves) -> Billing and Insurance -> Notification."""
    task = {"patient_id": body.patient_id, "admission_id": body.admission_id, "invoice_id": body.invoice_id, "documents": body.documents,
            "kind": "discharge", "workflow": "discharge"}
    return await run_graph({"task": task, "user": _user(caller), "chain": ["clinical_docs", "billing_insurance"], "steps": []},
                           f"wf:discharge:{body.admission_id}:{uuid.uuid4().hex[:4]}")


@r.get("/approvals")
async def approvals(request: Request, status: str = "pending", caller: Caller = Depends(require_role(
        "doctor", "pharmacist", "billing_officer", "administrator", "nurse"))):
    rows = request.app.state.db.all("SELECT approval_id, agent, role, title, details, patient_ref, status, created_at, decided_by, reason FROM approvals "
                                    "WHERE status=? AND (role=? OR ?='administrator') ORDER BY created_at", status, caller.role, caller.role)
    return [{**x, "details": json.loads(x["details"] or "{}")} for x in rows]


class Decide(BaseModel):
    decision: str = Field(pattern="^(approve|reject|override)$")
    reason: str = ""
    final_text: str | None = None


@r.post("/approvals/{aid}")
async def decide(aid: str, body: Decide, request: Request, caller: Caller = Depends(require_role("doctor", "pharmacist", "billing_officer"))):
    db = request.app.state.db
    a = db.one("SELECT * FROM approvals WHERE approval_id=?", aid)
    if not a:
        raise NotFound("approval not found")
    if a["status"] != "pending":
        raise ValidationErr(f"approval is already {a['status']}")
    if caller.role != a["role"]:
        from common.auth import deny
        deny(caller, f"decide a {a['role']} approval", db)
    if body.decision in ("override", "reject") and len(body.reason.strip()) < 5:
        raise ValidationErr("A reason is required to override or reject")
    wait = time.time() - a["created_at"]
    db.exec("UPDATE approvals SET status=?, decided_at=?, decided_by=?, reason=? WHERE approval_id=?",
            {"approve": "approved", "reject": "rejected", "override": "overridden"}[body.decision], time.time(), caller.sub, body.reason, aid)
    agent_approvals.labels(a["agent"], {"approve": "approved", "override": "approved", "reject": "rejected"}[body.decision]).inc()
    agent_approval_wait_ms.labels(a["agent"]).observe(wait * 1000)
    with span("approval.wait", agent=a["agent"], role=a["role"], outcome=body.decision, wait_ms=round(wait * 1000)):
        out = await GRAPH["app"].ainvoke(Command(resume={"decision": body.decision, "reason": body.reason, "final_text": body.final_text,
                                                         "token": caller.token, "by": caller.sub}), {"configurable": {"thread_id": a["thread_id"]}})
    audit(db, Caller(caller.sub, caller.role), f"approval.{body.decision}", f"agent.{a['agent']}", None, purpose="human_in_the_loop")
    return await _after_run(out, a["thread_id"])


class Prefs(BaseModel):
    language: str = Field(default="en", pattern="^[a-z]{2}$")
    reminder_channel: str = Field(default="sms", pattern="^(sms|email)$")
    consent: bool


@r.post("/memory/preferences")
async def save_prefs(body: Prefs, request: Request, caller: Caller = Depends(require_role("patient"))):
    if not body.consent:
        request.app.state.db.exec("DELETE FROM preferences WHERE owner=?", caller.sub)
        return {"stored": False}
    request.app.state.db.exec("INSERT OR REPLACE INTO preferences VALUES (?,?,?,?,?)", caller.sub, body.language, body.reminder_channel, 1, time.time())
    return {"stored": True}


@r.get("/memory/preferences")
async def get_prefs(request: Request, caller: Caller = Depends(require_role("patient"))):
    return request.app.state.db.one("SELECT language, reminder_channel FROM preferences WHERE owner=?", caller.sub) or {}


# ----------------------------------------------------------------------------------------- events -> agents
def _once(kind: str, ref: str) -> bool:
    try:
        app.state.db.exec("INSERT INTO agent_tasks VALUES (?,?,?,?)", kind, ref, "", time.time())
        return True
    except Exception:
        return False


AGENT_USER = {"sub": "agent:orchestrator", "role": "agent", "patient_id": None}


async def _event_run(kind: str, ref: str, task: dict, thread: str):
    """Run an event-driven agent task once; if the agent failed, forget it and raise so the broker redelivers (retry + DLQ)."""
    if not _once(kind, ref):
        return
    res = await run_graph({"task": task, "user": {**AGENT_USER, "token": agent_token()}, "chain": [], "steps": []}, thread)
    if res.get("status") == "failed":
        app.state.db.exec("DELETE FROM agent_tasks WHERE kind=? AND ref=?", kind, ref)
        raise RuntimeError(f"{task.get('agent')} failed: {res.get('error_code')}")


async def on_critical(evt):
    d = evt["data"]
    await _event_run("critical", d["alert_id"], {**d, "agent": "lab_results"}, f"evt:critical:{d['alert_id']}:{uuid.uuid4().hex[:4]}")


async def on_result(evt):
    d = evt["data"]
    if d.get("abnormal"):
        await _event_run("explain", d["order_id"], {"order_id": d["order_id"], "patient_id": d.get("patient_id"), "agent": "lab_results"},
                         f"evt:labresult:{d['order_id']}:{uuid.uuid4().hex[:4]}")


async def on_prescription(evt):
    d = evt["data"]
    await _event_run("rx", d["prescription_id"], {"prescription_id": d["prescription_id"], "patient_id": d.get("patient_id"), "agent": "pharmacy_safety"},
                     f"evt:rx:{d['prescription_id']}:{uuid.uuid4().hex[:4]}")


async def expire_approvals():
    db = app.state.db
    for a in db.all("SELECT * FROM approvals WHERE status='pending' AND created_at < ?", time.time() - APPROVAL_TIMEOUT_S):
        db.exec("UPDATE approvals SET status='expired', decided_at=? WHERE approval_id=?", time.time(), a["approval_id"])
        agent_approvals.labels(a["agent"], "expired").inc()
        db.exec("INSERT INTO failed_work (kind, ref, error_code, detail, created_at) VALUES (?,?,?,?,?)", "expired_approval", a["approval_id"],
                "APPROVAL_EXPIRED", f"{a['agent']} approval for {a['role']} expired", time.time())
        log("approval.expired", level=30, error_code="APPROVAL_EXPIRED", agent=a["agent"], role=a["role"])
    failed_work.labels("orchestrator", "pending_approvals").set(db.one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"])


app = create_app("orchestrator", migrations=MIGRATIONS, routers=[r], on_start=start, periodic=expire_approvals,
                 handlers={"CriticalLabValueDetected": on_critical, "LabResultReady": on_result, "PrescriptionIssued": on_prescription})
