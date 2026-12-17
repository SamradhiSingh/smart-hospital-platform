"""Database per service. Locally each service has its own SQLite file in DATA_DIR (no service can see another's);
schema migrations are numbered SQL scripts in each service (migrations list), applied in order and recorded.
Every query gets a db.query span (statement type only, never values) and a duration metric."""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from opentelemetry import trace

from common.config import data_dir, env_int
from common.logs import SERVICE
from common.telemetry import db_query_ms, span


SLOW_MS = env_int("DB_SLOW_MS", 0)


class DB:
    def __init__(self, service: str, migrations: list[str]):
        self.path: Path = data_dir() / f"{service}.db"
        self.service = service
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate(list(enumerate(migrations, 1)) + [(1000 + j, m) for j, m in enumerate(COMMON_MIGRATIONS, 1)])

    def _migrate(self, migrations: list[tuple[int, str]]) -> None:
        self.conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL)")
        done = {r[0] for r in self.conn.execute("SELECT version FROM schema_migrations")}
        for key, sql in migrations:
            if key in done:
                continue
            self.conn.executescript(sql)
            self.conn.execute("INSERT INTO schema_migrations VALUES (?, ?)", (key, time.time()))

    def _run(self, sql: str, args=(), many=False):
        stmt = sql.strip().split()[0].upper()
        start = time.perf_counter()
        # Only trace queries that belong to a request or event; idle background polling would flood the tracing backend.
        traced = trace.get_current_span().get_span_context().is_valid
        ctx = span("db.query", **{"db.system": "sqlite", "db.statement_type": stmt, "db.name": self.service}) if traced else nullcontext()
        with ctx:
            if SLOW_MS:  # drill 2: simulate a slow database
                time.sleep(SLOW_MS / 1000)
            with self._lock:
                cur = self.conn.executemany(sql, args) if many else self.conn.execute(sql, args)
                rows = cur.fetchall() if stmt in ("SELECT", "WITH") or " RETURNING " in sql.upper() else None
        db_query_ms.labels(SERVICE["name"], stmt).observe((time.perf_counter() - start) * 1000)
        return cur, rows

    def all(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self._run(sql, args)[1]]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def exec(self, sql: str, *args) -> int:
        cur, _ = self._run(sql, args)
        return cur.lastrowid or cur.rowcount

    def tx(self):
        """with db.tx(): ...  - one transaction (used to write business rows and outbox rows together)."""
        return _Tx(self)

    def ping(self) -> bool:
        self.conn.execute("SELECT 1")
        return True


class _Tx:
    def __init__(self, db: DB):
        self.db = db

    def __enter__(self):
        self.db._lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, exc_type, exc, tb):
        try:
            self.db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.db._lock.release()
        return False


COMMON_MIGRATIONS = [
    """
    CREATE TABLE IF NOT EXISTS outbox (event_id TEXT PRIMARY KEY, event_type TEXT, payload TEXT, status TEXT DEFAULT 'pending',
        created_at REAL, sent_at REAL);
    CREATE TABLE IF NOT EXISTS processed_events (event_id TEXT PRIMARY KEY, event_type TEXT, processed_at REAL);
    CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, role TEXT, action TEXT,
        resource TEXT, patient_ref TEXT, purpose TEXT, outcome TEXT, source TEXT, correlation_id TEXT);
    CREATE TABLE IF NOT EXISTS failed_work (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, ref TEXT, error_code TEXT,
        detail TEXT, created_at REAL, status TEXT DEFAULT 'open');
    CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
    CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
    """
]
