"""Incident drill (section 7.11): inject one of the five faults and print what to watch.

  python scripts/drill.py 1   stop the Lab Service           -> lab events back up; EventBacklog / ServiceDown alerts
  python scripts/drill.py 2   slow the Appointment database  -> BookingLatency / DatabasePressure (set DB_SLOW_MS)
  python scripts/drill.py 3   wrong Azure OpenAI deployment  -> agent LLM errors; chat falls back to a friendly reply
  python scripts/drill.py 4   20 requests with forged tokens -> 401s, sh_auth_failures, SuspiciousAccess alert, audit
  python scripts/drill.py 5   publish a malformed event      -> dead-lettered at once; DeadLetterMessages alert
Record: time injected, time the alert fired (Alertmanager / GET /api/notification/v1/alerts), time to diagnose, time to recover.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GW = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080").rstrip("/") + "/api"  # set GATEWAY_URL to test the Azure deployment


def stop(port: int):
    if os.name == "nt":
        out = subprocess.run(f"netstat -ano | findstr :{port}", shell=True, capture_output=True, text=True).stdout.split()
        pids = {out[i + 4] for i, x in enumerate(out) if x.endswith(f":{port}") and i + 4 < len(out) and out[i + 3] == "LISTENING"}
        for p in pids:
            subprocess.run(f"taskkill /PID {p} /F", shell=True)
    else:
        subprocess.run(f"pkill -f 'port {port}'", shell=True)


def main(n: int):
    t0 = time.strftime("%H:%M:%S")
    if n == 1:
        stop(8086)
        print(f"[{t0}] Lab Service stopped. Now order a lab test (scenario 2/3). Watch: Dashboard 4 active messages for 'lab' rise, "
              "alerts ServiceDown + EventBacklog. Recover: python run_local.py --only lab  -> backlog drains, no events lost.")
    elif n == 2:
        print("Restart the appointment service with a slow database:  set DB_SLOW_MS=1200  then  python run_local.py --only appointment\n"
              "Then book a few appointments. Watch: Dashboard 2 'Booking API p95' > 800 ms, Jaeger shows slow db.query spans, BookingLatency alert.")
    elif n == 3:
        print("Set CHAT_DEPLOYMENT=wrong-name in .env and restart the agents (python run_local.py --only agents orchestrator).\n"
              "Chat still answers (rule path) and sh_llm_errors rises; with LLM configured the FAQ answer falls back to the cited passage.")
    elif n == 4:
        import jwt
        forged = jwt.encode({"sub": "attacker", "role": "doctor", "aud": "smart-hospital", "iss": "smart-hospital-identity", "exp": 9999999999}, "wrong-key", algorithm="HS256")
        codes = [httpx.get(f"{GW}/patient/v1/patients/P-1001", headers={"authorization": f"Bearer {forged}"}).status_code for _ in range(20)]
        print(f"[{t0}] 20 forged-token calls -> {set(codes)} (no data returned). Watch Dashboard 6 and the SuspiciousAccess alert.")
    elif n == 5:
        from common.events import broker
        asyncio.run(broker().publish_raw("lab-events", "lab", '{"event_type": "LabOrdered", "data": {"oops": true}}'))
        print(f"[{t0}] Malformed event published to lab-events. Watch: sh_events_dead_lettered, Dashboard 4, DeadLetterMessages alert; "
              "GET /api/lab/v1/ops/failed-work (admin) lists it; other messages are unaffected.")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 5)
