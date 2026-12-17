# doctor_staff service
Doctor and Staff service: departments, doctors, weekly availability and slots (create, block, query).

Owns its own database (`data/runtime/doctor_staff.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only doctor_staff`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `GET /v1/departments`
- `GET /v1/doctors`
- `GET /v1/doctors/{doctor_id}/slots`
- `GET /v1/slots`
- `POST /v1/slots`
- `GET /v1/slots/{slot_id}`
- `PUT /v1/slots/{slot_id}/block`
