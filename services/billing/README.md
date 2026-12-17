# billing service
Billing and Insurance: charges collected from events, itemised invoices (totals reconcile, PDF stored),
payments, claim pre-check against rules and a mock insurer.

Owns its own database (`data/runtime/billing.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only billing`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `POST /v1/invoices`
- `GET /v1/invoices/{iid}`
- `GET /v1/invoices/{iid}/pdf`
- `GET /v1/charges`
- `POST /v1/payments`
- `POST /v1/claims/precheck`
- `POST /v1/claims/{cid}/submit`
