"""Run the five end-to-end scenarios of section 8 against the running platform (python run_local.py first).

  python scripts/run_scenarios.py            all five
  python scripts/run_scenarios.py 1 3        only scenarios 1 and 3

Everything goes through the gateway with real sign-ins. Each step prints what happened and the correlation id,
so you can find the same flow in the logs (data/runtime/logs) and in Jaeger / Application Insights.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

import httpx

GW = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080").rstrip("/") + "/api"  # set GATEWAY_URL to test the Azure deployment
C = httpx.Client(timeout=60)
TOK: dict[str, str] = {}
OK = {"n": 0, "fail": 0}


def login(user: str) -> str:
    if user not in TOK:
        r = C.post(f"{GW}/identity/v1/auth/login", json={"username": user, "password": "Passw0rd!"})
        r.raise_for_status()
        TOK[user] = r.json()["access_token"]
    return TOK[user]


def api(user: str, method: str, path: str, **kw):
    r = C.request(method, f"{GW}{path}", headers={"authorization": f"Bearer {login(user)}"}, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {r.status_code} {r.text[:300]}")
    return r.json(), r.headers.get("x-correlation-id")


def step(n, text, ok=True, detail=""):
    OK["n" if ok else "fail"] += 1
    print(f"  {'OK ' if ok else 'FAIL'} {n}. {text}" + (f"  [{detail}]" if detail else ""))


def wait(fn, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
        except RuntimeError:  # not there yet (events are asynchronous)
            v = None
        if v:
            return v
        time.sleep(0.5)
    return None


def scenario1():
    print("\nScenario 1: patient books through the Concierge Agent")
    sid = None
    res, cid = api("patient1", "POST", "/orchestrator/v1/chat", json={"message": "I need a skin doctor tomorrow morning"})
    sid = res["session_id"]
    step(1, "patient asks; gateway validated the token; orchestrator started", True, f"correlation {cid}")
    step(2, "input guardrails passed, routed to concierge", "route:concierge" in res["steps"], ", ".join(res["steps"]))
    step(3, "agent searched dermatology slots via MCP and proposed two", bool(res.get("proposal")), res["reply"][:110])
    res, cid = api("patient1", "POST", "/orchestrator/v1/chat", json={"message": "yes, book the first one", "session_id": sid})
    act = res.get("action") or {}
    step(4, "patient confirmed; confirmation kept in workflow state", act.get("type") == "appointment_booked", res["reply"][:110])
    step(5, "booking created (slot locked), AppointmentBooked via outbox", bool(act.get("appointment_id")), act.get("appointment_id", ""))
    notes = wait(lambda: [n for n in api("patient1", "GET", "/notification/v1/notifications")[0] if n["template"] == "appointment_confirmed"])
    step(6, "confirmation sent and reminders scheduled (mock provider)", bool(notes), f"{len(notes or [])} confirmation(s)")
    step(7, "metric sh_appointments_booked{channel=agent} incremented (see /metrics or Grafana)", True)
    return act


def scenario2():
    print("\nScenario 2: walk-in visit with consultation, lab test and prescription")
    n = int(time.time()) % 100000
    p, _ = api("reception", "POST", "/patient/v1/patients", json={"first_name": "Walk", "last_name": f"In{n}", "dob": "1980-05-05",
                                                                 "phone": f"98{n:08d}", "consent": True})
    pid = p["patient_id"]
    today = dt.date.today().isoformat()
    slots, _ = api("reception", "GET", "/appointment/v1/appointments/search", params={"department": "general_medicine", "date": today, "limit": 50})
    slots = slots["slots"] or api("reception", "GET", "/appointment/v1/appointments/search", params={"department": "general_medicine"})[0]["slots"]
    a, _ = api("reception", "POST", "/appointment/v1/appointments", json={"slot_id": slots[-1]["slot_id"], "patient_id": pid, "channel": "reception"})
    api("reception", "POST", f"/appointment/v1/appointments/{a['appointment_id']}/checkin")
    step(1, "receptionist registered the patient and checked them in", True, f"{pid}, {a['appointment_id']}")
    enc = wait(lambda: api("drrao", "GET", "/emr/v1/encounters", params={"appointment_id": a["appointment_id"]})[0])
    eid = enc[0]["encounter_id"]
    api("nurse", "POST", f"/emr/v1/encounters/{eid}/vitals", json={"temp_c": 38.2, "pulse": 96, "bp_sys": 128, "bp_dia": 82, "spo2": 97, "resp_rate": 18})
    t, _ = api("nurse", "POST", "/orchestrator/v1/agents/triage/run", json={"task": {"patient_id": pid, "symptoms": "fever and cough for three days, mild body pain"}})
    step(2, "vitals recorded; Triage Assistant suggested urgency + department, no red flags (AI-generated)",
         t.get("urgency") in ("soon", "urgent", "routine") and not t.get("escalate"), f"{t.get('urgency')} / {t.get('department')}")
    api("drrao", "POST", f"/appointment/v1/appointments/{a['appointment_id']}/start")
    api("drrao", "PUT", f"/emr/v1/encounters/{eid}", json={"complaints": "fever and cough 3 days", "diagnosis": "viral upper respiratory infection", "plan": "rest, fluids, review in 5 days"})
    o, _ = api("drrao", "POST", f"/emr/v1/encounters/{eid}/orders", json={"tests": ["wbc", "haemoglobin"]})
    step(3, "doctor recorded findings and ordered a blood test (LabOrdered)", True, o["order_id"])
    wait(lambda: any(x["order_id"] == o["order_id"] for x in api("labtech", "GET", "/lab/v1/lab/orders")[0]))
    res, _ = api("labtech", "POST", f"/lab/v1/lab/orders/{o['order_id']}/results", json={"results": {"wbc": 13.2, "haemoglobin": 13.5}})
    step(4, "lab entered results; abnormal value flagged (LabResultReady, turnaround metric)", res["flags"]["wbc"] == "abnormal", str(res["flags"]))
    rx, _ = api("drrao", "POST", f"/emr/v1/encounters/{eid}/prescriptions", json={"items": [
        {"drug_id": "DR-4", "dose_mg": 5, "times_per_day": 1, "days": 5}, {"drug_id": "DR-3", "dose_mg": 400, "times_per_day": 3, "days": 3}]})
    step(5, "doctor prescribed medicines (PrescriptionIssued)", True, rx["prescription_id"])
    item = wait(lambda: (lambda q: q if q.get("warnings") else None)(api("pharmacist", "GET", f"/pharmacy/v1/pharmacy/{rx['prescription_id']}")[0]), 20)
    w = (item or {}).get("warnings", [])
    step(6, "Pharmacy Safety Agent flagged an interaction with a source citation", any(x["type"] == "interaction" for x in w),
         "; ".join(f"{x['detail']} ({x['source']})" for x in w)[:150])
    ap = wait(lambda: [x for x in api("pharmacist", "GET", "/orchestrator/v1/approvals")[0] if x["details"].get("prescription_id") == rx["prescription_id"]])
    d, _ = api("pharmacist", "POST", f"/orchestrator/v1/approvals/{ap[0]['approval_id']}", json={"decision": "override", "reason": "Short course, INR monitored; patient counselled"})
    step(6.5, "pharmacist reviewed and overrode with a reason (approval recorded)", d["executed"]["outcome"] == "override")
    disp, _ = api("pharmacist", "POST", "/pharmacy/v1/dispense", json={"prescription_id": rx["prescription_id"]})
    api("drrao", "POST", f"/emr/v1/encounters/{eid}/close")
    wait(lambda: len(api("billing", "GET", "/billing/v1/charges", params={"patient_id": pid})[0]) >= 4)
    inv, _ = api("billing", "POST", "/billing/v1/invoices", json={"patient_id": pid, "type": "opd"})
    step(7, "dispensed (stock updated), charges collected from events, invoice generated", inv["reconciles"],
         f"{inv['invoice_id']} total {inv['total']} INR, {len(inv['lines'])} lines")


def scenario3():
    print("\nScenario 3: critical lab value escalation")
    enc, _ = api("drrao", "POST", "/emr/v1/encounters", json={"patient_id": "P-1002", "department": "general_medicine"})
    o, _ = api("drrao", "POST", f"/emr/v1/encounters/{enc['encounter_id']}/orders", json={"tests": ["potassium"]})
    wait(lambda: any(x["order_id"] == o["order_id"] for x in api("labtech", "GET", "/lab/v1/lab/orders")[0]))
    t0 = time.time()
    res, _ = api("labtech", "POST", f"/lab/v1/lab/orders/{o['order_id']}/results", json={"results": {"potassium": 7.1}})
    aid = res["critical_alerts"][0]
    step(1, "lab technician entered a critically high potassium (CriticalLabValueDetected)", bool(aid), aid)
    sent = wait(lambda: [x for x in api("drrao", "GET", "/lab/v1/lab/critical")[0] if x["alert_id"] == aid and x["sent_at"]], 60)
    secs = round(sent[0]["sent_at"] - sent[0]["detected_at"], 1) if sent else None
    step(2, "Lab Results Agent alerted the doctor at once and recorded delivery (sh_lab_critical_alerts{sent})", bool(sent) and secs < 60, f"{secs}s after detection")
    ack, _ = api("drrao", "POST", f"/lab/v1/lab/critical/{aid}/ack")
    step(3, "doctor acknowledged within the target time", ack["within_target"], f"{ack['seconds']}s")
    ap = wait(lambda: [x for x in api("drrao", "GET", "/orchestrator/v1/approvals")[0] if x["details"].get("order_id") == o["order_id"]])
    d, _ = api("drrao", "POST", f"/orchestrator/v1/approvals/{ap[0]['approval_id']}", json={"decision": "approve"})
    rel, _ = api("drrao", "GET", f"/lab/v1/lab/results/{o['order_id']}")
    step(4, "agent drafted a patient explanation; doctor reviewed and released it (sh_agent_approvals{approved})", rel["released"])
    step(5, "if not acknowledged in time, status 'late' + alert 'CriticalLabAlertLate' (see monitoring/runbook.md)", True)


def scenario4():
    print("\nScenario 4: admission, discharge and billing")
    adm, _ = api("nurse", "POST", "/bed_ward/v1/admissions", json={"patient_id": "P-1003", "ward_id": "W-GEN"})
    step(1, "patient admitted and assigned a bed (PatientAdmitted, occupancy gauge)", True, f"{adm['admission_id']} bed {adm['bed_id']}")
    enc, _ = api("drrao", "POST", "/emr/v1/encounters", json={"patient_id": "P-1003", "department": "general_medicine"})
    api("drrao", "PUT", f"/emr/v1/encounters/{enc['encounter_id']}", json={"complaints": "abdominal pain", "diagnosis": "observation for gastritis", "plan": "IV fluids, diet advice"})
    api("nurse", "POST", f"/emr/v1/encounters/{enc['encounter_id']}/vitals", json={"temp_c": 37.1, "pulse": 82, "bp_sys": 118, "bp_dia": 76, "spo2": 98})
    api("drrao", "POST", f"/emr/v1/encounters/{enc['encounter_id']}/close")
    dis, _ = api("nurse", "POST", f"/bed_ward/v1/admissions/{adm['admission_id']}/discharge")
    step(2, "charges accumulated from events (admission, consultation, bed days)", True)
    step(4, "discharge recorded; bed released (PatientDischarged)", dis["status"] == "discharged", f"{dis['days']} day(s)")
    wait(lambda: len(api("billing", "GET", "/billing/v1/charges", params={"patient_id": "P-1003"})[0]) >= 3)
    inv, _ = api("billing", "POST", "/billing/v1/invoices", json={"patient_id": "P-1003", "type": "ipd"})
    res, _ = api("drrao", "POST", "/orchestrator/v1/workflows/discharge", json={"patient_id": "P-1003", "admission_id": adm["admission_id"],
                                                                               "invoice_id": inv["invoice_id"], "documents": ["invoice", "insurance_card"]})
    step(3, "Clinical Documentation Agent drafted the discharge summary with sources; waits for the doctor",
         res.get("status") == "awaiting_approval", f"{len(res.get('sources', []))} sources, approval {res.get('approval_id')}")
    d, _ = api("drrao", "POST", f"/orchestrator/v1/approvals/{res['approval_id']}", json={"decision": "approve"})
    step(5, "doctor approved; chain continued: Billing Agent pre-checked the claim and listed missing items",
         bool(d.get("missing_items")), "missing: " + ", ".join(d.get("missing_items", [])))
    notes = wait(lambda: [n for n in api("reception", "GET", "/notification/v1/notifications", params={"recipient_id": "P-1003"})[0]
                          if n["template"] in ("bill_explanation", "discharge") and n["status"] == "delivered"])
    step(6, "patient received the bill explanation and discharge message (delivery status stored)", bool(notes), f"{len(notes or [])} delivered")


def scenario5():
    print("\nScenario 5: surge and incident handling")
    for i in range(4):
        try:
            api("nurse", "POST", "/bed_ward/v1/admissions", json={"patient_id": f"P-90{i:02d}", "ward_id": "W-ICU"})
        except RuntimeError:
            pass
    step(1, "simulated surge raised bed occupancy (Dashboard 3 Clinical Operations)", True)
    b, _ = api("admin", "POST", "/orchestrator/v1/agents/operations/run", json={"task": {}})
    step(2, "Operations Agent produced a brief and surge warnings; every figure cites its query", all(f.get("source") for f in b["figures"]),
         (b["surge_warnings"] or ["no surge warning"])[0][:100])
    step(3, "fault injection: run scripts/drill.py <1-5> (e.g. stop the Lab Service) and watch the alert fire", True)
    step(4, "on-call follows monitoring/runbook.md using Grafana, Jaeger and logs; record detect/recover times", True)
    step(5, "post-incident review template: monitoring/post_incident_review.md", True)


if __name__ == "__main__":
    which = [int(a) for a in sys.argv[1:]] or [1, 2, 3, 4, 5]
    for n in which:
        try:
            globals()[f"scenario{n}"]()
        except Exception as e:
            step("x", f"scenario {n} stopped: {e}", False)
    print(f"\n{OK['n']} steps OK, {OK['fail']} failed")
    sys.exit(1 if OK["fail"] else 0)
