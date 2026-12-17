# identity service
Identity and Access service: sign-in, short-lived signed JWTs with a role claim, roles, sign-in audit.

Owns its own database (`data/runtime/identity.db` locally, its own PostgreSQL database on Azure).

Run alone: `python run_local.py --only identity`  ·  OpenAPI: `openapi.json` (or http://127.0.0.1:<port>/docs)

## API
- `GET /health`
- `GET /ready`
- `POST /v1/auth/login`
- `GET /v1/auth/me`
- `GET /v1/roles`
