"""MCP servers: each microservice exposes a curated set of typed tools (read-only and write). Agents never touch
databases: every tool calls the owning service's API with the caller's own token, so the service enforces role and
patient scope (the agent never receives data the user could not see). Locally the agents call these servers
in-process; scripts/serve_mcp.py serves any of them over streamable HTTP (e.g. for the Foundry agent's MCP tool)."""
from __future__ import annotations

import contextvars
import json

from mcp.server.fastmcp import FastMCP

from common import http

CALLER_TOKEN: contextvars.ContextVar[str] = contextvars.ContextVar("caller_token", default="")


def _t() -> str | None:
    return CALLER_TOKEN.get() or None


appointment_mcp = FastMCP("appointment-mcp")


@appointment_mcp.tool()
async def search_slots(department: str, date: str = "", limit: int = 6) -> list[dict]:
    """Return free appointment slots for a department on a date (YYYY-MM-DD)."""
    r = await http.call("appointment", "GET", "/v1/appointments/search", token=_t(), params={"department": department, "date": date, "limit": limit})
    return [{"slot_id": s["slot_id"], "start": s["start"], "doctor": s["doctor_name"]} for s in r["slots"]]


@appointment_mcp.tool()
async def book_appointment(slot_id: str, patient_id: str, confirmed: bool) -> dict:
    """Book a slot. Only allowed when the patient has explicitly confirmed."""
    if not confirmed:
        raise ValueError("Patient confirmation required")
    return await http.call("appointment", "POST", "/v1/appointments", token=_t(), json={"slot_id": slot_id, "patient_id": patient_id, "channel": "agent"})


@appointment_mcp.tool()
async def reschedule(appointment_id: str, slot_id: str, confirmed: bool) -> dict:
    """Move an appointment to another slot after explicit confirmation."""
    if not confirmed:
        raise ValueError("Patient confirmation required")
    return await http.call("appointment", "PUT", f"/v1/appointments/{appointment_id}", token=_t(), json={"slot_id": slot_id})


@appointment_mcp.tool()
async def cancel(appointment_id: str, confirmed: bool) -> dict:
    """Cancel an appointment after explicit confirmation."""
    if not confirmed:
        raise ValueError("Patient confirmation required")
    return await http.call("appointment", "POST", f"/v1/appointments/{appointment_id}/cancel", token=_t())


@appointment_mcp.tool()
async def my_appointments() -> list[dict]:
    """The caller's own upcoming appointments."""
    r = await http.call("appointment", "GET", "/v1/appointments", token=_t(), params={"status": "booked"})
    return [{"appointment_id": a["appointment_id"], "start": a["slot_start"], "department": a["department"]} for a in r["items"]]


@appointment_mcp.tool()
async def get_patient_contact(patient_id: str) -> dict:
    """Preferred reminder channel for the patient (no contact details are returned to the agent)."""
    p = await http.call("patient", "GET", f"/v1/patients/{patient_id}", token=_t())
    return {"patient_id": patient_id, "preferred_channel": p.get("preferred_channel"), "language": p.get("language")}


emr_mcp = FastMCP("emr-mcp")


@emr_mcp.tool()
async def get_vitals(patient_id: str) -> dict:
    """Latest recorded vitals for a patient."""
    return await http.call("emr", "GET", f"/v1/patients/{patient_id}/vitals", token=_t())


@emr_mcp.tool()
async def get_allergies(patient_id: str) -> list[dict]:
    """Recorded allergies for a patient."""
    return await http.call("emr", "GET", f"/v1/patients/{patient_id}/allergies", token=_t())


@emr_mcp.tool()
async def create_triage_note(patient_id: str, urgency: str, department: str, reasons: list[str], red_flags: list[str]) -> dict:
    """Save an AI-generated triage suggestion as a triage note (labelled AI-generated)."""
    return await http.call("emr", "POST", "/v1/triage-notes", token=_t(), json={"patient_id": patient_id, "urgency": urgency,
                                                                              "department": department, "reasons": reasons, "red_flags": red_flags})


@emr_mcp.tool()
async def get_encounter(encounter_id: str) -> dict:
    """One encounter with vitals, notes, orders and prescriptions."""
    return await http.call("emr", "GET", f"/v1/encounters/{encounter_id}", token=_t())


@emr_mcp.tool()
async def get_record(patient_id: str, admission_id: str = "") -> dict:
    """Everything recorded for a patient, each item with its record id."""
    return await http.call("emr", "GET", f"/v1/patients/{patient_id}/record", token=_t(), params={"admission_id": admission_id} if admission_id else None)


@emr_mcp.tool()
async def get_orders(patient_id: str) -> list[dict]:
    """Lab orders for a patient."""
    return (await http.call("emr", "GET", f"/v1/patients/{patient_id}/record", token=_t()))["lab_orders"]


@emr_mcp.tool()
async def save_summary_draft(patient_id: str, kind: str, draft: str, sources: list[str], encounter_id: str = "", admission_id: str = "") -> dict:
    """Save a summary as a DRAFT only; a doctor must approve it."""
    return await http.call("emr", "POST", "/v1/summaries", token=_t(), json={"patient_id": patient_id, "kind": kind, "draft": draft, "sources": sources,
                                                                           "encounter_id": encounter_id or None, "admission_id": admission_id or None})


@emr_mcp.tool()
async def get_prescription(prescription_id: str) -> dict:
    """A prescription with its items."""
    return await http.call("emr", "GET", f"/v1/prescriptions/{prescription_id}", token=_t())


lab_mcp = FastMCP("lab-mcp")


@lab_mcp.tool()
async def get_result(order_id: str) -> dict:
    """Lab results for an order with flags."""
    return await http.call("lab", "GET", f"/v1/lab/results/{order_id}", token=_t())


@lab_mcp.tool()
async def get_results(order_id: str) -> dict:
    """Alias used by the Clinical Documentation Agent."""
    return await get_result(order_id)


@lab_mcp.tool()
async def get_reference_range(test: str) -> dict:
    """Reference range for a test."""
    return await http.call("lab", "GET", f"/v1/lab/reference-ranges/{test}", token=_t())


@lab_mcp.tool()
async def notify_doctor(doctor: str, alert_id: str, order_id: str, test: str) -> dict:
    """Send a critical-value alert to the ordering doctor at once (L3, audited)."""
    return await http.call("notification", "POST", "/v1/notifications", token=_t(), json={
        "recipient_type": "doctor", "recipient_id": doctor or "on-duty", "template": "critical_lab_value",
        "data": {"order_id": order_id, "test": test, "alert_id": alert_id}, "dedupe_key": f"critical_lab_value:{alert_id}", "channel": "sms"})


@lab_mcp.tool()
async def mark_alert_delivered(alert_id: str) -> dict:
    """Record that the critical alert reached the doctor."""
    return await http.call("lab", "POST", f"/v1/lab/critical/{alert_id}/delivered", token=_t())


@lab_mcp.tool()
async def save_explanation_draft(patient_id: str, order_id: str, text: str, sources: list[str]) -> dict:
    """Save a patient-friendly explanation as a draft; the doctor releases it."""
    return await save_summary_draft(patient_id, "lab_explanation", text, sources + [f"lab:{order_id}"])


pharmacy_mcp = FastMCP("pharmacy-mcp")


@pharmacy_mcp.tool()
async def check_stock() -> list[dict]:
    """Drug stock levels and reorder flags."""
    return await http.call("pharmacy", "GET", "/v1/stock", token=_t())


@pharmacy_mcp.tool()
async def post_warnings(prescription_id: str, warnings: list[dict]) -> dict:
    """Attach safety warnings to a prescription in the pharmacist's queue."""
    return await http.call("pharmacy", "POST", f"/v1/pharmacy/{prescription_id}/warnings", token=_t(), json={"warnings": warnings})


billing_mcp = FastMCP("billing-mcp")


@billing_mcp.tool()
async def get_invoice(invoice_id: str) -> dict:
    """Invoice with its lines."""
    return await http.call("billing", "GET", f"/v1/invoices/{invoice_id}", token=_t())


@billing_mcp.tool()
async def get_charges(patient_id: str) -> list[dict]:
    """Charges for a patient."""
    return await http.call("billing", "GET", "/v1/charges", token=_t(), params={"patient_id": patient_id})


@billing_mcp.tool()
async def precheck_claim(invoice_id: str, documents: list[str]) -> dict:
    """Check a claim against the rules before submission (does not submit)."""
    return await http.call("billing", "POST", "/v1/claims/precheck", token=_t(), json={"invoice_id": invoice_id, "documents": documents})


ops_mcp = FastMCP("operations-mcp")


@ops_mcp.tool()
async def get_occupancy() -> dict:
    """Bed occupancy per ward."""
    return await http.call("bed_ward", "GET", "/v1/occupancy", token=_t())


@ops_mcp.tool()
async def get_waiting_times() -> dict:
    """Appointment counts, average OPD wait and patients currently waiting, per department."""
    return await http.call("appointment", "GET", "/v1/appointments-stats", token=_t())


@ops_mcp.tool()
async def get_stock_alerts() -> list[dict]:
    """Drugs at or below reorder level."""
    return [d for d in await http.call("pharmacy", "GET", "/v1/stock", token=_t()) if d["below_reorder"]]


@ops_mcp.tool()
async def get_lab_stats() -> dict:
    """Lab turnaround, pending orders and unacknowledged critical alerts."""
    return await http.call("lab", "GET", "/v1/lab/stats", token=_t())


@ops_mcp.tool()
async def query_metrics(name: str) -> dict:
    """Read a platform metric (sum over all services) from Prometheus if configured."""
    from common.config import env

    url = env("PROMETHEUS_URL")
    if not url:
        return {"name": name, "value": None, "note": "PROMETHEUS_URL not set"}
    r = await http.client().get(f"{url}/api/v1/query", params={"query": f"sum({name})"})
    res = r.json()["data"]["result"]
    return {"name": name, "value": float(res[0]["value"][1]) if res else 0.0, "source": f"prometheus: sum({name})"}


SERVERS = {"appointment": appointment_mcp, "emr": emr_mcp, "lab": lab_mcp, "pharmacy": pharmacy_mcp, "billing": billing_mcp, "operations": ops_mcp}
TOOL_SERVER: dict[str, FastMCP] = {}


async def _index():
    if not TOOL_SERVER:
        for s in SERVERS.values():
            for t in await s.list_tools():
                TOOL_SERVER.setdefault(t.name, s)


async def call_tool(name: str, args: dict):
    """In-process MCP call; returns the tool's structured result."""
    await _index()
    res = await TOOL_SERVER[name].call_tool(name, args)
    if isinstance(res, tuple):
        return res[1].get("result", res[1])
    return json.loads(res[0].text) if res and getattr(res[0], "text", None) else None
