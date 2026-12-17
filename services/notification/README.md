# notification service
Notification service: templates, scheduling (24 h and 2 h reminders), mock SMS/email providers, delivery status,
retries, idempotent sending (dedupe key), and the 'action group' webhook that receives monitoring alerts.

Owns its own database (`data/runtime/notification.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only notification`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `POST /v1/notifications`
- `GET /v1/notifications`
- `GET /v1/notifications/{nid}`
- `POST /v1/alerts/webhook`
- `GET /v1/alerts`
