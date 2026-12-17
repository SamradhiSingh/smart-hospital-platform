"""Structured JSON logging (section 7.4) with trace_id and correlation_id on every line. No personal data."""
from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import hmac
import json
import logging
import sys

from common.config import PATIENT_REF_HMAC_KEY

correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="")
user_role: contextvars.ContextVar[str] = contextvars.ContextVar("user_role", default="")
SERVICE = {"name": "unknown"}
_PII_KEYS = {"name", "first_name", "last_name", "phone", "email", "address", "dob", "insurance_id", "note", "notes",
             "text", "message", "prompt", "value"}


def patient_ref(patient_id: str | None) -> str | None:
    """Keyed hash so support staff can follow a case without seeing identity (section 7.12)."""
    if not patient_id:
        return None
    return "p_" + hmac.new(PATIENT_REF_HMAC_KEY.encode(), str(patient_id).encode(), hashlib.sha256).hexdigest()[:10]


def _trace_id() -> str:
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        return format(ctx.trace_id, "032x") if ctx.trace_id else ""
    except Exception:
        return ""


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"), "level": record.levelname,
               "service": SERVICE["name"], "event": getattr(record, "event", record.name),
               "trace_id": _trace_id(), "correlation_id": correlation_id.get()}
        if user_role.get():
            out["user_role"] = user_role.get()
        for k, v in (getattr(record, "fields", None) or {}).items():
            if k in _PII_KEYS:  # defence in depth: never write personal fields
                continue
            out[k] = v
        msg = record.getMessage()
        if msg and msg != out["event"]:
            out["msg"] = msg
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(service: str) -> logging.Logger:
    SERVICE["name"] = service
    root = logging.getLogger()
    if not any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        root.handlers = []
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(JsonFormatter())
        root.addHandler(h)
        root.setLevel(logging.INFO)
        for noisy in ("httpx", "uvicorn.access", "azure", "httpcore"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger(service)


_RESERVED = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "event", "fields"}


def log(event: str, level: int = logging.INFO, **fields) -> None:
    """log('appointment.booked', patient_ref=..., operation=..., duration_ms=..., status=...)
    Fields are also attached one by one, so Application Insights shows them as separate custom dimensions
    (customDimensions.event_type, .agent, ...). The PII filter applies to both paths."""
    clean = {k: v for k, v in fields.items() if k not in _PII_KEYS and v is not None}
    flat = {k: (v if isinstance(v, (str, int, float, bool)) else str(v)) for k, v in clean.items() if k not in _RESERVED}
    if user_role.get() and "user_role" not in flat:
        flat["user_role"] = user_role.get()
    logging.getLogger(SERVICE["name"]).log(level, event, extra={"event": event, "fields": clean, **flat})
