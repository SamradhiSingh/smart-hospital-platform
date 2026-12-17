"""Notification service: templates, scheduling (24 h and 2 h reminders), mock SMS/email providers, delivery status,
retries, idempotent sending (dedupe key), and the 'action group' webhook that receives monitoring alerts."""
from __future__ import annotations

import datetime as dt
import json
import random
import time

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from common import http
from common.auth import Caller, check_patient_scope, require_role
from common.config import env
from common.errors import AuthInvalid, NotFound
from common.logs import log, patient_ref
from common.service import create_app
from common.telemetry import notifications_sent

TEMPLATES = {
    "appointment_confirmed": "Your appointment {appointment_id} is confirmed for {start}.",
    "reminder_24h": "Reminder: appointment {appointment_id} tomorrow at {start}.",
    "reminder_2h": "Reminder: appointment {appointment_id} in 2 hours ({start}).",
    "appointment_cancelled": "Appointment {appointment_id} was cancelled.",
    "appointment_rescheduled": "Appointment {appointment_id} moved to {start}.",
    "lab_result_ready": "Lab results for order {order_id} are ready for review.",
    "critical_lab_value": "CRITICAL lab value on order {order_id} ({test}). Please review now.",
    "invoice_ready": "Your invoice {invoice_id} for {amount} INR is ready.",
    "payment_received": "Payment of {amount} INR received for {invoice_id}.",
    "discharge": "You have been discharged. Your bill and discharge instructions will follow.",
    "stock_low": "Stock for {drug_id} is at {level} (below reorder level).",
    "welcome": "Welcome to CityCare. Your patient record is ready.",
    "bill_explanation": "{text}",
    "lab_explanation": "{text}",
}
MIGRATIONS = ["""
CREATE TABLE notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe_key TEXT UNIQUE, recipient_type TEXT, recipient_id TEXT,
  channel TEXT, template TEXT, data TEXT, send_at REAL, status TEXT, attempts INTEGER DEFAULT 0, last_error TEXT, created_at REAL, sent_at REAL);
CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, received_at REAL, status TEXT, alertname TEXT, severity TEXT, summary TEXT, payload TEXT);
"""]


def schedule(db, key, rtype, rid, template, data, send_at=None, channel="sms"):
    """Idempotent: the same dedupe key never creates a second notification."""
    return db.exec("INSERT OR IGNORE INTO notifications (dedupe_key, recipient_type, recipient_id, channel, template, data, send_at, status, created_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", key, rtype, rid, channel, template, json.dumps(data), send_at or time.time(), "scheduled", time.time())


def _ts(start: str) -> float:
    return dt.datetime.fromisoformat(start).timestamp()


async def on_booked(evt):
    d, db, k = evt["data"], app.state.db, evt["event_id"]
    schedule(db, f"{k}:confirm", "patient", d["patient_id"], "appointment_confirmed", d)
    start = _ts(d["start"])
    for tmpl, before in (("reminder_24h", 86400), ("reminder_2h", 7200)):
        if start - before > time.time():
            schedule(db, f"{d['appointment_id']}:{d['slot']}:{tmpl}", "patient", d["patient_id"], tmpl, d, start - before)


async def on_cancelled(evt):
    d, db = evt["data"], app.state.db
    db.exec("UPDATE notifications SET status='cancelled' WHERE dedupe_key LIKE ? AND status='scheduled'", f"{d['appointment_id']}:%")
    schedule(db, f"{evt['event_id']}:cancel", "patient", d["patient_id"], "appointment_cancelled", d)


async def on_rescheduled(evt):
    d, db = evt["data"], app.state.db
    db.exec("UPDATE notifications SET status='cancelled' WHERE dedupe_key LIKE ? AND status='scheduled'", f"{d['appointment_id']}:{d['old_slot']}:%")
    schedule(db, f"{evt['event_id']}:resched", "patient", d["patient_id"], "appointment_rescheduled", d)
    await on_booked({"event_id": evt["event_id"] + ":nb", "data": d})


def simple(template, rtype, key_field, rid_field):
    async def h(evt):
        d = evt["data"]
        schedule(app.state.db, f"{template}:{d[key_field]}", rtype, d.get(rid_field) or "on-duty", template, d)
    return h


r = APIRouter(prefix="/v1", tags=["notifications"])


class NewNotification(BaseModel):
    recipient_type: str
    recipient_id: str
    template: str
    data: dict = {}
    dedupe_key: str
    channel: str = "sms"
    send_at: float | None = None


@r.post("/notifications", status_code=201)
async def create(body: NewNotification, request: Request, caller: Caller = Depends(require_role("agent", "receptionist", "doctor", "billing_officer"))):
    if body.template not in TEMPLATES:
        from common.errors import ValidationErr
        raise ValidationErr("unknown template")
    db = request.app.state.db
    schedule(db, body.dedupe_key, body.recipient_type, body.recipient_id, body.template, body.data, body.send_at, body.channel)
    n = db.one("SELECT id, status FROM notifications WHERE dedupe_key=?", body.dedupe_key)
    if body.template == "critical_lab_value":
        await send_due()  # L3 critical alert: send now, do not wait for the next tick
        n = db.one("SELECT id, status, sent_at FROM notifications WHERE dedupe_key=?", body.dedupe_key)
    return n


@r.get("/notifications/{nid}")
async def get(nid: int, request: Request, caller: Caller = Depends(require_role("patient", "receptionist", "administrator", "agent", "doctor"))):
    db = request.app.state.db
    n = db.one("SELECT id, recipient_type, recipient_id, channel, template, status, attempts, send_at, sent_at FROM notifications WHERE id=?", nid)
    if not n:
        raise NotFound("notification not found")
    if n["recipient_type"] == "patient":
        check_patient_scope(caller, n["recipient_id"], db)
    return n


@r.get("/notifications")
async def list_n(request: Request, recipient_id: str | None = None, limit: int = 50,
                 caller: Caller = Depends(require_role("patient", "receptionist", "administrator", "agent", "doctor"))):
    if caller.role == "patient":
        recipient_id = caller.patient_id
    return request.app.state.db.all("SELECT id, recipient_type, recipient_id, channel, template, status, attempts, send_at, sent_at FROM notifications "
                                    "WHERE (? IS NULL OR recipient_id=?) ORDER BY id DESC LIMIT ?", recipient_id, recipient_id, min(limit, 200))


@r.post("/alerts/webhook")
async def alert_webhook(request: Request, token: str = ""):
    """Action group (mock Teams/email): Alertmanager posts firing alerts here."""
    if token != env("ALERT_WEBHOOK_TOKEN", "dev-alert-token"):
        raise AuthInvalid("bad webhook token")
    body = await request.json()
    db = request.app.state.db
    for a in body.get("alerts", []):
        db.exec("INSERT INTO alerts (received_at, status, alertname, severity, summary, payload) VALUES (?,?,?,?,?,?)", time.time(), a.get("status"),
                a.get("labels", {}).get("alertname"), a.get("labels", {}).get("severity"), a.get("annotations", {}).get("summary"), json.dumps(a)[:4000])
        log("alert.received", alertname=a.get("labels", {}).get("alertname"), status=a.get("status"), severity=a.get("labels", {}).get("severity"))
    return {"ok": True}


@r.get("/alerts")
async def alerts(request: Request, caller: Caller = Depends(require_role("sre", "administrator"))):
    return request.app.state.db.all("SELECT received_at, status, alertname, severity, summary FROM alerts ORDER BY id DESC LIMIT 100")


async def deliver(n: dict) -> None:
    """Mock SMS/email provider. MOCK_PROVIDER_FAIL_RATE (0-1) simulates provider failures for the drill."""
    if random.random() < float(env("MOCK_PROVIDER_FAIL_RATE", "0")):
        raise RuntimeError("mock provider unavailable")
    if n["recipient_type"] == "patient":  # look up the channel; contact details never leave the patient service except to send
        try:
            c = await http.call("patient", "GET", f"/v1/patients/{n['recipient_id']}/contact")
            n["channel"] = c.get("preferred_channel") or n["channel"]
        except Exception:
            pass


async def send_due():
    db = app.state.db
    for n in db.all("SELECT * FROM notifications WHERE status IN ('scheduled','retry') AND send_at<=? ORDER BY id LIMIT 20", time.time()):
        try:
            await deliver(n)
            db.exec("UPDATE notifications SET status='delivered', sent_at=?, attempts=attempts+1, channel=? WHERE id=? AND status IN ('scheduled','retry')",
                    time.time(), n["channel"], n["id"])
            notifications_sent.labels(n["channel"], "delivered").inc()
            log("notification.sent", template=n["template"], channel=n["channel"],
                patient_ref=patient_ref(n["recipient_id"]) if n["recipient_type"] == "patient" else None)
        except Exception as e:
            attempts = n["attempts"] + 1
            status = "failed" if attempts >= 3 else "retry"
            db.exec("UPDATE notifications SET status=?, attempts=?, last_error=?, send_at=? WHERE id=?", status, attempts, type(e).__name__,
                    time.time() + 2 ** attempts, n["id"])
            notifications_sent.labels(n["channel"], status).inc()
            if status == "failed":
                db.exec("INSERT INTO failed_work (kind, ref, error_code, detail, created_at) VALUES (?,?,?,?,?)", "failed_notification", str(n["id"]),
                        "DEP_UNAVAILABLE", type(e).__name__, time.time())


app = create_app("notification", migrations=MIGRATIONS, routers=[r], periodic=send_due, handlers={
    "AppointmentBooked": on_booked, "AppointmentCancelled": on_cancelled, "AppointmentRescheduled": on_rescheduled,
    "PatientRegistered": simple("welcome", "patient", "patient_id", "patient_id"),
    "LabResultReady": simple("lab_result_ready", "doctor", "order_id", "doctor"),
    "CriticalLabValueDetected": simple("critical_lab_value", "doctor", "alert_id", "doctor"),
    "InvoiceGenerated": simple("invoice_ready", "patient", "invoice_id", "patient_id"),
    "PaymentReceived": simple("payment_received", "patient", "invoice_id", "patient_id"),
    "PatientDischarged": simple("discharge", "patient", "admission_id", "patient_id"),
    "StockBelowReorderLevel": simple("stock_low", "role", "drug_id", "pharmacist"),
})
