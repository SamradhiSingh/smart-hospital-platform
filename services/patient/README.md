# patient service
Patient service: registration with duplicate check and consent, contact details (scope + audit), search.

Owns its own database (`data/runtime/patient.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only patient`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `POST /v1/patients`
- `GET /v1/patients`
- `GET /v1/patients/{pid}`
- `PUT /v1/patients/{pid}`
- `GET /v1/patients/{pid}/contact`
