# bed_ward service
Bed and Ward: wards, beds (one patient per bed), admission, transfer, discharge, cancellation (saga compensation),
occupancy gauge per ward.

Owns its own database (`data/runtime/bed_ward.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only bed_ward`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `POST /v1/admissions`
- `POST /v1/admissions/{aid}/transfer`
- `POST /v1/admissions/{aid}/discharge`
- `POST /v1/admissions/{aid}/cancel`
- `PUT /v1/beds/{bed_id}`
- `GET /v1/beds`
- `GET /v1/occupancy`
