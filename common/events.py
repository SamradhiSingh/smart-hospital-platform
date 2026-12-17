"""Events: envelope (section 4.3), outbox, relay, broker and idempotent consumers.

Broker: Azure Service Bus topics/subscriptions when SERVICEBUS_NAMESPACE is set (managed identity); otherwise a local
broker (SQLite file standing in for Service Bus) with the same behaviour: one subscription per consuming service,
peek-lock, retries with backoff, max delivery count, dead-letter queue and replay.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import sqlite3
import threading
import time
import uuid

from opentelemetry import context as otel_context

from common.config import data_dir, env
from common.logs import SERVICE, correlation_id, log, patient_ref
from common.telemetry import (broker_active, broker_dead, broker_oldest_s, context_from_traceparent, current_traceparent,
                              events_consumed, events_dead_lettered, events_latency_ms, events_published, failed_work,
                              outbox_backlog, span)
from events.catalog import ENVELOPE_FIELDS, EVENTS, MAX_DELIVERY, subscribers, subscriptions_of, topic


def envelope(event_type: str, data: dict, patient_id: str | None = None) -> dict:
    if event_type not in EVENTS:
        raise ValueError(f"unknown event type {event_type}")
    return {"event_id": str(uuid.uuid4()), "event_type": event_type, "event_version": 1,
            "occurred_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "producer": f"{SERVICE['name']}-service", "correlation_id": correlation_id.get() or f"c-{uuid.uuid4().hex[:8]}",
            "traceparent": current_traceparent(), "patient_ref": patient_ref(patient_id), "data": data}


def add_to_outbox(db, event_type: str, data: dict, patient_id: str | None = None) -> str:
    """Call inside the same db.tx() as the business change (outbox pattern)."""
    env_ = envelope(event_type, data, patient_id)
    db.exec("INSERT INTO outbox (event_id, event_type, payload, created_at) VALUES (?,?,?,?)",
            env_["event_id"], event_type, json.dumps(env_), time.time())
    return env_["event_id"]


# ---------------------------------------------------------------- local broker (stand-in for Service Bus)
class LocalBroker:
    def __init__(self):
        from pathlib import Path

        bdir = Path(env("BROKER_DIR", str(data_dir())))
        bdir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(bdir / "broker.db", check_same_thread=False, isolation_level=None, timeout=15)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()
        self.conn.executescript("""CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT,
            subscription TEXT, event_type TEXT, event_id TEXT, body TEXT, delivery_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'active', enqueued_at REAL, available_at REAL, last_error TEXT);
            CREATE INDEX IF NOT EXISTS ix_sub ON messages(subscription, status, available_at);""")

    def _x(self, sql, *a):
        with self.lock:
            return self.conn.execute(sql, a).fetchall()

    async def publish(self, env_: dict) -> None:
        now = time.time()
        subs = subscribers(env_["event_type"])
        with self.lock:
            self.conn.executemany("INSERT INTO messages (topic, subscription, event_type, event_id, body, enqueued_at, available_at) "
                                  "VALUES (?,?,?,?,?,?,?)", [(topic(env_["event_type"]), s, env_["event_type"], env_["event_id"],
                                                             json.dumps(env_), now, now) for s in subs])

    async def publish_raw(self, topic_name: str, subscription: str, body: str) -> None:
        """Used by the drill to inject a malformed message."""
        now = time.time()
        self._x("INSERT INTO messages (topic, subscription, event_type, event_id, body, enqueued_at, available_at) VALUES (?,?,?,?,?,?,?)",
                topic_name, subscription, "unknown", str(uuid.uuid4()), body, now, now)

    async def receive(self, subscription: str, n: int = 20, lock_s: float = 30) -> list[dict]:
        now = time.time()
        with self.lock:
            rows = self.conn.execute("SELECT id, body, delivery_count, enqueued_at FROM messages WHERE subscription=? AND status='active' "
                                     "AND available_at<=? ORDER BY id LIMIT ?", (subscription, now, n)).fetchall()
            if rows:
                self.conn.executemany("UPDATE messages SET available_at=?, delivery_count=delivery_count+1 WHERE id=?",
                                      [(now + lock_s, r[0]) for r in rows])
        return [{"id": r[0], "body": r[1], "delivery_count": r[2] + 1, "enqueued_at": r[3]} for r in rows]

    async def complete(self, msg) -> None:
        self._x("UPDATE messages SET status='done' WHERE id=?", msg["id"])

    async def abandon(self, msg, error: str) -> bool:
        """Retry with exponential backoff; returns True if the message was dead-lettered."""
        if msg["delivery_count"] >= MAX_DELIVERY:
            await self.dead_letter(msg, error)
            return True
        self._x("UPDATE messages SET available_at=?, last_error=? WHERE id=?", time.time() + min(2 ** msg["delivery_count"], 30),
                error[:300], msg["id"])
        return False

    async def dead_letter(self, msg, error: str) -> None:
        self._x("UPDATE messages SET status='dead', last_error=? WHERE id=?", error[:300], msg["id"])

    def stats(self) -> list[dict]:
        rows = self._x("SELECT subscription, SUM(status='active'), SUM(status='dead'), MIN(CASE WHEN status='active' THEN enqueued_at END) "
                       "FROM messages GROUP BY subscription")
        now = time.time()
        return [{"subscription": r[0], "active": r[1] or 0, "dead": r[2] or 0, "oldest_age_s": round(now - r[3], 1) if r[3] else 0}
                for r in rows]

    def dead_letters(self, subscription: str | None = None) -> list[dict]:
        q = "SELECT id, subscription, event_type, event_id, delivery_count, last_error, enqueued_at FROM messages WHERE status='dead'"
        rows = self._x(q + (" AND subscription=?" if subscription else ""), *([subscription] if subscription else []))
        return [dict(zip(["id", "subscription", "event_type", "event_id", "delivery_count", "last_error", "enqueued_at"], r)) for r in rows]

    def replay(self, message_id: int) -> None:
        self._x("UPDATE messages SET status='active', delivery_count=0, available_at=? WHERE id=? AND status='dead'", time.time(), message_id)


class ServiceBusBroker:  # pragma: no cover - needs Azure
    """Azure Service Bus: one topic per domain, one subscription per consuming service with a SQL filter on event_type
    (created by infra/deploy.sh). Auth with managed identity (DefaultAzureCredential)."""

    def __init__(self, namespace: str):
        from azure.identity.aio import DefaultAzureCredential
        from azure.servicebus.aio import ServiceBusClient

        self.client = ServiceBusClient(f"{namespace}.servicebus.windows.net", DefaultAzureCredential())
        self.receivers: dict = {}

    async def publish(self, env_: dict) -> None:
        from azure.servicebus import ServiceBusMessage

        async with self.client.get_topic_sender(topic(env_["event_type"])) as s:
            await s.send_messages(ServiceBusMessage(json.dumps(env_), message_id=env_["event_id"],
                                                    application_properties={"event_type": env_["event_type"]}))

    async def receive(self, subscription: str, n: int = 20, lock_s: float = 30) -> list[dict]:
        out = []
        for t in sorted({topic(e) for e in subscriptions_of(subscription)}):
            r = self.receivers.get(t) or self.client.get_subscription_receiver(t, subscription)
            self.receivers[t] = r
            for m in await r.receive_messages(max_message_count=n, max_wait_time=1):
                out.append({"id": m, "receiver": r, "body": str(m), "delivery_count": m.delivery_count,
                            "enqueued_at": m.enqueued_time_utc.timestamp()})
        return out

    async def complete(self, msg) -> None:
        await msg["receiver"].complete_message(msg["id"])

    async def abandon(self, msg, error: str) -> bool:
        await msg["receiver"].abandon_message(msg["id"])  # Service Bus dead-letters after MaxDeliveryCount
        return msg["delivery_count"] >= MAX_DELIVERY

    async def dead_letter(self, msg, error: str) -> None:
        await msg["receiver"].dead_letter_message(msg["id"], reason=error[:100])

    def stats(self) -> list[dict]:
        return []  # use Service Bus platform metrics in Azure Monitor


_broker = {"b": None}


def broker():
    if _broker["b"] is None:
        ns = env("SERVICEBUS_NAMESPACE")
        _broker["b"] = ServiceBusBroker(ns) if ns else LocalBroker()
    return _broker["b"]


# ---------------------------------------------------------------- relay and consumer loops
async def relay_outbox(db) -> int:
    rows = db.all("SELECT event_id, event_type, payload FROM outbox WHERE status='pending' ORDER BY created_at LIMIT 50")
    for r in rows:
        env_ = json.loads(r["payload"])
        ctx = context_from_traceparent(env_.get("traceparent"))
        token = otel_context.attach(ctx) if ctx else None
        try:
            with span("event.publish", event_type=r["event_type"], event_id=r["event_id"], topic=topic(r["event_type"])):
                await broker().publish(env_)
            db.exec("UPDATE outbox SET status='sent', sent_at=? WHERE event_id=?", time.time(), r["event_id"])
            events_published.labels(r["event_type"], SERVICE["name"]).inc()
            log("event.published", event_type=r["event_type"], event_id=r["event_id"], correlation_id_evt=env_["correlation_id"])
        except Exception as e:
            log("event.publish_failed", level=40, error_code="EVENT_PUBLISH_FAILED", event_type=r["event_type"], exception=type(e).__name__)
            break
        finally:
            if token:
                otel_context.detach(token)
    outbox_backlog.labels(SERVICE["name"]).set(db.one("SELECT COUNT(*) n FROM outbox WHERE status='pending'")["n"])
    return len(rows)


def validate_envelope(env_: dict) -> None:
    missing = [f for f in ENVELOPE_FIELDS if f not in env_]
    if missing:
        raise ValueError(f"envelope missing {missing}")
    if env_["event_type"] not in EVENTS:
        raise ValueError(f"unknown event type {env_['event_type']}")
    need = EVENTS[env_["event_type"]][3]
    absent = [k for k in need if k not in (env_.get("data") or {})]
    if absent:
        raise ValueError(f"{env_['event_type']} data missing {absent}")


async def consume_once(db, handlers: dict) -> int:
    b, svc = broker(), SERVICE["name"]
    msgs = await b.receive(svc)
    for m in msgs:
        try:
            env_ = json.loads(m["body"])
            validate_envelope(env_)
        except Exception as e:  # poison message: dead-letter at once, never retry
            await b.dead_letter(m, f"malformed: {e}")
            events_dead_lettered.labels("malformed", svc).inc()
            db.exec("INSERT INTO failed_work (kind, ref, error_code, detail, created_at) VALUES (?,?,?,?,?)",
                    "dead_lettered_event", str(m.get("id")), "EVENT_DEAD_LETTER", str(e)[:200], time.time())
            log("event.dead_lettered", level=40, error_code="EVENT_DEAD_LETTER", reason="malformed")
            continue
        et, eid = env_["event_type"], env_["event_id"]
        ctx = context_from_traceparent(env_.get("traceparent"))
        token = otel_context.attach(ctx) if ctx else None  # continue the producer's trace across the queue
        correlation_id.set(env_.get("correlation_id", ""))
        try:
            with span("event.consume", event_type=et, event_id=eid, delivery_count=m["delivery_count"]):
                if db.one("SELECT 1 x FROM processed_events WHERE event_id=?", eid):  # duplicate delivery
                    await b.complete(m)
                    log("event.duplicate_ignored", event_type=et, event_id=eid)
                    continue
                handler = handlers.get(et)
                if handler:
                    await handler(env_)
                db.exec("INSERT OR IGNORE INTO processed_events VALUES (?,?,?)", eid, et, time.time())
                await b.complete(m)
                events_consumed.labels(et, svc).inc()
                events_latency_ms.labels(et).observe(max(time.time() - m["enqueued_at"], 0) * 1000)
                log("event.consumed", event_type=et, event_id=eid, delivery_count=m["delivery_count"])
        except Exception as e:
            dead = await b.abandon(m, f"{type(e).__name__}: {e}")
            if dead:
                events_dead_lettered.labels(et, svc).inc()
                db.exec("INSERT INTO failed_work (kind, ref, error_code, detail, created_at) VALUES (?,?,?,?,?)",
                        "dead_lettered_event", eid, "EVENT_DEAD_LETTER", type(e).__name__, time.time())
            log("event.consume_failed", level=40, error_code="EVENT_DEAD_LETTER" if dead else "DEP_UNAVAILABLE",
                event_type=et, event_id=eid, delivery_count=m["delivery_count"], exception=type(e).__name__)
        finally:
            if token:
                otel_context.detach(token)
    return len(msgs)


def update_broker_gauges() -> None:
    try:
        for s in broker().stats():
            broker_active.labels(s["subscription"]).set(s["active"])
            broker_dead.labels(s["subscription"]).set(s["dead"])
            broker_oldest_s.labels(s["subscription"]).set(s["oldest_age_s"])
    except Exception:
        pass


async def background_loops(db, handlers: dict, stop: asyncio.Event, extra=None) -> None:
    """Outbox relay + consumer + (optional) periodic job, every 0.5 s, until stop is set."""
    while not stop.is_set():
        try:
            await relay_outbox(db)
            if handlers:
                await consume_once(db, handlers)
            if extra:
                await extra()
            failed_work.labels(SERVICE["name"], "open").set(db.one("SELECT COUNT(*) n FROM failed_work WHERE status='open'")["n"])
        except Exception as e:  # keep looping; the error is logged and counted
            log("background.error", level=40, exception=type(e).__name__, msg_detail=str(e)[:200])
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass
