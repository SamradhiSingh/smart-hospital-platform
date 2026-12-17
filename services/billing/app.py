"""Billing and Insurance: charges collected from events, itemised invoices (totals reconcile, PDF stored),
payments, claim pre-check against rules and a mock insurer."""
from __future__ import annotations

import json
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from common import http
from common.auth import Caller, audit, check_patient_scope, require_role
from common.config import data_dir
from common.errors import NotFound, ValidationErr
from common.events import add_to_outbox
from common.logs import log, patient_ref
from common.service import create_app
from common.telemetry import invoices_generated
from data.synthetic import LAB_TESTS, TARIFF

MIGRATIONS = ["""
CREATE TABLE charges (charge_id TEXT PRIMARY KEY, patient_id TEXT, source_event TEXT UNIQUE, kind TEXT, code TEXT, description TEXT,
  qty REAL, unit_price REAL, amount REAL, ref TEXT, status TEXT DEFAULT 'unbilled', invoice_id TEXT, ts REAL);
CREATE TABLE invoices (invoice_id TEXT PRIMARY KEY, patient_id TEXT, type TEXT, subtotal REAL, tax REAL, total REAL, paid REAL DEFAULT 0,
  status TEXT, pdf_path TEXT, created_at REAL);
CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT, invoice_id TEXT, amount REAL, method TEXT, ts REAL);
CREATE TABLE claims (claim_id TEXT PRIMARY KEY, invoice_id TEXT, status TEXT, findings TEXT, submitted_by TEXT, ts REAL);
"""]
CLAIM_RULES = {  # required documents per invoice type (synthetic claim rules; also in the RAG knowledge base)
    "opd": ["invoice", "prescription", "insurance_card"],
    "ipd": ["invoice", "discharge_summary", "insurance_card", "id_proof", "admission_note"],
}

r = APIRouter(prefix="/v1", tags=["billing"])


def _charge(db, evt, patient_id, kind, code, desc, qty, price, ref):
    db.exec("INSERT OR IGNORE INTO charges (charge_id, patient_id, source_event, kind, code, description, qty, unit_price, amount, ref, ts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", f"CH-{uuid.uuid4().hex[:6].upper()}", patient_id, f"{evt['event_id']}:{code}", kind, code, desc,
            qty, price, round(qty * price, 2), ref, time.time())


async def on_encounter_closed(evt):
    d = evt["data"]
    _charge(app.state.db, evt, d["patient_id"], "consultation", "OPD-CONS", f"Consultation ({d.get('department', '')})", 1, TARIFF["consultation"], d["encounter_id"])


async def on_lab(evt):
    d = evt["data"]
    for t in d.get("tests", []):
        _charge(app.state.db, evt, d["patient_id"], "lab", f"LAB-{t.upper()}", f"Lab test: {t}", 1, LAB_TESTS[t][6], d["order_id"])


async def on_dispensed(evt):
    d = evt["data"]
    for it in d["items"]:
        _charge(app.state.db, evt, d["patient_id"], "medicine", f"MED-{it['drug_id']}", f"Medicine {it['drug_id']}", it["qty"], it["unit_price"], d["prescription_id"])


async def on_admitted(evt):
    d = evt["data"]
    _charge(app.state.db, evt, d["patient_id"], "admission", "IPD-ADM", "Admission fee", 1, TARIFF["admission_fee"], d["admission_id"])


async def on_discharged(evt):
    d = evt["data"]
    if d.get("cancelled"):  # saga compensation: a cancelled admission voids its unbilled charges
        app.state.db.exec("UPDATE charges SET status='void' WHERE ref=? AND status='unbilled'", d["admission_id"])
        return
    days = max(int(d.get("days", 1)), 1)
    rate = TARIFF["icu_day"] if d.get("ward") == "W-ICU" else TARIFF["bed_day"]
    _charge(app.state.db, evt, d["patient_id"], "bed", "IPD-BED", f"Bed charges ({d.get('ward', '')})", days, rate, d["admission_id"])


class NewInvoice(BaseModel):
    patient_id: str
    type: str = Field(default="opd", pattern="^(opd|ipd)$")


def _pdf(lines: list[str]) -> bytes:
    """Tiny valid one-page PDF (no extra dependency). On Azure the file is stored in Blob Storage."""
    text = "BT /F1 11 Tf 50 790 Td 14 TL " + " ".join(f"({l.replace('(', '[').replace(')', ']')}) '" for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(text)} >>\nstream\n{text}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    return out + f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF".encode()


@r.post("/invoices", status_code=201)
async def generate(body: NewInvoice, request: Request, caller: Caller = Depends(require_role("billing_officer"))):
    db = request.app.state.db
    lines = db.all("SELECT * FROM charges WHERE patient_id=? AND status='unbilled' ORDER BY ts", body.patient_id)
    if not lines:
        raise ValidationErr("No unbilled charges for this patient")
    iid = f"INV-{uuid.uuid4().hex[:6].upper()}"
    subtotal = round(sum(l["amount"] for l in lines), 2)
    tax = 0.0  # healthcare services: no GST in this synthetic tariff
    total = round(subtotal + tax, 2)
    pdf_path = data_dir() / "invoices" / f"{iid}.pdf"
    pdf_path.parent.mkdir(exist_ok=True)
    pdf_path.write_bytes(_pdf([f"CityCare Hospital - Invoice {iid}", f"Patient ref {patient_ref(body.patient_id)}", ""] +
                              [f"{l['code']}  {l['description']}  x{l['qty']:g}  {l['amount']:.2f}" for l in lines] + ["", f"TOTAL  {total:.2f} INR"]))
    with db.tx():
        db.exec("INSERT INTO invoices (invoice_id, patient_id, type, subtotal, tax, total, status, pdf_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                iid, body.patient_id, body.type, subtotal, tax, total, "issued", str(pdf_path), time.time())
        db.exec(f"UPDATE charges SET status='billed', invoice_id=? WHERE charge_id IN ({','.join('?' * len(lines))})", iid, *[l["charge_id"] for l in lines])
        add_to_outbox(db, "InvoiceGenerated", {"invoice_id": iid, "amount": total, "patient_id": body.patient_id}, body.patient_id)
    invoices_generated.labels(body.type).inc()
    audit(db, caller, "create", "invoice", body.patient_id)
    return await _invoice(db, iid)


async def _invoice(db, iid):
    inv = db.one("SELECT * FROM invoices WHERE invoice_id=?", iid)
    if not inv:
        raise NotFound("invoice not found")
    lines = db.all("SELECT code, description, kind, qty, unit_price, amount, ref FROM charges WHERE invoice_id=? ORDER BY ts", iid)
    inv["lines"] = lines
    inv["reconciles"] = abs(sum(l["amount"] for l in lines) - inv["subtotal"]) < 0.01 and abs(inv["subtotal"] + inv["tax"] - inv["total"]) < 0.01
    inv.pop("pdf_path", None)
    return inv


@r.get("/invoices/{iid}")
async def get_invoice(iid: str, request: Request, caller: Caller = Depends(require_role("billing_officer", "patient", "administrator", "agent"))):
    db = request.app.state.db
    inv = await _invoice(db, iid)
    check_patient_scope(caller, inv["patient_id"], db)
    audit(db, caller, "read", "invoice", inv["patient_id"])
    return inv


@r.get("/invoices/{iid}/pdf")
async def invoice_pdf(iid: str, request: Request, caller: Caller = Depends(require_role("billing_officer", "patient"))):
    db = request.app.state.db
    inv = db.one("SELECT patient_id, pdf_path FROM invoices WHERE invoice_id=?", iid)
    if not inv:
        raise NotFound("invoice not found")
    check_patient_scope(caller, inv["patient_id"], db)
    from pathlib import Path
    return Response(Path(inv["pdf_path"]).read_bytes(), media_type="application/pdf")


@r.get("/charges")
async def charges(request: Request, patient_id: str, caller: Caller = Depends(require_role("billing_officer", "agent"))):
    return request.app.state.db.all("SELECT code, description, kind, qty, amount, status, invoice_id FROM charges WHERE patient_id=?", patient_id)


class Payment(BaseModel):
    invoice_id: str
    amount: float = Field(gt=0)
    method: str = "card"


@r.post("/payments", status_code=201)
async def pay(body: Payment, request: Request, caller: Caller = Depends(require_role("billing_officer"))):
    db = request.app.state.db
    inv = db.one("SELECT * FROM invoices WHERE invoice_id=?", body.invoice_id)
    if not inv:
        raise NotFound("invoice not found")
    with db.tx():
        db.exec("INSERT INTO payments (invoice_id, amount, method, ts) VALUES (?,?,?,?)", body.invoice_id, body.amount, body.method, time.time())
        paid = inv["paid"] + body.amount
        db.exec("UPDATE invoices SET paid=?, status=? WHERE invoice_id=?", paid, "paid" if paid >= inv["total"] - 0.01 else "part_paid", body.invoice_id)
        add_to_outbox(db, "PaymentReceived", {"invoice_id": body.invoice_id, "amount": body.amount, "patient_id": inv["patient_id"]}, inv["patient_id"])
    return {"invoice_id": body.invoice_id, "paid": paid}


class Precheck(BaseModel):
    invoice_id: str
    documents: list[str] = []


@r.post("/claims/precheck")
async def precheck(body: Precheck, request: Request, caller: Caller = Depends(require_role("billing_officer", "agent"))):
    db = request.app.state.db
    inv = await _invoice(db, body.invoice_id)
    findings = []
    for doc in CLAIM_RULES[inv["type"]]:
        if doc not in body.documents:
            findings.append({"type": "missing_document", "item": doc, "rule": f"claim_rules/{inv['type']}"})
    if any(l["kind"] == "lab" for l in inv["lines"]) and "lab_reports" not in body.documents:
        findings.append({"type": "missing_document", "item": "lab_reports", "rule": "claim_rules/lab"})
    for l in inv["lines"]:
        if not l["code"] or l["amount"] <= 0:
            findings.append({"type": "coding_issue", "item": l["description"], "rule": "claim_rules/coding"})
    if not inv["reconciles"]:
        findings.append({"type": "totals_mismatch", "item": inv["invoice_id"], "rule": "claim_rules/totals"})
    cid = f"CL-{uuid.uuid4().hex[:6].upper()}"
    db.exec("INSERT INTO claims VALUES (?,?,?,?,?,?)", cid, body.invoice_id, "ready" if not findings else "incomplete", json.dumps(findings), caller.sub, time.time())
    return {"claim_id": cid, "invoice_id": body.invoice_id, "ready_to_submit": not findings, "findings": findings,
            "source": "billing-service claim rules"}


@r.post("/claims/{cid}/submit")
async def submit(cid: str, request: Request, caller: Caller = Depends(require_role("billing_officer"))):
    """Mock insurer. Billing officer approves submission (L2) - an agent cannot call this."""
    db = request.app.state.db
    c = db.one("SELECT * FROM claims WHERE claim_id=?", cid)
    if not c:
        raise NotFound("claim not found")
    if c["status"] != "ready":
        raise ValidationErr("Claim has open findings; fix them first")
    db.exec("UPDATE claims SET status='submitted' WHERE claim_id=?", cid)
    return {"claim_id": cid, "insurer_response": {"status": "received", "reference": f"MOCK-{cid[-6:]}"}}


app = create_app("billing", migrations=MIGRATIONS, routers=[r],
                 handlers={"EncounterClosed": on_encounter_closed, "LabResultReady": on_lab, "MedicationDispensed": on_dispensed,
                           "PatientAdmitted": on_admitted, "PatientDischarged": on_discharged})
