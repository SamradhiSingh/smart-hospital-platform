"""Patient service: registration with duplicate check and consent, contact details (scope + audit), search."""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from common.auth import Caller, audit, check_patient_scope, require_role
from common.errors import Conflict, NotFound
from common.events import add_to_outbox
from common.logs import log, patient_ref
from common.service import create_app
from data.synthetic import PATIENTS

MIGRATIONS = ["""CREATE TABLE patients (patient_id TEXT PRIMARY KEY, first_name TEXT, last_name TEXT, dob TEXT, phone TEXT,
                 email TEXT, address TEXT, insurance_id TEXT, preferred_channel TEXT DEFAULT 'sms', language TEXT DEFAULT 'en',
                 created_at REAL, UNIQUE(first_name, last_name, dob, phone));
                 CREATE TABLE consents (patient_id TEXT, kind TEXT, granted INTEGER, ts REAL);
                 CREATE TABLE contact_history (patient_id TEXT, changed_by TEXT, ts REAL, fields TEXT);"""]


async def seed(db):
    if db.one("SELECT COUNT(*) n FROM patients")["n"]:
        return
    for pid, fn, ln, dob, ph, _ in PATIENTS:
        db.exec("INSERT INTO patients (patient_id, first_name, last_name, dob, phone, email, insurance_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                pid, fn, ln, dob, ph, f"{fn.lower()}@example.test", f"INS-{pid[-4:]}", time.time())
        db.exec("INSERT INTO consents VALUES (?,?,?,?)", pid, "treatment_and_data", 1, time.time())


r = APIRouter(prefix="/v1/patients", tags=["patients"])


class NewPatient(BaseModel):
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    dob: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    phone: str = Field(pattern=r"^\+?\d{8,15}$")
    email: str | None = None
    address: str | None = None
    insurance_id: str | None = None
    consent: bool = Field(description="Consent to treatment and data processing")


class ContactUpdate(BaseModel):
    phone: str | None = Field(default=None, pattern=r"^\+?\d{8,15}$")
    email: str | None = None
    address: str | None = None
    preferred_channel: str | None = Field(default=None, pattern="^(sms|email)$")


@r.post("", status_code=201)
async def register(body: NewPatient, request: Request, caller: Caller = Depends(require_role("receptionist", "administrator"))):
    db = request.app.state.db
    if not body.consent:
        from common.errors import ValidationErr
        raise ValidationErr("Consent is required to register")
    if db.one("SELECT patient_id FROM patients WHERE lower(first_name)=lower(?) AND lower(last_name)=lower(?) AND dob=? AND phone=?",
              body.first_name, body.last_name, body.dob, body.phone):
        raise Conflict("A patient with the same name, date of birth and phone already exists", code="DUPLICATE_PATIENT")
    n = db.one("SELECT COUNT(*) n FROM patients")["n"]
    pid = f"P-{1001 + n}"
    with db.tx():
        db.exec("INSERT INTO patients (patient_id, first_name, last_name, dob, phone, email, address, insurance_id, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)", pid, body.first_name, body.last_name, body.dob, body.phone, body.email,
                body.address, body.insurance_id, time.time())
        db.exec("INSERT INTO consents VALUES (?,?,?,?)", pid, "treatment_and_data", 1, time.time())
        add_to_outbox(db, "PatientRegistered", {"patient_id": pid}, pid)
    audit(db, caller, "create", "patient", pid, purpose="registration")
    log("patient.registered", patient_ref=patient_ref(pid))
    return {"patient_id": pid}


def _masked(p: dict, caller: Caller) -> dict:
    out = dict(p)
    if caller.role not in ("patient", "receptionist", "administrator", "service"):  # need-to-know: mask contact for clinical roles
        out["phone"] = "******" + (p["phone"] or "")[-2:]
        out["email"] = None
        out["address"] = None
        out["insurance_id"] = None if caller.role != "billing_officer" else p["insurance_id"]
    return out


@r.get("/{pid}")
async def get_patient(pid: str, request: Request, caller: Caller = Depends(require_role(
        "patient", "receptionist", "doctor", "nurse", "lab_technician", "pharmacist", "billing_officer", "administrator", "agent"))):
    db = request.app.state.db
    check_patient_scope(caller, pid, db)
    p = db.one("SELECT * FROM patients WHERE patient_id=?", pid)
    if not p:
        raise NotFound("patient not found")
    audit(db, caller, "read", "patient", pid)
    return _masked(p, caller)


@r.put("/{pid}")
async def update_contact(pid: str, body: ContactUpdate, request: Request,
                         caller: Caller = Depends(require_role("patient", "receptionist", "administrator"))):
    db = request.app.state.db
    check_patient_scope(caller, pid, db)
    if not db.one("SELECT 1 x FROM patients WHERE patient_id=?", pid):
        raise NotFound("patient not found")
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    for k, v in fields.items():
        db.exec(f"UPDATE patients SET {k}=? WHERE patient_id=?", v, pid)  # k comes from the fixed model fields
    db.exec("INSERT INTO contact_history VALUES (?,?,?,?)", pid, caller.sub, time.time(), ",".join(fields))
    audit(db, caller, "update", "patient.contact", pid)
    return {"ok": True, "changed": list(fields)}


@r.get("/{pid}/contact")
async def contact(pid: str, request: Request, caller: Caller = Depends(require_role("receptionist", "administrator"))):
    """Internal: used by Notification (service role) and receptionists."""
    db = request.app.state.db
    p = db.one("SELECT patient_id, phone, email, preferred_channel, language FROM patients WHERE patient_id=?", pid)
    if not p:
        raise NotFound("patient not found")
    audit(db, caller, "read", "patient.contact", pid, purpose="notification")
    return p


@r.get("")
async def search(request: Request, q: str = "", limit: int = 20, offset: int = 0,
                 caller: Caller = Depends(require_role("receptionist", "doctor", "nurse", "administrator"))):
    db = request.app.state.db
    rows = db.all("SELECT patient_id, first_name, last_name, dob FROM patients WHERE first_name LIKE ? OR last_name LIKE ? "
                  "OR patient_id LIKE ? ORDER BY patient_id LIMIT ? OFFSET ?", f"%{q}%", f"%{q}%", f"%{q}%", min(limit, 100), offset)
    audit(db, caller, "search", "patient")
    return {"items": rows, "limit": limit, "offset": offset}


app = create_app("patient", migrations=MIGRATIONS, routers=[r], on_start=seed)
