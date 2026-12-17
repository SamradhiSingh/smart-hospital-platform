"""Dr Asha Rao orders a potassium test for a patient, so the lab technician screen has a sample waiting.
Usage: python scripts/order_test.py [patient_id] [test]   (defaults: P-1001 potassium)"""
import sys

sys.path.insert(0, ".")
from scripts.run_scenarios import api  # noqa: E402

pid = sys.argv[1] if len(sys.argv) > 1 else "P-1001"
test = sys.argv[2] if len(sys.argv) > 2 else "potassium"
enc, _ = api("drrao", "POST", "/emr/v1/encounters", json={"patient_id": pid, "department": "general_medicine"})
order, _ = api("drrao", "POST", f"/emr/v1/encounters/{enc['encounter_id']}/orders", json={"tests": [test]})
print(f"Ordered {test} for {pid}: {order['order_id']}. Refresh the Lab technician screen.")
