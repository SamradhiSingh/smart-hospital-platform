"""Generate the six Grafana dashboards of section 7.6 into monitoring/grafana/dashboards (time range + service filter)."""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "monitoring" / "grafana" / "dashboards"
DS = {"type": "prometheus", "uid": "prometheus"}
SVC = 'service=~"$service"'


def dash(uid, title, panels, svc_filter=True):
    pid = 0
    out, x, y = [], 0, 0
    for p in panels:
        pid += 1
        kind, t, exprs = p[0], p[1], p[2]
        w = p[3] if len(p) > 3 else (6 if kind == "stat" else 12)
        h = 4 if kind == "stat" else 8
        if x + w > 24:
            x, y = 0, y + h
        unit = p[4] if len(p) > 4 else "short"
        out.append({"id": pid, "type": kind, "title": t, "datasource": DS, "gridPos": {"x": x, "y": y, "w": w, "h": h},
                    "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": l, "datasource": DS, **({"instant": True} if kind in ("stat", "bargauge", "table") else {})}
                                for i, (e, l) in enumerate(exprs)],
                    "fieldConfig": {"defaults": {"unit": unit, "noValue": "0"}, "overrides": []},
                    "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "legend": {"showLegend": True, "placement": "bottom"}}})
        x += w
    tmpl = [{"name": "service", "type": "query", "datasource": DS, "query": "label_values(up, service)", "includeAll": True, "multi": True,
             "current": {"text": "All", "value": "$__all"}, "refresh": 2}] if svc_filter else []
    return {"uid": uid, "title": title, "tags": ["smart-hospital"], "schemaVersion": 39, "refresh": "10s", "time": {"from": "now-1h", "to": "now"},
            "templating": {"list": tmpl}, "panels": out}


R = "[$__rate_interval]"
D = {
 "1-platform-health": dash("sh-platform", "1. Platform and Service Health", [
   ("stat", "Services up", [(f"sum(up{{{SVC}}})", "")]),
   ("stat", "Gateway availability (30d SLO 99.5%)", [("sli:gateway_availability:ratio_30d", "")], 6, "percentunit"),
   ("stat", "Restarts (15m)", [(f"sum(changes(process_start_time_seconds{{{SVC}}}[15m]))", "")]),
   ("stat", "Booking success SLO (99%)", [("sli:booking_success:ratio_30d", "")], 6, "percentunit"),
   ("timeseries", "Request rate per service", [(f"sum by (service) (rate(sh_http_requests_total{{{SVC}}}{R}))", "{{service}}")], 12, "reqps"),
   ("timeseries", "Failure rate per service (5xx)", [(f"sum by (service) (rate(sh_http_requests_total{{{SVC},status=~\"5..\"}}{R})) / clamp_min(sum by (service) (rate(sh_http_requests_total{{{SVC}}}{R})), 0.001)", "{{service}}")], 12, "percentunit"),
   ("timeseries", "p95 latency per service", [(f"histogram_quantile(0.95, sum by (le, service) (rate(sh_http_duration_ms_bucket{{{SVC}}}{R})))", "{{service}}")], 12, "ms"),
   ("timeseries", "Memory per service", [(f"process_resident_memory_bytes{{{SVC}}}", "{{service}}")], 12, "bytes"),
   ("timeseries", "CPU per service", [(f"rate(process_cpu_seconds_total{{{SVC}}}{R})", "{{service}}")], 12, "percentunit"),
   ("table", "Service up / down", [(f"up{{{SVC}}}", "{{service}}")], 12)]),
 "2-api-dependencies": dash("sh-api", "2. API and Dependency Performance", [
   ("table", "Top slow operations (p95 ms)", [(f"topk(10, histogram_quantile(0.95, sum by (le, service, route, method) (rate(sh_http_duration_ms_bucket{{{SVC}}}[15m]))))", "")], 12),
   ("table", "Error codes by operation", [(f"sum by (service, route, status) (increase(sh_http_requests_total{{{SVC},status=~\"4..|5..\"}}[1h]))", "")], 12),
   ("timeseries", "Database query duration p95", [(f"histogram_quantile(0.95, sum by (le, service, statement) (rate(sh_db_query_ms_bucket{{{SVC}}}{R})))", "{{service}} {{statement}}")], 12, "ms"),
   ("timeseries", "Outbound dependency failures", [(f"sum by (service, target, code) (rate(sh_dependency_failures_total{{{SVC}}}{R}))", "{{service}}->{{target}} {{code}}")], 12),
   ("timeseries", "Circuit-breaker openings", [(f"sum by (service, target) (increase(sh_circuit_breaker_open_total{{{SVC}}}[5m]))", "{{service}}->{{target}}")], 12),
   ("timeseries", "Booking API p95 (target 800 ms)", [("histogram_quantile(0.95, sum by (le) (rate(sh_http_duration_ms_bucket{service=\"appointment\",route=\"/v1/appointments\",method=\"POST\"}[5m])))", "p95")], 12, "ms")]),
 "3-clinical-operations": dash("sh-clinical", "3. Clinical Operations", [
   ("stat", "Appointments booked", [("sum(increase(sh_appointments_booked_total[$__range]))", "")]),
   ("stat", "No-show rate", [("sum(increase(sh_appointments_noshow_total[$__range])) / clamp_min(sum(increase(sh_appointments_booked_total[$__range])), 1)", "")], 6, "percentunit"),
   ("stat", "Critical alerts sent", [("sum(increase(sh_lab_critical_alerts_total{status=\"sent\"}[$__range]))", "")]),
   ("stat", "Stock alerts", [("sum(increase(sh_pharmacy_stock_low_total[$__range]))", "")]),
   ("bargauge", "Bookings by channel", [("sum by (channel) (increase(sh_appointments_booked_total[$__range]))", "{{channel}}")], 8),
   ("bargauge", "Bed occupancy by ward", [("sh_beds_occupancy_ratio", "{{ward}}")], 8, "percentunit"),
   ("bargauge", "Critical alerts by status", [("sum by (status) (increase(sh_lab_critical_alerts_total[$__range]))", "{{status}}")], 8),
   ("timeseries", "OPD wait p50 by department", [("histogram_quantile(0.5, sum by (le, department) (rate(sh_opd_wait_ms_bucket[30m])))", "{{department}}")], 12, "ms"),
   ("timeseries", "Lab turnaround p95", [("histogram_quantile(0.95, sum by (le, test_group) (rate(sh_lab_turnaround_ms_bucket[30m])))", "{{test_group}}")], 12, "ms"),
   ("timeseries", "Prescriptions and invoices", [("sum(rate(sh_prescriptions_issued_total[5m]))*60", "prescriptions/min"), ("sum by (type) (rate(sh_invoices_generated_total[5m]))*60", "invoices {{type}}/min")], 24)], False),
 "4-messaging-workflow": dash("sh-messaging", "4. Messaging and Workflow", [
   ("stat", "Dead-letter messages", [("sum(max by (subscription) (sh_broker_deadletter_messages))", "")]),
   ("stat", "Oldest waiting message (s)", [("max(sh_broker_oldest_message_age_seconds)", "")], 6, "s"),
   ("stat", "Outbox backlog", [("sum(sh_outbox_backlog)", "")]),
   ("stat", "Events not dead-lettered SLO (99.9%)", [("sli:events_not_deadlettered:ratio_7d", "")], 6, "percentunit"),
   ("timeseries", "Active messages per subscription", [("max by (subscription) (sh_broker_active_messages)", "{{subscription}}")], 12),
   ("timeseries", "Publish vs consume rate", [("sum by (event_type) (rate(sh_events_published_total[5m]))", "pub {{event_type}}"), ("sum by (event_type) (rate(sh_events_consumed_total[5m]))", "con {{event_type}}")], 12),
   ("timeseries", "Event end-to-end latency p95", [("histogram_quantile(0.95, sum by (le, event_type) (rate(sh_events_latency_ms_bucket[5m])))", "{{event_type}}")], 12, "ms"),
   ("timeseries", "Dead-lettered by event and service", [("sum by (event_type, service) (increase(sh_events_dead_lettered_total[5m]))", "{{service}} {{event_type}}")], 12),
   ("bargauge", "Admission saga progress (events consumed)", [("sum by (event_type) (sh_events_consumed_total{event_type=~\"PatientAdmitted|PatientDischarged|InvoiceGenerated\"})", "{{event_type}}")], 12),
   ("table", "Failed work waiting for follow-up", [("sh_failed_work_open", "{{service}} {{kind}}")], 12)], False),
 "5-agents-llm": dash("sh-agents", "5. Agents and LLM", [
   ("stat", "Agent runs", [("sum(increase(sh_agent_runs_total[$__range]))", "")]),
   ("stat", "Guardrail blocks", [("sum(increase(sh_agent_guardrail_blocks_total[$__range]))", "")]),
   ("stat", "Agent success SLO (97%)", [("sli:agent_success:ratio_7d", "")], 6, "percentunit"),
   ("stat", "Tokens today (est. cost: x price per 1K)", [("sum(increase(sh_llm_tokens_total[1d]))", "")]),
   ("timeseries", "Runs by agent and status", [("sum by (agent, status) (rate(sh_agent_runs_total[5m]))*60", "{{agent}} {{status}}")], 12),
   ("timeseries", "Agent duration p50 / p95", [("histogram_quantile(0.5, sum by (le, agent) (rate(sh_agent_duration_ms_bucket[5m])))", "p50 {{agent}}"), ("histogram_quantile(0.95, sum by (le, agent) (rate(sh_agent_duration_ms_bucket[5m])))", "p95 {{agent}}")], 12, "ms"),
   ("bargauge", "Guardrail blocks by rule", [("sum by (rule) (increase(sh_agent_guardrail_blocks_total[$__range]))", "{{rule}}")], 8),
   ("bargauge", "Approvals by outcome", [("sum by (agent, outcome) (increase(sh_agent_approvals_total[$__range]))", "{{agent}} {{outcome}}")], 8),
   ("timeseries", "Approval wait p95", [("histogram_quantile(0.95, sum by (le, agent) (rate(sh_agent_approval_wait_ms_bucket[30m])))", "{{agent}}")], 8, "ms"),
   ("timeseries", "Tokens per agent", [("sum by (agent, kind) (rate(sh_llm_tokens_total[5m]))*60", "{{agent}} {{kind}}")], 12),
   ("timeseries", "LLM errors (429 / timeout / filter) and RAG", [("sum by (code) (rate(sh_llm_errors_total[5m]))", "llm {{code}}"), ("sum by (result) (rate(sh_rag_requests_total[5m]))", "rag {{result}}"),
                                                                ("histogram_quantile(0.95, sum by (le) (rate(sh_rag_latency_ms_bucket[5m])))", "rag p95 ms")], 12)], False),
 "6-security-audit": dash("sh-security", "6. Security and Audit", [
   ("stat", "Failed logins / token errors", [("sum(increase(sh_auth_failures_total[$__range]))", "")]),
   ("stat", "403 forbidden", [("sum(increase(sh_access_denied_total[$__range]))", "")]),
   ("stat", "Audit events", [("sum(increase(sh_audit_events_total[$__range]))", "")]),
   ("stat", "Restricted-record access", [("sum(increase(sh_restricted_access_total[$__range]))", "")]),
   ("bargauge", "403 by role and service", [("sum by (role, service) (increase(sh_access_denied_total[$__range]))", "{{role}} @ {{service}}")], 12),
   ("bargauge", "Auth failures by reason", [("sum by (reason, service) (increase(sh_auth_failures_total[$__range]))", "{{reason}} @ {{service}}")], 12),
   ("timeseries", "Access to restricted records by role", [("sum by (role) (rate(sh_restricted_access_total[5m]))*60", "{{role}}")], 12),
   ("timeseries", "After-hours restricted access (20:00-08:00 UTC)", [("sum(rate(sh_restricted_access_total[5m]))*60 and on() (hour() >= 20 or hour() < 8)", "after hours")], 12),
   ("timeseries", "Audit event volume per service", [("sum by (service) (rate(sh_audit_events_total[5m]))*60", "{{service}}")], 24)], False),
}
for name, d in D.items():
    (OUT / f"{name}.json").write_text(json.dumps(d, indent=1))
print(len(D), "dashboards")
