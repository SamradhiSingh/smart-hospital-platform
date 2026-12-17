# appointment service
Appointment service: search free slots, book (no double booking), reschedule, cancel (waiting list offer),
check-in, consultation start (OPD wait), no-show. Events via the outbox.

Owns its own database (`data/runtime/appointment.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only appointment`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `GET /v1/appointments/search`
- `POST /v1/appointments`
- `GET /v1/appointments`
- `GET /v1/appointments/{aid}`
- `PUT /v1/appointments/{aid}`
- `POST /v1/appointments/{aid}/cancel`
- `POST /v1/appointments/{aid}/checkin`
- `POST /v1/appointments/{aid}/start`
- `POST /v1/appointments/{aid}/noshow`
- `POST /v1/waiting-list`
- `GET /v1/appointments-stats`
