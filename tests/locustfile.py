"""Load test (section 10.1): booking and check-in under load; compare p95 with the 800 ms SLO.
  locust -f tests/locustfile.py --host http://localhost:8080 -u 200 -r 20 -t 10m --headless --csv data/runtime/load"""
import datetime as dt
import random

from locust import HttpUser, between, task


class Reception(HttpUser):
    wait_time = between(0.5, 2)

    def on_start(self):
        t = self.client.post("/api/identity/v1/auth/login", json={"username": "reception", "password": "Passw0rd!"}).json()["access_token"]
        self.h = {"authorization": f"Bearer {t}"}

    @task(5)
    def search(self):
        day = (dt.date.today() + dt.timedelta(days=random.randint(1, 6))).isoformat()
        self.client.get("/api/appointment/v1/appointments/search", params={"department": random.choice(["dermatology", "cardiology", "general_medicine"]), "date": day},
                        headers=self.h, name="search slots")

    @task(1)
    def book(self):
        day = (dt.date.today() + dt.timedelta(days=random.randint(1, 6))).isoformat()
        s = self.client.get("/api/appointment/v1/appointments/search", params={"department": "orthopaedics", "date": day}, headers=self.h, name="search slots").json()
        if s.get("slots"):
            with self.client.post("/api/appointment/v1/appointments", json={"slot_id": random.choice(s["slots"])["slot_id"], "patient_id": "P-1002",
                                  "channel": "reception"}, headers=self.h, name="book", catch_response=True) as r:
                if r.status_code == 409:
                    r.success()  # expected under contention
