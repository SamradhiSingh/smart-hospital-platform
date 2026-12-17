# Design note: Smart Hospital Platform (Milestone 3)

## 1. Architecture
```mermaid
flowchart LR
  U[Patients and staff<br/>web UI / API client] --> GW[API gateway<br/>JWT, rate limit, correlation id<br/>APIM on Azure]
  GW --> ID[identity] & PAT[patient] & DOC[doctor_staff] & APP[appointment] & EMR[emr] & LAB[lab] & PH[pharmacy] & BIL[billing] & BED[bed_ward] & NOT[notification] & ORC[orchestrator]
  subgraph Events[Broker: Service Bus topics / local broker]
    T1[(appointment-events)]:::t
    T2[(lab-events)]:::t
    T3[(prescription-events)]:::t
    T4[(ward/billing/emr events)]:::t
  end
  APP & EMR & LAB & PH & BED & BIL -- outbox relay --> Events
  Events -- subscriptions --> NOT & EMR & LAB & PH & BIL & DOC & ORC
  ORC -- A2A --> AG[agent host: concierge, triage, clinical_docs,<br/>lab_results, pharmacy_safety, billing_insurance, operations]
  AG -- MCP tools, caller's token --> APP & EMR & LAB & PH & BIL & BED
  AG -- RAG --> KB[(knowledge base<br/>AI Search / BM25)]
  AG -. optional .-> AOAI[Azure OpenAI]
  GW & ID & PAT & APP & EMR & LAB & PH & BIL & BED & NOT & ORC & AG --> OBS[OpenTelemetry traces, sh_* metrics, JSON logs<br/>Jaeger + Prometheus + Grafana / Azure Monitor]
  classDef t fill:#eef
```

## 2. Service boundaries
Ten business services + identity follow the hospital's capabilities (section 4.1). Each owns its data (separate database file locally, one PostgreSQL database per service on Azure); nothing joins across services. **APIs for questions** (appointment asks doctor_staff for a slot), **events for facts** (AppointmentBooked, LabResultReady ...). Slots belong to doctor_staff; bookings belong to appointment, which is why double booking is prevented in appointment by a partial unique index on the slot (T1: 20 parallel requests -> 1 x 201, 19 x 409).

## 3. Event design
Common envelope (section 4.3) with event_id, correlation_id, W3C traceparent and a keyed-hash patient_ref (no names, no clinical text). **Outbox**: the business row and the event are written in one transaction; a relay publishes every 0.5 s. **Idempotent consumers**: processed event ids are stored; duplicates are acknowledged and ignored. **Retries** with exponential backoff, max delivery 5, then **dead-letter** + failed_work row + alert; malformed (poison) messages are dead-lettered at once (drill 5). **Saga** (choreography) admission -> charges -> discharge -> invoice; compensation: a cancelled admission publishes PatientDischarged{cancelled:true} and billing voids its unbilled charges. The local broker is a SQLite file standing in for Service Bus with the same semantics; `SERVICEBUS_NAMESPACE` switches to Service Bus (adapter written, not exercised against Azure).

## 4. Agent safety decisions
See agents/README.md. Key choices: the red-flag check is a rule that runs **before** any model; triage output is limited to urgency + department + reasons + disclaimer; agents act with the caller's identity through MCP tools, so a patient's agent cannot see another patient's data even if the model is tricked; write tools need confirmation (concierge) or human approval (summaries, explanations, pharmacy, claims); no agent has a tool to submit claims or approve its own drafts.

## 5. Security and privacy (section 6) and regulatory mapping
JWT (short lifetime) checked at the gateway **and** in every service (role + patient scope, deny by default, 401/403 audited); append-only audit table per service (triggers block UPDATE/DELETE) for every restricted read/write; contact details masked for clinical roles; telemetry pseudonymised (patient_ref = HMAC), log formatter drops personal fields; Key Vault + managed identity on Azure; only the gateway has external ingress. Supports DPDP Act / HIPAA / GDPR principles (purpose limitation via `purpose` in audit, minimisation, access control, accountability) - no real compliance is claimed. Retention: operational logs 30 days, audit kept separately; deletion procedure: pseudonymise patient rows and keep audit.

## 6. What monitoring revealed while building
- The pharmacy agent sometimes ran before the pharmacy service had queued the prescription (both consume PrescriptionIssued): `agent.failed ToolError` in the logs and Dashboard 5. Fix: short retry in the agent and broker redelivery for failed event-driven agent runs.
- Discharged beds stayed in "cleaning" forever, so admissions failed with NO_BED after a few runs (visible as 409s on Dashboard 2). Fix: beds return to available (housekeeping is out of scope).
- A PII mask mistook dates for phone numbers (seen in agent replies). Fix: stricter pattern + unit test.

## 7. Foundry-hosted agent vs self-hosted (Phase 14.4)
`infra/foundry_agent.py` registers the Billing and Insurance agent in Foundry Agent Service with the billing MCP server as its tool. Expected trade-offs (to be measured on Azure): Foundry gives managed hosting, built-in tracing in the Foundry portal and less code, but less control over guardrails between steps and an extra network hop (latency); self-hosted (LangGraph) gives full control of approval interrupts, guardrails and metrics in our own dashboards. Not executed against a real Foundry project in this build. The optional Microsoft Agent Framework track was not done.

## 8. Trade-offs and improvements
SQLite per service locally (PostgreSQL on Azure via the same SQL; switching needs a driver + `DATABASE_URL` - not done in this build); HS256 shared JWT secret (RS256 + JWKS or Entra ID is the next step); one agent host process locally (separate containers per agent on Azure); golden sets of 10, not 50, per agent; dashboards are Grafana (Azure Workbooks equivalents via the KQL query pack).
