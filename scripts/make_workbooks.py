"""Generate infra/workbooks.json: an ARM template that creates the six dashboards of section 7.6 as Azure Workbooks
on top of Application Insights (requests, dependencies and the structured log events in traces).

  python scripts/make_workbooks.py
  az deployment group create -g <rg> --template-file infra/workbooks.json --parameters appInsightsName=appi-smarthospital
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def ev(name: str) -> str:
    """Structured log events (common/logs.py) arrive in the traces table; fields are custom dimensions."""
    return f'traces | where message == "{name}"'


DASHBOARDS = {
    "1. Platform and Service Health": [
        ("Requests per service", "requests | summarize requests = count() by bin(timestamp, 5m), service = cloud_RoleName", "timechart"),
        ("Server errors (5xx) per service", "requests | where toint(resultCode) >= 500 | summarize errors = count() by bin(timestamp, 5m), service = cloud_RoleName", "timechart"),
        ("p95 response time per service (ms)", "requests | summarize p95_ms = percentile(duration, 95) by bin(timestamp, 5m), service = cloud_RoleName", "timechart"),
        ("Gateway availability (non-5xx share, SLO 99.5%)", 'requests | where cloud_RoleName == "gateway" | summarize availability_pct = round(100.0 * countif(toint(resultCode) < 500) / count(), 2), requests = count()', "table"),
        ("Service starts (restarts)", ev("service.started") + " | summarize starts = count() by service = cloud_RoleName", "barchart"),
        ("Booking success (SLO 99%)", 'requests | where cloud_RoleName == "appointment" and name startswith "POST /v1/appointments" | summarize success_pct = round(100.0 * countif(toint(resultCode) < 500) / count(), 2), bookings = count()', "table"),
    ],
    "2. API and Dependency Performance": [
        ("Slowest operations (p95 ms)", "requests | summarize p95_ms = round(percentile(duration, 95), 1), calls = count() by service = cloud_RoleName, operation = name | top 15 by p95_ms desc", "table"),
        ("Error codes by operation", "requests | where toint(resultCode) >= 400 | summarize count() by operation = name, code = resultCode | order by count_ desc", "table"),
        ("Database query p95 (ms)", 'dependencies | where name == "db.query" | summarize p95_ms = percentile(duration, 95) by bin(timestamp, 5m), service = cloud_RoleName', "timechart"),
        ("Outbound dependency failures", 'dependencies | where success == false and name != "db.query" | summarize failures = count() by target, service = cloud_RoleName', "table"),
        ("Circuit-breaker openings", ev("circuit.open") + " | summarize openings = count() by target = tostring(customDimensions.target)", "barchart"),
        ("Booking API p95 (target 800 ms)", 'requests | where cloud_RoleName == "appointment" and name startswith "POST /v1/appointments" | summarize p95_ms = percentile(duration, 95) by bin(timestamp, 5m)', "timechart"),
    ],
    "3. Clinical Operations": [
        ("Appointments booked by channel", ev("appointment.booked") + " | summarize booked = count() by channel = tostring(customDimensions.channel)", "piechart"),
        ("Bookings by department", ev("appointment.booked") + " | summarize booked = count() by department = tostring(customDimensions.department)", "barchart"),
        ("Critical lab values detected", ev("event.published") + ' | where customDimensions.event_type == "CriticalLabValueDetected" | summarize critical = count() by bin(timestamp, 15m)', "timechart"),
        ("Critical alerts acknowledged late", ev("lab.critical_late") + " | project timestamp, alert = tostring(customDimensions.alert)", "table"),
        ("Admissions and discharges", ev("event.published") + ' | where customDimensions.event_type in ("PatientAdmitted", "PatientDischarged") | summarize count() by event = tostring(customDimensions.event_type), bin(timestamp, 15m)', "timechart"),
        ("Lab results, prescriptions and invoices", ev("event.published") + ' | where customDimensions.event_type in ("LabResultReady", "PrescriptionIssued", "InvoiceGenerated") | summarize count() by event = tostring(customDimensions.event_type)', "barchart"),
    ],
    "4. Messaging and Workflow": [
        ("Events published per type", ev("event.published") + " | summarize published = count() by bin(timestamp, 5m), event_type = tostring(customDimensions.event_type)", "timechart"),
        ("Published vs consumed", 'traces | where message in ("event.published", "event.consumed") | summarize count() by bin(timestamp, 5m), message', "timechart"),
        ("Dead-lettered messages", 'traces | where message == "event.dead_lettered" | summarize dead_lettered = count() by service = cloud_RoleName, reason = tostring(customDimensions.reason)', "table"),
        ("Redeliveries (delivery count > 1)", ev("event.consumed") + " | where toint(customDimensions.delivery_count) > 1 | summarize redelivered = count() by event_type = tostring(customDimensions.event_type)", "barchart"),
        ("Duplicates ignored (idempotent consumers)", ev("event.duplicate_ignored") + " | summarize ignored = count() by event_type = tostring(customDimensions.event_type)", "barchart"),
        ("Failed work waiting for follow-up", 'traces | where message in ("event.consume_failed", "event.publish_failed") | summarize count() by service = cloud_RoleName, error_code = tostring(customDimensions.error_code)', "table"),
    ],
    "5. Agents and LLM": [
        ("Agent runs by agent and status", ev("agent.run") + " | summarize runs = count() by agent = tostring(customDimensions.agent), status = tostring(customDimensions.status)", "barchart"),
        ("Agent success (SLO 97%)", 'traces | where message in ("agent.run", "agent.failed") | summarize success_pct = round(100.0 * countif(message == "agent.run") / count(), 2), runs = count()', "table"),
        ("Guardrail blocks by rule", ev("guardrail.blocked") + " | summarize blocks = count() by rule = tostring(customDimensions.rule)", "piechart"),
        ("Approvals requested by agent", ev("approval.requested") + " | summarize requested = count() by agent = tostring(customDimensions.agent), role = tostring(customDimensions.role)", "table"),
        ("Agent step duration p95 (ms)", 'dependencies | where name in ("agent.run", "agent.workflow", "tool.call", "guardrail.check") | summarize p95_ms = percentile(duration, 95) by step = name', "barchart"),
        ("LLM errors (429 / timeout) and expired approvals", 'traces | where message in ("llm.error", "approval.expired") | summarize count() by message, code = tostring(customDimensions.error_code)', "table"),
    ],
    "6. Security and Audit": [
        ("Failed logins and token errors", 'traces | where message in ("access.denied", "auth.login_failed") | summarize count() by bin(timestamp, 5m), reason = tostring(customDimensions.reason)', "timechart"),
        ("401 / 403 by service", 'requests | where resultCode in ("401", "403") | summarize count() by service = cloud_RoleName, code = resultCode', "barchart"),
        ("Forbidden (403) by role", ev("access.denied") + ' | where isempty(customDimensions.reason) | summarize attempts = count() by role = tostring(customDimensions.user_role), operation = tostring(customDimensions.operation)', "table"),
        ("Audit events by action", ev("audit") + " | summarize events = count() by action = tostring(customDimensions.action), resource = tostring(customDimensions.resource)", "table"),
        ("After-hours restricted access (20:00-08:00 UTC)", ev("audit") + " | where hourofday(timestamp) >= 20 or hourofday(timestamp) < 8 | summarize events = count() by role = tostring(customDimensions.user_role)", "table"),
        ("Audit volume per service", ev("audit") + " | summarize events = count() by bin(timestamp, 15m), service = cloud_RoleName", "timechart"),
    ],
}


def workbook(title: str, panels: list[tuple[str, str, str]]) -> dict:
    items = [
        {"type": 1, "name": "intro", "content": {"json": f"## {title}\nSmart Hospital on Azure Container Apps. Data: Application Insights "
                                                          "(requests, dependencies, structured log events). Synthetic patients only."}},
        {"type": 9, "name": "params", "content": {"version": "KqlParameterItem/1.0", "parameters": [{
            "id": "tr", "version": "KqlParameterItem/1.0", "name": "TimeRange", "label": "Time range", "type": 4, "isRequired": True,
            "value": {"durationMs": 3600000},
            "typeSettings": {"selectableValues": [{"durationMs": d} for d in (900000, 3600000, 14400000, 43200000, 86400000)]}}]}},
    ]
    for i, (name, query, viz) in enumerate(panels):
        items.append({"type": 3, "name": f"q{i}", "customWidth": "50", "content": {
            "version": "KqlItem/1.0", "query": query, "size": 0, "title": name, "timeContextFromParameter": "TimeRange",
            "queryType": 0, "resourceType": "microsoft.insights/components", "visualization": viz}})
    return {"version": "Notebook/1.0", "items": items, "isLocked": False, "fallbackResourceIds": ["[variables('appiId')]"]}


def main() -> None:
    resources = []
    for n, (title, panels) in enumerate(DASHBOARDS.items(), 1):
        resources.append({
            "type": "Microsoft.Insights/workbooks", "apiVersion": "2022-04-01",
            "name": f"[guid(resourceGroup().id, 'smart-hospital-workbook-{n}')]", "location": "[resourceGroup().location]", "kind": "shared",
            "properties": {"displayName": f"Smart Hospital - {title}", "category": "workbook", "sourceId": "[variables('appiId')]",
                           "serializedData": f"[string(variables('wb{n}'))]"}})
    variables = {"appiId": "[resourceId('Microsoft.Insights/components', parameters('appInsightsName'))]"}
    for n, (title, panels) in enumerate(DASHBOARDS.items(), 1):
        variables[f"wb{n}"] = workbook(title, panels)
    template = {"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#", "contentVersion": "1.0.0.0",
                "parameters": {"appInsightsName": {"type": "string", "defaultValue": "appi-smarthospital"}},
                "variables": variables, "resources": resources}
    out = ROOT / "infra" / "workbooks.json"
    out.write_text(json.dumps(template, indent=1), encoding="utf-8")
    print(f"wrote {out} ({len(resources)} workbooks, {sum(len(p) for p in DASHBOARDS.values())} panels)")


if __name__ == "__main__":
    main()
