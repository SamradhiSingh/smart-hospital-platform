# pharmacy service
Pharmacy and Inventory: verification queue (from PrescriptionIssued), safety warnings from the Pharmacy Safety
Agent, pharmacist approve/override with reason, dispensing, stock and reorder alerts.

Owns its own database (`data/runtime/pharmacy.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only pharmacy`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `GET /v1/pharmacy/queue`
- `GET /v1/pharmacy/{rid}`
- `POST /v1/pharmacy/{rid}/warnings`
- `POST /v1/pharmacy/{rid}/verify`
- `POST /v1/dispense`
- `GET /v1/stock`
