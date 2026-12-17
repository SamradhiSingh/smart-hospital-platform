"""Appointment service: search free slots, book (no double booking), reschedule, cancel (waiting list offer),
check-in, consultation start (OPD wait), no-show. Events via the outbox."""
from __future__ import annotations

import sqlite3
import time
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from common import http
from common.auth import Caller, audit, check_patient_scope, require_role
from common.errors import Conflict, NotFound, ValidationErr
from common.events import add_to_outbox
from common.logs import log, patient_ref
from common.service import create_app
from common.telemetry import appointments_booked, appointments_noshow, opd_wait_ms

MIGRATIONS = ["""CREATE TABLE appointments (appointment_id TEXT PRIMARY KEY, patient_id TEXT, doctor_id TEXT, department TEXT,
                 slot_id TEXT, slot_start TEXT, status TEXT, channel TEXT, created_at REAL, checked_in_at REAL, started_at REAL,
                 version INTEGER DEFAULT 1);
                 CREATE UNIQUE INDEX one_booking_per_slot ON appointments(slot_id) WHERE status IN ('booked', 'checked_in');
                 CREATE TABLE waiting_list (id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id TEXT, department TEXT, created_at REAL,
                 status TEXT DEFAULT 'waiting', offered_slot TEXT);"""]

r = APIRouter(prefix="/v1", tags=["appointments"])
BOOKERS = ("patient", "receptionist", "agent")


def _taken(db) -> set[str]:
    return {x["slot_id"] for x in db.all("SELECT slot_id FROM appointments WHERE status IN ('booked','checked_in')")}


@r.get("/appointments/search")
async def search_slots(request: Request, department: str, date: str | None = None, limit: int = 10,
                       caller: Caller = Depends(require_role(*BOOKERS, "doctor", "nurse", "administrator"))):
    slots = await http.call("doctor_staff", "GET", "/v1/slots", params={"department": department, "date": date or "", "limit": 100})
    taken = _taken(request.app.state.db)
    free = [s for s in slots if s["slot_id"] not in taken]
    return {"department": department, "date": date, "slots": free[:min(limit, 50)]}


class Book(BaseModel):
    slot_id: str
    patient_id: str
    channel: str = Field(default="portal", pattern="^(agent|portal|reception)$")


@r.post("/appointments", status_code=201)
async def book(body: Book, request: Request, caller: Caller = Depends(require_role(*BOOKERS))):
    db = request.app.state.db
    check_patient_scope(caller, body.patient_id, db)
    slot = await http.call("doctor_staff", "GET", f"/v1/slots/{body.slot_id}")
    if slot["status"] == "blocked":
        raise Conflict("Slot is not available", code="SLOT_UNAVAILABLE")
    aid = f"A-{uuid.uuid4().hex[:6].upper()}"
    try:
        with db.tx():
            db.exec("INSERT INTO appointments (appointment_id, patient_id, doctor_id, department, slot_id, slot_start, status, channel, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", aid, body.patient_id, slot["doctor_id"], slot["dept_id"], body.slot_id, slot["start"],
                    "booked", body.channel, time.time())
            add_to_outbox(db, "AppointmentBooked", {"appointment_id": aid, "patient_id": body.patient_id, "doctor_id": slot["doctor_id"],
                                                    "slot": body.slot_id, "start": slot["start"], "department": slot["dept_id"]}, body.patient_id)
    except sqlite3.IntegrityError:
        raise Conflict("This slot has just been booked by someone else", code="DB_CONFLICT")
    appointments_booked.labels(body.channel, slot["dept_id"]).inc()
    audit(db, caller, "create", "appointment", body.patient_id)
    log("appointment.booked", patient_ref=patient_ref(body.patient_id), department=slot["dept_id"], channel=body.channel)
    return {"appointment_id": aid, "slot_id": body.slot_id, "start": slot["start"], "doctor": slot["doctor_name"],
            "department": slot["dept_id"], "status": "booked"}


def _get(db, aid: str, caller: Caller) -> dict:
    a = db.one("SELECT * FROM appointments WHERE appointment_id=?", aid)
    if not a:
        raise NotFound("appointment not found")
    check_patient_scope(caller, a["patient_id"], db)
    return a


@r.get("/appointments")
async def list_appts(request: Request, patient_id: str | None = None, status: str | None = None, limit: int = 50, offset: int = 0,
                     caller: Caller = Depends(require_role(*BOOKERS, "doctor", "nurse", "administrator"))):
    db = request.app.state.db
    if caller.role == "patient":
        patient_id = caller.patient_id
    rows = db.all("SELECT * FROM appointments WHERE (? IS NULL OR patient_id=?) AND (? IS NULL OR status=?) ORDER BY slot_start LIMIT ? OFFSET ?",
                  patient_id, patient_id, status, status, min(limit, 200), offset)
    return {"items": rows, "limit": limit, "offset": offset}


@r.get("/appointments/{aid}")
async def get_appt(aid: str, request: Request, caller: Caller = Depends(require_role(*BOOKERS, "doctor", "nurse", "administrator"))):
    return _get(request.app.state.db, aid, caller)


class Reschedule(BaseModel):
    slot_id: str


@r.put("/appointments/{aid}")
async def reschedule(aid: str, body: Reschedule, request: Request, caller: Caller = Depends(require_role(*BOOKERS))):
    db = request.app.state.db
    a = _get(db, aid, caller)
    if a["status"] != "booked":
        raise Conflict("Only booked appointments can be rescheduled", code="INVALID_STATE")
    slot = await http.call("doctor_staff", "GET", f"/v1/slots/{body.slot_id}")
    try:
        with db.tx():
            db.exec("UPDATE appointments SET slot_id=?, slot_start=?, doctor_id=?, version=version+1 WHERE appointment_id=? AND version=?",
                    body.slot_id, slot["start"], slot["doctor_id"], aid, a["version"])
            add_to_outbox(db, "AppointmentRescheduled", {"appointment_id": aid, "patient_id": a["patient_id"], "doctor_id": slot["doctor_id"],
                                                         "slot": body.slot_id, "old_slot": a["slot_id"], "start": slot["start"]}, a["patient_id"])
    except sqlite3.IntegrityError:
        raise Conflict("That slot is already taken", code="DB_CONFLICT")
    await _offer_waiting_list(db, a)
    return {"appointment_id": aid, "slot_id": body.slot_id, "start": slot["start"], "status": "booked"}


async def _offer_waiting_list(db, a: dict) -> None:
    w = db.one("SELECT * FROM waiting_list WHERE department=? AND status='waiting' ORDER BY created_at LIMIT 1", a["department"])
    if w:
        db.exec("UPDATE waiting_list SET status='offered', offered_slot=? WHERE id=?", a["slot_id"], w["id"])
        log("waiting_list.offered", patient_ref=patient_ref(w["patient_id"]), department=a["department"])


@r.post("/appointments/{aid}/cancel")
async def cancel(aid: str, request: Request, caller: Caller = Depends(require_role(*BOOKERS))):
    db = request.app.state.db
    a = _get(db, aid, caller)
    if a["status"] != "booked":
        raise Conflict("Only booked appointments can be cancelled", code="INVALID_STATE")
    with db.tx():
        db.exec("UPDATE appointments SET status='cancelled', version=version+1 WHERE appointment_id=?", aid)
        add_to_outbox(db, "AppointmentCancelled", {"appointment_id": aid, "patient_id": a["patient_id"], "doctor_id": a["doctor_id"],
                                                   "slot": a["slot_id"]}, a["patient_id"])
    await _offer_waiting_list(db, a)
    return {"appointment_id": aid, "status": "cancelled"}


@r.post("/appointments/{aid}/checkin")
async def checkin(aid: str, request: Request, caller: Caller = Depends(require_role("receptionist", "nurse"))):
    db = request.app.state.db
    a = _get(db, aid, caller)
    if a["status"] != "booked":
        raise Conflict("Only booked appointments can be checked in", code="INVALID_STATE")
    now = time.time()
    with db.tx():
        db.exec("UPDATE appointments SET status='checked_in', checked_in_at=? WHERE appointment_id=?", now, aid)
        add_to_outbox(db, "PatientCheckedIn", {"appointment_id": aid, "patient_id": a["patient_id"], "doctor_id": a["doctor_id"],
                                               "department": a["department"], "time": now}, a["patient_id"])
    return {"appointment_id": aid, "status": "checked_in", "checked_in_at": now}


@r.post("/appointments/{aid}/start")
async def start_consultation(aid: str, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    a = _get(db, aid, caller)
    if not a["checked_in_at"]:
        raise Conflict("Patient has not checked in", code="INVALID_STATE")
    now = time.time()
    db.exec("UPDATE appointments SET started_at=?, status='in_consultation' WHERE appointment_id=?", now, aid)
    opd_wait_ms.labels(a["department"]).observe((now - a["checked_in_at"]) * 1000)
    return {"appointment_id": aid, "wait_minutes": round((now - a["checked_in_at"]) / 60, 1)}


@r.post("/appointments/{aid}/noshow")
async def noshow(aid: str, request: Request, caller: Caller = Depends(require_role("receptionist"))):
    db = request.app.state.db
    a = _get(db, aid, caller)
    db.exec("UPDATE appointments SET status='no_show' WHERE appointment_id=?", aid)
    appointments_noshow.labels(a["department"]).inc()
    return {"appointment_id": aid, "status": "no_show"}


class Wait(BaseModel):
    patient_id: str
    department: str


@r.post("/waiting-list", status_code=201)
async def join_waiting_list(body: Wait, request: Request, caller: Caller = Depends(require_role(*BOOKERS))):
    db = request.app.state.db
    check_patient_scope(caller, body.patient_id, db)
    i = db.exec("INSERT INTO waiting_list (patient_id, department, created_at) VALUES (?,?,?)", body.patient_id, body.department, time.time())
    return {"id": i, "status": "waiting"}


@r.get("/appointments-stats")
async def stats(request: Request, caller: Caller = Depends(require_role("administrator", "agent"))):
    """Aggregates only (Operations Agent): no patient data."""
    db = request.app.state.db
    by = db.all("SELECT department, status, COUNT(*) n FROM appointments GROUP BY department, status")
    waits = db.all("SELECT department, AVG(started_at - checked_in_at)/60.0 avg_wait_min, COUNT(*) n FROM appointments "
                   "WHERE started_at IS NOT NULL GROUP BY department")
    waiting = db.all("SELECT department, COUNT(*) n FROM appointments WHERE status='checked_in' GROUP BY department")
    return {"by_status": by, "avg_wait": waits, "currently_waiting": waiting,
            "source": "appointment-service GET /v1/appointments-stats"}


app = create_app("appointment", migrations=MIGRATIONS, routers=[r])
