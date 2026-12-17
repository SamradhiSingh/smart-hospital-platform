"""Clinical Records (EMR): encounters, vitals, notes with amendment history, diagnoses, allergies, lab orders,
prescriptions, triage notes, AI summary drafts (doctor approves). Every read/write of restricted data is audited."""
from __future__ import annotations

import json
import time
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from common.auth import Caller, audit, check_patient_scope, require_role
from common.errors import Conflict, NotFound
from common.events import add_to_outbox
from common.logs import log, patient_ref
from common.service import create_app
from common.telemetry import prescriptions_issued
from data.synthetic import LAB_TESTS, PATIENTS

MIGRATIONS = ["""
CREATE TABLE encounters (encounter_id TEXT PRIMARY KEY, patient_id TEXT, doctor_id TEXT, appointment_id TEXT, department TEXT,
  status TEXT, opened_at REAL, closed_at REAL, complaints TEXT, diagnosis TEXT, plan TEXT);
CREATE TABLE vitals (id INTEGER PRIMARY KEY AUTOINCREMENT, encounter_id TEXT, patient_id TEXT, recorded_by TEXT, ts REAL,
  temp_c REAL, pulse INTEGER, bp_sys INTEGER, bp_dia INTEGER, spo2 INTEGER, resp_rate INTEGER);
CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, encounter_id TEXT, author TEXT, ts REAL, text TEXT, version INTEGER,
  supersedes INTEGER);
CREATE TABLE allergies (patient_id TEXT, substance TEXT, severity TEXT, UNIQUE(patient_id, substance));
CREATE TABLE lab_orders (order_id TEXT PRIMARY KEY, encounter_id TEXT, patient_id TEXT, doctor_id TEXT, tests TEXT, status TEXT,
  ordered_at REAL, result_ref TEXT, abnormal INTEGER);
CREATE TABLE prescriptions (prescription_id TEXT PRIMARY KEY, encounter_id TEXT, patient_id TEXT, doctor_id TEXT, items TEXT,
  status TEXT, issued_at REAL);
CREATE TABLE triage_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id TEXT, urgency TEXT, department TEXT, reasons TEXT,
  red_flags TEXT, ai_generated INTEGER, created_by TEXT, ts REAL);
CREATE TABLE summaries (summary_id TEXT PRIMARY KEY, patient_id TEXT, encounter_id TEXT, admission_id TEXT, kind TEXT, draft TEXT,
  final TEXT, sources TEXT, status TEXT, created_by TEXT, approved_by TEXT, created_at REAL, approved_at REAL);
CREATE TABLE admissions (admission_id TEXT PRIMARY KEY, patient_id TEXT, bed_id TEXT, admitted_at REAL, discharged_at REAL);
"""]


async def seed(db):
    for pid, *_, allergies in PATIENTS:
        for a in allergies:
            db.exec("INSERT OR IGNORE INTO allergies VALUES (?,?,?)", pid, a, "high")


r = APIRouter(prefix="/v1", tags=["emr"])
CLIN = ("doctor", "nurse")


def _enc(db, eid, caller) -> dict:
    e = db.one("SELECT * FROM encounters WHERE encounter_id=?", eid)
    if not e:
        raise NotFound("encounter not found")
    check_patient_scope(caller, e["patient_id"], db)
    return e


class NewEncounter(BaseModel):
    patient_id: str
    appointment_id: str | None = None
    department: str = "general_medicine"


@r.post("/encounters", status_code=201)
async def open_encounter(body: NewEncounter, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    eid = f"E-{uuid.uuid4().hex[:6].upper()}"
    db.exec("INSERT INTO encounters (encounter_id, patient_id, doctor_id, appointment_id, department, status, opened_at) VALUES (?,?,?,?,?,?,?)",
            eid, body.patient_id, caller.sub, body.appointment_id, body.department, "open", time.time())
    audit(db, caller, "create", "encounter", body.patient_id)
    return {"encounter_id": eid}


@r.get("/encounters")
async def find_encounters(request: Request, patient_id: str | None = None, appointment_id: str | None = None,
                          caller: Caller = Depends(require_role(*CLIN, "agent"))):
    db = request.app.state.db
    rows = db.all("SELECT * FROM encounters WHERE (? IS NULL OR patient_id=?) AND (? IS NULL OR appointment_id=?) ORDER BY opened_at DESC",
                  patient_id, patient_id, appointment_id, appointment_id)
    audit(db, caller, "search", "encounter", patient_id)
    return rows


@r.get("/encounters/{eid}")
async def get_encounter(eid: str, request: Request, caller: Caller = Depends(require_role(*CLIN, "agent"))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    out = dict(e)
    out["allergies"] = db.all("SELECT substance, severity FROM allergies WHERE patient_id=?", e["patient_id"])  # shown prominently
    out["vitals"] = db.all("SELECT * FROM vitals WHERE encounter_id=? ORDER BY ts", eid)
    out["notes"] = db.all("SELECT id, author, ts, text, version, supersedes FROM notes WHERE encounter_id=? ORDER BY id", eid)
    out["lab_orders"] = db.all("SELECT * FROM lab_orders WHERE encounter_id=?", eid)
    out["prescriptions"] = db.all("SELECT * FROM prescriptions WHERE encounter_id=?", eid)
    audit(db, caller, "read", "encounter", e["patient_id"])
    return out


class Update(BaseModel):
    complaints: str | None = None
    diagnosis: str | None = None
    plan: str | None = None


@r.put("/encounters/{eid}")
async def update_encounter(eid: str, body: Update, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    for k, v in body.model_dump().items():
        if v is not None:
            db.exec(f"UPDATE encounters SET {k}=? WHERE encounter_id=?", v, eid)
    audit(db, caller, "update", "encounter", e["patient_id"])
    return {"ok": True}


class Vitals(BaseModel):
    temp_c: float | None = Field(default=None, ge=30, le=45)
    pulse: int | None = Field(default=None, ge=20, le=250)
    bp_sys: int | None = Field(default=None, ge=50, le=260)
    bp_dia: int | None = Field(default=None, ge=30, le=160)
    spo2: int | None = Field(default=None, ge=50, le=100)
    resp_rate: int | None = Field(default=None, ge=4, le=60)


@r.post("/encounters/{eid}/vitals", status_code=201)
async def add_vitals(eid: str, body: Vitals, request: Request, caller: Caller = Depends(require_role(*CLIN))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    db.exec("INSERT INTO vitals (encounter_id, patient_id, recorded_by, ts, temp_c, pulse, bp_sys, bp_dia, spo2, resp_rate) VALUES (?,?,?,?,?,?,?,?,?,?)",
            eid, e["patient_id"], caller.sub, time.time(), body.temp_c, body.pulse, body.bp_sys, body.bp_dia, body.spo2, body.resp_rate)
    audit(db, caller, "create", "vitals", e["patient_id"])
    return {"ok": True}


@r.get("/patients/{pid}/vitals")
async def latest_vitals(pid: str, request: Request, caller: Caller = Depends(require_role(*CLIN, "agent"))):
    db = request.app.state.db
    audit(db, caller, "read", "vitals", pid)
    return db.one("SELECT temp_c, pulse, bp_sys, bp_dia, spo2, resp_rate, ts FROM vitals WHERE patient_id=? ORDER BY ts DESC LIMIT 1", pid) or {}


@r.get("/patients/{pid}/allergies")
async def allergies(pid: str, request: Request, caller: Caller = Depends(require_role(*CLIN, "pharmacist", "agent"))):
    db = request.app.state.db
    audit(db, caller, "read", "allergies", pid)
    return db.all("SELECT substance, severity FROM allergies WHERE patient_id=?", pid)


class Note(BaseModel):
    text: str = Field(min_length=1, max_length=5000)
    amends: int | None = None


@r.post("/encounters/{eid}/notes", status_code=201)
async def add_note(eid: str, body: Note, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    version = 1
    if body.amends:  # amendments keep history: the old note stays, the new one points to it
        old = db.one("SELECT version FROM notes WHERE id=? AND encounter_id=?", body.amends, eid)
        if not old:
            raise NotFound("note to amend not found")
        version = old["version"] + 1
    nid = db.exec("INSERT INTO notes (encounter_id, author, ts, text, version, supersedes) VALUES (?,?,?,?,?,?)",
                  eid, caller.sub, time.time(), body.text, version, body.amends)
    audit(db, caller, "amend" if body.amends else "create", "note", e["patient_id"])
    return {"note_id": nid, "version": version}


class LabOrder(BaseModel):
    tests: list[str] = Field(min_length=1)


@r.post("/encounters/{eid}/orders", status_code=201)
async def order_lab(eid: str, body: LabOrder, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    bad = [t for t in body.tests if t not in LAB_TESTS]
    if bad:
        from common.errors import ValidationErr
        raise ValidationErr(f"Unknown tests: {bad}")
    oid = f"L-{uuid.uuid4().hex[:6].upper()}"
    with db.tx():
        db.exec("INSERT INTO lab_orders (order_id, encounter_id, patient_id, doctor_id, tests, status, ordered_at) VALUES (?,?,?,?,?,?,?)",
                oid, eid, e["patient_id"], caller.sub, json.dumps(body.tests), "ordered", time.time())
        add_to_outbox(db, "LabOrdered", {"order_id": oid, "tests": body.tests, "patient_id": e["patient_id"], "encounter_id": eid,
                                         "doctor": caller.sub, "ordered_at": time.time()}, e["patient_id"])
    audit(db, caller, "create", "lab_order", e["patient_id"])
    return {"order_id": oid}


class RxItem(BaseModel):
    drug_id: str
    dose_mg: float = Field(gt=0)
    times_per_day: int = Field(ge=1, le=6)
    days: int = Field(ge=1, le=90)


class Rx(BaseModel):
    items: list[RxItem] = Field(min_length=1)


@r.post("/encounters/{eid}/prescriptions", status_code=201)
async def prescribe(eid: str, body: Rx, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    rid = f"RX-{uuid.uuid4().hex[:6].upper()}"
    items = [i.model_dump() for i in body.items]
    with db.tx():
        db.exec("INSERT INTO prescriptions VALUES (?,?,?,?,?,?,?)", rid, eid, e["patient_id"], caller.sub, json.dumps(items), "issued", time.time())
        add_to_outbox(db, "PrescriptionIssued", {"prescription_id": rid, "items": items, "patient_id": e["patient_id"], "encounter_id": eid},
                      e["patient_id"])
    prescriptions_issued.inc()
    audit(db, caller, "create", "prescription", e["patient_id"])
    return {"prescription_id": rid}


@r.get("/prescriptions/{rid}")
async def get_rx(rid: str, request: Request, caller: Caller = Depends(require_role("doctor", "pharmacist", "agent"))):
    db = request.app.state.db
    p = db.one("SELECT * FROM prescriptions WHERE prescription_id=?", rid)
    if not p:
        raise NotFound("prescription not found")
    audit(db, caller, "read", "prescription", p["patient_id"])
    return {**p, "items": json.loads(p["items"])}


@r.post("/encounters/{eid}/close")
async def close(eid: str, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    e = _enc(db, eid, caller)
    if e["status"] == "closed":
        raise Conflict("Encounter already closed", code="INVALID_STATE")
    with db.tx():
        db.exec("UPDATE encounters SET status='closed', closed_at=? WHERE encounter_id=?", time.time(), eid)
        add_to_outbox(db, "EncounterClosed", {"encounter_id": eid, "patient_id": e["patient_id"], "services": ["consultation"],
                                              "department": e["department"]}, e["patient_id"])
    audit(db, caller, "close", "encounter", e["patient_id"])
    return {"encounter_id": eid, "status": "closed"}


class Triage(BaseModel):
    patient_id: str
    urgency: str
    department: str
    reasons: list[str]
    red_flags: list[str] = []


@r.post("/triage-notes", status_code=201)
async def triage_note(body: Triage, request: Request, caller: Caller = Depends(require_role("nurse", "agent"))):
    db = request.app.state.db
    i = db.exec("INSERT INTO triage_notes (patient_id, urgency, department, reasons, red_flags, ai_generated, created_by, ts) VALUES (?,?,?,?,?,?,?,?)",
                body.patient_id, body.urgency, body.department, json.dumps(body.reasons), json.dumps(body.red_flags),
                int(caller.role == "agent"), caller.sub, time.time())
    audit(db, caller, "create", "triage_note", body.patient_id)
    return {"triage_note_id": i, "ai_generated": caller.role == "agent"}


class Draft(BaseModel):
    patient_id: str
    kind: str = Field(pattern="^(encounter|discharge|lab_explanation)$")
    draft: str
    sources: list[str]
    encounter_id: str | None = None
    admission_id: str | None = None


@r.post("/summaries", status_code=201)
async def save_draft(body: Draft, request: Request, caller: Caller = Depends(require_role("doctor", "agent"))):
    """Agents may only save drafts; a doctor approves (L2)."""
    db = request.app.state.db
    sid = f"SUM-{uuid.uuid4().hex[:6].upper()}"
    db.exec("INSERT INTO summaries (summary_id, patient_id, encounter_id, admission_id, kind, draft, sources, status, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", sid, body.patient_id, body.encounter_id, body.admission_id, body.kind, body.draft,
            json.dumps(body.sources), "draft", caller.sub, time.time())
    audit(db, caller, "create", f"summary_draft.{body.kind}", body.patient_id, purpose="ai_draft" if caller.role == "agent" else "care")
    return {"summary_id": sid, "status": "draft"}


class Approve(BaseModel):
    final_text: str | None = None


@r.post("/summaries/{sid}/approve")
async def approve(sid: str, body: Approve, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    s = db.one("SELECT * FROM summaries WHERE summary_id=?", sid)
    if not s:
        raise NotFound("summary not found")
    if caller.role == "service" or caller.role == "agent":
        raise Conflict("Only a doctor can approve", code="AUTH_FORBIDDEN", status=403)
    db.exec("UPDATE summaries SET status='approved', final=?, approved_by=?, approved_at=? WHERE summary_id=?",
            body.final_text or s["draft"], caller.sub, time.time(), sid)
    audit(db, caller, "approve", f"summary.{s['kind']}", s["patient_id"])
    return {"summary_id": sid, "status": "approved"}


@r.get("/patients/{pid}/summary")
async def patient_summary(pid: str, request: Request, caller: Caller = Depends(require_role("patient", "doctor", "nurse", "agent"))):
    """Patients see only approved summaries about themselves."""
    db = request.app.state.db
    check_patient_scope(caller, pid, db)
    audit(db, caller, "read", "summary", pid)
    rows = db.all("SELECT summary_id, kind, final, approved_at FROM summaries WHERE patient_id=? AND status='approved'", pid)
    if caller.role != "patient":
        rows += db.all("SELECT summary_id, kind, draft, status, sources FROM summaries WHERE patient_id=? AND status='draft'", pid)
    return rows


@r.get("/patients/{pid}/record")
async def record(pid: str, request: Request, admission_id: str | None = None, caller: Caller = Depends(require_role("doctor", "agent"))):
    """Everything recorded for a patient (Clinical Documentation Agent uses this; each item has a source id)."""
    db = request.app.state.db
    audit(db, caller, "read", "record", pid, purpose="summary")
    return {"encounters": db.all("SELECT encounter_id, department, complaints, diagnosis, plan, status, opened_at FROM encounters WHERE patient_id=?", pid),
            "vitals": db.all("SELECT id, encounter_id, temp_c, pulse, bp_sys, bp_dia, spo2, ts FROM vitals WHERE patient_id=? ORDER BY ts", pid),
            "lab_orders": db.all("SELECT order_id, tests, status, result_ref, abnormal FROM lab_orders WHERE patient_id=?", pid),
            "prescriptions": [{**p, "items": json.loads(p["items"])} for p in
                              db.all("SELECT prescription_id, items, status FROM prescriptions WHERE patient_id=?", pid)],
            "allergies": db.all("SELECT substance, severity FROM allergies WHERE patient_id=?", pid),
            "admissions": db.all("SELECT * FROM admissions WHERE patient_id=? AND (? IS NULL OR admission_id=?)", pid, admission_id, admission_id)}


# ---- event handlers
async def on_checked_in(evt):
    d = evt["data"]
    db = app.state.db
    if not db.one("SELECT 1 x FROM encounters WHERE appointment_id=?", d["appointment_id"]):
        db.exec("INSERT INTO encounters (encounter_id, patient_id, doctor_id, appointment_id, department, status, opened_at) VALUES (?,?,?,?,?,?,?)",
                f"E-{uuid.uuid4().hex[:6].upper()}", d["patient_id"], d.get("doctor_id"), d["appointment_id"], d.get("department"), "open", time.time())
        log("encounter.opened", patient_ref=patient_ref(d["patient_id"]))


async def on_result(evt):
    d = evt["data"]
    app.state.db.exec("UPDATE lab_orders SET status='resulted', result_ref=?, abnormal=? WHERE order_id=?", d["result_ref"], int(d["abnormal"]), d["order_id"])


async def on_dispensed(evt):
    app.state.db.exec("UPDATE prescriptions SET status='dispensed' WHERE prescription_id=?", evt["data"]["prescription_id"])


async def on_admitted(evt):
    d = evt["data"]
    app.state.db.exec("INSERT OR IGNORE INTO admissions VALUES (?,?,?,?,?)", d["admission_id"], d["patient_id"], d["bed_id"], time.time(), None)


async def on_discharged(evt):
    app.state.db.exec("UPDATE admissions SET discharged_at=? WHERE admission_id=?", time.time(), evt["data"]["admission_id"])


app = create_app("emr", migrations=MIGRATIONS, routers=[r], on_start=seed,
                 handlers={"PatientCheckedIn": on_checked_in, "LabResultReady": on_result, "MedicationDispensed": on_dispensed,
                           "PatientAdmitted": on_admitted, "PatientDischarged": on_discharged})
