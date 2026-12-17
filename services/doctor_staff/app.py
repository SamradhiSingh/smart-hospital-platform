"""Doctor and Staff service: departments, doctors, weekly availability and slots (create, block, query)."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from common.auth import Caller, require_role
from common.errors import NotFound
from common.service import create_app
from data.synthetic import DEPARTMENTS, DOCTORS

MIGRATIONS = ["""CREATE TABLE departments (dept_id TEXT PRIMARY KEY, name TEXT);
                 CREATE TABLE doctors (doctor_id TEXT PRIMARY KEY, name TEXT, dept_id TEXT REFERENCES departments(dept_id));
                 CREATE TABLE slots (slot_id TEXT PRIMARY KEY, doctor_id TEXT, dept_id TEXT, start TEXT, status TEXT DEFAULT 'free',
                    UNIQUE(doctor_id, start));"""]


def _gen_slots(db, days: int = 7):
    today = dt.date.today()
    for d in range(days):
        day = today + dt.timedelta(days=d)
        for doc_id, _, dept in DOCTORS:
            for h in (9, 10, 11, 12):
                for m in (0, 30):
                    start = f"{day.isoformat()}T{h:02d}:{m:02d}"
                    db.exec("INSERT OR IGNORE INTO slots (slot_id, doctor_id, dept_id, start) VALUES (?,?,?,?)",
                            f"S-{doc_id[2:]}-{day.strftime('%m%d')}-{h:02d}{m:02d}", doc_id, dept, start)


async def seed(db):
    if not db.one("SELECT COUNT(*) n FROM departments")["n"]:
        for d, n in DEPARTMENTS:
            db.exec("INSERT INTO departments VALUES (?,?)", d, n)
        for i, n, d in DOCTORS:
            db.exec("INSERT INTO doctors VALUES (?,?,?)", i, n, d)
    _gen_slots(db)


r = APIRouter(prefix="/v1", tags=["doctors"])
ANY = ("patient", "receptionist", "doctor", "nurse", "administrator", "agent")


@r.get("/departments")
async def departments(request: Request, caller: Caller = Depends(require_role(*ANY))):
    return request.app.state.db.all("SELECT * FROM departments")


@r.get("/doctors")
async def doctors(request: Request, department: str | None = None, caller: Caller = Depends(require_role(*ANY))):
    db = request.app.state.db
    if department:
        return db.all("SELECT * FROM doctors WHERE dept_id=?", department)
    return db.all("SELECT * FROM doctors")


@r.get("/doctors/{doctor_id}/slots")
async def doctor_slots(doctor_id: str, request: Request, date: str | None = None, caller: Caller = Depends(require_role(*ANY))):
    db = request.app.state.db
    return db.all("SELECT * FROM slots WHERE doctor_id=? AND start LIKE ? ORDER BY start", doctor_id, f"{date or ''}%")


@r.get("/slots")
async def slots(request: Request, department: str | None = None, date: str | None = None, status: str = "free",
                limit: int = 50, caller: Caller = Depends(require_role(*ANY))):
    db = request.app.state.db
    return db.all("SELECT s.*, d.name doctor_name FROM slots s JOIN doctors d USING(doctor_id) WHERE (? IS NULL OR s.dept_id=?) "
                  "AND s.start LIKE ? AND s.status=? ORDER BY s.start LIMIT ?", department, department, f"{date or ''}%", status, min(limit, 200))


@r.get("/slots/{slot_id}")
async def slot(slot_id: str, request: Request, caller: Caller = Depends(require_role(*ANY))):
    s = request.app.state.db.one("SELECT s.*, d.name doctor_name FROM slots s JOIN doctors d USING(doctor_id) WHERE slot_id=?", slot_id)
    if not s:
        raise NotFound("slot not found")
    return s


class NewSlot(BaseModel):
    doctor_id: str
    start: str


@r.post("/slots", status_code=201)
async def create_slot(body: NewSlot, request: Request, caller: Caller = Depends(require_role("administrator"))):
    db = request.app.state.db
    doc = db.one("SELECT * FROM doctors WHERE doctor_id=?", body.doctor_id)
    if not doc:
        raise NotFound("doctor not found")
    sid = f"S-{body.doctor_id[2:]}-{body.start.replace('-', '').replace(':', '').replace('T', '-')[4:]}"
    db.exec("INSERT OR IGNORE INTO slots (slot_id, doctor_id, dept_id, start) VALUES (?,?,?,?)", sid, body.doctor_id, doc["dept_id"], body.start)
    return {"slot_id": sid}


@r.put("/slots/{slot_id}/block")
async def block(slot_id: str, request: Request, caller: Caller = Depends(require_role("administrator"))):
    request.app.state.db.exec("UPDATE slots SET status='blocked' WHERE slot_id=?", slot_id)
    return {"ok": True}


async def on_booked(evt):
    app.state.db.exec("UPDATE slots SET status='booked' WHERE slot_id=?", evt["data"]["slot"])


async def on_released(evt):
    old = evt["data"].get("old_slot") or evt["data"]["slot"]
    app.state.db.exec("UPDATE slots SET status='free' WHERE slot_id=? AND status='booked'", old)
    if evt["event_type"] == "AppointmentRescheduled":
        app.state.db.exec("UPDATE slots SET status='booked' WHERE slot_id=?", evt["data"]["slot"])


app = create_app("doctor_staff", migrations=MIGRATIONS, routers=[r], on_start=seed,
                 handlers={"AppointmentBooked": on_booked, "AppointmentCancelled": on_released, "AppointmentRescheduled": on_released})
