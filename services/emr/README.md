# emr service
Clinical Records (EMR): encounters, vitals, notes with amendment history, diagnoses, allergies, lab orders,
prescriptions, triage notes, AI summary drafts (doctor approves). Every read/write of restricted data is audited.

Owns its own database (`data/runtime/emr.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only emr`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `POST /v1/encounters`
- `GET /v1/encounters`
- `GET /v1/encounters/{eid}`
- `PUT /v1/encounters/{eid}`
- `POST /v1/encounters/{eid}/vitals`
- `GET /v1/patients/{pid}/vitals`
- `GET /v1/patients/{pid}/allergies`
- `POST /v1/encounters/{eid}/notes`
- `POST /v1/encounters/{eid}/orders`
- `POST /v1/encounters/{eid}/prescriptions`
- `GET /v1/prescriptions/{rid}`
- `POST /v1/encounters/{eid}/close`
- `POST /v1/triage-notes`
- `POST /v1/summaries`
- `POST /v1/summaries/{sid}/approve`
- `GET /v1/patients/{pid}/summary`
- `GET /v1/patients/{pid}/record`
