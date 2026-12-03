"""SQLite persistence (standard library). One connection, serialized by a lock, explicit transactions (Phase 12).

  business data   users, sessions, products, conversations, messages, orders, approvals
  evidence        audit_log (one row per stage), ai_calls (one row per model attempt), reports (evaluation runs)
  control         settings (business policy), cache (validated model replies)

CHECK and UNIQUE constraints repeat the most important rules inside the database, so even a bug in the Python
code cannot store negative stock, an unknown status or the same order twice.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

from app.config import DEFAULT_POLICY

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('customer','rep','admin')), password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
  price REAL NOT NULL CHECK(price>=0), min_price REAL NOT NULL, max_discount_pct REAL NOT NULL DEFAULT 10,
  stock INTEGER NOT NULL DEFAULT 0 CHECK(stock>=0), warranty TEXT,
  unit TEXT NOT NULL DEFAULT 'unit', category TEXT NOT NULL DEFAULT 'general',
  storage_requirements TEXT NOT NULL DEFAULT '', perishable INTEGER NOT NULL DEFAULT 0,
  min_order_qty INTEGER NOT NULL DEFAULT 1, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, conversation_id INTEGER NOT NULL REFERENCES conversations(id), request_id TEXT,
  role TEXT NOT NULL, text TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, conversation_id INTEGER, customer_id INTEGER NOT NULL, product_id INTEGER NOT NULL,
  quantity INTEGER NOT NULL CHECK(quantity>0), unit TEXT NOT NULL DEFAULT 'unit', unit_price REAL NOT NULL, discount_pct REAL NOT NULL,
  total REAL NOT NULL, delivery_address TEXT NOT NULL, delivery_date TEXT,
  status TEXT NOT NULL CHECK(status IN ('confirmed','pending_approval','rejected','cancelled')),
  idempotency_key TEXT NOT NULL UNIQUE, request_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, order_id INTEGER, request_id TEXT, reason TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending'
  CHECK(status IN ('pending','approved','rejected')), decided_by INTEGER, decision_note TEXT,
  created_at REAL NOT NULL, decided_at REAL);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY, request_id TEXT, ts REAL NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL,
  actor TEXT, provider TEXT, model TEXT, validation TEXT, detail TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS ai_calls(
  id INTEGER PRIMARY KEY, request_id TEXT, ts REAL NOT NULL, stage TEXT NOT NULL, provider TEXT NOT NULL,
  model TEXT NOT NULL, prompt_version TEXT, tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0, cost_inr REAL NOT NULL DEFAULT 0, latency_ms INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, cache_hit INTEGER NOT NULL DEFAULT 0, error TEXT, attempt INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS cache(
  key TEXT PRIMARY KEY, response TEXT NOT NULL, tokens_in INTEGER, tokens_out INTEGER, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('evaluation','benchmark')), actor TEXT,
  payload TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_audit_req ON audit_log(request_id);
CREATE INDEX IF NOT EXISTS idx_calls_req ON ai_calls(request_id);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON ai_calls(ts);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_msgs_conv ON messages(conversation_id);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        self._c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._c.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        self._c.execute("PRAGMA foreign_keys=ON")
        if path != ":memory:":
            self._c.execute("PRAGMA journal_mode=WAL")
            self._c.execute("PRAGMA busy_timeout=5000")
        self._c.executescript(SCHEMA)
        self._migrate_legacy_columns()

    def _migrate_legacy_columns(self) -> None:
        """Keep an existing demo database usable after the business pivot.

        Nimbus or a professor's laptop may already have the original DealDesk
        SQLite file. These additive migrations avoid deleting that data while
        introducing restaurant-specific product metadata.
        """
        additions = {
            "products": {
                "unit": "TEXT NOT NULL DEFAULT 'unit'",
                "category": "TEXT NOT NULL DEFAULT 'general'",
                "storage_requirements": "TEXT NOT NULL DEFAULT ''",
                "perishable": "INTEGER NOT NULL DEFAULT 0",
                "min_order_qty": "INTEGER NOT NULL DEFAULT 1",
            },
            "orders": {"unit": "TEXT NOT NULL DEFAULT 'unit'"},
            "ai_calls": {
                "chain_index": "INTEGER NOT NULL DEFAULT 0",
                "est_cost_inr": "REAL NOT NULL DEFAULT 0",
                "saved_inr": "REAL NOT NULL DEFAULT 0",
                "user_id": "INTEGER",
            },
        }
        for table, columns in additions.items():
            present = {row[1] for row in self._c.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, definition in columns.items():
                if name not in present:
                    self._c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def execute(self, sql: str, params: tuple = ()):
        with self._lock:
            return self._c.execute(sql, params)

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._c.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextmanager
    def tx(self):
        """Atomic block (BEGIN IMMEDIATE). Nested use joins the outer transaction."""
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._c.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if outer:
                    self._c.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self._c.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._c.close()


def get_policy(db: Database) -> dict:
    policy = dict(DEFAULT_POLICY)
    for row in db.query("SELECT key, value FROM settings"):
        if row["key"] in policy:
            policy[row["key"]] = type(DEFAULT_POLICY[row["key"]])(json.loads(row["value"]))
    return policy


def set_policy(db: Database, key: str, value) -> None:
    if key not in DEFAULT_POLICY:
        raise KeyError(key)
    value = type(DEFAULT_POLICY[key])(value)
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value)))


PRODUCTS = [
    # sku, name, description, price, floor price, max discount, stock,
    # legacy warranty slot, unit, category, storage, perishable, minimum order
    ("RST-RICE10", "Premium Basmati Rice", "Long-grain rice for restaurant kitchens", 120, 100, 10, 500, None,
     "kg", "dry goods", "Store in a cool, dry place", 0, 1),
    ("RST-OIL20", "Cooking Oil", "Neutral cooking oil for commercial kitchens", 220, 190, 10, 300, None,
     "litre", "dry goods", "Store sealed away from heat and sunlight", 0, 1),
    ("RST-TOM30", "Fresh Tomatoes", "Fresh tomatoes for daily kitchen preparation", 60, 50, 5, 200, None,
     "kg", "fresh produce", "Refrigerate; use within 3 days", 1, 5),
    ("RST-CHI40", "Frozen Chicken Breast", "Frozen, portion-ready chicken breast", 420, 380, 8, 150, None,
     "kg", "frozen food", "Keep frozen at -18°C", 1, 2),
    ("RST-CUP50", "Compostable Takeaway Cups", "12 oz compostable cups for takeaway service", 350, 300, 15, 100, None,
     "box", "packaging", "Keep dry and sealed", 0, 1),
]


def save_report(db: Database, kind: str, actor: str, payload: dict) -> None:
    db.execute("INSERT INTO reports(kind,actor,payload,created_at) VALUES(?,?,?,?)",
               (kind, actor, json.dumps(payload, default=str), time.time()))


def last_report(db: Database, kind: str) -> dict | None:
    row = db.one("SELECT * FROM reports WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,))
    return {**json.loads(row["payload"]), "actor": row["actor"], "saved_at": row["created_at"]} if row else None


def seed(db: Database, demo_password: str, iters: int) -> None:
    from app.security import hash_password
    if db.one("SELECT id FROM users LIMIT 1"):
        return
    with db.tx():
        for email, name, role in [
            ("admin@dealdesk.demo", "Meera (Administrator)", "admin"),
            ("rep@dealdesk.demo", "Priya (Supplier agent)", "rep"),
            ("asha@dealdesk.demo", "Asha (Restaurant manager)", "customer"),
            ("ravi@dealdesk.demo", "Ravi (Restaurant manager)", "customer"),
        ]:
            db.execute("INSERT INTO users(email,name,role,password_hash) VALUES(?,?,?,?)",
                       (email, name, role, hash_password(demo_password, iters)))
        for p in PRODUCTS:
            db.execute("INSERT INTO products(sku,name,description,price,min_price,max_discount_pct,stock,warranty,unit,category,"
                       "storage_requirements,perishable,min_order_qty) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", p)
        for k, v in DEFAULT_POLICY.items():
            db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v)))


# Columns that must never leave the server, even to staff.
_SECRET_COLUMNS = {"password_hash", "token_hash"}


def inspect_database(db: Database, rows_per_table: int = 8) -> dict:
    """Read-only overview for the Database page: where the data lives, every table, its row count and newest rows.

    Also runs a passive WAL checkpoint, which copies committed rows from the -wal journal into the main .db file,
    so an external viewer that reads only the .db file shows the same data as the app."""
    if db.path != ":memory:":
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    path = db.path if db.path == ":memory:" else os.path.abspath(db.path)
    tables = []
    for t in db.query("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        name = t["name"]
        cols = [c["name"] for c in db.query(f'PRAGMA table_info("{name}")')]
        shown = [c for c in cols if c not in _SECRET_COLUMNS]
        rows = [] if name == "sessions" else db.query(
            f'SELECT {", ".join(chr(34) + c + chr(34) for c in shown)} FROM "{name}" ORDER BY rowid DESC LIMIT ?',
            (rows_per_table,))
        for r in rows:  # keep the page readable: long JSON payloads and cached replies are cut
            for k, v in r.items():
                if isinstance(v, str) and len(v) > 160:
                    r[k] = v[:160] + "…"
        tables.append({"name": name, "rows": db.one(f'SELECT COUNT(*) n FROM "{name}"')["n"], "columns": shown,
                       "hidden_columns": [c for c in cols if c in _SECRET_COLUMNS], "latest": rows})
    size = sum(os.path.getsize(p) for p in (path, path + "-wal") if path != ":memory:" and os.path.exists(p))
    return {"engine": "SQLite " + sqlite3.sqlite_version, "path": path, "size_bytes": size, "tables": tables}
