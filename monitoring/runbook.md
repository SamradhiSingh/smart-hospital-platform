# Runbook (section 7.11)
Every alert in `prometheus/alerts.yml` (and `infra/alerts.sh` on Azure) links to a section here. Tools: Grafana (http://localhost:3002), Jaeger traces (http://localhost:16686), JSON logs (`data/runtime/logs/<service>.log`, or Log Analytics on Azure), received alerts (`GET /api/notification/v1/alerts` as sre). Follow one flow with its correlation id: `grep c-8841 data/runtime/logs/*.log` (KQL query 3 on Azure).

## Service down or high failure rate
- Meaning: a service has no healthy instance, or more than 5% of its requests fail. Users may not book / see results.
- Confirm: Dashboard 1 (up, failure rate per service), Dashboard 2 (error codes by operation); Jaeger: search the service, look for red spans; recent deploy?
- Mitigate: restart (`python run_local.py --only <service>` / new Container Apps revision); roll back to the previous revision; scale up.
- Escalate: service owner.

## Dead-letter messages
- Meaning: an event could not be processed after 5 deliveries, or was malformed.
- Confirm: Dashboard 4; `GET /api/<service>/v1/ops/failed-work` (admin/sre) shows the error code and reason. One bad message, or a broken consumer (many)?
- Mitigate: fix the consumer or the data; replay with `POST /api/<service>/v1/ops/failed-work/{id}/redrive`.
- Escalate: service owner.

## Event backlog
- Meaning: events for lab / pharmacy / orchestrator wait more than 2 minutes.
- Confirm: Dashboard 4 active messages per subscription and oldest age; is the consumer up (Dashboard 1)? slow database (Dashboard 2)?
- Mitigate: start/scale the consumer; fix the slow query; pause producers if needed. Backlog drains on its own once the consumer is back; no events are lost (outbox + broker).
- Escalate: platform owner.

## Critical lab alert late
- Meaning: a critical value was not acknowledged by a doctor within the target (CRITICAL_ACK_TARGET_MIN, default 15).
- Confirm: `GET /api/lab/v1/lab/critical`; trace the flow: Jaeger search `event_type=CriticalLabValueDetected` -> lab_results agent -> notification.
- Mitigate: re-send manually (`POST /api/notification/v1/notifications` template critical_lab_value), **call the doctor**, fix the failing hop.
- Escalate: clinical lead and service owner.

## Booking latency and database pressure
- Confirm: Dashboard 2 booking p95 and database query p95; Jaeger: slow `db.query` spans under `POST /v1/appointments`.
- Mitigate: remove the cause (drill 2: unset DB_SLOW_MS), add an index, scale; compare dashboards before/after.
- Escalate: service owner.

## LLM throttling
- Confirm: Dashboard 5 `sh_llm_errors{code="429"}`, tokens per agent; Azure OpenAI quota.
- Mitigate: reduce parallelism, raise capacity; agents already fall back to the rule/template path (booking keeps working).
- Escalate: platform owner.

## Guardrail spike
- Confirm: Dashboard 5 guardrail blocks by rule; sample the blocked requests in logs (`agent.run` status blocked, rule) - an attack, or a rule that is too broad?
- Mitigate: block the source (gateway rate limit), or tune the rule and re-run `python -m agents.evaluation.run_eval`.

## Suspicious access
- Confirm: Dashboard 6 (403 by role and service, failed logins); audit trail `GET /api/<service>/v1/ops/audit` (admin): who, which role, which records, when.
- Mitigate: disable the account (identity `users.active=0`) or rotate JWT_SECRET; confirm no data was returned (status 401/403 only).
- Escalate: security contact.

## Agent failures
- Confirm: Dashboard 5 runs by status; agent host log `agent.failed` with error_code; is a downstream service down (ToolError)?
- Mitigate: fix the dependency; event-driven agent tasks are redelivered automatically (failed run -> broker retry -> DLQ).

## Approvals waiting / expired
- Confirm: `GET /api/orchestrator/v1/approvals` per role; failed-work kind `expired_approval`.
- Mitigate: page the on-duty role; expired items are listed for follow-up.
