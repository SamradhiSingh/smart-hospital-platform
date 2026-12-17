"""Start the whole platform on your laptop: every service, the orchestrator and the agents, each as its own process.

  python run_local.py            (Ctrl + C stops everything)
  python run_local.py --reset    (delete local databases first, start fresh)

Open http://localhost:8080 for the web front end. Logs (JSON) are in data/runtime/logs/<service>.log.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from common.config import PORTS, data_dir  # noqa: E402

APPS = {name: f"services.{name}.app:app" for name in
        ["identity", "patient", "doctor_staff", "appointment", "emr", "lab", "pharmacy", "billing", "bed_ward", "notification"]}
APPS["orchestrator"] = "agents.orchestrator:app"
APPS["agents"] = "agents.host:app"
APPS["gateway"] = "services.gateway.app:app"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--only", nargs="*", help="start only these services")
    args = ap.parse_args()
    if args.reset and data_dir().exists():
        shutil.rmtree(data_dir())
    logs = data_dir() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    procs = {}
    for name, target in APPS.items():
        if args.only and name not in args.only:
            continue
        env = {**os.environ, "SERVICE_NAME": name, "PYTHONPATH": str(ROOT)}
        # LOG_TO_STDOUT=1 (in Azure): logs go to the container console, so Azure Log Analytics collects them
        f = None if os.environ.get("LOG_TO_STDOUT") else open(logs / f"{name}.log", "a", encoding="utf-8")
        host = os.environ.get("BIND_HOST", "127.0.0.1") if name == "gateway" else "127.0.0.1"  # BIND_HOST=0.0.0.0 in a container
        procs[name] = subprocess.Popen([sys.executable, "-m", "uvicorn", target, "--host", host, "--port", str(PORTS[name]),
                                        "--log-level", "warning"], cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT)
        print(f"  started {name:<13} http://127.0.0.1:{PORTS[name]}")
    print("\nWeb front end: http://localhost:8080   (Ctrl + C to stop)\n")
    try:
        while True:
            time.sleep(2)
            for n, p in procs.items():
                if p.poll() is not None:
                    print(f"  !! {n} stopped (exit {p.returncode}) - see data/runtime/logs/{n}.log")
                    procs[n] = None
            procs = {k: v for k, v in procs.items() if v}
    except KeyboardInterrupt:
        print("stopping...")
    finally:
        for p in procs.values():
            if p and p.poll() is None:
                p.send_signal(signal.SIGINT if os.name != "nt" else signal.CTRL_BREAK_EVENT) if False else p.terminate()
        for p in procs.values():
            try:
                p.wait(5)
            except Exception:
                p.kill()


if __name__ == "__main__":
    main()
