"""Pharmacy and Inventory: verification queue (from PrescriptionIssued), safety warnings from the Pharmacy Safety
Agent, pharmacist approve/override with reason, dispensing, stock and reorder alerts."""
from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from common.auth import Caller, audit, require_role
from common.errors import Conflict, NotFound, ValidationErr
from common.events import add_to_outbox
from common.logs import log, patient_ref
from common.service import create_app
from common.telemetry import pharmacy_stock_low
from data.synthetic import DRUGS

MIGRATIONS = ["""
CREATE TABLE drugs (drug_id TEXT PRIMARY KEY, name TEXT, category TEXT, stock INTEGER, reorder_level INTEGER, unit_price REAL);
CREATE TABLE queue (prescription_id TEXT PRIMARY KEY, patient_id TEXT, items TEXT, status TEXT, warnings TEXT, decision TEXT,
  reason TEXT, verified_by TEXT, received_at REAL, verified_at REAL, dispensed_at REAL);
CREATE TABLE dispenses (id INTEGER PRIMARY KEY AUTOINCREMENT, prescription_id TEXT, drug_id TEXT, qty INTEGER, by TEXT, ts REAL);
"""]


async def seed(db):
    for d in DRUGS:
        db.exec("INSERT OR IGNORE INTO drugs VALUES (?,?,?,?,?,?)", *d)


r = APIRouter(prefix="/v1", tags=["pharmacy"])


@r.get("/pharmacy/queue")
async def queue(request: Request, caller: Caller = Depends(require_role("pharmacist", "agent"))):
    rows = request.app.state.db.all("SELECT prescription_id, items, status, warnings, received_at FROM queue WHERE status!='dispensed' ORDER BY received_at")
    return [{**x, "items": json.loads(x["items"]), "warnings": json.loads(x["warnings"] or "[]")} for x in rows]


@r.get("/pharmacy/{rid}")
async def get_item(rid: str, request: Request, caller: Caller = Depends(require_role("pharmacist", "agent", "doctor"))):
    q = request.app.state.db.one("SELECT * FROM queue WHERE prescription_id=?", rid)
    if not q:
        raise NotFound("prescription not in pharmacy queue")
    return {**q, "items": json.loads(q["items"]), "warnings": json.loads(q["warnings"] or "[]")}


class Warnings(BaseModel):
    warnings: list[dict]


@r.post("/pharmacy/{rid}/warnings")
async def add_warnings(rid: str, body: Warnings, request: Request, caller: Caller = Depends(require_role("agent"))):
    db = request.app.state.db
    if not db.one("SELECT 1 x FROM queue WHERE prescription_id=?", rid):
        raise NotFound("prescription not in queue")
    db.exec("UPDATE queue SET warnings=?, status=? WHERE prescription_id=?", json.dumps(body.warnings),
            "needs_review" if body.warnings else "pending_verification", rid)
    return {"ok": True, "warnings": len(body.warnings)}


class Verify(BaseModel):
    decision: str = Field(pattern="^(approve|override|reject)$")
    reason: str = ""


@r.post("/pharmacy/{rid}/verify")
async def verify(rid: str, body: Verify, request: Request, caller: Caller = Depends(require_role("pharmacist"))):
    db = request.app.state.db
    q = db.one("SELECT * FROM queue WHERE prescription_id=?", rid)
    if not q:
        raise NotFound("prescription not in queue")
    warnings = json.loads(q["warnings"] or "[]")
    if warnings and body.decision == "approve":
        raise ValidationErr("There are safety warnings: choose 'override' with a reason, or 'reject'")
    if body.decision in ("override", "reject") and len(body.reason.strip()) < 5:
        raise ValidationErr("A reason is required to override or reject")
    status = "rejected" if body.decision == "reject" else "verified"
    db.exec("UPDATE queue SET status=?, decision=?, reason=?, verified_by=?, verified_at=? WHERE prescription_id=?",
            status, body.decision, body.reason, caller.sub, time.time(), rid)
    audit(db, caller, f"verify.{body.decision}", "prescription", q["patient_id"])
    return {"prescription_id": rid, "status": status, "decision": body.decision}


class Dispense(BaseModel):
    prescription_id: str


@r.post("/dispense")
async def dispense(body: Dispense, request: Request, caller: Caller = Depends(require_role("pharmacist"))):
    db = request.app.state.db
    q = db.one("SELECT * FROM queue WHERE prescription_id=?", body.prescription_id)
    if not q:
        raise NotFound("prescription not in queue")
    if q["status"] != "verified":
        raise Conflict("Prescription must be verified before dispensing", code="INVALID_STATE")
    items, out, low = json.loads(q["items"]), [], []
    with db.tx():
        for it in items:
            d = db.one("SELECT * FROM drugs WHERE drug_id=?", it["drug_id"])
            qty = it["times_per_day"] * it["days"]
            if not d or d["stock"] < qty:
                raise Conflict(f"Not enough stock for {it['drug_id']}", code="OUT_OF_STOCK")
            db.exec("UPDATE drugs SET stock=stock-? WHERE drug_id=?", qty, it["drug_id"])
            db.exec("INSERT INTO dispenses (prescription_id, drug_id, qty, by, ts) VALUES (?,?,?,?,?)", body.prescription_id, it["drug_id"], qty, caller.sub, time.time())
            out.append({"drug_id": it["drug_id"], "qty": qty, "unit_price": d["unit_price"]})
            if d["stock"] - qty <= d["reorder_level"]:
                low.append(d)
                add_to_outbox(db, "StockBelowReorderLevel", {"drug_id": d["drug_id"], "level": d["stock"] - qty, "category": d["category"]})
        db.exec("UPDATE queue SET status='dispensed', dispensed_at=? WHERE prescription_id=?", time.time(), body.prescription_id)
        add_to_outbox(db, "MedicationDispensed", {"prescription_id": body.prescription_id, "items": out, "patient_id": q["patient_id"]}, q["patient_id"])
    for d in low:
        pharmacy_stock_low.labels(d["category"]).inc()
    audit(db, caller, "dispense", "prescription", q["patient_id"])
    return {"prescription_id": body.prescription_id, "dispensed": out, "low_stock": [d["drug_id"] for d in low]}


@r.get("/stock")
async def stock(request: Request, caller: Caller = Depends(require_role("pharmacist", "administrator", "agent", "doctor"))):
    rows = request.app.state.db.all("SELECT drug_id, name, category, stock, reorder_level, unit_price FROM drugs ORDER BY drug_id")
    return [{**x, "below_reorder": x["stock"] <= x["reorder_level"]} for x in rows]


async def on_prescription(evt):
    d = evt["data"]
    app.state.db.exec("INSERT OR IGNORE INTO queue (prescription_id, patient_id, items, status, received_at) VALUES (?,?,?,?,?)",
                      d["prescription_id"], d.get("patient_id"), json.dumps(d["items"]), "pending_verification", time.time())
    log("pharmacy.queued", patient_ref=patient_ref(d.get("patient_id")))


app = create_app("pharmacy", migrations=MIGRATIONS, routers=[r], on_start=seed, handlers={"PrescriptionIssued": on_prescription})
