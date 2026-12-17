# Backlog, ownership and Definition of Done (Phase 1)
## Epics -> stories (section 2)
| Epic | Stories | Status |
|---|---|---|
| Identity & access | IAM-1 | done |
| Patients | PAT-1, PAT-2 | done |
| Scheduling | DOC-1, APP-1, APP-2, APP-3 | done (waiting-list offer logged; patient offer message is a stretch) |
| Clinical | EMR-1, EMR-2, LAB-1, PHA-1 | done |
| Billing & beds | BIL-1, BIL-2, BED-1 | done |
| Notifications | NOT-1 | done (mock provider, retries, idempotent) |
| Agents | AG-1 ... AG-7 | done |
| Observability | section 7 | done locally (Prometheus/Grafana/Jaeger); Azure Monitor scripts provided |
## Ownership (fill in your team)
| Area | Owner |
|---|---|
| identity, patient, doctor_staff, appointment | |
| emr, lab, pharmacy | |
| billing, bed_ward, notification, gateway | |
| agents, orchestrator, RAG, guardrails | |
| platform: Azure, CI/CD | |
| observability: dashboards, alerts, runbook | |
## Definition of Done
Tests green (unit, contract, acceptance) · /health and /ready · telemetry (traces, sh_* metrics, JSON logs with correlation id, no personal data) · README · OpenAPI exported (`scripts/export_contracts.py`) · input validation + role checks inside the service · reviewed pull request.
