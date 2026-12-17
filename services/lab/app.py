"""Lab service: orders from LabOrdered, results with reference ranges, abnormal/critical flags, critical-value alerts
(sent / acknowledged / late), turnaround metric, release to patient after doctor approval."""
from __future__ import annotations

import json
import time
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from common.auth import Caller, audit, check_patient_scope, require_role
from common.config import env_int
from common.errors import Conflict, NotFound, ValidationErr
from common.events import add_to_outbox
from common.logs import log, patient_ref
from common.service import create_app
from common.telemetry import lab_critical_alerts, lab_turnaround_ms
from data.synthetic import LAB_TESTS

ACK_TARGET_S = env_int("CRITICAL_ACK_TARGET_MIN", 15) * 60
MIGRATIONS = ["""
CREATE TABLE ref_ranges (test TEXT PRIMARY KEY, test_group TEXT, unit TEXT, low REAL, high REAL, crit_low REAL, crit_high REAL, price REAL);
CREATE TABLE orders (order_id TEXT PRIMARY KEY, patient_id TEXT, encounter_id TEXT, doctor TEXT, tests TEXT, status TEXT, ordered_at REAL,
  resulted_at REAL, released INTEGER DEFAULT 0);
CREATE TABLE results (order_id TEXT, test TEXT, value REAL, unit TEXT, flag TEXT, low REAL, high REAL, entered_by TEXT, ts REAL);
CREATE TABLE critical_alerts (alert_id TEXT PRIMARY KEY, order_id TEXT, test TEXT, doctor TEXT, detected_at REAL, sent_at REAL,
  acknowledged_at REAL, status TEXT);
"""]


async def seed(db):
    for t, (g, u, lo, hi, clo, chi, price) in LAB_TESTS.items():
        db.exec("INSERT OR IGNORE INTO ref_ranges VALUES (?,?,?,?,?,?,?,?)", t, g, u, lo, hi, clo, chi, price)


r = APIRouter(prefix="/v1/lab", tags=["lab"])


def flag(value: float, rr: dict) -> str:
    if value <= rr["crit_low"] or value >= rr["crit_high"]:
        return "critical"
    if value < rr["low"] or value > rr["high"]:
        return "abnormal"
    return "normal"


@r.get("/orders")
async def queue(request: Request, status: str = "ordered", caller: Caller = Depends(require_role("lab_technician", "doctor", "agent"))):
    rows = request.app.state.db.all("SELECT order_id, encounter_id, tests, status, ordered_at FROM orders WHERE status=? ORDER BY ordered_at", status)
    return [{**x, "tests": json.loads(x["tests"])} for x in rows]


@r.get("/reference-ranges/{test}")
async def ref_range(test: str, request: Request, caller: Caller = Depends(require_role("lab_technician", "doctor", "nurse", "agent"))):
    rr = request.app.state.db.one("SELECT * FROM ref_ranges WHERE test=?", test)
    if not rr:
        raise NotFound("unknown test")
    return rr


class Results(BaseModel):
    results: dict[str, float]


@r.post("/orders/{oid}/results")
async def enter_results(oid: str, body: Results, request: Request, caller: Caller = Depends(require_role("lab_technician"))):
    db = request.app.state.db
    o = db.one("SELECT * FROM orders WHERE order_id=?", oid)
    if not o:
        raise NotFound("order not found (has LabOrdered arrived?)")
    if o["status"] == "resulted":
        raise Conflict("Results already entered", code="INVALID_STATE")
    flags, criticals, now = {}, [], time.time()
    with db.tx():
        for test, value in body.results.items():
            rr = db.one("SELECT * FROM ref_ranges WHERE test=?", test)
            if not rr:
                raise ValidationErr(f"unknown test {test}")
            f = flag(value, rr)
            flags[test] = f
            db.exec("INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?)", oid, test, value, rr["unit"], f, rr["low"], rr["high"], caller.sub, now)
            if f == "critical":
                aid = f"CA-{uuid.uuid4().hex[:6].upper()}"
                db.exec("INSERT INTO critical_alerts (alert_id, order_id, test, doctor, detected_at, status) VALUES (?,?,?,?,?,?)",
                        aid, oid, test, o["doctor"], now, "detected")
                add_to_outbox(db, "CriticalLabValueDetected", {"order_id": oid, "test": test, "value": value, "alert_id": aid,
                                                               "doctor": o["doctor"], "patient_id": o["patient_id"]}, o["patient_id"])
                criticals.append(aid)
        db.exec("UPDATE orders SET status='resulted', resulted_at=? WHERE order_id=?", now, oid)
        abnormal = any(v != "normal" for v in flags.values())
        add_to_outbox(db, "LabResultReady", {"order_id": oid, "result_ref": f"lab:{oid}", "abnormal": abnormal, "patient_id": o["patient_id"],
                                             "doctor": o["doctor"], "tests": list(body.results)}, o["patient_id"])
    grp = LAB_TESTS[next(iter(body.results))][0]
    lab_turnaround_ms.labels(grp).observe((now - o["ordered_at"]) * 1000)
    audit(db, caller, "create", "lab_result", o["patient_id"])
    log("lab.resulted", patient_ref=patient_ref(o["patient_id"]), abnormal=abnormal, critical=len(criticals))
    return {"order_id": oid, "flags": flags, "critical_alerts": criticals}


@r.get("/results/{oid}")
async def get_results(oid: str, request: Request, caller: Caller = Depends(require_role("doctor", "nurse", "patient", "agent", "lab_technician"))):
    db = request.app.state.db
    o = db.one("SELECT * FROM orders WHERE order_id=?", oid)
    if not o:
        raise NotFound("order not found")
    check_patient_scope(caller, o["patient_id"], db)
    if caller.role == "patient" and not o["released"]:
        raise NotFound("Results are not released yet")
    audit(db, caller, "read", "lab_result", o["patient_id"])
    return {"order_id": oid, "status": o["status"], "released": bool(o["released"]), "patient_id": o["patient_id"],
            "results": db.all("SELECT test, value, unit, flag, low, high FROM results WHERE order_id=?", oid)}


@r.post("/results/{oid}/release")
async def release(oid: str, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    o = db.one("SELECT patient_id FROM orders WHERE order_id=?", oid)
    if not o:
        raise NotFound("order not found")
    db.exec("UPDATE orders SET released=1 WHERE order_id=?", oid)
    audit(db, caller, "release", "lab_result", o["patient_id"])
    return {"order_id": oid, "released": True}


@r.post("/critical/{aid}/delivered")
async def delivered(aid: str, request: Request, caller: Caller = Depends(require_role("agent", "lab_technician"))):
    db = request.app.state.db
    a = db.one("SELECT * FROM critical_alerts WHERE alert_id=?", aid)
    if not a:
        raise NotFound("alert not found")
    if a["status"] == "detected":
        db.exec("UPDATE critical_alerts SET sent_at=?, status='sent' WHERE alert_id=?", time.time(), aid)
        lab_critical_alerts.labels("sent").inc()
    return {"alert_id": aid, "status": "sent", "seconds_after_detection": round(time.time() - a["detected_at"], 1)}


@r.post("/critical/{aid}/ack")
async def acknowledge(aid: str, request: Request, caller: Caller = Depends(require_role("doctor"))):
    db = request.app.state.db
    a = db.one("SELECT * FROM critical_alerts WHERE alert_id=?", aid)
    if not a:
        raise NotFound("alert not found")
    now = time.time()
    late = now - a["detected_at"] > ACK_TARGET_S
    db.exec("UPDATE critical_alerts SET acknowledged_at=?, status=? WHERE alert_id=?", now, "late_ack" if late else "acknowledged", aid)
    lab_critical_alerts.labels("acknowledged").inc()
    return {"alert_id": aid, "status": "acknowledged", "within_target": not late, "seconds": round(now - a["detected_at"], 1)}


@r.get("/critical")
async def critical_list(request: Request, caller: Caller = Depends(require_role("doctor", "administrator", "agent"))):
    return request.app.state.db.all("SELECT alert_id, order_id, test, doctor, detected_at, sent_at, acknowledged_at, status FROM critical_alerts "
                                    "ORDER BY detected_at DESC LIMIT 50")


@r.get("/stats")
async def stats(request: Request, caller: Caller = Depends(require_role("administrator", "agent"))):
    db = request.app.state.db
    return {"avg_turnaround_min": db.one("SELECT AVG(resulted_at-ordered_at)/60.0 v FROM orders WHERE resulted_at IS NOT NULL")["v"],
            "pending_orders": db.one("SELECT COUNT(*) n FROM orders WHERE status='ordered'")["n"],
            "unacknowledged_critical": db.one("SELECT COUNT(*) n FROM critical_alerts WHERE acknowledged_at IS NULL")["n"],
            "source": "lab-service GET /v1/lab/stats"}


async def on_ordered(evt):
    d = evt["data"]
    app.state.db.exec("INSERT OR IGNORE INTO orders (order_id, patient_id, encounter_id, doctor, tests, status, ordered_at) VALUES (?,?,?,?,?,?,?)",
                      d["order_id"], d.get("patient_id"), d.get("encounter_id"), d.get("doctor"), json.dumps(d["tests"]), "ordered",
                      d.get("ordered_at", time.time()))


async def check_late():
    """Critical values not acknowledged within the target are marked late (metric + log -> alert 'Critical lab alert late')."""
    db = app.state.db
    for a in db.all("SELECT alert_id FROM critical_alerts WHERE acknowledged_at IS NULL AND status IN ('detected','sent') AND detected_at < ?",
                    time.time() - ACK_TARGET_S):
        db.exec("UPDATE critical_alerts SET status='late' WHERE alert_id=?", a["alert_id"])
        lab_critical_alerts.labels("late").inc()
        log("lab.critical_late", level=40, error_code="CRITICAL_ACK_LATE", alert=a["alert_id"])


app = create_app("lab", migrations=MIGRATIONS, routers=[r], on_start=seed, handlers={"LabOrdered": on_ordered}, periodic=check_late)
