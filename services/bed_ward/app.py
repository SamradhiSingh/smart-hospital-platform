"""Bed and Ward: wards, beds (one patient per bed), admission, transfer, discharge, cancellation (saga compensation),
occupancy gauge per ward."""
from __future__ import annotations

import math
import sqlite3
import time
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from common.auth import Caller, audit, require_role
from common.errors import Conflict, NotFound
from common.events import add_to_outbox
from common.service import create_app
from common.telemetry import beds_occupancy_ratio
from data.synthetic import WARDS

MIGRATIONS = ["""
CREATE TABLE wards (ward_id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE beds (bed_id TEXT PRIMARY KEY, ward_id TEXT, status TEXT DEFAULT 'available', patient_id TEXT UNIQUE);
CREATE TABLE admissions (admission_id TEXT PRIMARY KEY, patient_id TEXT, bed_id TEXT, ward_id TEXT, status TEXT, admitted_at REAL, discharged_at REAL);
CREATE UNIQUE INDEX one_active_admission_per_bed ON admissions(bed_id) WHERE status='admitted';
"""]


async def seed(db):
    if not db.one("SELECT COUNT(*) n FROM wards")["n"]:
        for w, n, beds in WARDS:
            db.exec("INSERT INTO wards VALUES (?,?)", w, n)
            for i in range(1, beds + 1):
                db.exec("INSERT INTO beds (bed_id, ward_id) VALUES (?,?)", f"{w[2:]}-{i:02d}", w)
    _gauge(db)


def _gauge(db):
    rows = db.all("SELECT ward_id, COUNT(*) total, SUM(status='occupied') occ FROM beds GROUP BY ward_id")
    for x in rows:
        beds_occupancy_ratio.labels(x["ward_id"]).set((x["occ"] or 0) / x["total"])
    return rows


r = APIRouter(prefix="/v1", tags=["beds"])


class Admit(BaseModel):
    patient_id: str
    ward_id: str = "W-GEN"


@r.post("/admissions", status_code=201)
async def admit(body: Admit, request: Request, caller: Caller = Depends(require_role("nurse", "doctor"))):
    db = request.app.state.db
    bed = db.one("SELECT bed_id FROM beds WHERE ward_id=? AND status='available' ORDER BY bed_id LIMIT 1", body.ward_id)
    if not bed:
        raise Conflict("No free bed in this ward", code="NO_BED")
    aid = f"AD-{uuid.uuid4().hex[:6].upper()}"
    try:
        with db.tx():
            db.exec("UPDATE beds SET status='occupied', patient_id=? WHERE bed_id=? AND status='available'", body.patient_id, bed["bed_id"])
            db.exec("INSERT INTO admissions VALUES (?,?,?,?,?,?,?)", aid, body.patient_id, bed["bed_id"], body.ward_id, "admitted", time.time(), None)
            add_to_outbox(db, "PatientAdmitted", {"admission_id": aid, "bed_id": bed["bed_id"], "ward": body.ward_id, "patient_id": body.patient_id}, body.patient_id)
    except sqlite3.IntegrityError:
        raise Conflict("Patient already has a bed, or the bed was just taken", code="DB_CONFLICT")
    _gauge(db)
    audit(db, caller, "admit", "admission", body.patient_id)
    return {"admission_id": aid, "bed_id": bed["bed_id"], "ward_id": body.ward_id}


def _adm(db, aid):
    a = db.one("SELECT * FROM admissions WHERE admission_id=?", aid)
    if not a:
        raise NotFound("admission not found")
    if a["status"] != "admitted":
        raise Conflict("Admission is not active", code="INVALID_STATE")
    return a


class Transfer(BaseModel):
    ward_id: str


@r.post("/admissions/{aid}/transfer")
async def transfer(aid: str, body: Transfer, request: Request, caller: Caller = Depends(require_role("nurse", "doctor"))):
    db = request.app.state.db
    a = _adm(db, aid)
    bed = db.one("SELECT bed_id FROM beds WHERE ward_id=? AND status='available' LIMIT 1", body.ward_id)
    if not bed:
        raise Conflict("No free bed in target ward", code="NO_BED")
    with db.tx():
        db.exec("UPDATE beds SET status='available', patient_id=NULL WHERE bed_id=?", a["bed_id"])
        db.exec("UPDATE beds SET status='occupied', patient_id=? WHERE bed_id=?", a["patient_id"], bed["bed_id"])
        db.exec("UPDATE admissions SET bed_id=?, ward_id=? WHERE admission_id=?", bed["bed_id"], body.ward_id, aid)
    _gauge(db)
    audit(db, caller, "transfer", "admission", a["patient_id"])
    return {"admission_id": aid, "bed_id": bed["bed_id"]}


def _release(db, a, cancelled: bool):
    days = max(math.ceil((time.time() - a["admitted_at"]) / 86400), 1)
    with db.tx():
        db.exec("UPDATE beds SET status='available', patient_id=NULL WHERE bed_id=?", a["bed_id"])
        db.exec("UPDATE admissions SET status=?, discharged_at=? WHERE admission_id=?", "cancelled" if cancelled else "discharged", time.time(), a["admission_id"])
        add_to_outbox(db, "PatientDischarged", {"admission_id": a["admission_id"], "bed_id": a["bed_id"], "ward": a["ward_id"], "days": days,
                                                "patient_id": a["patient_id"], "cancelled": cancelled}, a["patient_id"])
    _gauge(db)
    return days


@r.post("/admissions/{aid}/discharge")
async def discharge(aid: str, request: Request, caller: Caller = Depends(require_role("nurse", "doctor"))):
    db = request.app.state.db
    a = _adm(db, aid)
    days = _release(db, a, False)
    audit(db, caller, "discharge", "admission", a["patient_id"])
    return {"admission_id": aid, "status": "discharged", "days": days}


@r.post("/admissions/{aid}/cancel")
async def cancel(aid: str, request: Request, caller: Caller = Depends(require_role("nurse", "doctor"))):
    db = request.app.state.db
    a = _adm(db, aid)
    _release(db, a, True)
    audit(db, caller, "cancel", "admission", a["patient_id"])
    return {"admission_id": aid, "status": "cancelled"}


class BedStatus(BaseModel):
    status: str = Field(pattern="^(available|cleaning|maintenance)$")


@r.put("/beds/{bed_id}")
async def set_bed(bed_id: str, body: BedStatus, request: Request, caller: Caller = Depends(require_role("nurse", "administrator"))):
    db = request.app.state.db
    b = db.one("SELECT * FROM beds WHERE bed_id=?", bed_id)
    if not b:
        raise NotFound("bed not found")
    if b["status"] == "occupied":
        raise Conflict("Bed is occupied", code="INVALID_STATE")
    db.exec("UPDATE beds SET status=? WHERE bed_id=?", body.status, bed_id)
    _gauge(db)
    return {"bed_id": bed_id, "status": body.status}


@r.get("/beds")
async def beds(request: Request, ward_id: str | None = None, caller: Caller = Depends(require_role("nurse", "doctor", "receptionist", "administrator"))):
    return request.app.state.db.all("SELECT bed_id, ward_id, status FROM beds WHERE (? IS NULL OR ward_id=?)", ward_id, ward_id)


@r.get("/occupancy")
async def occupancy(request: Request, caller: Caller = Depends(require_role("nurse", "doctor", "administrator", "agent", "receptionist"))):
    rows = _gauge(request.app.state.db)
    return {"wards": [{"ward_id": x["ward_id"], "beds": x["total"], "occupied": x["occ"] or 0,
                       "ratio": round((x["occ"] or 0) / x["total"], 2)} for x in rows], "source": "bed-ward-service GET /v1/occupancy"}


app = create_app("bed_ward", migrations=MIGRATIONS, routers=[r], on_start=seed)
