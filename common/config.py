"""Configuration loader: environment variables, then .env (Appendix B keys). Secrets come from Key Vault on Azure."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
except ImportError:  # pragma: no cover
    pass

# service name -> local port (gateway is the only public entry point)
PORTS = {
    "gateway": 8080, "identity": 8081, "patient": 8082, "doctor_staff": 8083, "appointment": 8084, "emr": 8085,
    "lab": 8086, "pharmacy": 8087, "billing": 8088, "bed_ward": 8089, "notification": 8090,
    "orchestrator": 8091, "agents": 8092,
}


def env(key: str, default: str = "") -> str:
    v = os.getenv(key)
    return v if v not in (None, "") else default


def env_int(key: str, default: int) -> int:
    try:
        return int(env(key, str(default)))
    except ValueError:
        return default


def data_dir() -> Path:
    p = Path(env("DATA_DIR", str(ROOT / "data" / "runtime")))
    p.mkdir(parents=True, exist_ok=True)
    return p


def service_url(name: str) -> str:
    """Internal URL of a service: <NAME>_URL env (Azure internal FQDN / compose name) or localhost port."""
    return env(f"{name.upper()}_URL", f"http://127.0.0.1:{PORTS[name]}")


JWT_SECRET = env("JWT_SECRET", "dev-only-change-me-0123456789abcdef")  # from Key Vault in Azure
JWT_ISSUER = env("JWT_ISSUER", "smart-hospital-identity")
JWT_AUDIENCE = env("JWT_AUDIENCE", "smart-hospital")
TOKEN_MINUTES = env_int("TOKEN_MINUTES", 30)
PATIENT_REF_HMAC_KEY = env("PATIENT_REF_HMAC_KEY", "dev-only-patient-ref-key")
