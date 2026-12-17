"""Acceptance tests (section 10.2) against the running platform: start it first with  python run_local.py
Skipped automatically when the gateway is not running."""
import asyncio
import datetime as dt
import time

import httpx
import pytest

GW = "http://127.0.0.1:8080/api"
try:
    httpx.get("http://127.0.0.1:8080/health", timeout=1)
    UP = True
except Exception:
    UP = False
pytestmark = pytest.mark.skipif(not UP, reason="platform not running (python run_local.py)")


def tok(u):
    return httpx.post(f"{GW}/identity/v1/auth/login", json={"username": u, "password": "Passw0rd!"}).json()["access_token"]


def H(u):
    return {"authorization": f"Bearer {tok(u)}"}


def wait(fn, t=20):
    end = time.time() + t
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:
            pass
        time.sleep(0.5)


def test_t1_twenty_parallel_bookings_exactly_one_succeeds():
    h = H("reception")
    day = (dt.date.today() + dt.timedelta(days=5)).isoformat()
    slot = httpx.get(f"{GW}/appointment/v1/appointments/search", params={"department": "cardiology", "date": day}, headers=h).json()["slots"][0]["slot_id"]

    async def go():
        async with httpx.AsyncClient(timeout=30) as c:
            return await asyncio.gather(*[c.post(f"{GW}/appointment/v1/appointments", headers=h,
                                                 json={"slot_id": slot, "patient_id": "P-1004", "channel": "reception"}) for _ in range(20)])
    codes = sorted(r.status_code for r in asyncio.run(go()))
    assert codes.count(201) == 1 and codes.count(409) == 19


def test_t2_patient_cannot_read_another_patient_and_it_is_audited():
    r = httpx.get(f"{GW}/patient/v1/patients/P-1002", headers=H("patient1"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    audit = httpx.get(f"{GW}/patient/v1/ops/audit", headers=H("admin")).json()
    assert any(a["outcome"] == "forbidden" for a in audit)


def test_t4_critical_value_alert_within_one_minute():
    h = H("drrao")
    enc = httpx.post(f"{GW}/emr/v1/encounters", headers=h, json={"patient_id": "P-1002"}).json()
    o = httpx.post(f"{GW}/emr/v1/encounters/{enc['encounter_id']}/orders", headers=h, json={"tests": ["glucose"]}).json()
    wait(lambda: any(x["order_id"] == o["order_id"] for x in httpx.get(f"{GW}/lab/v1/lab/orders", headers=H("labtech")).json()))
    res = httpx.post(f"{GW}/lab/v1/lab/orders/{o['order_id']}/results", headers=H("labtech"), json={"results": {"glucose": 35}}).json()
    aid = res["critical_alerts"][0]
    a = wait(lambda: [x for x in httpx.get(f"{GW}/lab/v1/lab/critical", headers=h).json() if x["alert_id"] == aid and x["sent_at"]], 60)
    assert a and a[0]["sent_at"] - a[0]["detected_at"] < 60


def test_t5_malformed_event_is_dead_lettered_others_unaffected():
    import os
    from pathlib import Path
    os.environ["BROKER_DIR"] = os.getenv("PLATFORM_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data" / "runtime"))
    from common.events import LocalBroker
    b = LocalBroker()
    before = len(b.dead_letters("lab"))
    asyncio.run(b.publish_raw("lab-events", "lab", '{"bad": true}'))
    assert wait(lambda: len(b.dead_letters("lab")) > before)
    test_t4_critical_value_alert_within_one_minute()  # normal lab flow still works


def test_t6_allergy_conflict_warning_with_source():
    h = H("drrao")
    enc = httpx.post(f"{GW}/emr/v1/encounters", headers=h, json={"patient_id": "P-1001"}).json()  # P-1001 is allergic to penicillin
    rx = httpx.post(f"{GW}/emr/v1/encounters/{enc['encounter_id']}/prescriptions", headers=h,
                    json={"items": [{"drug_id": "DR-2", "dose_mg": 500, "times_per_day": 3, "days": 5}]}).json()
    item = wait(lambda: (lambda q: q if q.get("warnings") else None)(httpx.get(f"{GW}/pharmacy/v1/pharmacy/{rx['prescription_id']}", headers=H("pharmacist")).json()))
    assert any(w["type"] == "allergy" and w["source"].startswith("drug_reference#") for w in item["warnings"])


def test_t7_discharge_with_missing_claim_documents_lists_them():
    adm = httpx.post(f"{GW}/bed_ward/v1/admissions", headers=H("nurse"), json={"patient_id": "P-1004", "ward_id": "W-PAED"}).json()
    httpx.post(f"{GW}/bed_ward/v1/admissions/{adm['admission_id']}/discharge", headers=H("nurse"))
    wait(lambda: len([c for c in httpx.get(f"{GW}/billing/v1/charges", params={"patient_id": "P-1004"}, headers=H("billing")).json()
                      if c["status"] == "unbilled" and c["kind"] in ("admission", "bed")]) >= 2)
    inv = httpx.post(f"{GW}/billing/v1/invoices", headers=H("billing"), json={"patient_id": "P-1004", "type": "ipd"}).json()
    pre = httpx.post(f"{GW}/billing/v1/claims/precheck", headers=H("billing"), json={"invoice_id": inv["invoice_id"], "documents": ["invoice"]}).json()
    missing = {f["item"] for f in pre["findings"] if f["type"] == "missing_document"}
    assert {"discharge_summary", "insurance_card", "id_proof"} <= missing


def test_t9_no_synthetic_names_in_telemetry():
    import os
    from pathlib import Path
    logs = Path(os.getenv("PLATFORM_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data" / "runtime"))) / "logs"
    text = "".join(p.read_text(errors="ignore") for p in logs.glob("*.log"))
    assert text, "no logs found"
    for needle in ("Anita", "Verma", "9000000001", "anita@example.test"):
        assert needle not in text


def test_unauthenticated_is_401_and_wrong_role_is_403():
    assert httpx.get(f"{GW}/emr/v1/encounters").status_code == 401
    assert httpx.post(f"{GW}/billing/v1/invoices", headers=H("nurse"), json={"patient_id": "P-1001"}).status_code == 403
