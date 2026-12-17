# lab service
Lab service: orders from LabOrdered, results with reference ranges, abnormal/critical flags, critical-value alerts
(sent / acknowledged / late), turnaround metric, release to patient after doctor approval.

Owns its own database (`data/runtime/lab.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only lab`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `GET /v1/lab/orders`
- `GET /v1/lab/reference-ranges/{test}`
- `POST /v1/lab/orders/{oid}/results`
- `GET /v1/lab/results/{oid}`
- `POST /v1/lab/results/{oid}/release`
- `POST /v1/lab/critical/{aid}/delivered`
- `POST /v1/lab/critical/{aid}/ack`
- `GET /v1/lab/critical`
- `GET /v1/lab/stats`
