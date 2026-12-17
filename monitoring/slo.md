# Service level objectives (section 7.8)
Recording rules in `prometheus/slo_rules.yml`; tiles on dashboards 1, 4 and 5.

| SLI | Target | Window | Rule |
|---|---|---|---|
| Gateway availability | 99.5% | 30 d | sli:gateway_availability:ratio_30d |
| Booking requests faster than 800 ms | 95% | 30 d | sli:booking_fast:ratio_30d |
| Booking requests non-5xx | 99% | 30 d | sli:booking_success:ratio_30d |
| Lab results to EMR within 60 s | 95% | 7 d | sh_events_latency_ms{event_type="LabResultReady"} p95 (dashboard 4) |
| Critical lab alerts to a doctor within 1 min | 99% | 7 d | sli:critical_alert_delivered:ratio_7d (scenario 3 measured 0.8 s) |
| Events processed without dead-lettering | 99.9% | 7 d | sli:events_not_deadlettered:ratio_7d |
| Agent requests without system error | 97% | 7 d | sli:agent_success:ratio_7d |
| Time to detect a simulated incident | <= 5 min | per drill | drill report |
