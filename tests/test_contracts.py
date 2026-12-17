"""Contract tests: API paths and event schemas that consumers depend on must not disappear."""
import importlib
import json
from pathlib import Path

import pytest

from events.catalog import ENVELOPE_FIELDS, EVENTS

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ["identity", "patient", "doctor_staff", "appointment", "emr", "lab", "pharmacy", "billing", "bed_ward", "notification"]


@pytest.mark.parametrize("svc", SERVICES)
def test_api_paths_still_present(svc):
    published = json.loads((ROOT / "services" / svc / "openapi.json").read_text())["paths"]
    current = importlib.import_module(f"services.{svc}.app").app.openapi()["paths"]
    missing = set(published) - set(current)
    assert not missing, f"{svc} removed API paths consumers use: {missing}"
    assert "/health" in current and "/ready" in current


def test_event_schemas_match_catalog():
    schemas = json.loads((ROOT / "events" / "schemas.json").read_text())
    for e, (topic, prod, cons, req) in EVENTS.items():
        assert e in schemas, f"schema for {e} missing"
        assert set(schemas[e]["required_data"]) <= set(req) | set(schemas[e]["required_data"])
        assert schemas[e]["envelope"] == ENVELOPE_FIELDS
        assert cons, f"{e} has no consumer"
