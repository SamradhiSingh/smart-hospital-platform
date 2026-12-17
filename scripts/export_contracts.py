"""Write OpenAPI documents (services/<name>/openapi.json) and event schemas (events/schemas.json). Run after API changes;
tests/test_contracts.py fails if a service drops a path or an event loses a required field that consumers rely on."""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
import importlib  # noqa: E402

from events.catalog import ENVELOPE_FIELDS, EVENTS  # noqa: E402

for s in ["identity", "patient", "doctor_staff", "appointment", "emr", "lab", "pharmacy", "billing", "bed_ward", "notification"]:
    app = importlib.import_module(f"services.{s}.app").app
    (ROOT / "services" / s / "openapi.json").write_text(json.dumps(app.openapi(), indent=1))
schemas = {e: {"topic": t, "producer": p, "consumers": c, "envelope": ENVELOPE_FIELDS, "required_data": req,
               "example": {"event_id": "uuid", "event_type": e, "event_version": 1, "occurred_at": "2026-12-17T09:14:22Z", "producer": f"{p}-service",
                           "correlation_id": "c-8841", "traceparent": "00-<trace>-<span>-01", "patient_ref": "p_7f3a91", "data": {k: "..." for k in req}}}
           for e, (t, p, c, req) in EVENTS.items()}
(ROOT / "events" / "schemas.json").write_text(json.dumps(schemas, indent=1))
print("contracts written")
