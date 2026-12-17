"""Tracing and metrics (section 7).

Traces: OpenTelemetry. Exported to Application Insights when APPLICATIONINSIGHTS_CONNECTION_STRING is set,
otherwise to OTLP (Jaeger locally) when OTEL_EXPORTER_OTLP_ENDPOINT is set. FastAPI and httpx are auto-instrumented;
event.publish / event.consume / agent.run / guardrail.check / rag.retrieve / llm.call / tool.call / approval.wait /
db.query are created by the shared code.

Metrics: the custom catalogue of section 7.3. Prometheus cannot use dots, so sh.appointments.booked is exposed as
sh_appointments_booked_total (same meaning, same dimensions) on every service's /metrics page.
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from opentelemetry import propagate, trace
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

_DONE = {"v": False}
tracer = trace.get_tracer("smarthospital")


def setup_telemetry(service: str, app=None) -> None:
    if not _DONE["v"]:
        os.environ.setdefault("OTEL_SERVICE_NAME", service)  # becomes the cloud role name
        conn = os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING")
        if conn:
            from azure.monitor.opentelemetry import configure_azure_monitor

            configure_azure_monitor(connection_string=conn)
        else:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider = TracerProvider(resource=Resource.create({"service.name": service}))
            endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
            if endpoint:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces")))
            trace.set_tracer_provider(provider)
        try:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

            HTTPXClientInstrumentor().instrument()
        except Exception:
            pass
        _DONE["v"] = True
    if app is not None:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app, excluded_urls="health,ready,metrics")
        except Exception:
            pass


@contextmanager
def span(name: str, **attrs):
    with tracer.start_as_current_span(name) as s:
        for k, v in attrs.items():
            if v is not None:
                s.set_attribute(k, v if isinstance(v, (str, int, float, bool)) else str(v))
        try:
            yield s
        except Exception as e:
            s.record_exception(e)
            s.set_attribute("error_code", getattr(e, "code", type(e).__name__))
            s.set_status(trace.Status(trace.StatusCode.ERROR))
            raise


def current_traceparent() -> str:
    carrier: dict = {}
    propagate.inject(carrier)
    return carrier.get("traceparent", "")


def context_from_traceparent(tp: str):
    return propagate.extract({"traceparent": tp}) if tp else None


# ---- custom metrics (section 7.3) ------------------------------------------------------------------
MS = (25, 50, 100, 200, 400, 800, 1500, 3000, 5000, 10000, 30000, 60000, 300000)
appointments_booked = Counter("sh_appointments_booked", "Appointments booked", ["channel", "department"])
appointments_noshow = Counter("sh_appointments_noshow", "No-shows", ["department"])
opd_wait_ms = Histogram("sh_opd_wait_ms", "Check-in to consultation start", ["department"], buckets=MS + (900000, 1800000, 3600000))
lab_turnaround_ms = Histogram("sh_lab_turnaround_ms", "Lab order to result", ["test_group"], buckets=MS + (900000, 3600000))
lab_critical_alerts = Counter("sh_lab_critical_alerts", "Critical-value handling", ["status"])
prescriptions_issued = Counter("sh_prescriptions_issued", "Prescriptions issued")
pharmacy_stock_low = Counter("sh_pharmacy_stock_low", "Stock below reorder level", ["category"])
beds_occupancy_ratio = Gauge("sh_beds_occupancy_ratio", "Bed occupancy", ["ward"])
invoices_generated = Counter("sh_invoices_generated", "Invoices", ["type"])
events_published = Counter("sh_events_published", "Events published", ["event_type", "service"])
events_consumed = Counter("sh_events_consumed", "Events consumed", ["event_type", "service"])
events_dead_lettered = Counter("sh_events_dead_lettered", "Events dead-lettered", ["event_type", "service"])
events_latency_ms = Histogram("sh_events_latency_ms", "Publish to consume latency", ["event_type"], buckets=MS)
outbox_backlog = Gauge("sh_outbox_backlog", "Unsent outbox rows", ["service"])
broker_active = Gauge("sh_broker_active_messages", "Messages waiting per subscription", ["subscription"])
broker_dead = Gauge("sh_broker_deadletter_messages", "Dead-letter messages per subscription", ["subscription"])
broker_oldest_s = Gauge("sh_broker_oldest_message_age_seconds", "Oldest waiting message age", ["subscription"])
agent_runs = Counter("sh_agent_runs", "Agent runs", ["agent", "status"])
agent_duration_ms = Histogram("sh_agent_duration_ms", "Agent response time", ["agent"], buckets=MS)
agent_guardrail_blocks = Counter("sh_agent_guardrail_blocks", "Guardrail blocks", ["agent", "rule"])
agent_approvals = Counter("sh_agent_approvals", "Human approvals", ["agent", "outcome"])
agent_approval_wait_ms = Histogram("sh_agent_approval_wait_ms", "Approval wait", ["agent"], buckets=MS + (900000, 3600000))
llm_tokens = Counter("sh_llm_tokens", "LLM tokens", ["deployment", "kind", "agent"])
llm_errors = Counter("sh_llm_errors", "LLM errors", ["code"])
rag_requests = Counter("sh_rag_requests", "RAG retrievals", ["result"])
rag_latency_ms = Histogram("sh_rag_latency_ms", "RAG latency", buckets=MS)
auth_failures = Counter("sh_auth_failures", "Auth failures", ["reason", "service"])
access_denied = Counter("sh_access_denied", "Forbidden (403) by role and service", ["role", "service"])
restricted_access = Counter("sh_restricted_access", "Reads/writes of restricted data", ["role", "service", "action"])
audit_events = Counter("sh_audit_events", "Audit events written", ["service"])
http_requests = Counter("sh_http_requests", "HTTP requests (RED)", ["service", "route", "method", "status"])
http_duration_ms = Histogram("sh_http_duration_ms", "HTTP request duration", ["service", "route", "method"], buckets=MS)
dependency_failures = Counter("sh_dependency_failures", "Outbound call failures", ["service", "target", "code"])
circuit_open = Counter("sh_circuit_breaker_open", "Circuit breaker opened", ["service", "target"])
db_query_ms = Histogram("sh_db_query_ms", "Database query duration", ["service", "statement"], buckets=(1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 3000))
failed_work = Gauge("sh_failed_work_open", "Failures waiting for follow-up", ["service", "kind"])
notifications_sent = Counter("sh_notifications", "Notifications", ["channel", "status"])


def metrics_response():
    from fastapi.responses import Response

    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
