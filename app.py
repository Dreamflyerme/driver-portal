import os
import re
import sys
import json
import shutil
import sqlite3
import hashlib
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from functools import wraps

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from jinja2 import ChoiceLoader, DictLoader

try:  # Push notifications are optional; the app works without them.
    from pywebpush import WebPushException, webpush
except ImportError:  # pragma: no cover
    webpush = None
from concurrent.futures import ThreadPoolExecutor

try:  # Postgres support is optional so local SQLite development needs no extra setup.
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover - only hit when psycopg is not installed
    psycopg = None


APP_ROOT = os.path.dirname(os.path.abspath(__file__))
LOCAL_DB = os.path.join(APP_ROOT, "data", "driver_portal.sqlite3")


def default_database_path():
    return LOCAL_DB

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-me-before-production")
app.config["DATABASE_PATH"] = os.environ.get("DATABASE_PATH", default_database_path())
# When DATABASE_URL is set (e.g. a Neon Postgres connection string) the app stores
# everything in Postgres. When it is empty the app uses the SQLite file above.
app.config["DATABASE_URL"] = os.environ.get("DATABASE_URL", "").strip()
app.config["PORTAL_TIMEZONE"] = os.environ.get("PORTAL_TIMEZONE", "Pacific/Auckland")
# Phone app logins: stay signed in for LOGIN_DAYS so drivers are not asked to log
# in every time they open the home-screen app. Disabling an account still signs
# that person out on their next tap.
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=int(os.environ.get("LOGIN_DAYS", "30")))
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("RENDER"))  # HTTPS-only cookie on Render
# The starting accounts' passwords are written in this public code, so the live site
# refuses them. Set ALLOW_DEFAULT_PASSWORDS=1 briefly only to set up a brand-new database.
app.config["BLOCK_DEFAULT_PASSWORDS"] = bool(os.environ.get("RENDER")) and os.environ.get("ALLOW_DEFAULT_PASSWORDS") != "1"
DEFAULT_PASSWORDS = {"admin": "admin123", "demo_driver": "driver123", "demo_dispatch": "dispatch123"}
# Shift details (truck, depot) are confirmed again once they are this old.
app.config["SHIFT_HOURS"] = float(os.environ.get("SHIFT_HOURS", "14"))
# Push notifications. Both keys come from Render's Environment Variables; without
# them the app works exactly as before, just with no notifications.
app.config["VAPID_PUBLIC_KEY"] = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
app.config["VAPID_PRIVATE_KEY"] = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
app.config["VAPID_SUBJECT"] = os.environ.get("VAPID_SUBJECT", "").strip()
# A dispatcher's chosen regions (phone or PC notifications) switch off after this.
app.config["DESK_HOURS"] = float(os.environ.get("DESK_HOURS", os.environ.get("SHIFT_HOURS", "14")))


BASELINE_REQUEST_TYPES = [
    {
        "label": "CIPs",
        "sort_order": 10,
        "button_color": "#2563eb",
        "form_schema": {
            "receipt_mode": "ack_done",
            "fields": [
                {
                    "name": "cip_action",
                    "label": "CIP action",
                    "type": "choice",
                    "required": True,
                    "choices": [
                        "Add CIP Start Of Day",
                        "Add CIP End Of Day",
                        "Remove CIP Start of day",
                        "Remove CIP End Of Day",
                    ],
                }
            ]
        },
    },
    {
        "label": "Milk Left Behind",
        "sort_order": 20,
        "button_color": "#b86b00",
        "form_schema": {
            "receipt_mode": "none",
            "fields": [
                {
                    "name": "supply_number",
                    "label": "Supply number",
                    "type": "text",
                    "required": True,
                },
                {
                    "name": "milk_volume",
                    "label": "Milk left behind",
                    "type": "choice",
                    "required": True,
                    "choices": ["0-500L", "500-1000L", "1000L+"],
                },
                {
                    "name": "milk_stirred",
                    "label": "Is milk being stirred?",
                    "type": "choice",
                    "required": True,
                    "choices": ["Yes", "No"],
                    "show_when": {"field": "milk_volume", "equals": "0-500L"},
                },
            ]
        },
    },
    {
        "label": "Already Started Milking",
        "sort_order": 30,
        "button_color": "#7c3aed",
        "form_schema": {
            "receipt_mode": "none",
            "fields": [
                {
                    "name": "supply_number",
                    "label": "Supply number",
                    "type": "text",
                    "required": True,
                }
            ]
        },
    },
    {
        "label": "Still Milking",
        "sort_order": 40,
        "button_color": "#0f766e",
        "form_schema": {
            "receipt_mode": "none",
            "fields": [
                {
                    "name": "supply_number",
                    "label": "Supply number",
                    "type": "text",
                    "required": True,
                }
            ]
        },
    },
    {
        "label": "I'm Complete - Have Room",
        "sort_order": 50,
        "button_color": "#138a57",
        "form_schema": {"receipt_mode": "ack_only", "fields": []},
    },
    {
        "label": "Call Me Back",
        "sort_order": 60,
        "button_color": "#dc2626",
        "form_schema": {"receipt_mode": "ack_only", "fields": []},
    },
    {
        "label": "Split has been cleared",
        "sort_order": 65,
        "button_color": "#0891b2",
        "form_schema": {
            "receipt_mode": "none",
            "fields": [
                {
                    "name": "supply_number",
                    "label": "Supply number",
                    "type": "text",
                    "required": True,
                }
            ],
        },
    },
    {
        "label": "Free Text",
        "sort_order": 70,
        "button_color": "#334155",
        "form_schema": {
            "receipt_mode": "none",
            "note_label": "Message",
            "note_placeholder": "Type the message for Dispatch",
            "note_required": True,
            "fields": [],
        },
    },
]


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def portal_timezone():
    try:
        return ZoneInfo(app.config.get("PORTAL_TIMEZONE", "Pacific/Auckland"))
    except Exception:
        return timezone.utc


def format_local_datetime(value):
    """Convert stored UTC/ISO timestamps to the portal's local display time."""
    parsed = parse_iso(value)
    if not parsed:
        return value or ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(portal_timezone()).strftime("%d/%m/%Y %H:%M")


def using_postgres():
    return bool(app.config.get("DATABASE_URL"))


def database_identity():
    """What init_db last prepared, so a config change in tests triggers a fresh init."""
    return app.config.get("DATABASE_URL") or app.config["DATABASE_PATH"]


if psycopg is not None:
    IntegrityError = (sqlite3.IntegrityError, psycopg.errors.IntegrityError)
else:  # pragma: no cover
    IntegrityError = sqlite3.IntegrityError


# Tables whose primary key is an auto-numbered "id" column. Inserts into these
# get "RETURNING id" on Postgres so cursor.lastrowid works the same as SQLite.
TABLES_WITH_ID = {
    "users",
    "dispatcher_groups",
    "depots",
    "request_types",
    "driver_requests",
    "request_comments",
    "desk_profiles",
    "push_subscriptions",
    "driver_messages",
    "feedback",
    "audit_log",
}

_INSERT_OR_IGNORE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_INSERT_TABLE = re.compile(r"^\s*INSERT\s+INTO\s+(\w+)", re.IGNORECASE)
_LIKE = re.compile(r"\bLIKE\b")


def to_postgres_sql(sql):
    """Translate the SQLite-flavoured SQL used throughout the app to Postgres."""
    sql = sql.replace("%", "%%").replace("?", "%s")
    ignore = bool(_INSERT_OR_IGNORE.search(sql))
    if ignore:
        sql = _INSERT_OR_IGNORE.sub("INSERT INTO", sql)
        sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    sql = _LIKE.sub("ILIKE", sql)  # SQLite LIKE ignores case; Postgres needs ILIKE.
    match = _INSERT_TABLE.match(sql)
    if match and match.group(1).lower() in TABLES_WITH_ID and "RETURNING" not in sql.upper():
        sql = sql.rstrip().rstrip(";") + " RETURNING id"
    return sql


def to_postgres_ddl(script):
    return script.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")


class PgCursor:
    """Gives a psycopg cursor the small part of the sqlite3 cursor API the app uses."""

    def __init__(self, cursor, returns_id):
        self._cursor = cursor
        self.lastrowid = None
        self._pending = None
        if returns_id:
            row = cursor.fetchone()
            self.lastrowid = row["id"] if row else None
            self._pending = [row] if row else []

    def fetchone(self):
        if self._pending is not None:
            return self._pending.pop(0) if self._pending else None
        return self._cursor.fetchone() if self._cursor.description else None

    def fetchall(self):
        if self._pending is not None:
            rows, self._pending = self._pending, []
            return rows
        return self._cursor.fetchall() if self._cursor.description else []


class PgConnection:
    """Wraps a pooled Postgres connection so it behaves like the sqlite3 connection."""

    is_postgres = True

    def __init__(self, pool):
        self._pool = pool
        self._conn = pool.getconn()

    def execute(self, sql, params=()):
        if is_write_sql(sql):
            data_changed()
        translated = to_postgres_sql(sql)
        cursor = self._conn.execute(translated, tuple(params))
        returns_id = translated.rstrip().endswith("RETURNING id")
        return PgCursor(cursor, returns_id)

    def executescript(self, script):
        data_changed()
        self._conn.execute(to_postgres_ddl(script))

    def commit(self):
        self._conn.commit()
        data_changed()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        if self._conn is None:
            return
        try:
            self._conn.rollback()  # discard anything not committed
        finally:
            self._pool.putconn(self._conn)
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        # Matches sqlite3: commit on success, roll back on error. Also hands the
        # connection back to the pool, which sqlite3 does not need to do.
        try:
            if exc_type is None:
                self.commit()
        finally:
            self.close()
        return False


_pg_pools = {}
_pg_pools_lock = threading.Lock()


def pg_pool(url):
    with _pg_pools_lock:
        pool = _pg_pools.get(url)
        if pool is None:
            if psycopg is None:
                raise RuntimeError("DATABASE_URL is set but psycopg is not installed.")
            if not url.startswith(("postgresql://", "postgres://")):
                raise RuntimeError(
                    "DATABASE_URL must start with postgresql:// - check it was pasted on its own, "
                    "without psql, quotes or spaces around it."
                )
            pool = ConnectionPool(
                url,
                # No connection is kept open while the app is quiet, and spare ones
                # close after 2 minutes, so nothing stops Neon from going to sleep.
                min_size=0,
                max_idle=120,
                max_size=int(os.environ.get("DATABASE_POOL_SIZE", "5")),
                # prepare_threshold=None keeps it compatible with Neon's pooled endpoint.
                kwargs={"row_factory": dict_row, "prepare_threshold": None},
                # Neon pauses idle databases, which drops connections; check before use.
                check=ConnectionPool.check_connection,
                open=True,
            )
            _pg_pools[url] = pool
        return pool


# --- Reading from memory --------------------------------------------------------
# Open dispatch boards and driver screens check in every few seconds, all day.
# If every check read the database, Neon would never get to sleep (it sleeps
# after 5 quiet minutes) and the free hours and data allowance would run out.
# So the answer to each read is remembered, and the memory is wiped whenever
# anything is written. Quiet checks are then answered without the database.
# This works because the live site runs as one copy of the app (Render free plan,
# one gunicorn worker). Set DB_READ_CACHE=0 to turn it off.
_read_cache = {}
_read_cache_lock = threading.RLock()
_data_version = 0
DB_STATS = {"connections": 0}
_WRITE_SQL = re.compile(r"^\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP)\b", re.IGNORECASE)


def is_write_sql(sql):
    return bool(_WRITE_SQL.match(sql))


def data_changed():
    global _data_version
    with _read_cache_lock:
        _data_version += 1
        _read_cache.clear()


def read_cache_on():
    return os.environ.get("DB_READ_CACHE", "1") != "0"


def _cached_read(kind, sql, params):
    if not read_cache_on() or is_write_sql(sql):
        with closing(get_db()) as db:
            cur = db.execute(sql, params)
            return cur.fetchall() if kind == "all" else cur.fetchone()
    key = (database_identity(), kind, sql, tuple(params))
    with _read_cache_lock:
        if key in _read_cache:
            return _copy_rows(_read_cache[key])
        version = _data_version
    with closing(get_db()) as db:
        cur = db.execute(sql, params)
        result = cur.fetchall() if kind == "all" else cur.fetchone()
    with _read_cache_lock:
        if version == _data_version:
            if len(_read_cache) > 5000:
                _read_cache.clear()
            _read_cache[key] = result
    return _copy_rows(result)


def _copy_rows(result):
    """Hand out copies, so code that changes a row can't change the remembered one."""
    if result is None:
        return None
    if isinstance(result, list):
        return [dict(row) if isinstance(row, dict) else row for row in result]
    return dict(result) if isinstance(result, dict) else result


class SqliteConnection(sqlite3.Connection):
    def execute(self, sql, params=()):
        if is_write_sql(sql):
            data_changed()
        return super().execute(sql, params)

    def executescript(self, script):
        data_changed()
        return super().executescript(script)

    def commit(self):
        super().commit()
        data_changed()


def get_db():
    DB_STATS["connections"] += 1
    if using_postgres():
        return PgConnection(pg_pool(app.config["DATABASE_URL"]))
    db_path = app.config["DATABASE_PATH"]
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    if (
        os.environ.get("DATABASE_PATH")
        and db_path != LOCAL_DB
        and not os.path.exists(db_path)
        and os.path.exists(LOCAL_DB)
    ):
        shutil.copy2(LOCAL_DB, db_path)
    conn = sqlite3.connect(db_path, factory=SqliteConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def query_all(sql, params=()):
    return _cached_read("all", sql, params)


def query_one(sql, params=()):
    return _cached_read("one", sql, params)


def execute(sql, params=(), log=None):
    """Write to the database and return the new row's id.

    log: Audit Log lines (from audit_entry) to save in the same step, so a change
    and its line in the log are either both saved or neither is.
    """
    with closing(get_db()) as db:
        cur = db.execute(sql, params)
        row_id = cur.lastrowid
        if log:
            write_audit_entries(db, log, row_id)
        db.commit()
        data_changed()
        return row_id


def ensure_column(db, table, column, definition):
    if getattr(db, "is_postgres", False):
        db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
        return
    columns = {
        row["name"]
        for row in db.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def migrate_db(db):
    ensure_column(db, "request_types", "form_schema", "TEXT")
    ensure_column(db, "request_types", "button_color", "TEXT DEFAULT '#2563eb'")
    ensure_column(db, "driver_requests", "details_json", "TEXT")
    ensure_column(db, "driver_requests", "supply_number", "TEXT")
    ensure_column(db, "driver_requests", "driver_hidden", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "request_comments", "visible_to_driver", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(db, "users", "access_role", "TEXT")
    ensure_column(db, "users", "driver_number", "TEXT")
    ensure_column(db, "users", "home_depot_id", "INTEGER REFERENCES depots(id) ON DELETE SET NULL")
    ensure_column(db, "users", "access_status", "TEXT NOT NULL DEFAULT 'approved'")
    ensure_column(db, "users", "reviewed_at", "TEXT")
    ensure_column(db, "users", "reviewed_by", "INTEGER")
    ensure_column(db, "users", "must_change_password", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "users", "default_truck_number", "TEXT")
    ensure_column(db, "users", "default_depot_id", "INTEGER REFERENCES depots(id) ON DELETE SET NULL")
    ensure_column(db, "driver_messages", "sender_role", "TEXT")
    ensure_column(db, "users", "default_desk_profile_id", "INTEGER REFERENCES desk_profiles(id) ON DELETE SET NULL")


def init_db():
    with closing(get_db()) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('driver', 'dispatch', 'admin')),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS dispatcher_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100
            );

            CREATE TABLE IF NOT EXISTS depots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                dispatcher_group_id INTEGER REFERENCES dispatcher_groups(id) ON DELETE SET NULL,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100
            );

            CREATE TABLE IF NOT EXISTS request_types (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100,
                button_color TEXT DEFAULT '#2563eb',
                form_schema TEXT
            );

            CREATE TABLE IF NOT EXISTS driver_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                driver_name TEXT NOT NULL,
                truck_number TEXT NOT NULL,
                depot_id INTEGER REFERENCES depots(id) ON DELETE SET NULL,
                depot_name TEXT NOT NULL,
                dispatcher_group_name TEXT,
                request_type_id INTEGER REFERENCES request_types(id) ON DELETE SET NULL,
                request_type_label TEXT NOT NULL,
                supply_number TEXT,
                note TEXT,
                details_json TEXT,
                status TEXT NOT NULL CHECK(status IN ('new', 'acknowledged', 'done')),
                created_at TEXT NOT NULL,
                acknowledged_at TEXT,
                completed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS request_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER NOT NULL REFERENCES driver_requests(id) ON DELETE CASCADE,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                author_name TEXT NOT NULL,
                body TEXT NOT NULL,
                visible_to_driver INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS dispatch_preferences (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                dispatcher_group_id INTEGER NOT NULL REFERENCES dispatcher_groups(id) ON DELETE CASCADE,
                PRIMARY KEY (user_id, dispatcher_group_id)
            );

            CREATE TABLE IF NOT EXISTS desk_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT,
                is_default INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100
            );

            CREATE TABLE IF NOT EXISTS desk_profile_groups (
                desk_profile_id INTEGER NOT NULL REFERENCES desk_profiles(id) ON DELETE CASCADE,
                dispatcher_group_id INTEGER NOT NULL REFERENCES dispatcher_groups(id) ON DELETE CASCADE,
                PRIMARY KEY (desk_profile_id, dispatcher_group_id)
            );

            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                device_kind TEXT NOT NULL DEFAULT 'phone',
                duty_group_ids TEXT,
                duty_started_at TEXT,
                created_at TEXT NOT NULL,
                last_used_at TEXT
            );

            CREATE TABLE IF NOT EXISTS user_depots (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                depot_id INTEGER NOT NULL REFERENCES depots(id) ON DELETE CASCADE,
                PRIMARY KEY (user_id, depot_id)
            );

            CREATE TABLE IF NOT EXISTS driver_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                sender_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                sender_name TEXT NOT NULL,
                body TEXT NOT NULL,
                request_id INTEGER REFERENCES driver_requests(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                acknowledged_at TEXT
            );

            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                author_name TEXT NOT NULL,
                author_role TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                page TEXT,
                context TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                setting TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            -- Deliberately not linked to requests or users: deleting those must
            -- not remove or change what the log says happened.
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                direction TEXT NOT NULL,
                event TEXT NOT NULL,
                actor_name TEXT NOT NULL,
                actor_login TEXT NOT NULL,
                actor_role TEXT NOT NULL,
                driver_name TEXT NOT NULL,
                truck_number TEXT NOT NULL,
                depot_name TEXT NOT NULL,
                region_name TEXT NOT NULL,
                request_id INTEGER,
                body TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS audit_log_created_at ON audit_log (created_at);
            """
        )
        migrate_db(db)
        db.commit()
        if getattr(db, "is_postgres", False) and app.config.get("IMPORT_STARTER_DATA", True):
            import_starter_data_if_empty(db)

    seed_defaults()
    app.config["_DB_READY_FOR"] = database_identity()
    if not app.config.get("TESTING"):
        log_database_choice()


def log_database_choice():
    """Say in the server logs (e.g. Render > Logs) which database is in use."""
    if using_postgres():
        try:
            from psycopg.conninfo import conninfo_to_dict

            host = conninfo_to_dict(app.config["DATABASE_URL"]).get("host", "?")
        except Exception:
            host = "?"
        message = f"QuickDispatch database: Postgres at {host}. Data is permanent."
    else:
        message = (
            f"QuickDispatch database: SQLite file {app.config['DATABASE_PATH']}."
        )
        if os.environ.get("RENDER"):
            message += (
                " WARNING: this is TEMPORARY storage on Render. Changes are lost on every"
                " restart or deploy. Set the DATABASE_URL environment variable."
            )
        near_misses = [
            name for name in os.environ
            if name.upper().replace("-", "_").strip() == "DATABASE_URL" and name != "DATABASE_URL"
        ]
        if near_misses:
            message += (
                f" Found {near_misses!r}, which is not spelled exactly DATABASE_URL"
                " (capitals and underscore matter), so it was ignored."
            )
    print(message, file=sys.stderr, flush=True)


# Copy order respects foreign keys: a row is copied after the rows it points to.
STARTER_COPY_ORDER = [
    "dispatcher_groups",
    "depots",
    "desk_profiles",
    "desk_profile_groups",
    "request_types",
    "users",
    "user_depots",
    "dispatch_preferences",
    "driver_requests",
    "request_comments",
]


def import_starter_data_if_empty(db, source_path=None):
    """On a brand-new Postgres database, copy in the committed SQLite starter data.

    This makes a fresh Neon database start with the same depots, regions, driver
    buttons and accounts as the SQLite file in the repo. It only runs when the
    Postgres database has no users yet, so it never overwrites real data.
    """
    source_path = source_path or LOCAL_DB
    if not os.path.exists(source_path):
        return False
    if db.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]:
        return False
    source = sqlite3.connect(source_path)
    source.row_factory = sqlite3.Row
    try:
        for table in STARTER_COPY_ORDER:
            exists = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue
            target_columns = {
                row["column_name"]
                for row in db.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
                    (table,),
                ).fetchall()
            }
            rows = source.execute(f"SELECT * FROM {table}").fetchall()
            for row in rows:
                columns = [c for c in row.keys() if c in target_columns]
                placeholders = ", ".join("?" for _ in columns)
                db.execute(
                    f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
                    [row[c] for c in columns],
                )
            if table in TABLES_WITH_ID:
                # Point the id counter past the copied rows so new rows get fresh ids.
                db.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)"
                )
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        source.close()


def seed_defaults():
    """Fill a brand-new database with the starter regions, depots, buttons, desks and accounts.

    Only when there are no accounts yet. This runs at every start, and topping up
    missing items each time brought back whatever an admin had deleted or renamed.
    """
    groups = [
        "Lower South/Upper North",
        "Te Rapa",
        "Te Awamutu",
        "Whareroa",
        "Pahiatua",
        "Darfield",
        "Clandeboye",
    ]
    depots_by_group = {
        "Lower South/Upper North": [
            "Kauri",
            "Dunedin",
            "Stirling",
            "Edendale",
            "Winton",
        ],
        "Te Rapa": ["Te Rapa", "Waitoa"],
        "Te Awamutu": [
            "Te Awamutu",
            "Hautapu",
            "Lichfield",
            "Edgecumbe",
            "Reporoa",
            "Tirau",
        ],
        "Whareroa": ["Whareroa", "Swans Road"],
        "Pahiatua": ["Pahiatua", "Longburn"],
        "Darfield": ["Takaka", "Brightwater", "Amberley", "Darfield"],
        "Clandeboye": ["Clandeboye", "Ashburton", "Studholme"],
    }
    with closing(get_db()) as db:
        if db.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]:
            return
        for idx, name in enumerate(groups, start=1):
            db.execute(
                """
                INSERT OR IGNORE INTO dispatcher_groups (name, sort_order)
                VALUES (?, ?)
                """,
                (name, idx * 10),
            )
        for label, depot_names in depots_by_group.items():
            group = db.execute(
                "SELECT id FROM dispatcher_groups WHERE name = ?", (label,)
            ).fetchone()
            for idx, depot_name in enumerate(depot_names, start=1):
                db.execute(
                    """
                    INSERT OR IGNORE INTO depots
                        (name, dispatcher_group_id, sort_order)
                    VALUES (?, ?, ?)
                    """,
                    (depot_name, group["id"], idx * 10),
                )
        for item in BASELINE_REQUEST_TYPES:
            db.execute(
                """
                INSERT INTO request_types (label, sort_order, active, button_color, form_schema)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(label) DO NOTHING
                """,
                (
                    item["label"],
                    item["sort_order"],
                    item["button_color"],
                    json.dumps(item["form_schema"]),
                ),
            )
        db.execute(
            """
            INSERT INTO users
                (username, display_name, password_hash, role, active, created_at)
            VALUES (?, ?, ?, 'admin', 1, ?)
            """,
            (
                "admin",
                "Portal Admin",
                generate_password_hash("admin123"),
                now_iso(),
            ),
        )
        seed_users = [
            ("demo_driver", "Demo Driver", "driver123", "driver"),
            ("demo_dispatch", "Demo Dispatch", "dispatch123", "dispatch"),
        ]
        for username, display_name, password, role in seed_users:
            exists = db.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()
            if not exists:
                db.execute(
                    """
                    INSERT INTO users
                        (username, display_name, password_hash, role, active, created_at)
                    VALUES (?, ?, ?, ?, 1, ?)
                    """,
                    (
                        username,
                        display_name,
                        generate_password_hash(password),
                        role,
                        now_iso(),
                    ),
                )
        desk_profiles = [
            (
                "Upper North/Lower South",
                "Standard desk for Kauri and Lower South work.",
                0,
                10,
                ["Lower South/Upper North"],
            ),
            (
                "Central South",
                "Standard desk profile for Clandeboye and Darfield queues.",
                0,
                20,
                ["Clandeboye", "Darfield"],
            ),
        ]
        for name, description, is_default, sort_order, group_names in desk_profiles:
            db.execute(
                """
                INSERT INTO desk_profiles
                    (name, description, is_default, active, sort_order)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(name) DO NOTHING
                """,
                (name, description, is_default, sort_order),
            )
            profile = db.execute(
                "SELECT id FROM desk_profiles WHERE name = ?", (name,)
            ).fetchone()
            for group_name in group_names:
                group = db.execute(
                    "SELECT id FROM dispatcher_groups WHERE name = ?", (group_name,)
                ).fetchone()
                if group:
                    db.execute(
                        """
                        INSERT OR IGNORE INTO desk_profile_groups
                            (desk_profile_id, dispatcher_group_id)
                        VALUES (?, ?)
                        """,
                        (profile["id"], group["id"]),
                    )
        db.commit()


@app.before_request
def ensure_db():
    if request.endpoint == "health":
        return  # the keep-awake ping must not wake the database
    if app.config.get("_DB_READY_FOR") != database_identity():
        init_db()


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    return query_one(
        "SELECT id, username, display_name, COALESCE(access_role, role) AS role, active, driver_number, home_depot_id, access_status, must_change_password, default_truck_number, default_depot_id, default_desk_profile_id FROM users WHERE id = ?",
        (user_id,),
    )


def wants_json():
    """True for the driver page's background fetch() calls."""
    return request.headers.get("X-Requested-With") == "fetch"


def redirect_or_json(url, message, show_on_page=True):
    """fetch() calls get JSON telling the page where to go; normal pages get a redirect."""
    if wants_json():
        return jsonify(ok=False, error=message, redirect=url), 409
    if message and show_on_page:
        flash(message)
    return redirect(url)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or not user["active"]:
            session.clear()
            return redirect_or_json(url_for("login"), "Please log in again.")
        if user["must_change_password"] and request.endpoint not in {"change_password", "logout", "static"}:
            return redirect(url_for("change_password", required=1))
        return view(*args, **kwargs)

    return wrapped


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            user = current_user()
            if user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def rows_to_dicts(rows):
    return [dict(row) for row in rows]


def depot_options(active_only=True):
    where = "WHERE d.active = 1 AND g.active = 1" if active_only else ""
    return query_all(
        f"""
        SELECT d.id, d.name, d.active, d.sort_order,
               g.id AS group_id, g.name AS group_name
        FROM depots d
        LEFT JOIN dispatcher_groups g ON g.id = d.dispatcher_group_id
        {where}
        ORDER BY COALESCE(g.sort_order, 999), g.name, d.sort_order, d.name
        """
    )


def request_type_options(active_only=True):
    where = "WHERE active = 1" if active_only else ""
    return query_all(
        f"""
        SELECT id, label, active, sort_order, button_color, form_schema
        FROM request_types
        {where}
        ORDER BY sort_order, label
        """
    )


def sanitize_color(value):
    color = (value or "#2563eb").strip()
    if len(color) == 7 and color.startswith("#"):
        allowed = set("0123456789abcdefABCDEF")
        if all(char in allowed for char in color[1:]):
            return color
    return "#2563eb"


def receipt_mode_label(raw):
    return {
        "none": "No driver receipt",
        "ack_only": "Acknowledge only",
        "ack_done": "Acknowledge + done",
    }.get(raw or "none", "No driver receipt")


def parse_form_schema(raw):
    if not raw:
        return {"fields": []}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"fields": []}
    parsed.setdefault("fields", [])
    parsed.setdefault("receipt_mode", "none")
    parsed.setdefault("version", 2)
    for index, field in enumerate(parsed["fields"]):
        field.setdefault("id", field.get("name") or f"field_{index + 1}")
        field.setdefault("name", field["id"])
    return parsed


def receipt_mode_for_schema(schema):
    mode = schema.get("receipt_mode", "none")
    if mode not in {"none", "ack_only", "ack_done"}:
        return "none"
    return mode


def driver_status_for(status, receipt_mode):
    if receipt_mode == "ack_done":
        return {
            "new": ("Sent", "new"),
            "acknowledged": ("Acknowledged", "acknowledged"),
            "done": ("Done", "done"),
        }.get(status, ("Sent", "new"))
    if receipt_mode == "ack_only":
        if status in {"acknowledged", "done"}:
            return ("Acknowledged", "acknowledged")
        return ("Sent", "new")
    return ("Sent", "new")


def parse_iso(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def format_age(value):
    created = parse_iso(value)
    if not created:
        return ""
    delta = datetime.now(timezone.utc) - created
    total_minutes = max(0, int(delta.total_seconds() // 60))
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours = total_minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def request_type_cards():
    cards = []
    for row in request_type_options():
        item = dict(row)
        item["form_schema"] = parse_form_schema(item.get("form_schema"))
        item["button_color"] = sanitize_color(item.get("button_color"))
        cards.append(item)
    return cards


def request_type_admin_rows():
    rows = []
    for row in request_type_options(active_only=False):
        item = dict(row)
        schema = parse_form_schema(item.get("form_schema"))
        item["button_color"] = sanitize_color(item.get("button_color"))
        item["receipt_mode"] = receipt_mode_for_schema(schema)
        item["receipt_label"] = receipt_mode_label(item["receipt_mode"])
        fields = schema.get("fields", [])
        item["field_count"] = len(fields)
        follow = sum(1 for f in fields if f.get("show_when"))
        main = len(fields) - follow
        if not fields:
            summary = "No questions, sends straight away"
        else:
            summary = f"{main} question{'' if main == 1 else 's'}"
            if follow:
                summary += f" + {follow} follow-up{'' if follow == 1 else 's'}"
        if any(f.get("name") == "supply_number" for f in fields):
            summary += " · asks supply no."
        item["question_summary"] = summary
        item["receipt_steps"] = {"none": "Sent", "ack_only": "Sent → Acknowledged", "ack_done": "Sent → Acknowledged → Done"}[item["receipt_mode"]]
        rows.append(item)
    return rows


def field_is_visible(field, values):
    condition = field.get("show_when")
    if not condition:
        return True
    return values.get(condition.get("field")) == condition.get("equals")


def collect_request_details(schema):
    details = {}
    errors = []
    fields = schema.get("fields", [])

    for field in fields:
        name = field.get("name")
        if not name:
            continue
        value = request.form.get(f"detail_{name}", "").strip()
        details[name] = value

    for field in fields:
        name = field.get("name")
        if not name or not field_is_visible(field, details):
            details.pop(name, None)
            continue
        if field.get("required") and not details.get(name):
            errors.append(f"{field.get('label', name)} is required.")
        choices = field.get("choices") or []
        if details.get(name) and choices and details[name] not in choices:
            errors.append(f"{field.get('label', name)} has an invalid value.")

    return details, errors


def supply_number_from_details(details):
    return (details.get("supply_number") or "").strip()


def request_details_for_display(details_json, schema=None):
    if not details_json:
        return []
    try:
        details = json.loads(details_json)
    except json.JSONDecodeError:
        return []

    labels = {}
    if schema:
        for field in schema.get("fields", []):
            labels[field.get("name")] = field.get("label", field.get("name"))

    return [
        {"label": labels.get(key, key.replace("_", " ").title()), "value": value}
        for key, value in details.items()
        if value and key != "supply_number"
    ]


def details_summary(details):
    if not details:
        return ""
    return "; ".join(f"{detail['label']}: {detail['value']}" for detail in details)


def enrich_request_item(row):
    item = dict(row)
    type_row = query_one(
        "SELECT form_schema FROM request_types WHERE id = ?",
        (row["request_type_id"],),
    )
    schema = parse_form_schema(type_row["form_schema"]) if type_row else {"fields": []}
    receipt_mode = receipt_mode_for_schema(schema)
    driver_label, driver_class = driver_status_for(item["status"], receipt_mode)
    details = request_details_for_display(item["details_json"], schema)
    item["details"] = details
    item["details_summary"] = details_summary(details)
    if not item.get("supply_number") and item.get("details_json"):
        try:
            item["supply_number"] = supply_number_from_details(json.loads(item["details_json"]))
        except json.JSONDecodeError:
            item["supply_number"] = ""
    item["receipt_mode"] = receipt_mode
    item["driver_status_label"] = driver_label
    item["driver_status_class"] = driver_class
    item["age"] = format_age(item["created_at"])
    item["created_at_raw"] = item["created_at"]
    item["created_at"] = format_local_datetime(item["created_at_raw"])
    if item.get("acknowledged_at"):
        item["acknowledged_at"] = format_local_datetime(item["acknowledged_at"])
    if item.get("completed_at"):
        item["completed_at"] = format_local_datetime(item["completed_at"])
    item["row_class"] = {
        "new": "row-new",
        "acknowledged": "row-acknowledged",
        "done": "row-done",
    }.get(item["status"], "row-new")
    item["can_acknowledge"] = item["status"] == "new" and receipt_mode != "none"
    item["can_complete"] = item["status"] in {"new", "acknowledged"}
    return item


def group_options(active_only=True):
    where = "WHERE active = 1" if active_only else ""
    return query_all(
        f"""
        SELECT id, name, active, sort_order
        FROM dispatcher_groups
        {where}
        ORDER BY sort_order, name
        """
    )


def desk_profile_options(active_only=True):
    where = "WHERE active = 1" if active_only else ""
    profiles = rows_to_dicts(
        query_all(
            f"""
            SELECT id, name, description, is_default, active, sort_order
            FROM desk_profiles
            {where}
            ORDER BY sort_order, name
            """
        )
    )
    for profile in profiles:
        groups = rows_to_dicts(
            query_all(
                """
                SELECT g.id, g.name
                FROM desk_profile_groups pg
                JOIN dispatcher_groups g ON g.id = pg.dispatcher_group_id
                WHERE pg.desk_profile_id = ?
                ORDER BY g.sort_order, g.name
                """,
                (profile["id"],),
            )
        )
        profile["groups"] = groups
        profile["group_ids"] = [group["id"] for group in groups]
        profile["group_names"] = [group["name"] for group in groups]
    return profiles


BASE_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ title }} | QuickDispatch</title>
  <link rel="icon" href="{{ url_for('static', filename='quickdispatch-icon.svg') }}" type="image/svg+xml">
  <link rel="icon" href="{{ url_for('static', filename='icons/favicon-32.png') }}" sizes="32x32" type="image/png">
  <link rel="manifest" href="{{ url_for('web_manifest') }}">
  <link rel="apple-touch-icon" href="{{ url_for('static', filename='icons/apple-touch-icon.png') }}">
  <meta name="theme-color" content="#2563eb">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="QuickDispatch">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <script>
  // Shared phone/PC and notification helpers (QD = QuickDispatch).
  window.QD = (function () {
    const key = "{{ push_key }}";
    // The app helper (service worker). Not called "sw.js": ad blockers block that name,
    // because spam sites use it for their notification pop-ups.
    const HELPER = "/quickdispatch-app.js";
    const standalone = window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
    const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    // A phone or tablet (touch screen) or the installed app counts as a phone.
    const isPhone = standalone || window.matchMedia("(pointer: coarse)").matches;
    if (isPhone) document.documentElement.classList.add("is-phone");
    function keyBytes(base64) {
      const padded = (base64 + "=".repeat((4 - base64.length % 4) % 4)).replace(/-/g, "+").replace(/_/g, "/");
      return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
    }
    function state() {
      if (!key) return "off";                       // server has no keys yet
      if (isIOS && !standalone) return "install";   // iPhone: only installed apps get notifications
      if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) return "unsupported";
      if (Notification.permission === "denied") return "blocked";
      return Notification.permission === "granted" ? "allowed" : "ask";
    }
    async function currentSubscription() {
      if (!("serviceWorker" in navigator)) return null;
      const reg = await navigator.serviceWorker.getRegistration();
      return reg && reg.pushManager ? reg.pushManager.getSubscription() : null;
    }
    async function save(sub) {
      const response = await fetch("/push/subscribe", {
        method: "POST", headers: {"Content-Type": "application/json", "X-Requested-With": "fetch"},
        body: JSON.stringify({subscription: sub.toJSON(), device_kind: isPhone ? "phone" : "pc"})
      });
      if (!response.ok) throw new Error("the server refused it (" + response.status + ")");
      return sub.endpoint;
    }
    // Describe where the helper file actually leads from this browser, to help track down a redirect.
    async function redirectReport() {
      const parts = [];
      for (const [label, options] of [["with login", {cache: "no-store"}], ["without login", {cache: "no-store", credentials: "omit"}]]) {
        try {
          const r = await fetch(HELPER, options);
          parts.push(label + ": " + r.status + (r.redirected ? " via redirect to " + r.url : " direct"));
        } catch (e) { parts.push(label + ": " + (e.message || e) + " (probably blocked by an ad blocker or security software)"); }
      }
      return " [Check " + parts.join("; ") + "]";
    }
    // While the free server is waking up, the host briefly redirects to a loading page,
    // which browsers refuse for the app helper. Wake the server and try again a few times.
    async function registerHelper() {
      for (let attempt = 1; ; attempt++) {
        try { return await navigator.serviceWorker.register(HELPER); }
        catch (err) {
          if (attempt >= 4) throw new Error(((err && err.message) || err) + await redirectReport());
          await fetch(HELPER, {cache: "no-store"}).catch(() => null);
          await new Promise((resolve) => setTimeout(resolve, attempt * 3000));
        }
      }
    }
    // Run one step; if it fails, say which step and why, so problems can be reported.
    async function step(name, work) {
      try { return await work(); }
      catch (err) { throw new Error(name + ": " + ((err && (err.message || err.name)) || err)); }
    }
    function withTimeout(promise, seconds, what) {
      return Promise.race([promise, new Promise((_, reject) => setTimeout(() => reject(new Error(what + " took too long")), seconds * 1000))]);
    }
    // Ask permission (must be called from a tap/click) and register this device.
    async function subscribe() {
      const s = state();
      if (s !== "ask" && s !== "allowed") return {error: s};
      const permission = await Notification.requestPermission();
      if (permission !== "granted") return {error: "blocked"};
      const reg = await step("Setting up the app helper", async () => {
        await registerHelper();
        return withTimeout(navigator.serviceWorker.ready, 20, "Starting the app helper");
      });
      const sub = await step("Registering with the browser's push service", async () => {
        const options = {userVisibleOnly: true, applicationServerKey: keyBytes(key)};
        let existing = await reg.pushManager.getSubscription();
        try {
          return existing || await reg.pushManager.subscribe(options);
        } catch (err) {
          // A leftover registration (for example from an older key) blocks a new one: clear it and try once more.
          existing = await reg.pushManager.getSubscription();
          if (existing) await existing.unsubscribe();
          return reg.pushManager.subscribe(options);
        }
      });
      return {endpoint: await step("Saving this device", () => save(sub))};
    }
    // Turn a failure from subscribe() into a message for the screen.
    function explain(err) {
      return {error: "failed", detail: (err && err.message) || String(err)};
    }
    function describe(result) {
      if (result.error === "failed") return "Couldn't turn on notifications. " + result.detail;
      return messages[result.error] || "Couldn't turn on notifications.";
    }
    // Keep an existing registration linked to whoever is logged in now.
    async function relink() {
      if (state() !== "allowed") return null;
      const sub = await currentSubscription();
      return sub ? save(sub) : null;
    }
    const messages = {
      off: "",
      install: "To get notifications on iPhone, add QuickDispatch to your Home Screen first (Share, then Add to Home Screen) and open it from there.",
      unsupported: "This browser can't show notifications.",
      blocked: "Notifications are blocked for this site. Allow them in your phone or browser settings, then try again."
    };
    return {key, isPhone, isIOS, standalone, state, subscribe, relink, currentSubscription, messages, explain, describe};
  })();
  // Dark theme is chosen per device (account menu) and applied before the page draws.
  try { if (localStorage.getItem("qd-theme") === "dark") document.documentElement.dataset.theme = "dark"; } catch (_) {}
  </script>
  <style>
    :root {
      --ink: #17202a;
      --muted: #64748b;
      --line: #d9e2ec;
      --paper: #f7fafc;
      --panel: #ffffff;
      --blue: #2563eb;
      --blue-dark: #1e40af;
      --green: #138a57;
      --amber: #b86b00;
      --red: #b42318;
      --shadow: 0 18px 42px rgba(15, 23, 42, .08);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      color: var(--ink);
      background:
        linear-gradient(180deg, #eef6ff 0, rgba(238, 246, 255, 0) 280px),
        var(--paper);
      min-height: 100vh;
    }
    a { color: inherit; }
    .shell { width: min(1180px, calc(100% - 28px)); margin: 0 auto; }
    .topbar {
      background: rgba(255, 255, 255, .86);
      backdrop-filter: blur(16px);
      border-bottom: 1px solid var(--line);
      position: sticky;
      top: 0;
      z-index: 10;
    }
    .topbar-inner {
      min-height: 64px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }
    .brand { font-weight: 800; letter-spacing: 0; }
    .nav { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .nav a, .chip {
      border: 1px solid var(--line);
      background: #fff;
      color: var(--ink);
      padding: 8px 11px;
      border-radius: 8px;
      text-decoration: none;
      font-size: 14px;
    }
    main { padding: 28px 0 48px; }
    .hero {
      display: flex;
      align-items: flex-end;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 18px;
    }
    h1 { margin: 0; font-size: clamp(28px, 4vw, 42px); line-height: 1.05; }
    h2 { margin: 0 0 14px; font-size: 22px; }
    h3 { margin: 0 0 12px; font-size: 17px; }
    p { margin: 0 0 12px; color: var(--muted); }
    .grid { display: grid; gap: 16px; }
    .grid.two { grid-template-columns: minmax(0, 1fr) minmax(320px, .55fr); }
    .grid.three { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .panel {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: var(--shadow);
      padding: 18px;
    }
    .panel.tight { padding: 12px; box-shadow: none; }
    label { display: block; font-weight: 700; margin: 0 0 7px; font-size: 14px; }
    input, select, textarea {
      width: 100%;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      background: #fff;
      color: var(--ink);
      padding: 11px 12px;
      font: inherit;
      min-height: 43px;
    }
    textarea { resize: vertical; min-height: 88px; }
    .field { margin-bottom: 13px; }
    .inline { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
    .btn {
      border: 0;
      border-radius: 8px;
      padding: 10px 13px;
      font: inherit;
      font-weight: 800;
      color: #fff;
      background: var(--blue);
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 42px;
      gap: 7px;
    }
    .btn:hover { background: var(--blue-dark); }
    .btn.secondary { background: #334155; }
    .btn.green { background: var(--green); }
    .btn.amber { background: var(--amber); }
    .btn.red { background: var(--red); }
    .btn.ghost {
      background: #fff;
      color: var(--ink);
      border: 1px solid var(--line);
    }
    .btn.full { width: 100%; }
    .request-buttons {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 10px;
    }
    .request-buttons .btn {
      min-height: 72px;
      white-space: normal;
      text-align: center;
      line-height: 1.2;
    }
    .status {
      display: inline-flex;
      align-items: center;
      border-radius: 999px;
      padding: 5px 9px;
      font-size: 12px;
      font-weight: 900;
      text-transform: uppercase;
      letter-spacing: .03em;
    }
    .status.new { background: #dbeafe; color: #1d4ed8; }
    .status.acknowledged { background: #fef3c7; color: #92400e; }
    .status.done { background: #dcfce7; color: #166534; }
    .list { display: grid; gap: 10px; }
    .item {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 13px;
      background: #fff;
    }
    .item-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      margin-bottom: 7px;
    }
    .meta { color: var(--muted); font-size: 13px; line-height: 1.45; }
    .flash {
      padding: 12px 14px;
      border: 1px solid #bfdbfe;
      background: #eff6ff;
      color: #1e3a8a;
      border-radius: 8px;
      margin-bottom: 14px;
    }
    table { width: 100%; border-collapse: collapse; }
    th, td {
      text-align: left;
      border-bottom: 1px solid var(--line);
      padding: 10px 8px;
      vertical-align: top;
      font-size: 14px;
    }
    th { color: #475569; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
    .table-wrap { overflow-x: auto; }
    .dispatch-tools {
      background: #fff;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px;
      margin-bottom: 12px;
      box-shadow: var(--shadow);
    }
    .segmented {
      display: inline-flex;
      gap: 4px;
      background: #e2e8f0;
      border-radius: 8px;
      padding: 4px;
    }
    .segmented a {
      text-decoration: none;
      border-radius: 7px;
      padding: 7px 10px;
      font-size: 13px;
      font-weight: 900;
    }
    .segmented a.active { background: #0f172a; color: #fff; }
    .dispatch-table {
      width: 100%;
      min-width: 1180px;
      border-collapse: collapse;
      box-shadow: var(--shadow);
      overflow: hidden;
      border-radius: 8px;
      font-size: 13px;
    }
    .dispatch-table th {
      background: #0f172a;
      color: #fff;
      padding: 7px 8px;
      font-size: 11px;
      border-bottom: 0;
    }
    .dispatch-table td {
      padding: 8px;
      border-bottom: 1px solid rgba(15, 23, 42, .08);
      font-size: 13px;
    }
    .dispatch-table .row-new { background: #fee2e2; }
    .dispatch-table .row-acknowledged { background: #fef3c7; }
    .dispatch-table .row-done { background: #dcfce7; }
    body:not(.multi-select-active) .select-col,
    body:not(.multi-select-active) .select-cell {
      display: none;
    }
    .select-cell input {
      width: 18px;
      min-height: 18px;
      height: 18px;
      margin: 0;
    }
    .bulk-delete-tools {
      display: none;
      gap: 8px;
      align-items: center;
      margin-top: 10px;
    }
    body.multi-select-active .bulk-delete-tools {
      display: flex;
    }
    .live-indicator {
      display: inline-flex;
      align-items: center;
      border-radius: 999px;
      background: #ecfdf5;
      color: #047857;
      border: 1px solid #a7f3d0;
      padding: 5px 9px;
      font-size: 12px;
      font-weight: 900;
    }
    .live-indicator.wait { background:#fffbeb; color:#92400e; border-color:#fcd34d; }
    .live-indicator.bad { background:#fef2f2; color:#b91c1c; border-color:#fca5a5; }
    .board-alert { display:flex; align-items:center; justify-content:space-between; gap:8px 14px; flex-wrap:wrap; background:#fef2f2; border:1px solid #fca5a5; color:#7f1d1d; border-radius:12px; padding:9px 12px; margin:0 0 10px; }
    .board-alert[hidden] { display:none; }
    .queue-pill {
      display: inline-flex;
      align-items: center;
      border-radius: 7px;
      background: #dbeafe;
      color: #1d4ed8;
      padding: 3px 7px;
      font-weight: 900;
      font-size: 12px;
    }
    .action-pills { display: inline-flex; gap: 4px; align-items: center; }
    .action-pill {
      width: 22px;
      height: 22px;
      border: 0;
      border-radius: 999px;
      color: #fff;
      font-size: 11px;
      font-weight: 900;
      cursor: pointer;
      line-height: 22px;
      padding: 0;
      text-align: center;
    }
    .action-pill.n { background: #ef4444; }
    .action-pill.a { background: #f59e0b; }
    .action-pill.d { background: #22c55e; }
    .action-pill:disabled { opacity: .28; cursor: default; }
    .dispatch-row { cursor: default; }
    .dispatch-row:hover { outline: 2px solid rgba(37, 99, 235, .35); outline-offset: -2px; }
    .context-menu {
      position: fixed;
      z-index: 40;
      width: 260px;
      display: none;
      background: #fff;
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: 0 18px 45px rgba(15, 23, 42, .22);
      padding: 12px;
    }
    .modal-backdrop {
      position: fixed;
      inset: 0;
      z-index: 45;
      display: none;
      align-items: center;
      justify-content: center;
      background: rgba(15, 23, 42, .46);
      padding: 18px;
    }
    .modal {
      width: min(560px, 100%);
      background: #fff;
      border-radius: 8px;
      border: 1px solid var(--line);
      box-shadow: 0 24px 70px rgba(15, 23, 42, .25);
      padding: 18px;
    }
    .admin-tabs {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 16px;
    }
    .admin-tabs a {
      text-decoration: none;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 9px 12px;
      font-weight: 900;
      font-size: 14px;
    }
    .flow-preview {
      color: #fff;
      border-radius: 8px;
      padding: 9px 12px;
      font-weight: 900;
      min-width: 150px;
      text-align: center;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 48px;
    }
    .admin-section { margin-bottom: 14px; }
    .admin-section > summary {
      cursor: pointer;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      font-weight: 900;
      font-size: 20px;
    }
    .admin-section > summary::-webkit-details-marker { display: none; }
    .admin-section > summary::after {
      content: "+";
      border: 1px solid var(--line);
      border-radius: 999px;
      width: 28px;
      height: 28px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      background: #fff;
      font-size: 18px;
    }
    .admin-section[open] > summary::after { content: "-"; }
    .flow-tile-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 10px;
      margin-top: 12px;
    }
    .choice-tiles {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 9px;
    }
    .choice-tile {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #f8fafc;
      color: var(--ink);
      min-height: 54px;
      padding: 10px;
      font: inherit;
      font-weight: 900;
      cursor: pointer;
    }
    .choice-tile.selected {
      background: #0f172a;
      color: #fff;
      border-color: #0f172a;
    }
    input[type="color"] {
      min-height: 43px;
      padding: 4px;
      width: 68px;
    }
    .split-actions { display: flex; gap: 8px; align-items: flex-start; flex-wrap: wrap; }
    .comment { border-left: 3px solid #bfdbfe; padding-left: 10px; margin-top: 8px; }
    .small { font-size: 13px; color: var(--muted); }
    .danger-zone { border-color: #fecaca; }
    @media (max-width: 820px) {
      .grid.two, .grid.three { grid-template-columns: 1fr; }
      .hero { align-items: flex-start; flex-direction: column; }
      .topbar-inner { align-items: flex-start; padding: 12px 0; flex-direction: column; }
      table, thead, tbody, th, td, tr { display: block; }
      thead { display: none; }
      tr { border-bottom: 1px solid var(--line); padding: 8px 0; }
      td { border-bottom: 0; padding: 6px 0; }
    }

    .btn.compact { min-height: 34px; padding: 6px 10px; }
    .btn:disabled { opacity: .4; cursor: default; }
    .driver-flow[hidden], .send-state[hidden], [hidden] { display: none !important; }
    .flow-topline { display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:18px; }
    .driver-question h3 { font-size:24px; margin-bottom:16px; }
    .question-heading { display:flex; justify-content:space-between; align-items:center; gap:10px; }
    .driver-answer-buttons { display:grid; gap:11px; }
    .driver-answer { width:100%; min-height:64px; border:2px solid #cbd5e1; border-radius:10px; background:#fff; color:var(--ink); font:inherit; font-size:18px; font-weight:800; padding:12px; cursor:pointer; }
    .driver-answer:active, .driver-answer.selected { border-color:var(--blue); background:#eff6ff; }
    .flow-actions { margin-top:16px; }
    .driver-next, .driver-send { min-height:58px; font-size:17px; }
    .review-card { border:1px solid var(--line); border-radius:10px; padding:14px; background:#f8fafc; }
    .review-row { display:flex; justify-content:space-between; gap:14px; padding:10px 0; border-bottom:1px solid var(--line); }
    .review-row:last-child { border-bottom:0; }
    .send-state { text-align:center; padding:26px 10px; }
    .success-mark { width:68px; height:68px; margin:0 auto 14px; border-radius:50%; background:#dcfce7; color:#166534; display:grid; place-items:center; font-size:38px; font-weight:900; }
    .error-message { background:#fee2e2; color:#991b1b; padding:12px; border-radius:8px; margin-top:10px; }
    .input-error { border-color:var(--red) !important; }
    .admin-flow-layout { align-items:start; }
    .admin-preview { position:sticky; top:16px; }
    .preview-phone { margin-top:14px; border:8px solid #0f172a; border-radius:26px; padding:18px 12px; min-height:360px; background:#f8fafc; }
    .preview-question { background:#fff; border:1px solid var(--line); border-radius:8px; padding:10px; margin-top:9px; }
    .question-editor form { margin:0; }
    .admin-create { margin: 12px 0 16px; }
    .compact-record { border:1px solid var(--line); border-radius:10px; background:#fff; overflow:hidden; margin-top:8px; }
    .compact-record > summary { cursor:pointer; list-style:none; display:grid; grid-template-columns:minmax(180px, 2fr) minmax(120px, 1fr) minmax(100px, .8fr) auto; align-items:center; gap:12px; padding:12px 14px; font-weight:800; }
    .compact-record > summary::-webkit-details-marker { display:none; }
    .compact-record > summary:hover { background:#f8fafc; }
    .compact-record > summary::after { content:'Manage'; color:var(--blue); font-size:13px; justify-self:end; }
    .compact-record[open] > summary { border-bottom:1px solid var(--line); background:#f8fafc; }
    .compact-record[open] > summary::after { content:'Close'; }
    .record-body { padding:14px; }
    .record-title { min-width:0; }
    .record-title strong, .record-title span { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .record-title span { color:var(--muted); font-size:12px; font-weight:600; margin-top:2px; }
    .status-badge { display:inline-flex; width:max-content; border-radius:999px; padding:4px 8px; font-size:12px; font-weight:900; background:#e2e8f0; color:#334155; }
    .status-badge.active { background:#dcfce7; color:#166534; }
    .status-badge.pending { background:#fef3c7; color:#92400e; }
    .status-badge.inactive { background:#fee2e2; color:#991b1b; }
    .record-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; padding-top:12px; border-top:1px solid var(--line); }
    .routing-summary { color:var(--muted); font-size:13px; }
    .admin-list-head { display:grid; grid-template-columns:minmax(180px, 2fr) minmax(120px, 1fr) minmax(100px, .8fr) auto; gap:12px; padding:0 14px 5px; color:var(--muted); font-size:12px; font-weight:900; text-transform:uppercase; letter-spacing:.04em; }
    /* ---- Notice to users ---- */
    .app-notice[hidden] { display:none; }
    .app-notice { display:flex; gap:10px; align-items:flex-start; background:#eff6ff; border:1px solid #bfdbfe; color:#1e3a8a; border-radius:10px; padding:10px 12px; margin-bottom:14px; }
    .app-notice-icon { flex:none; width:22px; height:22px; border-radius:50%; background:var(--blue); color:#fff; font-weight:900; font-size:13px; display:flex; align-items:center; justify-content:center; font-family:Georgia, serif; }
    .app-notice-text { flex:1; min-width:0; }
    .app-notice-text p { margin:0; white-space:pre-line; overflow-wrap:anywhere; color:inherit; font-weight:600; line-height:1.4; }
    .app-notice-text p + p { margin-top:8px; padding-top:8px; border-top:1px solid #bfdbfe; }
    .login-notice { text-align:left; white-space:pre-line; background:#eff6ff; border:1px solid #bfdbfe; color:#1e3a8a; font-weight:600; border-radius:10px; padding:12px 14px; margin:4px 0 16px; line-height:1.4; }
    .notice-panel { margin-bottom:16px; }
    .notice-panel > summary { list-style:none; cursor:pointer; display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
    .notice-panel > summary::-webkit-details-marker { display:none; }
    .notice-panel > summary strong { font-size:17px; }
    .notice-panel > summary .notice-preview { color:var(--muted); font-size:14px; flex:1 1 200px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .notice-panel > summary::after { content:"Edit"; color:var(--blue); font-weight:800; font-size:14px; margin-left:auto; }
    .notice-panel[open] > summary::after { content:"Close"; }
    .notice-panel form { margin-top:14px; }
    .notice-panel textarea { min-height:76px; }
    .notice-panel .notice-moved { margin:14px 0 0; }
    /* ---- Driver notices (Dispatch) ---- */
    .notice-all { display:flex; align-items:center; gap:10px; margin:0; padding:9px 12px; border:1px solid var(--line); border-radius:10px; font-size:15px; font-weight:700; cursor:pointer; }
    .notice-all input, .notice-depots input { width:18px; height:18px; min-height:0; margin:0; flex:none; }
    .notice-all:has(input:checked) { border-color:var(--blue); background:#eff6ff; }
    .notice-region { margin-top:8px; }
    .notice-region details { margin:4px 0 0 12px; }
    @media (min-width: 821px) { .notice-regions.many { display:grid; grid-template-columns:repeat(2, minmax(0,1fr)); column-gap:10px; align-items:start; } }
    .notice-region summary, .notice-down > summary { cursor:pointer; color:var(--blue); font-size:13px; font-weight:700; padding:5px 0; }
    .notice-depots { display:flex; flex-wrap:wrap; gap:6px; padding:4px 0 6px; }
    .notice-depots .chip { display:inline-flex; align-items:center; gap:7px; margin:0; font-weight:600; cursor:pointer; }
    .notice-depots .chip:has(input:disabled), .notice-all:has(input:disabled) { opacity:.5; cursor:default; }
    .notice-will { margin:0 0 10px; font-weight:600; color:inherit; }
    .notice-will:empty { display:none; }
    .notice-will.problem { color:var(--red); }
    .notice-card .notice-words { margin:0 0 6px; white-space:pre-line; overflow-wrap:anywhere; color:inherit; font-weight:600; }
    .notice-for { font-size:13px; font-weight:700; }
    .notice-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
    .notice-actions form { margin:0; }
    .notice-down { margin-top:12px; }
    .notice-tell .switch-row { margin:0 0 7px; }
    .notice-again > summary { list-style:none; }
    .notice-again > summary::-webkit-details-marker { display:none; }
    .notice-again[open] { flex-basis:100%; order:1; }
    .notice-again form { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-top:8px; }
    .notice-again form .small { flex-basis:100%; }

    /* ---- Admin: tabs and lists ---- */
    .admin-hero { margin-bottom: 10px; }
    .admin-tabs { display:flex; gap:4px; border-bottom:1px solid var(--line); margin:0 0 18px; overflow-x:auto; scrollbar-width:none; }
    .admin-tabs::-webkit-scrollbar { display:none; }
    .admin-tabs a { border:0; border-radius:0; background:none; padding:11px 14px; font-weight:800; text-decoration:none; color:var(--muted); border-bottom:3px solid transparent; margin-bottom:-1px; white-space:nowrap; display:flex; gap:7px; align-items:center; }
    .admin-tabs a.on { color:var(--ink); border-bottom-color:var(--blue); }
    .admin-tabs a:hover { color:var(--ink); }
    .tab-count { font-size:12px; font-weight:800; background:#e2e8f0; color:#334155; border-radius:999px; padding:2px 8px; }
    .tab-count.warn { background:#fef3c7; color:#92400e; }
    .js-tabs .admin-pane:not(.on) { display:none; }
    .admin-pane { margin-bottom:28px; }
    .pane-head { display:flex; justify-content:space-between; align-items:flex-end; gap:16px; flex-wrap:wrap; margin-bottom:14px; }
    .pane-head h2 { margin:0 0 4px; }
    .pane-head p { margin:0; }
    .new-tile { display:flex; gap:8px; flex:1 1 320px; max-width:460px; }
    .new-tile .btn { white-space:nowrap; }
    .icon-btn { border:1px solid var(--line); background:#fff; border-radius:8px; min-width:34px; height:34px; padding:0 9px; font:inherit; font-size:14px; font-weight:800; cursor:pointer; color:var(--ink); }
    .icon-btn:hover:not(:disabled) { background:#f1f5f9; }
    .icon-btn:disabled { opacity:.3; cursor:default; }
    .icon-btn.danger { color:var(--red); }
    .link-btn { border:0; background:none; color:var(--blue); font:inherit; font-weight:800; font-size:14px; cursor:pointer; padding:6px 0; }
    .tile-list { display:flex; flex-direction:column; gap:8px; }
    .tile-row { display:grid; grid-template-columns:auto 150px minmax(0,1fr) auto auto; gap:14px; align-items:center; background:#fff; border:1px solid var(--line); border-radius:10px; padding:10px 12px; }
    .tile-row.is-hidden .tile-chip { opacity:.35; filter:grayscale(.6); }
    .tile-row.is-hidden .tile-info strong { color:var(--muted); }
    .tile-order { display:flex; flex-direction:column; gap:4px; }
    .tile-chip { color:#fff; text-decoration:none; font-weight:800; border-radius:8px; min-height:52px; padding:8px 10px; display:flex; align-items:center; justify-content:center; text-align:center; font-size:14px; line-height:1.15; }
    .tile-info { display:flex; flex-direction:column; gap:2px; min-width:0; }
    .tile-info a { text-decoration:none; }
    .tile-info span { color:var(--muted); font-size:13px; }
    .vis-toggle { display:inline-flex; align-items:center; gap:8px; border:1px solid var(--line); background:#f8fafc; color:var(--muted); border-radius:999px; padding:5px 12px 5px 5px; font:inherit; font-size:13px; font-weight:800; cursor:pointer; min-width:104px; }
    .vis-toggle .knob { width:30px; height:18px; border-radius:999px; background:#cbd5e1; position:relative; flex:none; }
    .vis-toggle .knob::after { content:""; position:absolute; top:2px; left:2px; width:14px; height:14px; border-radius:50%; background:#fff; transition:left .15s; }
    .vis-toggle.on { color:#166534; background:#f0fdf4; border-color:#bbf7d0; }
    .vis-toggle.on .knob { background:var(--green); }
    .vis-toggle.on .knob::after { left:14px; }
    .seg { display:inline-flex; flex-wrap:wrap; gap:4px; background:#f1f5f9; border-radius:10px; padding:4px; }
    .seg button { border:0; background:none; font:inherit; font-size:14px; font-weight:700; padding:7px 11px; border-radius:7px; cursor:pointer; color:var(--muted); }
    .seg button.on { background:#fff; color:var(--ink); box-shadow:0 1px 3px rgba(15,23,42,.12); }
    .switch-row { display:flex; gap:10px; align-items:flex-start; font-weight:400; cursor:pointer; margin:4px 0 12px; }
    .switch-row input { width:20px; height:20px; min-height:0; margin:1px 0 0; flex:none; accent-color:var(--green); }
    .switch-row span { display:flex; flex-direction:column; }
    .switch-row small { color:var(--muted); font-size:13px; }
    .grid.two-even { grid-template-columns:repeat(2, minmax(0,1fr)); }
    .people-tools { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }
    .people-tools input { flex:1 1 240px; max-width:360px; }
    .people-group { border:1px solid var(--line); border-radius:12px; margin-bottom:8px; background:var(--panel); }
    .people-group > summary { cursor:pointer; list-style:none; display:flex; align-items:center; gap:8px; padding:12px 14px; font-weight:700; }
    .people-group > summary::-webkit-details-marker { display:none; }
    .people-group > summary::after { content:'Show ▾'; margin-left:auto; color:var(--blue); font-size:13px; }
    .people-group[open] > summary::after { content:'Hide ▴'; }
    .people-group > .compact-record { margin:0 10px 8px; }
    .access-panel { border-color:#fed7aa; background:#fffaf5; margin-bottom:18px; }
    .access-panel h2 { font-size:18px; }
    .add-person { margin-bottom:16px; }
    .nowrap { flex-wrap:nowrap; }
    .record-actions .spacer { flex:1; }
    .reset-pass > summary { list-style:none; }
    .reset-pass > summary::-webkit-details-marker { display:none; }
    .reset-pass[open] { flex-basis:100%; }
    .reset-pass form { margin-top:8px; }
    .reset-pass input { max-width:240px; }
    .depot-access { margin-top:10px; }
    .depot-access .btn { margin-top:8px; }
    .setup-grid { display:grid; grid-template-columns:repeat(2, minmax(0,1fr)); gap:16px; align-items:start; }
    .setup-grid .panel + .panel { margin-top:16px; }
    .setup-grid h3 { margin-bottom:4px; }
    .setup-row > summary { grid-template-columns:minmax(0,1fr) auto auto auto; }
    .add-inline { display:flex; gap:8px; margin-top:12px; flex-wrap:wrap; }
    .add-inline input { flex:1 1 160px; }
    .add-inline select { flex:0 1 160px; }
    .add-desk { margin-top:12px; }
    .add-desk > summary { list-style:none; width:max-content; }
    .add-desk > summary::-webkit-details-marker { display:none; }

    /* ---- Admin: request button editor ---- */
    .tile-hero { margin-bottom:12px; }
    .back-link { display:inline-block; text-decoration:none; color:var(--blue); font-weight:800; margin-bottom:8px; font-size:14px; }
    .tile-editor { display:grid; grid-template-columns:minmax(0,1fr) 340px; gap:18px; align-items:start; padding-bottom:80px; }
    .tile-main { display:flex; flex-direction:column; gap:16px; min-width:0; }
    .tile-settings { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:0 16px; }
    .tile-settings .switch-row { grid-column:1/-1; }
    .swatches { display:flex; flex-wrap:wrap; gap:6px; }
    .swatch { width:34px; height:34px; border-radius:8px; border:2px solid #fff; box-shadow:0 0 0 1px var(--line); cursor:pointer; padding:0; position:relative; margin:0; }
    .swatch.on { box-shadow:0 0 0 3px var(--ink); }
    .swatch.custom { display:flex; align-items:center; justify-content:center; background:#f1f5f9; color:var(--muted); font-weight:900; font-size:18px; overflow:hidden; }
    .swatch.custom.on { color:#fff; }
    .swatch.custom input { position:absolute; inset:0; opacity:0; cursor:pointer; width:100%; height:100%; padding:0; min-height:0; }
    .q-tree { display:flex; flex-direction:column; gap:8px; margin-bottom:12px; }
    .q-empty { border:1px dashed #cbd5e1; border-radius:10px; padding:16px; color:var(--muted); text-align:center; }
    .q-card { border:1px solid var(--line); border-radius:10px; background:#fff; }
    .q-card.open { border-color:#93c5fd; box-shadow:0 0 0 3px #dbeafe; }
    .q-head { display:flex; align-items:center; gap:10px; padding:8px 10px; }
    .q-num { flex:none; min-width:30px; height:30px; padding:0 6px; border-radius:999px; background:#eff6ff; color:var(--blue-dark); font-weight:900; font-size:13px; display:flex; align-items:center; justify-content:center; }
    .q-title { flex:1; min-width:0; text-align:left; border:0; background:none; font:inherit; font-weight:800; cursor:pointer; padding:4px 0; color:var(--ink); display:flex; flex-direction:column; overflow-wrap:anywhere; }
    .q-label.untitled { font-style:italic; color:var(--muted); }
    .q-title small { color:var(--muted); font-weight:600; font-size:12px; }
    .q-tools { display:flex; gap:4px; flex:none; }
    .q-body { padding:4px 14px 12px; border-top:1px solid var(--line); background:#fbfdff; }
    .q-body .field { margin:10px 0; }
    .q-warn { margin:0 10px 8px; padding:8px 10px; border-radius:8px; background:#fef3c7; color:#92400e; font-size:13px; }
    .opt-list { display:flex; flex-direction:column; gap:6px; }
    .opt-row { display:flex; gap:4px; align-items:center; }
    .opt-row input { min-height:38px; padding:8px 10px; }
    .branch { margin:0 10px 8px 24px; padding-left:12px; border-left:3px solid #bfdbfe; display:flex; flex-direction:column; gap:6px; }
    .branch-label { font-size:13px; color:var(--blue-dark); padding-top:4px; }
    .follow-add { display:flex; flex-wrap:wrap; gap:6px; align-items:center; padding:0 10px 10px 50px; font-size:13px; color:var(--muted); }
    .chip-btn { border:1px dashed #93c5fd; background:#fff; color:var(--blue-dark); border-radius:999px; padding:4px 10px; font:inherit; font-size:13px; font-weight:700; cursor:pointer; }
    .chip-btn:hover { background:#eff6ff; }
    .receipt-cards { display:grid; grid-template-columns:repeat(3, minmax(0,1fr)); gap:8px; }
    .receipt-card { display:flex; gap:8px; border:1px solid var(--line); border-radius:10px; padding:10px; cursor:pointer; font-weight:400; margin:0; }
    .receipt-card:has(input:checked) { border-color:var(--blue); background:#eff6ff; }
    .receipt-card input { width:18px; height:18px; min-height:0; margin:2px 0 0; flex:none; }
    .receipt-card span { display:flex; flex-direction:column; gap:2px; }
    .receipt-card small { color:var(--muted); font-size:12px; line-height:1.3; }
    .danger-zone { box-shadow:none; }
    .tile-side { position:sticky; top:84px; }
    .phone-preview { border:10px solid #1e293b; border-radius:28px; background:#f8fafc; overflow:hidden; box-shadow:var(--shadow); }
    .phone-top { background:#1e293b; color:#cbd5e1; font-size:12px; padding:0 4px 8px; display:flex; justify-content:space-between; }
    .phone-top .link-btn { color:#93c5fd; font-size:12px; padding:0; }
    .phone-screen { min-height:440px; padding:16px 14px; display:flex; flex-direction:column; gap:8px; }
    .p-h { font-weight:900; font-size:18px; margin-bottom:4px; }
    .p-tile { border:0; border-radius:10px; color:#fff; font:inherit; font-weight:800; font-size:16px; min-height:72px; padding:10px; cursor:pointer; }
    .p-hidden { font-size:12px; color:var(--red); text-align:center; }
    .p-bar { display:flex; justify-content:space-between; align-items:center; font-size:12px; color:var(--muted); }
    .p-back { border:1px solid var(--line); background:#fff; border-radius:8px; padding:5px 10px; font:inherit; font-size:13px; font-weight:700; cursor:pointer; }
    .p-title { font-weight:900; font-size:17px; }
    .p-q { font-weight:800; font-size:16px; margin:6px 0 2px; }
    .p-opt { font-size:12px; color:var(--muted); font-weight:600; }
    .p-ans { border:2px solid #cbd5e1; background:#fff; border-radius:10px; min-height:50px; font:inherit; font-weight:800; cursor:pointer; padding:8px; }
    .p-ans.on { border-color:var(--blue); background:#eff6ff; }
    .p-skip, .p-next, .p-send { border:0; border-radius:10px; min-height:46px; font:inherit; font-weight:800; cursor:pointer; }
    .p-skip { background:#fff; border:1px solid var(--line); }
    .p-next { background:var(--blue); color:#fff; }
    .p-send { background:var(--green); color:#fff; margin-top:auto; }
    .p-in { min-height:46px; }
    .p-review { background:#fff; border:1px solid var(--line); border-radius:10px; padding:10px; font-size:13px; }
    .p-review p { margin:0; }
    .p-row { display:flex; justify-content:space-between; gap:8px; padding:4px 0; border-bottom:1px solid #f1f5f9; }
    .p-row span { color:var(--muted); }
    .p-note-label { font-weight:800; margin-top:8px; }
    .p-note { height:46px; border:1px solid #cbd5e1; border-radius:8px; margin-top:4px; }
    .p-done { font-size:20px; font-weight:900; color:var(--green); text-align:center; margin-top:60px; }
    .p-small { text-align:center; font-size:13px; }
    .center { text-align:center; }
    .save-bar { position:fixed; left:0; right:0; bottom:0; background:rgba(255,255,255,.96); border-top:1px solid var(--line); z-index:20; backdrop-filter:blur(8px); }
    .save-bar.dirty { background:#fffbeb; border-top-color:#fcd34d; }
    .save-inner { display:flex; justify-content:space-between; align-items:center; gap:12px; min-height:62px; }
    .save-state { font-weight:700; color:var(--muted); font-size:14px; }
    .save-bar.dirty .save-state { color:#92400e; }
    .save-state.good { color:var(--green); }
    .save-state.bad { color:var(--red); }
    @media (max-width: 900px) {
      .tile-editor { grid-template-columns:1fr; }
      .tile-side { position:static; max-width:360px; margin:0 auto; width:100%; }
      .setup-grid { grid-template-columns:1fr; }
    }
    @media (max-width: 640px) {
      .tile-row { grid-template-columns:auto minmax(0,1fr) auto; grid-template-areas:"order chip vis" "order info edit"; gap:8px 10px; }
      .tile-order { grid-area:order; }
      .tile-chip { grid-area:chip; min-height:44px; }
      .tile-info { grid-area:info; }
      .tile-info strong { display:none; }
      .tile-vis { grid-area:vis; }
      .tile-row > .btn { grid-area:edit; }
      .vis-toggle { min-width:0; }
      .tile-settings, .grid.two-even, .receipt-cards { grid-template-columns:1fr; }
      .new-tile { max-width:none; }
      .q-head { flex-wrap:wrap; }
      .q-title { flex-basis:calc(100% - 44px); }
      .q-tools { margin-left:40px; }
      .q-tools .icon-btn { min-width:34px; padding:0 8px; }
      .branch { margin-left:10px; }
      .follow-add { padding-left:10px; }
      .seg button { padding:6px 9px; font-size:13px; }
      .admin-tabs { flex-wrap:nowrap !important; gap:0; }
      .admin-tabs a { padding:10px 9px; font-size:14px; }
      .admin-tabs a[data-tab="buttons"] .tab-count { display:none; }
    }
    .user-role-group, .driver-depot-group { border:1px solid var(--line); border-radius:14px; margin:10px 0; background:rgba(255,255,255,.5); overflow:hidden; }
    .user-role-group > summary, .driver-depot-group > summary { cursor:pointer; list-style:none; padding:13px 14px; font-weight:900; display:flex; align-items:center; justify-content:space-between; gap:10px; }
    .user-role-group > summary::-webkit-details-marker, .driver-depot-group > summary::-webkit-details-marker { display:none; }
    .user-role-group > summary::after, .driver-depot-group > summary::after { content:'+'; font-size:20px; color:var(--muted); margin-left:auto; }
    .user-role-group[open] > summary::after, .driver-depot-group[open] > summary::after { content:'−'; }
    .user-role-group > .compact-record, .driver-depot-group > .compact-record { margin:8px 10px; }
    .driver-depot-group { margin:8px 12px 12px; background:var(--surface); }
    .driver-depot-group > summary { padding:11px 12px; }
    .empty-group { padding:0 14px 14px; }
    .pending-overview { display:flex; flex-wrap:wrap; gap:8px; margin:12px 0 18px; }
    .pending-link { display:inline-flex; align-items:center; gap:8px; padding:9px 12px; border-radius:999px; background:#fff7ed; border:1px solid #fed7aa; color:#9a3412; font-weight:900; text-decoration:none; }
    .pending-count { display:inline-grid; place-items:center; min-width:24px; height:24px; padding:0 7px; border-radius:999px; background:#f97316; color:white; font-size:12px; }
    .depot-people-group { border:1px solid var(--line); border-radius:14px; margin:10px 0; overflow:hidden; background:#fff; }
    .depot-people-group > summary { cursor:pointer; list-style:none; display:flex; align-items:center; gap:10px; padding:14px; font-weight:900; }
    .depot-people-group > summary::-webkit-details-marker { display:none; }
    .depot-people-group > summary::after { content:'+'; margin-left:auto; color:var(--muted); font-size:20px; }
    .depot-people-group[open] > summary::after { content:'−'; }
    .depot-people-group .compact-record { margin:8px 10px; }
    @media (max-width: 760px) {
      .driver-layout { display:block; }
      .driver-history-panel { margin-top:14px; }
      .driver-hero { align-items:flex-start; }
      .request-buttons { grid-template-columns:1fr; }
      .request-buttons .btn { min-height:68px; font-size:17px; }
      .driver-send-panel { padding:14px; }
      .admin-preview { position:static; }
    }
  .install-banner{display:flex;align-items:center;gap:12px;background:#fff;border:1px solid #bfdbfe;border-radius:10px;padding:12px 14px;margin-bottom:14px;box-shadow:var(--shadow)}
  .install-banner img{width:40px;height:40px;border-radius:9px;flex:none}
  .install-banner .install-text{flex:1;min-width:0;font-size:14px;line-height:1.4}
  .install-banner .install-text strong{display:block;font-size:15px}
  .install-banner .install-close{background:none;border:0;font-size:22px;line-height:1;color:var(--muted);cursor:pointer;padding:4px 6px}
  .share-icon{display:inline-block;vertical-align:-3px;width:16px;height:16px}
  html.is-phone .pc-only{display:none!important}
  html:not(.is-phone) .phone-only{display:none!important}
  .push-card{display:flex;align-items:center;gap:12px;flex-wrap:wrap;background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:14px}
  .push-card .push-text{flex:1;min-width:200px;font-size:14px;line-height:1.4}
  .pc-push-last{flex-basis:100%;margin:-4px 0 0}
  .pc-push-warn{flex-basis:100%;background:#fef3c7;border:1px solid #fcd34d;color:#78350f;border-radius:8px;padding:10px 12px;font-size:14px;line-height:1.45}
  .pc-push-warn strong{display:block}
  .pc-push-board{flex-basis:100%;line-height:1.45}
  .pc-push-board .link-btn{display:block;text-align:left;padding:4px 0 0}
  .pc-push-stay{flex-basis:100%;color:var(--muted);display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .pc-push-stay select{width:auto;min-height:34px;padding:4px 8px;font-size:14px}
  .pc-push-warn code{background:#fff;border-radius:4px;padding:1px 5px}
  .push-card .push-text strong{display:block;font-size:15px}
  .push-card.on{border-color:#a7f3d0;background:#ecfdf5}
  .desk-bar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#0f172a;color:#fff;border-radius:10px;padding:12px 14px;margin-bottom:12px}
  .desk-bar .desk-text{flex:1;min-width:180px;font-size:14px;line-height:1.4}
  .desk-bar .desk-text strong{display:block;font-size:16px}
  .desk-bar .btn{min-height:40px}
  .region-tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:14px 0}
  .region-tile{display:flex;align-items:center;gap:10px;border:2px solid #cbd5e1;border-radius:10px;background:#fff;padding:14px;font-weight:800;font-size:17px;cursor:pointer;margin:0}
  .region-tile input{width:22px;height:22px;min-height:0;margin:0;flex:none}
  .region-tile:has(input:checked){border-color:var(--blue);background:#eff6ff}
  .pill-text{display:none}
  .row-more{border:1px solid var(--line);background:#fff;border-radius:999px;width:26px;height:22px;line-height:18px;padding:0;font-size:16px;font-weight:900;cursor:pointer;color:var(--ink)}
  .filter-panel > summary{list-style:none;display:none}
  .filter-panel > summary::-webkit-details-marker{display:none}
  .m-label{display:none}
  @media (max-width: 820px) {
    /* Dispatch board: one card per request instead of a wide table. */
    .dispatch-table{min-width:0;box-shadow:none;background:transparent;border-radius:0}
    .dispatch-table thead{display:none}
    .dispatch-table tbody{display:grid;gap:10px}
    .dispatch-table tr.dispatch-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px;border:1px solid rgba(15,23,42,.12);border-radius:12px;padding:12px;box-shadow:0 4px 14px rgba(15,23,42,.06)}
    .dispatch-table tr.dispatch-row td{display:block;border:0;padding:0;font-size:14px}
    .dispatch-table tr.dispatch-row:hover{outline:none}
    .dispatch-table .c-request{order:1;flex:1 1 60%;font-size:18px}
    .dispatch-table .c-status{order:2;margin-left:auto}
    .dispatch-table .c-driver{order:3;font-weight:800}
    .dispatch-table .c-truck{order:4;color:#334155}
    .dispatch-table .c-depot{order:5;color:#334155}
    .dispatch-table .c-age{order:6;color:#334155}
    .dispatch-table .c-truck::before,.dispatch-table .c-depot::before,.dispatch-table .c-age::before{content:"·";margin-right:8px;color:var(--muted)}
    .dispatch-table .c-queue{order:7}
    .dispatch-table .c-time{display:none!important}
    .dispatch-table .c-supply,.dispatch-table .c-details,.dispatch-table .c-notes{order:6;flex:1 1 100%}
    .dispatch-table .m-empty{display:none!important}
    .dispatch-table .c-select{order:0;flex:0 0 auto}
    .dispatch-table .c-action{order:9;flex:1 1 100%;margin-top:8px}
    .m-label{display:inline;color:var(--muted);font-weight:600}
    .m-status{display:inline-block;border-radius:999px;padding:4px 10px;font-size:12px;font-weight:900;text-transform:uppercase;background:#fff}
    .action-pills{display:flex;gap:8px;width:100%}
    .action-pills form{flex:1}
    .action-pill{width:100%;height:46px;border-radius:10px;font-size:15px;line-height:46px}
    .pill-text{display:inline}
    .row-more{width:52px;height:46px;border-radius:10px;font-size:22px;flex:none}
    .dispatch-table tr:not(.dispatch-row){display:block;border:0}
    /* The top menu scrolls away instead of covering the screen. */
    .topbar{position:static}
    .nav a,.nav .chip{padding:6px 9px;font-size:13px}
    /* Filters fold away behind a button. */
    .filter-panel > summary{display:inline-flex;margin-top:10px}
    .filter-panel[open] > summary{margin-bottom:10px}
    .dispatch-tools form.inline > select,.dispatch-tools form.inline > input{width:100%!important}
    .dispatch-tools > .inline{display:block}
    /* Menus become a sheet along the bottom of the screen. */
    .context-menu{left:8px!important;right:8px;top:auto!important;bottom:8px;width:auto;padding:16px;border-radius:14px}
    /* Admin lists: name on the left, status on the right. */
    .compact-record > summary{grid-template-columns:minmax(0,1fr) auto;gap:2px 8px}
    .compact-record > summary > :nth-child(2){grid-column:1;grid-row:2;font-size:12px;color:var(--muted);font-weight:600}
    .compact-record > summary > :nth-child(3){grid-column:2;grid-row:1 / span 2;align-self:center}
    .compact-record > summary::after{display:none}
    .admin-list-head{display:none}
  }
  .driver-message{background:#fef3c7;border:2px solid #f59e0b;border-radius:16px;padding:14px 16px;margin-bottom:12px;box-shadow:0 6px 18px rgba(245,158,11,.25)}
  .driver-message .dm-head{font-weight:900;color:#92400e;text-transform:uppercase;font-size:13px;letter-spacing:.04em}
  .driver-message .dm-body{font-size:19px;font-weight:700;margin:6px 0;white-space:pre-wrap;color:#0f172a}
  .driver-message .dm-meta{font-size:13px;color:#92400e;margin-bottom:10px}
  .driver-message .dm-ack{background:#d97706;font-size:18px;min-height:52px}
  .driver-open-panel{margin-bottom:14px;padding:14px}
  .driver-open-panel h2{margin:0 0 10px}
  .driver-request-list{display:grid;gap:8px}
  .driver-request{border:1px solid var(--line,#e2e8f0);border-radius:12px;background:#fff}
  .driver-request.is-open{border-left:5px solid #2563eb}
  .driver-request.is-finished{opacity:.8}
  .driver-request summary{list-style:none;cursor:pointer;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 10px;padding:10px 12px;align-items:center}
  .driver-request summary::-webkit-details-marker{display:none}
  .driver-request .dr-title{font-weight:900}
  .driver-request .dr-age{grid-column:1;font-size:13px;color:var(--muted,#64748b)}
  .driver-request .status{grid-column:2;grid-row:1 / span 2}
  .driver-request .dr-reply{grid-column:1 / span 2;font-size:14px;background:#f1f5f9;border-radius:8px;padding:6px 8px;margin-top:4px}
  .driver-request .dr-more{padding:0 12px 12px}
  #driver-earlier > summary{cursor:pointer}
  .earlier-heading{font-size:14px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted,#64748b);margin:12px 0 8px}
  .driver-past-message{border:1px solid #fde68a;border-left:5px solid #f59e0b;background:#fffbeb;border-radius:12px;padding:10px 12px}
  .driver-past-message .dpm-body{font-weight:700;white-space:pre-wrap;margin-bottom:4px}
  .toast-stack{position:fixed;right:16px;bottom:16px;z-index:300;display:grid;gap:8px;max-width:380px}
  .toast-stack .flash{margin:0;box-shadow:0 10px 30px rgba(15,23,42,.2);animation:toast-out .5s ease 5s forwards}
  @keyframes toast-out{to{opacity:0;visibility:hidden}}
  .tools-row{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
  .tools-row .live-indicator{margin-left:auto}
  .dispatch-tools{padding:8px 10px}
  .dispatch-tools .segmented a{padding:6px 10px}
  .filter-panel{position:relative;min-width:0;max-width:100%}
  .filter-panel > summary.filter-toggle{display:inline-flex!important;gap:4px;align-items:center;max-width:46vw;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;margin:0}
  .filter-panel > summary.filter-toggle strong{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
  .filter-drop{position:absolute;top:calc(100% + 6px);left:0;z-index:120;background:#fff;border:1px solid var(--line,#e2e8f0);border-radius:12px;box-shadow:0 18px 40px rgba(15,23,42,.18);padding:12px;width:min(820px,92vw)}
  .filter-drop form.inline{gap:8px}
  .filter-drop-foot{border-top:1px solid var(--line,#e2e8f0);margin-top:10px;padding-top:10px}
  @media (min-width: 821px){
    .dispatch-table .cell-clip{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;max-width:340px}
  }
  .cell-pop{position:fixed;z-index:400;max-width:440px;background:#0f172a;color:#fff;border-radius:10px;padding:10px 12px;font-size:14px;line-height:1.4;box-shadow:0 14px 34px rgba(15,23,42,.35);pointer-events:none;white-space:normal}
  .cell-pop strong{color:#bfdbfe}
  @media (max-width: 820px){
    .filter-panel{flex:1 1 100%}
    .filter-panel > summary.filter-toggle{display:flex!important;width:100%;max-width:100%;box-sizing:border-box}
    .filter-drop{position:static;width:auto;box-shadow:none;margin-top:8px}
  }
  .presence-chip{display:inline-flex;align-items:center;gap:6px;margin-top:6px;font-size:13px;font-weight:800;border-radius:999px;padding:3px 10px}
  .presence-chip::before{content:"";width:9px;height:9px;border-radius:50%;background:currentColor}
  .presence-chip.on{background:#dcfce7;color:#166534}
  .presence-chip.off{background:#f1f5f9;color:#64748b}
  .access-strip{background:#eff6ff;border:1px solid #93c5fd;border-radius:12px;padding:8px 12px;margin:0 0 10px}
  .access-title{font-weight:800;display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px}
  .access-title small{font-weight:500;color:#64748b}
  .access-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 0;border-top:1px solid #dbeafe}
  .access-row > span{flex:1;min-width:220px}
  .access-row form{margin:0}
  @media (max-width:600px){.access-row > span{flex-basis:100%}}
  .pick-tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px}
  .pick-tools input{flex:1;min-width:180px}
  .pick-filter{display:inline-flex;border:1px solid #cbd5e1;border-radius:10px;overflow:hidden}
  .pick-filter button{border:0;background:#fff;padding:8px 12px;font-weight:700;font-size:13px;color:#334155;cursor:pointer}
  .pick-filter button+button{border-left:1px solid #cbd5e1}
  .pick-filter button.on{background:#0f172a;color:#fff}
  .pick-filter b{display:inline-block;min-width:18px;margin-left:4px;padding:0 5px;border-radius:999px;background:#e2e8f0;color:#0f172a;font-size:12px}
  .driver-pick{max-height:330px;overflow:auto;border:1px solid #cbd5e1;border-radius:12px;background:#fff}
  .pick-group{position:sticky;top:0;z-index:1;background:#f1f5f9;padding:6px 12px;font-size:12px;font-weight:800;text-transform:uppercase;letter-spacing:.03em;color:#475569;border-bottom:1px solid #e2e8f0}
  .pick-row{display:flex;align-items:center;gap:10px;padding:9px 12px;border-bottom:1px solid #f1f5f9;cursor:pointer;margin:0;font-weight:400}
  .pick-row:hover{background:#f8fafc}
  .pick-row.picked{background:#eff6ff;box-shadow:inset 3px 0 0 #2563eb}
  .pick-row input{width:auto;margin:0;accent-color:#2563eb}
  .pick-name{flex:1;min-width:0;font-weight:700;color:#0f172a}
  .pick-name small{display:block;font-weight:500;color:#64748b;font-size:12px}
  .pick-depot{color:#64748b;font-size:13px;text-align:right;white-space:nowrap}
  .pick-empty{padding:12px;color:#64748b;margin:0}
  .pick-warning{background:#fef3c7;border:1px solid #f59e0b;color:#92400e;border-radius:10px;padding:8px 12px;font-size:14px;margin:0 0 12px}
  .roster-group{margin-top:18px}
  .roster-group h2{display:flex;align-items:center;gap:4px;margin:0;font-size:18px}
  details.roster-group summary{cursor:pointer;list-style:none}
  details.roster-group summary::-webkit-details-marker{display:none}
  details.roster-group summary h2::after{content:"Show ▾";margin-left:8px;font-size:13px;color:#2563eb;font-weight:700}
  details.roster-group[open] summary h2::after{content:"Hide ▴"}
  .roster-hint{margin:2px 0 8px;font-size:14px}
  .roster{width:100%;border-collapse:collapse}
  .roster th{text-align:left;font-size:12px;text-transform:uppercase;color:#64748b;padding:6px 10px;border-bottom:1px solid #e2e8f0}
  .roster td{padding:8px 10px;border-bottom:1px solid #f1f5f9;vertical-align:middle}
  .reach-dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;vertical-align:middle;background:#cbd5e1;cursor:help}
  .reach-dot.app{background:#16a34a;box-shadow:0 0 0 2px #bbf7d0}
  .reach-dot.push{background:#2563eb}
  .count-dot{display:inline-flex;min-width:20px;height:20px;padding:0 6px;border-radius:999px;background:#dc2626;color:#fff;font-size:12px;font-weight:900;align-items:center;justify-content:center;margin-left:4px}
  .feedback-kinds{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-bottom:12px}
  .feedback-kinds label{display:flex;align-items:center;gap:8px;border:1px solid var(--line,#cbd5e1);border-radius:12px;padding:12px;font-weight:700;cursor:pointer}
  .feedback-kinds input{width:auto;min-height:0;margin:0}
  .feedback-kinds label:has(input:checked){border-color:#2563eb;background:#eff6ff;color:#1d4ed8}
  .feedback-item.new{border-left:4px solid #2563eb}
  .feedback-item .feedback-message{white-space:pre-wrap;margin:8px 0}
  .brand{display:flex;align-items:center}.dispatch-tools form.inline{gap:8px}.compact-record[style*="display: none"]{display:none!important}

  /* ---- Top bar: page links, notifications bell, account menu ---- */
  .topbar-inner{min-height:56px}
  .nav{gap:4px;flex-wrap:nowrap}
  .nav a.nav-link{border:0;background:none;padding:7px 11px;border-radius:8px;color:var(--muted);font-weight:600;font-size:14px}
  .nav a.nav-link:hover{background:rgba(100,116,139,.12);color:var(--ink)}
  .nav a.nav-link.here{color:var(--ink);background:rgba(37,99,235,.10)}
  details.menu{position:relative}
  details.menu > summary{list-style:none}
  details.menu > summary::-webkit-details-marker{display:none}
  .menu-button{display:inline-flex;align-items:center;gap:8px;cursor:pointer;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:999px;padding:4px 10px 4px 4px;font-size:14px;font-weight:600;user-select:none}
  .menu-button:hover{border-color:#94a3b8}
  .menu-button.icon-only{position:relative;padding:0;width:36px;height:36px;justify-content:center;color:var(--muted)}
  .avatar{display:inline-grid;place-items:center;width:28px;height:28px;border-radius:50%;background:var(--blue);color:#fff;font-size:13px;font-weight:700}
  .account-name{max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .caret{font-size:10px;color:var(--muted)}
  .menu-panel{position:absolute;right:0;top:calc(100% + 8px);z-index:200;min-width:220px;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 18px 40px rgba(15,23,42,.18);padding:6px}
  .menu-panel > a,.menu-panel > button{display:flex;align-items:center;justify-content:space-between;width:100%;border:0;background:none;color:var(--ink);text-decoration:none;font:inherit;font-size:14px;padding:9px 10px;border-radius:8px;cursor:pointer;text-align:left}
  .menu-panel > a:hover,.menu-panel > button:hover{background:rgba(100,116,139,.12)}
  .menu-head{padding:8px 10px 10px;border-bottom:1px solid var(--line);margin-bottom:4px;display:flex;flex-direction:column;gap:2px}
  .menu-head span{font-size:13px;color:var(--muted)}
  .switch{position:relative;width:34px;height:20px;border-radius:999px;background:#cbd5e1;flex:none;transition:background .15s}
  .switch::after{content:"";position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;background:#fff;transition:left .15s}
  .theme-toggle.on .switch{background:var(--blue)}
  .theme-toggle.on .switch::after{left:16px}
  .bell-dot{position:absolute;top:7px;right:8px;width:8px;height:8px;border-radius:50%;background:#94a3b8;border:2px solid var(--panel)}
  .bell-menu.on .bell-dot{background:#16a34a}
  .bell-menu.on .menu-button{color:var(--ink)}
  .bell-menu[data-unread]:not([data-unread=""]) .bell-dot{background:#dc2626}
  .bell-panel{width:340px;padding:14px}
  .bell-panel .push-card{display:flex;flex-wrap:wrap;gap:8px;border:0;background:none;padding:0;margin:0;box-shadow:none}
  .bell-panel .push-card .push-text{flex-basis:100%;min-width:0}
  .bell-panel .push-card .btn{min-height:34px;padding:6px 12px;font-weight:600;font-size:14px}
  .bell-panel .pc-push-stay{margin-top:4px}
  @media (max-width: 700px){
    .account-name,.caret{display:none}
    .topbar-inner{flex-direction:row;align-items:center;padding:8px 0;min-height:52px}
    .brand img{height:28px!important}
    .brand-short{font-size:0}  /* admins have more links: logo only, so the account button fits */
    .menu-button{padding:4px}
    .nav a.nav-link{padding:6px 8px;font-size:13px}
  }

  /* ---- Board toolbar: smaller and lighter ---- */
  .dispatch-tools{padding:6px 8px;box-shadow:none;margin-bottom:10px}
  .dispatch-tools .btn,.dispatch-tools summary.btn{min-height:32px;padding:4px 11px;font-size:14px;font-weight:500}
  .dispatch-tools summary.btn strong{font-weight:600}
  .dispatch-tools .segmented{padding:3px;gap:2px}
  .dispatch-tools .segmented a{padding:4px 10px;font-size:13px;font-weight:500}
  .dispatch-tools .segmented a.active{font-weight:600}
  .dispatch-tools .live-indicator{font-weight:500}

  /* ---- Driver screen: buttons first, everything else compact ---- */
  .driver-strip{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin:0 0 12px;font-size:14px;color:var(--muted)}
  .driver-who strong{color:var(--ink)}
  .driver-who a{color:var(--blue);font-weight:600;text-decoration:none;margin-left:4px}
  .driver-strip .presence-chip{margin-top:0;font-weight:600}
  .driver-push{padding:10px 12px;margin-bottom:12px}
  .driver-push .push-text{font-size:13px}
  .driver-push .push-text strong{display:inline;font-size:13px;margin-right:4px}
  .driver-push .btn{min-height:36px;padding:6px 12px}
  .driver-send-panel h2{font-size:18px;margin:0 0 10px}
  .driver-side .driver-open-panel{margin-bottom:14px}
  .driver-open-panel h2{font-size:17px}
  @media (max-width: 760px){
    main.shell{padding-top:14px}
    .driver-side{margin-top:14px}
    .driver-history-panel{margin-top:0}
    .request-buttons{grid-template-columns:1fr 1fr;gap:8px}
    .request-buttons .btn{min-height:64px;font-size:16px;padding:8px}
    .driver-send-panel{padding:12px}
  }

  /* ---- "My board / All regions" switch ---- */
  .region-switch{margin:0 0 10px;padding:3px;gap:2px}
  .region-switch a{padding:6px 11px;font-size:13px;font-weight:600}
  @media (max-width: 820px){.region-switch{display:flex}.region-switch a{flex:1 1 auto;text-align:center;padding:10px 8px}}

  /* ---- Audit log ---- */
  .audit-hero{margin-bottom:12px}
  .audit-hero h1{font-size:26px}
  .audit-hero p{margin:4px 0 0}
  .audit-tools{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;padding:8px 10px;margin-bottom:10px}
  .audit-tools .segmented{padding:3px;gap:2px}
  .audit-tools .segmented a{padding:6px 11px;font-size:13px;font-weight:600}
  .audit-tools form{display:flex;flex:1 1 380px;align-items:center;gap:8px;margin:0}
  .audit-tools input{min-height:34px;padding:5px 10px;font-size:14px}
  .audit-tools input[type=search]{flex:1 1 160px;min-width:0}
  .audit-tools input[type=date]{flex:0 0 auto;width:150px}
  .audit-panel{padding:4px 16px 12px}
  .audit-day{margin:14px 0 4px;font-size:13px;color:var(--muted)}
  .audit-row{display:grid;grid-template-columns:44px 58px minmax(0,1fr);gap:2px 10px;align-items:start;padding:8px 0;border-top:1px solid var(--line)}
  .audit-time{font-size:14px;color:var(--muted);line-height:22px;font-variant-numeric:tabular-nums}
  .audit-tag{justify-self:start;border-radius:999px;padding:2px 9px;font-size:12px;font-weight:700;line-height:18px;background:#e2e8f0;color:#334155}
  .audit-tag.in{background:#dbeafe;color:#1e40af}
  .audit-tag.out{background:#dcfce7;color:#166534}
  .audit-main{font-size:14px;line-height:1.45}
  .audit-text{white-space:pre-wrap;overflow-wrap:anywhere}
  .audit-facts{font-size:13px;color:var(--muted)}
  .audit-none{margin:14px 0}
  .audit-pages{display:flex;gap:8px;padding-top:12px;border-top:1px solid var(--line)}
  .audit-keep{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin:12px 2px 0;font-size:14px;color:var(--muted)}
  .audit-keep summary{cursor:pointer;color:var(--blue);font-weight:600}
  .audit-keep form{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:8px}
  .audit-keep input{width:90px;min-height:34px;padding:5px 10px}
  @media (max-width: 820px){
    .audit-tools .segmented{display:flex;width:100%}
    .audit-tools .segmented a{flex:1;text-align:center;padding:9px 4px}
    .audit-tools form{flex:1 1 100%;flex-wrap:wrap}
    .audit-tools input[type=search]{flex:1 1 100%}
    .audit-tools input[type=date]{flex:1 1 130px}
    .audit-tools input,.audit-tools .btn{min-height:44px;font-size:16px}
    .audit-panel{padding:4px 12px 12px}
    .audit-row{grid-template-columns:auto minmax(0,1fr)}
    .audit-main{grid-column:1 / -1}
    .audit-pages .btn{min-height:44px;flex:1}
  }

  /* ---- Dark theme (Account menu > Dark theme) ---- */
  html[data-theme=dark]{color-scheme:dark;--ink:#e5e7eb;--muted:#94a3b8;--line:#2c3a4e;--paper:#0f1623;--panel:#1b2433;--shadow:0 12px 30px rgba(0,0,0,.35)}
  html[data-theme=dark] body{background:var(--paper)}
  html[data-theme=dark] .topbar{background:rgba(17,24,39,.9)}
  html[data-theme=dark] .modal-backdrop{background:rgba(0,0,0,.6)}
  html[data-theme=dark] .switch{background:#475569}
  html[data-theme=dark] .menu-button:hover{border-color:#475569}
  html[data-theme=dark] a{color:inherit}
  html[data-theme=dark] .live-indicator{color:#86efac}
  html[data-theme=dark] .dispatch-table th{background:#0b1220;color:#cbd5e1}
  html[data-theme=dark] .segmented a.active{background:#e5e7eb;color:#0f172a}
  @media (max-width: 820px){html[data-theme=dark] .dispatch-table .c-truck{color:#cbd5e1}}
  @media (max-width: 820px){html[data-theme=dark] .dispatch-table .c-depot{color:#cbd5e1}}
  @media (max-width: 820px){html[data-theme=dark] .dispatch-table .c-age{color:#cbd5e1}}
  @media (max-width: 820px){html[data-theme=dark] .m-status{background:#1b2433}}
  html[data-theme=dark] body{background:linear-gradient(180deg, #111827 0, rgba(238, 246, 255, 0) 280px),
        var(--paper)}
  html[data-theme=dark] .nav a,html[data-theme=dark] .chip{background:#1b2433}
  html[data-theme=dark] input,html[data-theme=dark] select,html[data-theme=dark] textarea{border:1px solid #3a4659;background:#1b2433}
  html[data-theme=dark] .btn.ghost{background:#1b2433}
  html[data-theme=dark] .status.new{background:#1c3557;color:#93c5fd}
  html[data-theme=dark] .status.acknowledged{background:#3a3018;color:#fcd34d}
  html[data-theme=dark] .status.done{background:#17362a;color:#86efac}
  html[data-theme=dark] .item{background:#1b2433}
  html[data-theme=dark] .flash{border:1px solid #2b4a75;background:#172a46;color:#bfdbfe}
  html[data-theme=dark] .dispatch-tools{background:#1b2433}
  html[data-theme=dark] .segmented{background:#2a3547}
  html[data-theme=dark] .dispatch-table .row-new{background:#3a1f24}
  html[data-theme=dark] .dispatch-table .row-acknowledged{background:#3a3018}
  html[data-theme=dark] .dispatch-table .row-done{background:#17362a}
  html[data-theme=dark] .live-indicator{background:#14302a;border:1px solid #1f5a44}
  html[data-theme=dark] .live-indicator.wait{background:#33270f;color:#fcd34d;border-color:#6b5416}
  html[data-theme=dark] .live-indicator.bad{background:#3b1518;color:#fca5a5;border-color:#7f1d1d}
  html[data-theme=dark] .board-alert{background:#3b1518;border-color:#7f1d1d;color:#fecaca}
  html[data-theme=dark] .queue-pill{background:#1c3557;color:#93c5fd}
  html[data-theme=dark] .context-menu{background:#1b2433}
  html[data-theme=dark] .modal{background:#1b2433}
  html[data-theme=dark] .admin-tabs a{background:#1b2433}
  html[data-theme=dark] .admin-section > summary::after{background:#1b2433}
  html[data-theme=dark] .choice-tile{background:#151d2a}
  html[data-theme=dark] .comment{border-left:3px solid #2b4a75}
  html[data-theme=dark] .driver-answer{border:2px solid #3a4659;background:#1b2433}
  html[data-theme=dark] .driver-answer:active,html[data-theme=dark] .driver-answer.selected{background:#172a46}
  html[data-theme=dark] .review-card{background:#151d2a}
  html[data-theme=dark] .success-mark{background:#17362a;color:#86efac}
  html[data-theme=dark] .error-message{background:#3a1f24;color:#fca5a5}
  html[data-theme=dark] .preview-phone{background:#151d2a}
  html[data-theme=dark] .preview-question{background:#1b2433}
  html[data-theme=dark] .compact-record{background:#1b2433}
  html[data-theme=dark] .compact-record > summary:hover{background:#151d2a}
  html[data-theme=dark] .compact-record[open] > summary{background:#151d2a}
  html[data-theme=dark] .status-badge{background:#2a3547;color:#cbd5e1}
  html[data-theme=dark] .status-badge.active{background:#17362a;color:#86efac}
  html[data-theme=dark] .status-badge.pending{background:#3a3018;color:#fcd34d}
  html[data-theme=dark] .status-badge.inactive{background:#3a1f24;color:#fca5a5}
  html[data-theme=dark] .app-notice{background:#172a46;border:1px solid #2b4a75;color:#bfdbfe}
  html[data-theme=dark] .app-notice-text p + p{border-top-color:#2b4a75}
  html[data-theme=dark] .notice-all:has(input:checked){background:#172a46}
  html[data-theme=dark] .notice-region summary,html[data-theme=dark] .notice-down > summary{color:#93c5fd}
  html[data-theme=dark] .notice-will.problem{color:#fca5a5}
  html[data-theme=dark] .login-notice{background:#172a46;border:1px solid #2b4a75;color:#bfdbfe}
  html[data-theme=dark] .tab-count{background:#2a3547;color:#cbd5e1}
  html[data-theme=dark] .tab-count.warn{background:#3a3018;color:#fcd34d}
  html[data-theme=dark] .icon-btn{background:#1b2433}
  html[data-theme=dark] .icon-btn:hover:not(:disabled){background:#151d2a}
  html[data-theme=dark] .tile-row{background:#1b2433}
  html[data-theme=dark] .vis-toggle{background:#151d2a}
  html[data-theme=dark] .vis-toggle .knob::after{background:#1b2433}
  html[data-theme=dark] .vis-toggle.on{color:#86efac;background:#14302a;border-color:#1f5a44}
  html[data-theme=dark] .seg{background:#151d2a}
  html[data-theme=dark] .seg button.on{background:#1b2433}
  html[data-theme=dark] .access-panel{border-color:#5a3d22;background:#2c2219}
  html[data-theme=dark] .swatch.custom{background:#151d2a}
  html[data-theme=dark] .q-empty{border:1px dashed #3a4659}
  html[data-theme=dark] .q-card{background:#1b2433}
  html[data-theme=dark] .q-card.open{border-color:#2b4a75}
  html[data-theme=dark] .q-num{background:#172a46}
  html[data-theme=dark] .q-body{background:#151d2a}
  html[data-theme=dark] .q-warn{background:#3a3018;color:#fcd34d}
  html[data-theme=dark] .branch{border-left:3px solid #2b4a75}
  html[data-theme=dark] .chip-btn{border:1px dashed #2b4a75;background:#1b2433}
  html[data-theme=dark] .chip-btn:hover{background:#172a46}
  html[data-theme=dark] .receipt-card:has(input:checked){background:#172a46}
  html[data-theme=dark] .phone-preview{background:#151d2a}
  html[data-theme=dark] .p-back{background:#1b2433}
  html[data-theme=dark] .p-ans{border:2px solid #3a4659;background:#1b2433}
  html[data-theme=dark] .p-ans.on{background:#172a46}
  html[data-theme=dark] .p-skip{background:#1b2433}
  html[data-theme=dark] .p-review{background:#1b2433}
  html[data-theme=dark] .p-note{border:1px solid #3a4659}
  html[data-theme=dark] .save-bar.dirty{background:#332a14;border-top-color:#6b5520}
  html[data-theme=dark] .save-bar.dirty .save-state{color:#fcd34d}
  html[data-theme=dark] .pending-link{background:#36261a;border:1px solid #5a3d22}
  html[data-theme=dark] .depot-people-group{background:#1b2433}
  html[data-theme=dark] .install-banner{background:#1b2433;border:1px solid #2b4a75}
  html[data-theme=dark] .push-card{background:#1b2433}
  html[data-theme=dark] .pc-push-warn{background:#3a3018;border:1px solid #6b5520;color:#fde68a}
  html[data-theme=dark] .pc-push-warn code{background:#1b2433}
  html[data-theme=dark] .push-card.on{border-color:#1f5a44;background:#14302a}
  html[data-theme=dark] .region-tile{border:2px solid #3a4659;background:#1b2433}
  html[data-theme=dark] .region-tile:has(input:checked){background:#172a46}
  html[data-theme=dark] .row-more{background:#1b2433}
  html[data-theme=dark] .driver-message{background:#3a3018}
  html[data-theme=dark] .driver-message .dm-head{color:#fcd34d}
  html[data-theme=dark] .driver-message .dm-body{color:#e5e7eb}
  html[data-theme=dark] .driver-message .dm-meta{color:#fcd34d}
  html[data-theme=dark] .driver-request{border:1px solid var(--line,#2c3a4e);background:#1b2433}
  html[data-theme=dark] .driver-request .dr-reply{background:#151d2a}
  html[data-theme=dark] .driver-past-message{background:#332a14}
  html[data-theme=dark] .filter-drop{background:#1b2433;border:1px solid var(--line,#2c3a4e)}
  html[data-theme=dark] .filter-drop-foot{border-top:1px solid var(--line,#2c3a4e)}
  html[data-theme=dark] .presence-chip.on{background:#17362a;color:#86efac}
  html[data-theme=dark] .presence-chip.off{background:#151d2a}
  html[data-theme=dark] .access-strip{background:#172a46;border:1px solid #2b4a75}
  html[data-theme=dark] .pick-filter{border:1px solid #3a4659}
  html[data-theme=dark] .pick-filter button{background:#1b2433;color:#cbd5e1}
  html[data-theme=dark] .pick-filter button+button{border-left:1px solid #3a4659}
  html[data-theme=dark] .pick-filter b{background:#2a3547;color:#e5e7eb}
  html[data-theme=dark] .driver-pick{border:1px solid #3a4659;background:#1b2433}
  html[data-theme=dark] .pick-group{background:#151d2a;border-bottom:1px solid #2c3a4e}
  html[data-theme=dark] .pick-row:hover{background:#151d2a}
  html[data-theme=dark] .pick-row.picked{background:#172a46}
  html[data-theme=dark] .pick-name{color:#e5e7eb}
  html[data-theme=dark] .pick-warning{background:#3a3018;color:#fcd34d}
  html[data-theme=dark] .roster th{border-bottom:1px solid #2c3a4e}
  html[data-theme=dark] .feedback-kinds label{border:1px solid var(--line,#3a4659)}
  html[data-theme=dark] .feedback-kinds label:has(input:checked){background:#172a46;color:#93c5fd}
  html[data-theme=dark] .pick-row,html[data-theme=dark] .roster td{border-bottom-color:#2c3a4e}
  html[data-theme=dark] .pc-push-board .link-btn,html[data-theme=dark] .people-group > summary::after,html[data-theme=dark] details.roster-group summary h2::after{color:#93c5fd}
  html[data-theme=dark] .audit-tag{background:#2a3547;color:#cbd5e1}
  html[data-theme=dark] .audit-tag.in{background:#1c3557;color:#93c5fd}
  html[data-theme=dark] .audit-tag.out{background:#17362a;color:#86efac}
  html[data-theme=dark] .audit-keep summary{color:#93c5fd}
</style>
</head>
<body>
  <header class="topbar">
    <div class="shell topbar-inner">
      <div class="brand{% if user and user.role == 'admin' %} brand-short{% endif %}"><img src="{{ url_for('static', filename='quickdispatch-icon.svg') }}" alt="" style="height:34px;vertical-align:middle;margin-right:10px;">QuickDispatch</div>
      <nav class="nav">
        {% if user %}
          {% set here = request.endpoint or '' %}
          {% if user.role == 'driver' %}<a class="nav-link{% if here.startswith('driver') %} here{% endif %}" href="{{ url_for('driver_home') }}">Driver</a>{% endif %}
          {% if user.role in ['dispatch', 'admin'] %}<a class="nav-link{% if here.startswith('dispatch') %} here{% endif %}" href="{{ url_for('dispatch_dashboard') }}">Dispatch</a>{% endif %}
          {% if user.role == 'dispatch' %}<a class="nav-link pc-only{% if here == 'audit_log' %} here{% endif %}" href="{{ url_for('audit_log') }}">Audit log</a>{% endif %}
          {% if user.role == 'depot' %}<a class="nav-link{% if here.startswith('depot') %} here{% endif %}" href="{{ url_for('depot_access_dashboard') }}">Depot people</a>{% endif %}
          {% if user.role == 'admin' %}
            <a class="nav-link{% if here.startswith('admin') and here != 'admin_feedback' %} here{% endif %}" href="{{ url_for('admin_dashboard') }}">Admin</a>
            <a class="nav-link{% if here == 'admin_feedback' %} here{% endif %}" href="{{ url_for('admin_feedback') }}">Feedback{% if new_feedback %} <span class="count-dot">{{ new_feedback }}</span>{% endif %}</a>
            <a class="nav-link pc-only{% if here == 'audit_log' %} here{% endif %}" href="{{ url_for('audit_log') }}">Audit log</a>
          {% endif %}
          {# PC notifications: the board moves its settings into this drop-down. #}
          <details class="menu bell-menu pc-only" id="bell-menu" hidden>
            <summary class="menu-button icon-only" title="PC notifications" aria-label="PC notifications">
              <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>
              <span class="bell-dot"></span>
            </summary>
            <div class="menu-panel bell-panel" id="bell-panel"></div>
          </details>
          <details class="menu account-menu">
            <summary class="menu-button" title="Your account">
              <span class="avatar">{{ (user.display_name or '?')[:1]|upper }}</span><span class="account-name">{{ user.display_name }}</span><span class="caret">&#9662;</span>
            </summary>
            <div class="menu-panel">
              <div class="menu-head"><strong>{{ user.display_name }}</strong><span>{{ {'dispatch': 'Dispatcher', 'depot': 'Depot access', 'driver': 'Driver', 'admin': 'Admin'}.get(user.role, user.role|title) }}</span></div>
              {% if user.role in ['dispatch', 'admin'] %}<a class="phone-only" href="{{ url_for('audit_log') }}">Audit log</a>{% endif %}
              {% if user.role != 'admin' %}<a href="{{ url_for('send_feedback', **{'from': request.path}) }}">Send feedback</a>{% endif %}
              <a href="{{ url_for('change_password') }}">Change password</a>
              <button type="button" class="theme-toggle" id="theme-toggle">Dark theme <span class="switch" aria-hidden="true"></span></button>
              <a href="{{ url_for('logout') }}">Log out</a>
            </div>
          </details>
        {% endif %}
      </nav>
    </div>
  </header>
  <script>
    (function () {
      // Drop-down menus in the top bar: one open at a time, close on a click elsewhere or Esc.
      const menus = () => [...document.querySelectorAll("details.menu")];
      document.addEventListener("click", (event) => {
        menus().forEach((menu) => { if (menu.open && !menu.contains(event.target)) menu.open = false; });
      });
      document.addEventListener("keydown", (event) => { if (event.key === "Escape") menus().forEach((menu) => { menu.open = false; }); });
      document.addEventListener("toggle", (event) => {
        if (event.target.matches && event.target.matches("details.menu") && event.target.open) menus().forEach((menu) => { if (menu !== event.target) menu.open = false; });
      }, true);
      const toggle = document.getElementById("theme-toggle");
      if (!toggle) return;
      const paint = () => toggle.classList.toggle("on", document.documentElement.dataset.theme === "dark");
      toggle.addEventListener("click", () => {
        const dark = document.documentElement.dataset.theme !== "dark";
        if (dark) document.documentElement.dataset.theme = "dark"; else delete document.documentElement.dataset.theme;
        try { localStorage.setItem("qd-theme", dark ? "dark" : "light"); } catch (_) {}
        paint();
      });
      paint();
    })();
  </script>
  <main class="shell">
    {% set messages = get_flashed_messages() %}
    {% if messages %}
      <div class="{{ 'toast-stack' if request.endpoint == 'dispatch_dashboard' else 'flash-stack' }}" role="status">
        {% for message in messages %}<div class="flash">{{ message }}</div>{% endfor %}
      </div>
    {% endif %}
    {% if user and user.role in ('driver', 'depot') %}
      <div class="app-notice" id="app-notice" role="note" aria-live="polite" {% if not app_notices %}hidden{% endif %}>
        <span class="app-notice-icon" aria-hidden="true">i</span>
        <div class="app-notice-text" id="app-notice-text">{% for text in app_notices %}<p>{{ text }}</p>{% endfor %}</div>
      </div>
      <script>
        // Pick up a notice Dispatch puts up, changes or takes down, without a reload.
        (function () {
          const box = document.getElementById("app-notice");
          const list = document.getElementById("app-notice-text");
          let last = Date.now();
          window.qdShowNotices = (texts) => {
            last = Date.now();
            const shown = [...list.children].map((line) => line.textContent);
            if (JSON.stringify(shown) !== JSON.stringify(texts)) {
              list.replaceChildren(...texts.map((text) => { const line = document.createElement("p"); line.textContent = text; return line; }));
            }
            box.hidden = !texts.length;
          };
          async function check() {
            if (document.hidden) return;
            // The driver screen's own refresh, every few seconds, brings the notices with it.
            if (window.qdRefreshNow) { window.qdRefreshNow(); return; }
            try {
              const response = await fetch({{ url_for('current_notice')|tojson }}, {headers: {"X-Requested-With": "fetch", "Accept": "application/json"}});
              if (!response.ok) return;
              window.qdShowNotices((await response.json()).texts || []);
            } catch (err) { /* offline: try again next time */ }
          }
          setInterval(() => { if (Date.now() - last > 25000) check(); }, 30000);
          // Straight away when the app comes back to the front, or a notification arrives.
          document.addEventListener("visibilitychange", check);
          window.addEventListener("pageshow", (event) => { if (event.persisted) check(); });
          if ("serviceWorker" in navigator) navigator.serviceWorker.addEventListener("message", (event) => { if (event.data === "refresh") check(); });
        })();
      </script>
    {% endif %}
    <div class="install-banner" id="install-banner" hidden>
      <img src="{{ url_for('static', filename='icons/icon-192.png') }}" alt="">
      <div class="install-text" id="install-text">
        <strong>Install QuickDispatch</strong>
        Add it to your home screen to open it like an app.
      </div>
      <button class="btn compact" type="button" id="install-button" hidden>Install</button>
      <button class="install-close" type="button" id="install-close" aria-label="Hide install tip">&times;</button>
    </div>
    {{ body|safe }}
  </main>
<script>
(function(){
  // Phone app support: register the service worker and offer "Add to Home Screen".
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => navigator.serviceWorker.register('/quickdispatch-app.js').catch(() => {}));
  }
  {% if user %}window.addEventListener('load', () => { window.QD.relink().catch(() => {}); });{% endif %}
  const banner = document.getElementById('install-banner');
  if (!banner) return;
  const standalone = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  const dismissedAt = Number(localStorage.getItem('qd-install-dismissed') || 0);
  const recentlyDismissed = Date.now() - dismissedAt < 30 * 24 * 3600 * 1000;
  if (standalone || recentlyDismissed) return;
  const hide = () => { banner.hidden = true; };
  document.getElementById('install-close').addEventListener('click', () => {
    localStorage.setItem('qd-install-dismissed', String(Date.now())); hide();
  });
  const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  if (isIOS) {
    document.getElementById('install-text').innerHTML = '<strong>Install QuickDispatch</strong>Tap <svg class="share-icon" viewBox="0 0 24 24" fill="none" stroke="#2563eb" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-label="Share"><path d="M12 3v12"/><path d="M8 7l4-4 4 4"/><path d="M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7"/></svg> Share, then <b>Add to Home Screen</b>.';
    banner.hidden = false;
    return;
  }
  // Android Chrome / Edge / desktop Chrome: show our own Install button.
  let deferredPrompt = null;
  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    deferredPrompt = event;
    document.getElementById('install-button').hidden = false;
    banner.hidden = false;
  });
  document.getElementById('install-button').addEventListener('click', async () => {
    if (!deferredPrompt) return;
    deferredPrompt.prompt();
    await deferredPrompt.userChoice;
    deferredPrompt = null; hide();
  });
  window.addEventListener('appinstalled', hide);
})();
</script>
<script>
(function(){
  const key='portal-scroll:'+location.pathname;
  const editKey='portal-edited-section:'+location.pathname;
  const y=sessionStorage.getItem(key);
  if(y){requestAnimationFrame(()=>scrollTo(0,Number(y)));sessionStorage.removeItem(key);}
  const editedId=sessionStorage.getItem(editKey);
  if(editedId){const edited=document.getElementById(editedId);if(edited&&edited.tagName==='DETAILS')edited.open=false;sessionStorage.removeItem(editKey);}
  document.querySelectorAll('form').forEach(form=>form.addEventListener('submit',()=>{
    sessionStorage.setItem(key,String(scrollY));
    const section=form.closest('details[id]'); if(section)sessionStorage.setItem(editKey,section.id);
  }));
  const bindSearch=(id)=>{const el=document.getElementById(id);if(!el)return;el.addEventListener('input',()=>{
    const q=el.value.trim().toLowerCase(); let first=null;
    document.querySelectorAll('[data-driver-search]').forEach(card=>{const match=!q||card.dataset.driverSearch.includes(q);card.style.display=match?'':'none';if(match&&q){card.open=true;card.closest('details.depot-people-group')?.setAttribute('open','');if(!first)first=card;}});
    if(first)first.scrollIntoView({behavior:'smooth',block:'center'});
  });};
  bindSearch('admin-driver-search'); bindSearch('depot-driver-search');
  document.querySelectorAll('input[data-numeric-only]').forEach(input=>input.addEventListener('input',()=>input.value=input.value.replace(/\\D/g,'')));
})();
</script>
</body>
</html>
"""


DRIVER_NOTICE_MAX_LENGTH = 200
DRIVER_NOTICES_KEPT = 10  # how many taken-down notices to keep for using again


def read_setting(name, kind):
    """A saved setting kept as JSON, or None if there isn't one of this kind (dict or list)."""
    row = query_one("SELECT value FROM app_settings WHERE setting = ?", (name,))
    try:
        value = json.loads(row["value"]) if row else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, kind) else None


def save_setting(name, value, log=None):
    execute(
        "INSERT INTO app_settings (setting, value) VALUES (?, ?) "
        "ON CONFLICT (setting) DO UPDATE SET value = excluded.value",
        (name, json.dumps(value)),
        log=log,
    )


def get_login_notice():
    """The admin's message on the login screen."""
    saved = read_setting("notice", dict) or {}
    text = (saved.get("login_text") or "").strip()
    return {"text": text, "on": bool(saved.get("login_on") and text)}


def login_notice():
    notice = get_login_notice()
    return notice["text"] if notice["on"] else None


def driver_notices():
    """Dispatch's notices for drivers, newest first, on or taken down.

    Each is for every driver ("everyone"), or for whole regions and/or single depots.
    """
    saved = read_setting("driver_notices", list)
    if saved is None:
        # Admins used to set one message for everyone or for chosen regions: carry it over.
        old = read_setting("notice", dict) or {}
        text = (old.get("app_text") or "").strip()
        saved = [{
            "id": "carried-over", "text": text, "on": bool(old.get("app_on")),
            "everyone": not old.get("regions"), "regions": old.get("regions") or [], "depots": [], "by": "", "at": "",
        }] if text else []
    return describe_notices(saved)


def describe_notices(saved):
    """Add who each notice reaches, leaving out regions and depots that no longer exist."""
    regions = {group["id"]: group["name"] for group in group_options(active_only=False)}
    depots = {depot["id"]: depot for depot in depot_options(active_only=False)}
    notices = []
    for item in saved:
        notice = {key: item.get(key) for key in ("id", "text", "on", "everyone", "by", "at")}
        # A deleted region or depot simply drops off. That never turns into "every driver".
        notice["regions"] = [i for i in regions if i in (item.get("regions") or [])]
        notice["depots"] = [i for i in depots if i in (item.get("depots") or [])]
        # Every region it reaches, so a board can show the notices that matter to it.
        notice["in_regions"] = [i for i in regions if i in notice["regions"] or i in {depots[d]["group_id"] for d in notice["depots"]}]
        notice["where"] = notice_where(notice, regions, depots)
        notices.append(notice)
    return notices


def notice_where(notice, regions, depots, only_region=None):
    """Who a notice is for, in words. only_region: just the part about that region."""
    if notice["everyone"]:
        return "Every driver"
    names = [f"All of {regions[i]}" for i in notice["regions"] if only_region in (None, i)]
    names += [depots[i]["name"] for i in notice["depots"] if only_region in (None, depots[i]["group_id"])]
    return ", ".join(names) or "Nobody (its depot was removed)"


def notify_drivers_of_notice(notice, who):
    """Send a notice to the phones of the drivers it's for. Returns what to tell the dispatcher.

    who: "shift" (only drivers on the shift that's on now), "everyone" or "none".
    """
    if who == "none" or not push_ready():
        return ""
    shift = current_shift() if who != "everyone" else None
    on_shift = drivers_on_shift(shift) if shift else set()
    # Same rule as on screen: the depot they're running from this shift, else their home depot.
    depot_ids = {depot["name"]: depot["id"] for depot in depot_options(active_only=False)}
    regions = {depot["id"]: depot["group_id"] for depot in depot_options(active_only=False)}
    this_shift = time.time() - app.config["SHIFT_HOURS"] * 3600
    phones = []
    for row in query_all(
        """
        SELECT s.*, u.home_depot_id
        FROM push_subscriptions s
        JOIN users u ON u.id = s.user_id
        WHERE u.active = 1 AND COALESCE(u.access_role, u.role) = 'driver'
        """
    ):
        seen = DRIVER_SEEN.get(row["user_id"]) or {}
        running_from = depot_ids.get(seen.get("depot")) if seen.get("at", 0) >= this_shift else None
        if shift and row["user_id"] not in on_shift:
            continue
        if notice_is_for(notice, {running_from or row["home_depot_id"]}, regions):
            phones.append(row)
    send_push(phones, {
        "title": "Notice from Dispatch",
        "body": notice["text"],
        "url": url_for("driver_home"),
        "tag": f"notice-{notice['id']}",
    })
    drivers = len({row["user_id"] for row in phones})
    kind = f"{shift['name']} shift driver" if shift else "driver"
    if not drivers:
        return f" No notification sent: no {kind}s there have notifications on."
    return f" Notification sent to {drivers} {kind}{'' if drivers == 1 else 's'}."


def notify_choice(missing):
    """Who the dispatcher chose to notify. missing: what to use if the page didn't say."""
    who = request.form.get("notify", missing)
    return who if who in {"shift", "everyone", "none"} else "shift"


def notice_is_for(notice, depot_ids, regions):
    """Does a notice reach someone at these depots? regions: each depot's region."""
    return bool(
        notice["everyone"]
        or depot_ids & set(notice["depots"])
        or {regions.get(i) for i in depot_ids} & set(notice["regions"])
    )


def save_driver_notices(notices, log=None):
    keep = ("id", "text", "on", "everyone", "regions", "depots", "by", "at")
    taken_down = [notice["id"] for notice in notices if not notice["on"]]
    dropped = set(taken_down[DRIVER_NOTICES_KEPT:])
    save_setting("driver_notices", [{key: notice[key] for key in keep} for notice in notices if notice["id"] not in dropped], log)


def notices_on_board(notices, group_ids):
    """The notices that reach these regions (no regions = all of them)."""
    wanted = {int(i) for i in group_ids if str(i).isdecimal()}
    return [n for n in notices if not wanted or n["everyone"] or wanted & set(n["in_regions"])]


def app_notices_for(user):
    """What this person sees at the top of their screen: a list of texts, newest first.

    Drivers: notices for the depot they're running from today (else their home depot).
    Depot staff: notices for the depots they look after. Dispatch manages them from the board.
    """
    if not user or user["role"] not in {"driver", "depot"}:
        return []
    showing = [notice for notice in driver_notices() if notice["on"]]
    if not showing:
        return []
    if user["role"] == "driver":
        mine = {(session.get("shift_profile") or {}).get("depot_id") or user["home_depot_id"]}
    else:
        mine = {row["depot_id"] for row in query_all("SELECT depot_id FROM user_depots WHERE user_id = ?", (user["id"],))}
    regions = {depot["id"]: depot["group_id"] for depot in depot_options(active_only=False)}
    return [notice["text"] for notice in showing if notice_is_for(notice, mine, regions)]


def render_page(title, body, **context):
    user = current_user()
    new_feedback = 0
    if user and user["role"] == "admin":
        new_feedback = query_one("SELECT COUNT(*) AS n FROM feedback WHERE status = 'new'")["n"]
    return render_template_string(
        BASE_TEMPLATE,
        title=title,
        body=render_template_string(body, **context),
        user=user,
        new_feedback=new_feedback,
        app_notices=app_notices_for(user),
        push_key=app.config["VAPID_PUBLIC_KEY"] if push_enabled() else "",
    )


@app.route("/manifest.webmanifest")
def web_manifest():
    """Tells phones how to install QuickDispatch as a home-screen app."""
    manifest = {
        "name": "QuickDispatch",
        "short_name": "QuickDispatch",
        "description": "Quick messages between drivers and dispatch.",
        "id": "/",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f7fafc",
        "theme_color": "#2563eb",
        "icons": [
            {"src": url_for("static", filename="icons/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": url_for("static", filename="icons/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": url_for("static", filename="icons/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    response = jsonify(manifest)
    response.mimetype = "application/manifest+json"
    return response


@app.route("/quickdispatch-app.js")
@app.route("/sw.js")  # old address, kept so devices that installed it earlier still get updates
def service_worker():
    # Served from the site root so it can look after every page of the app.
    response = app.send_static_file("sw.js")
    response.headers["Content-Type"] = "application/javascript"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/health")
def health():
    # Visited every 10 minutes by cron-job.org so Render's free plan doesn't put the
    # app to sleep. Deliberately does no database work: Neon's free plan is allowed to
    # sleep, and waking it every 10 minutes would use up its free hours.
    response = app.response_class("ok", mimetype="text/plain")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/offline")
def offline_page():
    return app.send_static_file("offline.html")


@app.route("/")
def index():
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    if user["role"] == "driver":
        return redirect(url_for("driver_home"))
    if user["role"] == "dispatch":
        return redirect(url_for("dispatch_dashboard"))
    if user["role"] == "depot":
        return redirect(url_for("depot_access_dashboard"))
    return redirect(url_for("admin_dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = query_one("SELECT * FROM users WHERE username = ?", (username,))
        valid_password = bool(user and check_password_hash(user["password_hash"], password))
        public_default = (
            app.config.get("BLOCK_DEFAULT_PASSWORDS")
            and valid_password
            and DEFAULT_PASSWORDS.get(user["username"]) == password
        )
        if public_default:
            flash("This account still has its starting password, which isn't safe to use on the live site. Ask your admin to reset it.")
        elif user and valid_password and user["access_status"] == "pending":
            flash("Your account is awaiting approval from your transport depot.")
        elif user and valid_password and user["access_status"] == "rejected":
            flash("Your access request was not approved. Contact your transport depot for assistance.")
        elif user and valid_password and not user["active"]:
            flash("Your account is inactive or disabled. Contact your transport depot for assistance.")
        elif not user:
            flash("Login failed. Check the driver number or username and password.")
        elif not valid_password:
            flash("Incorrect password.")
        else:
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            if user["role"] == "driver":
                session.pop("shift_profile", None)
            if user["must_change_password"]:
                return redirect(url_for("change_password", required=1))
            return redirect(url_for("index"))

    body = """
    <section class="panel" style="max-width:460px;margin:48px auto;text-align:center;">
      <img src="{{ url_for('static', filename='quickdispatch-icon.svg') }}" alt="" style="width:88px;height:88px;margin:0 auto 18px;display:block;">
      <h1>QuickDispatch</h1>
      <p class="small">Non-urgent transport updates for Dispatch.</p>
      {% if login_notice %}<div class="login-notice" role="note">{{ login_notice }}</div>{% endif %}
      <form method="post" style="text-align:left;">
        <div class="field"><label for="username">Driver number or username</label><input id="username" name="username" autocomplete="username" required autofocus></div>
        <div class="field"><label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required></div>
        <button class="btn full" type="submit">Login</button>
      </form>
      <details style="margin-top:12px;text-align:left;"><summary class="btn ghost full" style="list-style:none;text-align:center;">Forgot password?</summary><p class="small" style="margin-top:10px;">Contact your transport depot to have your password reset.</p></details>
      <a class="btn ghost full" style="margin-top:12px;" href="{{ url_for('request_access') }}">Request access</a>
      <a class="btn ghost full" style="margin-top:12px;" href="{{ url_for('install_guide') }}">How to install the app</a>
    </section>
    """
    return render_page("Login", body, login_notice=login_notice())


@app.route("/install")
def install_guide():
    # A page anyone can open, so the link can be texted to new drivers.
    body = """
    <section class="panel install-guide" style="max-width:640px;margin:24px auto;">
      <img src="{{ url_for('static', filename='quickdispatch-icon.svg') }}" alt="" style="width:64px;height:64px;display:block;margin-bottom:12px;">
      <h1>Install QuickDispatch</h1>
      <p>QuickDispatch is a web app: you add it to your phone's home screen from the browser. There's nothing to download from an app store, and it's free.</p>
      <p class="small">Only send messages while you're stopped.</p>

      <h2>Android</h2>
      <ol>
        <li>Open <strong>{{ site }}</strong> in <strong>Chrome</strong>.</li>
        <li>Tap <strong>Install</strong> on the banner. No banner? Tap the <strong>⋮</strong> menu, then <strong>Install app</strong> (or <strong>Add to Home screen</strong>).</li>
        <li>Open QuickDispatch from the new icon on your home screen.</li>
      </ol>

      <h2>iPhone</h2>
      <ol>
        <li>Open <strong>{{ site }}</strong> in <strong>Safari</strong> (not Chrome).</li>
        <li>Tap the <strong>Share</strong> button (the square with an arrow), then <strong>Add to Home Screen</strong>, then <strong>Add</strong>.</li>
        <li>Open QuickDispatch from the new icon. Notifications only work when it's opened from the icon, and need iOS 16.4 or newer.</li>
      </ol>

      <h2>First login</h2>
      <ul>
        <li><strong>New driver?</strong> Tap <strong>Request access</strong> on the login screen and enter your driver number, name, home depot and a password. Your depot approves it, then you log in with your driver number.</li>
        <li>Each shift, confirm your truck and depot. The app asks again after 14 hours.</li>
        <li>You stay logged in for 30 days on your phone.</li>
      </ul>

      <h2>Notifications</h2>
      <ul>
        <li><strong>Drivers:</strong> tap <strong>Turn on</strong> in the Notifications box and choose <strong>Allow</strong>. You'll get a notification when Dispatch replies.</li>
        <li><strong>Dispatchers:</strong> after logging in, tick the regions you're covering and tap <strong>Start</strong>, then <strong>Allow</strong>. You're notified about new requests in those regions until you tap <strong>Off duty</strong> or 14 hours pass.</li>
        <li>Pressed <strong>Block</strong> by mistake? Turn notifications back on for this site in your phone's settings, then try again.</li>
      </ul>

      <h2>Forgot your password?</h2>
      <p>Contact your transport depot to have it reset.</p>

      <a class="btn full" style="margin-top:16px;" href="{{ url_for('login') }}">Go to login</a>
    </section>
    """
    return render_page("Install", body, site=request.host)


@app.route("/request-access", methods=["GET", "POST"])
def request_access():
    depots = depot_options()
    if request.method == "POST":
        driver_number = request.form.get("driver_number", "").strip()
        display_name = request.form.get("display_name", "").strip()
        depot_id = request.form.get("depot_id", "").strip()
        password = request.form.get("password", "")
        if not driver_number or not display_name or not depot_id or len(password) < 6:
            flash("Complete all fields. Password must be at least 6 characters.")
        elif not query_one("SELECT id FROM depots WHERE id = ? AND active = 1", (depot_id,)):
            flash("Choose a valid depot.")
        else:
            username = driver_number
            try:
                new_id = execute("""
                    INSERT INTO users
                    (username, display_name, password_hash, role, active, created_at,
                     driver_number, home_depot_id, access_status)
                    VALUES (?, ?, ?, 'driver', 0, ?, ?, ?, 'pending')
                """, (username, display_name, generate_password_hash(password), now_iso(), driver_number, depot_id))
                notify_dispatchers_of_access_request(new_id)
                flash("Access requested. Your depot team must approve the account before you can log in.")
                return redirect(url_for("login"))
            except IntegrityError:
                flash("That driver number already has an account or pending request.")
    body = """
    <section class="panel" style="max-width:560px;margin:auto;">
      <h1>Request driver access</h1>
      <p>Your driver number will be your username. The depot team will review the request.</p>
      <form method="post">
        <div class="field"><label>Driver number</label><input name="driver_number" type="text" inputmode="numeric" pattern="[0-9]*" required autofocus></div>
        <div class="field"><label>Your name</label><input name="display_name" required></div>
        <div class="field"><label>Home depot</label><select name="depot_id" required><option value="">Choose depot</option>{% for depot in depots %}<option value="{{ depot.id }}">{{ depot.name }}</option>{% endfor %}</select></div>
        <div class="field"><label>Password</label><input name="password" type="password" minlength="6" autocomplete="new-password" required></div>
        <button class="btn full" type="submit">Submit access request</button>
        <a class="btn ghost full" style="margin-top:10px;" href="{{ url_for('login') }}">Back to login</a>
      </form>
    </section>
    """
    return render_page("Request access", body, depots=depots)


def permitted_depot_ids(user):
    if user["role"] == "admin":
        return [row["id"] for row in query_all("SELECT id FROM depots")]
    return [row["depot_id"] for row in query_all("SELECT depot_id FROM user_depots WHERE user_id = ?", (user["id"],))]


def depot_managed_driver(user_id, manager=None):
    manager = manager or current_user()
    target = query_one(
        """
        SELECT id, username, display_name, role, COALESCE(access_role, role) AS effective_role,
               active, driver_number, home_depot_id, access_status
        FROM users
        WHERE id = ?
        """,
        (user_id,),
    )
    if not target:
        abort(404)
    if target["effective_role"] != "driver":
        abort(403)
    if target["home_depot_id"] not in permitted_depot_ids(manager):
        abort(403)
    return target


@app.route("/depot-access")
@roles_required("depot", "admin")
def depot_access_dashboard():
    user = current_user()
    depot_ids = permitted_depot_ids(user)
    people = []
    managed_depots = []
    if depot_ids:
        placeholders = ",".join("?" for _ in depot_ids)
        managed_depots = [dict(row) for row in query_all(
            f"SELECT id, name FROM depots WHERE id IN ({placeholders}) AND active = 1 ORDER BY name",
            depot_ids,
        )]
        people = [dict(row) for row in query_all(
            f"""
            SELECT u.*, d.name AS depot_name
            FROM users u
            JOIN depots d ON d.id = u.home_depot_id
            WHERE COALESCE(u.access_role, u.role) = 'driver'
              AND u.home_depot_id IN ({placeholders})
            ORDER BY
              d.name,
              CASE u.access_status WHEN 'pending' THEN 0 ELSE 1 END,
              u.display_name
            """,
            depot_ids,
        )]
    for depot in managed_depots:
        depot["people"] = [person for person in people if person["home_depot_id"] == depot["id"]]
        depot["pending_count"] = sum(1 for person in depot["people"] if person["access_status"] == "pending")

    body = """
    <section class="hero">
      <div><h1>Depot people</h1><p>Approve and manage drivers for your assigned depots.</p></div>
      <div class="actions"><a class="btn" href="{{ url_for('dispatch_messages') }}">Message a driver</a>
      <a class="btn ghost" href="{{ url_for('dispatch_drivers') }}">Who's on now</a></div>
    </section>
    {% set total_pending = managed_depots|sum(attribute='pending_count') %}
    {% if total_pending %}
      <section class="panel" style="border-color:#fed7aa;background:#fffaf5;">
        <h2 style="margin-bottom:6px;">Pending approvals <span class="status-badge pending">{{ total_pending }}</span></h2>
        <div class="pending-overview">
          {% for depot in managed_depots if depot.pending_count %}
            <a class="pending-link" href="#depot-{{ depot.id }}"><span>{{ depot.name }}</span><span class="pending-count">{{ depot.pending_count }}</span></a>
          {% endfor %}
        </div>
      </section>
    {% endif %}
    <section class="panel">
      <h2>Drivers by depot</h2><div class="field"><label for="depot-driver-search">Search driver number or name</label><input id="depot-driver-search" type="search" placeholder="Start typing..."></div>
      {% for depot in managed_depots %}
        <details id="depot-{{ depot.id }}" class="depot-people-group" {% if depot.pending_count %}open{% endif %}>
          <summary>
            <span>{{ depot.name }}</span>
            <span class="small">{{ depot.people|length }} driver{{ '' if depot.people|length == 1 else 's' }}</span>
            {% if depot.pending_count %}<span class="status-badge pending">{{ depot.pending_count }} pending</span>{% endif %}
          </summary>
          {% for item in depot.people %}
            <details class="compact-record" data-driver-search="{{ (item.display_name ~ ' ' ~ (item.driver_number or item.username))|lower }}">
              <summary>
                <span class="record-title"><strong>{{ item.display_name }}</strong><span>Driver {{ item.driver_number or item.username }}</span></span>
                <span>{{ item.depot_name }}</span>
                <span class="status-badge {{ 'active' if item.active else ('pending' if item.access_status == 'pending' else 'inactive') }}">{{ 'Active' if item.active else ('Pending' if item.access_status == 'pending' else ('Rejected' if item.access_status == 'rejected' else 'Inactive')) }}</span>
              </summary>
              <div class="record-body">
                <form id="depot-user-save-{{ item.id }}" method="post" action="{{ url_for('depot_update_driver', user_id=item.id) }}" class="grid three">
                  <div class="field"><label>Name</label><input name="display_name" value="{{ item.display_name }}" required></div>
                  <div class="field"><label>Driver number</label><input name="driver_number" value="{{ item.driver_number or item.username }}" required></div>
                  <div class="field"><label>Home depot</label><select name="home_depot_id" required>{% for destination in managed_depots %}<option value="{{ destination.id }}" {% if destination.id == item.home_depot_id %}selected{% endif %}>{{ destination.name }}</option>{% endfor %}</select></div>
                </form>
                <div class="record-actions">
                  {% if item.access_status == 'pending' %}
                    <form method="post" action="{{ url_for('approve_driver_access', user_id=item.id) }}"><button class="btn" type="submit">Approve</button></form>
                    <form method="post" action="{{ url_for('reject_driver_access', user_id=item.id) }}"><button class="btn red" type="submit">Reject</button></form>
                  {% endif %}
                  {% if item.active %}<a class="btn" href="{{ url_for('dispatch_messages', driver=item.id) }}">Message</a>{% endif %}
                  <button class="btn secondary" form="depot-user-save-{{ item.id }}" type="submit">Save details</button>
                  <details><summary class="btn amber" style="list-style:none;">Reset password</summary><form method="post" action="{{ url_for('depot_reset_driver_password', user_id=item.id) }}" class="inline" style="margin-top:8px;"><input name="password" type="password" minlength="6" placeholder="New password" required style="width:170px;"><button class="btn amber" type="submit">Apply</button></form></details>
                  <form method="post" action="{{ url_for('depot_toggle_driver', user_id=item.id) }}"><button class="btn ghost" type="submit">{{ 'Make inactive' if item.active else 'Make active' }}</button></form>
                  <form method="post" action="{{ url_for('depot_delete_driver', user_id=item.id) }}" onsubmit="return confirm('Delete this driver account? Existing request history will remain.');"><button class="btn red" type="submit">Delete</button></form>
                </div>
              </div>
            </details>
          {% else %}
            <p class="small empty-group">No drivers assigned to this depot.</p>
          {% endfor %}
        </details>
      {% else %}
        <p class="small">No depots are assigned to your account.</p>
      {% endfor %}
    </section>
    """
    return render_page("Depot people", body, managed_depots=managed_depots)


@app.route("/depot-access/<int:user_id>/approve", methods=["POST"])
@roles_required("depot", "admin")
def approve_driver_access(user_id):
    user = current_user()
    target = depot_managed_driver(user_id, user)
    if target["access_status"] != "pending":
        abort(404)
    execute(
        "UPDATE users SET active=1, access_status='approved', reviewed_at=?, reviewed_by=? WHERE id=?",
        (now_iso(), user["id"], user_id),
    )
    flash("Driver access approved.")
    return redirect(url_for("depot_access_dashboard"))


@app.route("/depot-access/<int:user_id>/reject", methods=["POST"])
@roles_required("depot", "admin")
def reject_driver_access(user_id):
    user = current_user()
    target = depot_managed_driver(user_id, user)
    if target["access_status"] != "pending":
        abort(404)
    execute(
        "UPDATE users SET active=0, access_status='rejected', reviewed_at=?, reviewed_by=? WHERE id=?",
        (now_iso(), user["id"], user_id),
    )
    flash("Driver access rejected.")
    return redirect(url_for("depot_access_dashboard"))


@app.route("/depot-access/<int:user_id>/update", methods=["POST"])
@roles_required("depot", "admin")
def depot_update_driver(user_id):
    manager = current_user()
    depot_managed_driver(user_id, manager)
    display_name = request.form.get("display_name", "").strip()
    driver_number = request.form.get("driver_number", "").strip()
    depot_id_raw = request.form.get("home_depot_id", "").strip()
    if not display_name or not driver_number or not depot_id_raw.isdigit():
        flash("Name, driver number and depot are required.")
        return redirect(url_for("depot_access_dashboard"))
    depot_id = int(depot_id_raw)
    if depot_id not in permitted_depot_ids(manager):
        abort(403)
    try:
        execute(
            "UPDATE users SET display_name=?, driver_number=?, username=?, home_depot_id=? WHERE id=?",
            (display_name, driver_number, driver_number, depot_id, user_id),
        )
        flash("Driver details updated.")
    except IntegrityError:
        flash("That driver number is already in use.")
    return redirect(url_for("depot_access_dashboard"))


@app.route("/depot-access/<int:user_id>/reset-password", methods=["POST"])
@roles_required("depot", "admin")
def depot_reset_driver_password(user_id):
    depot_managed_driver(user_id)
    password = request.form.get("password", "")
    if len(password) < 6:
        flash("Password must be at least 6 characters.")
    else:
        execute("UPDATE users SET password_hash=?, must_change_password=1 WHERE id=?", (generate_password_hash(password), user_id))
        flash("Driver password reset.")
    return redirect(url_for("depot_access_dashboard"))


@app.route("/depot-access/<int:user_id>/toggle", methods=["POST"])
@roles_required("depot", "admin")
def depot_toggle_driver(user_id):
    target = depot_managed_driver(user_id)
    new_active = 0 if target["active"] else 1
    new_status = "approved" if new_active else target["access_status"]
    execute("UPDATE users SET active=?, access_status=? WHERE id=?", (new_active, new_status, user_id))
    flash("Driver status updated.")
    return redirect(url_for("depot_access_dashboard"))


@app.route("/depot-access/<int:user_id>/delete", methods=["POST"])
@roles_required("depot", "admin")
def depot_delete_driver(user_id):
    depot_managed_driver(user_id)
    execute("DELETE FROM users WHERE id=?", (user_id,))
    flash("Driver deleted. Existing request history is kept.")
    return redirect(url_for("depot_access_dashboard"))


@app.route("/admin/users/<int:user_id>/depots", methods=["POST"])
@roles_required("admin")
def admin_assign_user_depots(user_id):
    target=query_one("SELECT id, COALESCE(access_role, role) AS effective_role FROM users WHERE id=?", (user_id,))
    if not target or target["effective_role"] != "depot": abort(404)
    depot_ids=[int(v) for v in request.form.getlist("depot_id") if v.isdigit()]
    with closing(get_db()) as db:
        db.execute("DELETE FROM user_depots WHERE user_id=?", (user_id,))
        for depot_id in depot_ids:
            db.execute("INSERT OR IGNORE INTO user_depots (user_id, depot_id) VALUES (?, ?)", (user_id, depot_id))
        db.commit()
    flash("Depot assignments updated.")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    user = current_user()
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")
        stored_user = query_one("SELECT password_hash FROM users WHERE id = ?", (user["id"],))

        if not stored_user or not check_password_hash(stored_user["password_hash"], current_password):
            flash("Current password is incorrect.")
        elif len(new_password) < 6:
            flash("New password must be at least 6 characters.")
        elif new_password != confirm_password:
            flash("New passwords do not match.")
        elif check_password_hash(stored_user["password_hash"], new_password):
            flash("New password must be different from your current password.")
        else:
            execute(
                "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                (generate_password_hash(new_password), user["id"]),
            )
            flash("Password changed successfully.")
            return redirect(url_for("index"))

    body = """
    <section class="panel" style="max-width:560px; margin:0 auto;">
      <div class="section-head">
        <div>
          <h1>{{ "Set a new password" if required else "Change password" }}</h1>
          <p class="muted">{% if required %}A temporary password was assigned to your account. Set your own password before continuing.{% else %}Update the password for {{ user.display_name }}.{% endif %}</p>
        </div>
      </div>
      <form method="post" class="stack" autocomplete="off">
        <div class="field">
          <label for="current_password">Current password</label>
          <input id="current_password" name="current_password" type="password" autocomplete="current-password" required autofocus>
        </div>
        <div class="field">
          <label for="new_password">New password</label>
          <input id="new_password" name="new_password" type="password" minlength="6" autocomplete="new-password" required>
          <div class="small">At least 6 characters.</div>
        </div>
        <div class="field">
          <label for="confirm_password">Confirm new password</label>
          <input id="confirm_password" name="confirm_password" type="password" minlength="6" autocomplete="new-password" required>
        </div>
        <div class="split-actions">
          <button class="btn" type="submit">Change password</button>
          {% if not required %}<a class="btn ghost" href="{{ url_for('index') }}">Cancel</a>{% endif %}
        </div>
      </form>
    </section>
    """
    return render_page("Change password", body, user=user, required=bool(request.args.get("required") or user["must_change_password"]))


@app.route("/logout")
def logout():
    endpoint = session.get("push_endpoint")
    if endpoint and session.get("user_id"):
        # Stop this phone/PC getting notifications meant for the person logging out.
        execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ? AND user_id = ?",
            (endpoint, session["user_id"]),
        )
    session.clear()
    return redirect(url_for("login"))


@app.route("/driver/profile", methods=["GET", "POST"])
@roles_required("driver")
def driver_profile():
    depots = depot_options()
    if request.method == "POST":
        driver_name = request.form.get("driver_name", "").strip()
        truck_number = request.form.get("truck_number", "").strip()
        depot_id = request.form.get("depot_id", "").strip()
        depot = query_one(
            """
            SELECT d.id, d.name, g.name AS group_name
            FROM depots d
            LEFT JOIN dispatcher_groups g ON g.id = d.dispatcher_group_id
            WHERE d.id = ? AND d.active = 1
            """,
            (depot_id,),
        )
        if not driver_name or not truck_number or not depot:
            flash("Please enter your name, truck number, and depot.")
        else:
            before = session.get("shift_profile")
            session["shift_profile"] = {
                "driver_name": driver_name,
                "truck_number": truck_number,
                "depot_id": depot["id"],
                "depot_name": depot["name"],
                "dispatcher_group_name": depot["group_name"],
                "saved_at": now_iso(),
                # Swapping trucks part-way through doesn't start a new shift.
                "started_at": shift_started_at(before) if before and not shift_profile_expired(before) else now_iso(),
            }
            if request.form.get("remember_defaults"):
                execute("UPDATE users SET display_name=?, default_truck_number=?, default_depot_id=? WHERE id=?", (driver_name, truck_number, depot["id"], current_user()["id"]))
                flash("Shift details saved and remembered for next login.")
            else:
                flash("Shift details saved for this login.")
            return redirect(url_for("driver_home"))

    profile = session.get("shift_profile", {})
    if not profile:
        u = current_user()
        profile = {"driver_name": u["display_name"], "truck_number": u["default_truck_number"] or "", "depot_id": u["default_depot_id"] or u["home_depot_id"]}
    body = """
    <section class="hero">
      <div>
        <h1>Shift details</h1>
        <p>Confirm these each time you log in. Update them any time you swap trucks.</p>
      </div>
    </section>
    <section class="panel" style="max-width: 560px;">
      <form method="post">
        <div class="field">
          <label for="driver_name">Driver name</label>
          <input id="driver_name" name="driver_name" value="{{ profile.get('driver_name', user.display_name) }}" required>
        </div>
        <div class="field">
          <label for="truck_number">Truck number</label>
          <input id="truck_number" name="truck_number" value="{{ profile.get('truck_number', '') }}" required>
        </div>
        <div class="field">
          <label for="depot_id">Depot based from</label>
          <select id="depot_id" name="depot_id" required>
            <option value="">Select depot</option>
            {% for depot in depots %}
              <option value="{{ depot.id }}" {% if profile.get('depot_id') == depot.id %}selected{% endif %}>
                {{ depot.name }}
              </option>
            {% endfor %}
          </select>
        </div>
        <label class="chip" style="display:flex;margin-bottom:12px;"><input type="checkbox" name="remember_defaults" style="width:auto;min-height:0;"> Remember these details for future logins</label><button class="btn" type="submit">Continue</button>
      </form>
    </section>
    """
    return render_page("Shift Details", body, depots=depots, profile=profile, user=current_user())


def shift_started_at(profile):
    """When this driver first confirmed their truck and depot for this shift."""
    return (profile or {}).get("started_at") or (profile or {}).get("saved_at") or ""


def shift_profile_expired(profile):
    times = [parse_iso(profile.get("saved_at")), parse_iso(shift_started_at(profile))]
    if not all(times):
        return True
    return datetime.now(timezone.utc) - min(times) > timedelta(hours=app.config["SHIFT_HOURS"])


def require_shift_profile():
    profile = session.get("shift_profile")
    if not profile:
        return redirect_or_json(url_for("driver_profile"), "Please confirm your truck and depot.", show_on_page=False)
    if shift_profile_expired(profile):
        session.pop("shift_profile", None)
        return redirect_or_json(url_for("driver_profile"), "New shift - please confirm your truck and depot.")
    return None


@app.route("/driver")
@roles_required("driver")
def driver_home():
    redirect_response = require_shift_profile()
    if redirect_response:
        return redirect_response
    user_id = current_user()["id"]
    record_driver_seen(user_id)
    requests = driver_request_rows(user_id)
    body = """
    <div id="driver-messages">{% include 'driver_message_items' %}</div>
    <section class="driver-strip">
      <div class="driver-who"><strong>{{ profile.driver_name }}</strong> · Truck {{ profile.truck_number }} · {{ profile.depot_name }} <a href="{{ url_for('driver_profile') }}">Change</a></div>
      <span id="dispatch-presence" class="presence-chip {{ 'on' if dispatch_online else 'off' }}">{{ 'Dispatch online' if dispatch_online else 'No dispatcher online - phone if urgent' }}</span>
    </section>
    <section class="push-card driver-push" id="driver-push" hidden>
      <div class="push-text" id="driver-push-text"><strong>Get notifications</strong>See replies and notices from Dispatch, even with the app closed.</div>
      <button class="btn" type="button" id="driver-push-button">Turn on</button>
    </section>
    <script>
      (function () {
        const card = document.getElementById("driver-push");
        const text = document.getElementById("driver-push-text");
        const button = document.getElementById("driver-push-button");
        async function show() {
          const state = QD.state();
          if (state === "off") return;
          card.hidden = false;
          if (state === "allowed" && await QD.currentSubscription()) {
            card.hidden = true;  // already on: nothing to do, so don't take up room
            return;
          } else if (QD.messages[state]) {
            text.innerHTML = "<strong>Notifications</strong>" + QD.messages[state];
            button.hidden = true;
          }
        }
        button.addEventListener("click", async () => {
          button.disabled = true; button.textContent = "Turning on...";
          const result = await QD.subscribe().catch(QD.explain);
          button.disabled = false; button.textContent = "Turn on";
          if (result.error) { text.innerHTML = "<strong>Notifications</strong>"; text.append(QD.describe(result)); return; }
          show();
        });
        show();
      })();
    </script>
    <div class="grid two driver-layout">
      <section class="panel driver-send-panel">
        <form id="request-form" method="post" action="{{ url_for('create_driver_request') }}">
          <input id="request_type_id" name="request_type_id" type="hidden" required>
          <div id="request-picker">
            <h2>What do you need?</h2>
            <div id="request-buttons" class="request-buttons">
              {% for item in request_types %}
                <button class="btn request-choice" data-request-id="{{ item.id }}" style="background: {{ item.button_color }};" type="button">{{ item.label }}</button>
              {% endfor %}
            </div>
          </div>
          <div id="flow-panel" class="driver-flow" hidden>
            <div class="flow-topline">
              <button id="flow-back" class="btn ghost compact" type="button">Back</button>
              <span id="flow-progress" class="chip"></span>
              <button id="driver-main-menu" class="btn ghost compact" type="button" style="margin-left:auto;">Main menu</button>
            </div>
            <h2 id="flow-title"></h2>
            <div id="flow-question"></div>
            <div id="flow-review" hidden></div>
            <div id="flow-actions" class="flow-actions"></div>
          </div>
          <div id="send-state" class="send-state" hidden aria-live="polite"></div>
        </form>
      </section>
      <div class="driver-side">
      <section class="panel driver-open-panel" id="driver-open-panel" {% if not top_items %}hidden{% endif %}>
        <h2>Your requests</h2>
        <div id="driver-open" class="driver-request-list">{% with items = top_items %}{% include 'driver_request_items' %}{% endwith %}</div>
      </section>
      <section class="panel driver-history-panel">
        <details id="driver-earlier">
          <summary><h2 style="margin:0;display:inline;">Earlier <span id="driver-earlier-count" class="small">({{ earlier_items|length + past_messages|length }})</span></h2></summary>
          <p class="small" style="margin:8px 0;">Messages you've tapped Got it on, finished requests (after {{ done_minutes }} minutes) and unanswered ones (after {{ open_hours }} hours). Everything clears after 24 hours.</p>
          <div id="driver-past-messages">{% include 'driver_past_message_items' %}</div>
          <h3 class="earlier-heading">Requests</h3>
          <div id="driver-earlier-list" class="driver-request-list">{% with items = earlier_items %}{% include 'driver_request_items' %}{% endwith %}</div>
        </details>
      </section>
      </div>
    </div>
    <script>
      function escapeHtml(value) {
        return String(value || "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[char]));
      }
      function swapList(id, html) {
        const box = document.getElementById(id);
        if (box.dataset.html === html) return;
        const openIds = Array.from(box.querySelectorAll("details[open]")).map((el) => el.dataset.requestId);
        box.innerHTML = html;
        box.dataset.html = html;
        openIds.forEach((rid) => { const el = box.querySelector(`details[data-request-id="${rid}"]`); if (el) el.open = true; });
      }
      async function refreshDriverRequests() {
        try {
          const response = await fetch("{{ url_for('driver_requests_api') }}", {
            headers: { "Accept": "application/json" },
            cache: "no-store"
          });
          if (!response.ok) return;
          const data = await response.json();
          if (!data.ok) return;
          const messages = document.getElementById("driver-messages");
          if (messages.dataset.html !== data.messages_html) { messages.innerHTML = data.messages_html; messages.dataset.html = data.messages_html; }
          swapList("driver-open", data.open_html);
          swapList("driver-earlier-list", data.earlier_html);
          swapList("driver-past-messages", data.past_messages_html);
          document.getElementById("driver-open-panel").hidden = data.open_count === 0;
          const presence = document.getElementById("dispatch-presence");
          presence.className = "presence-chip " + (data.dispatch_online ? "on" : "off");
          presence.textContent = data.dispatch_online ? "Dispatch online" : "No dispatcher online - phone if urgent";
          document.getElementById("driver-earlier-count").textContent = `(${data.earlier_count + data.past_message_count})`;
          window.qdShowNotices(data.notices);
        } catch (_) {}
      }
      async function deleteDriverRequest(requestId) {
        if (!confirm("Remove this request from your list?")) return;
        try {
          const response = await fetch(`/driver/request/${requestId}/delete`, {
            method: "POST",
            headers: {"X-Requested-With": "fetch", "Accept": "application/json"}
          });
          if (!response.ok) throw new Error("delete failed");
          await refreshDriverRequests();
        } catch (_) {
          alert("Could not remove the request. Please try again.");
        }
      }
      async function acknowledgeMessage(button) {
        button.disabled = true; button.textContent = "Saving…";
        try {
          const response = await fetch(`/driver/messages/${button.dataset.messageId}/ack`, {
            method: "POST",
            headers: {"X-Requested-With": "fetch", "Accept": "application/json"}
          });
          if (!response.ok) throw new Error("ack failed");
          button.closest(".driver-message").remove();
          refreshDriverRequests();
        } catch (_) {
          button.disabled = false; button.textContent = "Got it";
          alert("Could not save. Check your signal and try again.");
        }
      }
      document.addEventListener("click", (event) => {
        const remove = event.target.closest(".driver-delete-request");
        if (remove) { event.preventDefault(); deleteDriverRequest(remove.dataset.requestId); return; }
        const ack = event.target.closest(".dm-ack");
        if (ack) acknowledgeMessage(ack);
      });

      const requestTypes = {{ request_types_json|tojson }};
      const form = document.getElementById("request-form");
      const picker = document.getElementById("request-picker");
      const flowPanel = document.getElementById("flow-panel");
      const flowTitle = document.getElementById("flow-title");
      const flowQuestion = document.getElementById("flow-question");
      const flowReview = document.getElementById("flow-review");
      const flowActions = document.getElementById("flow-actions");
      const flowProgress = document.getElementById("flow-progress");
      const flowBack = document.getElementById("flow-back");
      const sendState = document.getElementById("send-state");
      const requestInput = document.getElementById("request_type_id");
      const driverMainMenu = document.getElementById("driver-main-menu");
      let returnTimer = null;
      let selectedType = null;
      let visibleFields = [];
      let step = 0;
      let answers = {};
      let submitting = false;

      function fieldVisible(field, depth = 0) {
        const condition = field.show_when;
        if (!condition) return true;
        if (answers[condition.field] !== condition.equals || depth > 20) return false;
        // A follow-up only counts if the question it follows is itself being asked.
        const parent = ((selectedType.form_schema || {}).fields || []).find((item) => item.name === condition.field);
        return parent ? fieldVisible(parent, depth + 1) : true;
      }
      function refreshVisibleFields() {
        visibleFields = ((selectedType && selectedType.form_schema && selectedType.form_schema.fields) || []).filter(fieldVisible);
        if (step > visibleFields.length) step = visibleFields.length;
      }
      function startFlow(id) {
        selectedType = requestTypes.find((item) => String(item.id) === String(id));
        if (!selectedType) return;
        requestInput.value = selectedType.id;
        answers = {};
        step = 0;
        picker.hidden = true;
        flowPanel.hidden = false;
        sendState.hidden = true;
        flowTitle.textContent = selectedType.label;
        refreshVisibleFields();
        renderStep();
      }
      function resetFlow() {
        if (returnTimer) { window.clearInterval(returnTimer); returnTimer = null; }
        selectedType = null; answers = {}; step = 0; submitting = false;
        requestInput.value = ""; flowPanel.hidden = true; sendState.hidden = true; picker.hidden = false;
        form.querySelectorAll('input[data-generated="true"], textarea[data-generated="true"]').forEach((el) => el.remove());
      }
      function goBack() {
        if (step <= 0) return resetFlow();
        step -= 1; renderStep();
      }
      function choose(field, value) {
        answers[field.name] = value;
        refreshVisibleFields();
        window.setTimeout(() => { step += 1; renderStep(); }, 90);
      }
      function saveTyped(field) {
        const input = document.getElementById("active-answer");
        const value = (input.value || "").trim();
        if (field.required && !value) { input.focus(); input.classList.add("input-error"); return; }
        answers[field.name] = value;
        refreshVisibleFields(); step += 1; renderStep();
      }
      function renderStep() {
        refreshVisibleFields();
        flowQuestion.innerHTML = ""; flowReview.hidden = true; flowActions.innerHTML = "";
        flowBack.textContent = step === 0 ? "All options" : "Back";
        driverMainMenu.hidden = step === 0;  // on the first question, Back already goes to all options
        if (step >= visibleFields.length) return renderReview();
        const field = visibleFields[step];
        flowProgress.textContent = `Question ${step + 1} of ${visibleFields.length}`;
        const requiredMark = field.required ? "" : '<span class="small">Optional</span>';
        flowQuestion.innerHTML = `<div class="driver-question"><div class="question-heading"><h3>${escapeHtml(field.label)}</h3>${requiredMark}</div><div id="answer-area"></div></div>`;
        const area = document.getElementById("answer-area");
        if (field.type === "choice" || field.type === "yes_no") {
          const choices = field.type === "yes_no" ? ["Yes", "No"] : (field.choices || []);
          area.innerHTML = `<div class="driver-answer-buttons">${choices.map((choice) => `<button type="button" class="driver-answer ${answers[field.name] === choice ? "selected" : ""}" data-value="${escapeHtml(choice)}">${escapeHtml(choice)}</button>`).join("")}</div>`;
          area.querySelectorAll(".driver-answer").forEach((button) => button.addEventListener("click", () => choose(field, button.dataset.value)));
          if (!field.required) flowActions.innerHTML = '<button class="btn ghost full" type="button" id="skip-answer">Skip</button>';
          document.getElementById("skip-answer")?.addEventListener("click", () => choose(field, ""));
        } else {
          const numericOnly = field.type === "number" || field.name === "supply_number";
          const multiline = field.type === "note";
          const numericAttrs = numericOnly ? ' inputmode="numeric" pattern="[0-9]*"' : '';
          area.innerHTML = multiline ? `<textarea id="active-answer" rows="4" placeholder="Type a short note">${escapeHtml(answers[field.name] || "")}</textarea>` : `<input id="active-answer" type="text"${numericAttrs} value="${escapeHtml(answers[field.name] || "")}" autocomplete="off">`;
          if (numericOnly) document.getElementById("active-answer").addEventListener("input", (event) => { event.target.value = event.target.value.replace(/\\D/g, ""); });
          flowActions.innerHTML = '<button class="btn full driver-next" type="button">Continue</button>';
          flowActions.querySelector("button").addEventListener("click", () => saveTyped(field));
          document.getElementById("active-answer").addEventListener("keydown", (event) => { if (event.key === "Enter" && !multiline) { event.preventDefault(); saveTyped(field); }});
          document.getElementById("active-answer").focus();
        }
      }
      function renderReview() {
        flowProgress.textContent = "Review";
        flowReview.hidden = false;
        const rows = visibleFields.filter((field) => answers[field.name]).map((field) => `<div class="review-row"><span>${escapeHtml(field.label)}</span><strong>${escapeHtml(answers[field.name])}</strong></div>`).join("");
        const schema = selectedType.form_schema || {};
        flowReview.innerHTML = `<div class="review-card">${rows || '<p>No extra details required.</p>'}<div class="field" style="margin-top:14px;"><label for="review-note">${escapeHtml(schema.note_label || "Optional note")}</label><textarea id="review-note" placeholder="${escapeHtml(schema.note_placeholder || "Add context if needed")}" ${schema.note_required ? "required" : ""}></textarea></div></div>`;
        flowActions.innerHTML = '<button id="send-flow" class="btn full driver-send" type="button">Send to Dispatch</button>';
        document.getElementById("send-flow").addEventListener("click", submitFlow);
      }
      async function submitFlow() {
        if (submitting) return;
        const schema = selectedType.form_schema || {};
        const reviewNote = document.getElementById("review-note");
        if (schema.note_required && !reviewNote.value.trim()) { reviewNote.focus(); return; }
        submitting = true;
        const button = document.getElementById("send-flow"); button.disabled = true; button.textContent = "Sending…";
        const payload = new FormData(); payload.set("request_type_id", selectedType.id); payload.set("note", reviewNote.value.trim());
        visibleFields.forEach((field) => payload.set(`detail_${field.name}`, answers[field.name] || ""));
        try {
          const response = await fetch(form.action, {
            method: "POST",
            body: payload,
            headers: {"X-Requested-With":"fetch", "Accept":"application/json"},
            redirect: "error"
          });
          const contentType = response.headers.get("content-type") || "";
          if (!contentType.includes("application/json")) throw new Error("send failed");
          const result = await response.json();
          if (result.redirect) { window.location.href = result.redirect; return; }
          if (!response.ok || !result.ok) throw new Error(result.error || "send failed");
          flowPanel.hidden = true; sendState.hidden = false;
          let seconds = 5;
          sendState.innerHTML = `<div class="success-mark">✓</div><h2>Sent to Dispatch</h2><p>${escapeHtml(selectedType.label)}</p><button class="btn full" type="button" id="send-another">Main Menu (${seconds})</button>`;
          const mainButton = document.getElementById("send-another");
          mainButton.addEventListener("click", resetFlow);
          returnTimer = window.setInterval(() => {
            seconds -= 1;
            if (seconds <= 0) { resetFlow(); return; }
            mainButton.textContent = `Main Menu (${seconds})`;
          }, 1000);
          await refreshDriverRequests();
        } catch (_) {
          submitting = false; button.disabled = false; button.textContent = "Try again";
          sendState.hidden = false; sendState.innerHTML = '<div class="error-message">Could not send. Check the connection and try again.</div>';
        }
      }
      document.querySelectorAll(".request-choice").forEach((button) => button.addEventListener("click", () => startFlow(button.dataset.requestId)));
      flowBack.addEventListener("click", goBack);
      driverMainMenu.addEventListener("click", resetFlow);
      setInterval(refreshDriverRequests, 5000);
      window.qdRefreshNow = refreshDriverRequests;
    </script>
    """
    return render_page(
        "Driver",
        body,
        profile=session["shift_profile"],
        request_types=request_type_cards(),
        request_types_json=request_type_cards(),
        top_items=[item for item in requests if item["on_top"]],
        earlier_items=[item for item in requests if not item["on_top"]],
        messages=driver_open_messages(user_id),
        past_messages=driver_past_messages(user_id),
        dispatch_online=dispatch_online_for_depot(session["shift_profile"].get("depot_id")),
        done_minutes=DRIVER_DONE_VISIBLE_MINUTES,
        open_hours=DRIVER_OPEN_VISIBLE_HOURS,
    )


# Show whatever people type as plain text, never as code, in every template. By itself
# Flask only does this for names ending in .html, which missed the shared pieces below.
app.jinja_options = {**app.jinja_options, "autoescape": True}
app.jinja_loader = ChoiceLoader(
    [
        app.jinja_loader,
        DictLoader(
            {
                "region_switch": """
{% if regions.label %}
  <nav class="segmented region-switch" aria-label="Which regions to show">
    <a class="{{ 'active' if not regions.all }}" href="{{ regions.board_url }}" title="{{ regions.title }}">My board: {{ regions.label }}</a>
    <a class="{{ 'active' if regions.all }}" href="{{ regions.all_url }}">All regions</a>
  </nav>
{% endif %}
""",
                "driver_picker": """
<div class="field">
  <label for="pick-search">Driver</label>
  <div class="pick-tools">
    <input id="pick-search" type="search" placeholder="Search name, depot or truck" autocomplete="off">
    <div class="pick-filter" role="group" aria-label="Show">
      <button type="button" data-filter="all" class="on">All</button>
      <button type="button" data-filter="app">On now <b>{{ groups[0].drivers|length }}</b></button>
      <button type="button" data-filter="reach">Reachable <b>{{ groups[0].drivers|length + groups[1].drivers|length }}</b></button>
    </div>
  </div>
  <div class="driver-pick" id="driver-pick" role="radiogroup">
    {% for group in groups if group.drivers %}
      <div class="pick-group" data-group="{{ group.key }}"><span class="reach-dot {{ group.key }}"></span>{{ group.title }} <span class="muted">({{ group.drivers|length }})</span></div>
      {% for driver in group.drivers %}
        <label class="pick-row" data-reach="{{ driver.reach }}" data-group="{{ group.key }}" data-name="{{ driver.display_name }}" data-search="{{ (driver.display_name ~ ' ' ~ (driver.driver_number or '') ~ ' ' ~ driver.where ~ ' ' ~ (driver.depot_name or '') ~ ' ' ~ driver.truck)|lower }}">
          <input type="radio" name="driver_user_id" value="{{ driver.id }}" required {% if driver.id == chosen %}checked{% endif %}>
          <span class="pick-name">{{ driver.display_name }}{% if driver.detail %}<small>{{ driver.detail }}</small>{% endif %}</span>
          <span class="pick-depot">{{ driver.where }}</span>
        </label>
      {% endfor %}
    {% else %}
      <p class="pick-empty">No drivers to show.</p>
    {% endfor %}
    <p class="pick-empty" id="pick-none" hidden>No drivers match.{% if regions and regions.ids %} <a href="{{ regions.all_url }}">Look in all regions</a>{% endif %}</p>
  </div>
</div>
<script>
  (function () {
    const box = document.getElementById("driver-pick");
    const search = document.getElementById("pick-search");
    let filter = "all";
    function apply() {
      const q = search.value.trim().toLowerCase();
      const shown = {};
      box.querySelectorAll(".pick-row").forEach((row) => {
        const okFilter = filter === "all" || (filter === "app" ? row.dataset.reach === "app" : row.dataset.reach !== "off");
        const ok = okFilter && (!q || row.dataset.search.includes(q));
        row.hidden = !ok;
        if (ok) shown[row.dataset.group] = true;
      });
      box.querySelectorAll(".pick-group").forEach((g) => { g.hidden = !shown[g.dataset.group]; });
      document.getElementById("pick-none").hidden = Object.keys(shown).length > 0 || !box.querySelector(".pick-row");
    }
    function chosen() {
      const input = box.querySelector("input:checked");
      box.querySelectorAll(".pick-row").forEach((row) => row.classList.toggle("picked", row.contains(input)));
      const warning = document.getElementById("pick-warning");  // sits further down the form
      if (!warning) return;
      const row = input && input.closest(".pick-row");
      if (row && row.dataset.reach === "off") {
        warning.textContent = row.dataset.name + " won't see this until they open the app. Phone them if it matters now.";
        warning.hidden = false;
      } else {
        warning.hidden = true;
      }
    }
    search.addEventListener("input", apply);
    document.querySelectorAll(".pick-filter button").forEach((btn) => btn.addEventListener("click", () => {
      filter = btn.dataset.filter;
      document.querySelectorAll(".pick-filter button").forEach((b) => b.classList.toggle("on", b === btn));
      apply();
    }));
    box.addEventListener("change", chosen);
    chosen();
    document.addEventListener("DOMContentLoaded", chosen);
    const picked = box.querySelector("input:checked");
    if (picked) picked.closest(".pick-row").scrollIntoView({ block: "nearest" });
  })();
</script>
""",
    "driver_request_items": """
      {% for item in items %}
        <details class="driver-request {{ 'is-open' if item.is_open else 'is-finished' }}" data-request-id="{{ item.id }}">
          <summary>
            <span class="dr-title">{{ item.request_type_label }}</span>
            <span class="status {{ item.driver_status_class }}">{{ item.driver_status_label }}</span>
            <span class="dr-age">{{ 'Just now' if item.age == '0m' else item.age ~ ' ago' }}</span>
            {% if item.latest_reply %}<span class="dr-reply"><strong>Dispatch:</strong> {{ item.latest_reply }}</span>{% endif %}
          </summary>
          <div class="dr-more">
            <div class="meta">{{ item.created_at }} · {{ item.depot_name }} · Truck {{ item.truck_number }}</div>
            {% if item.details %}
              <div class="meta" style="margin-top: 6px;">
                {% for detail in item.details %}<strong>{{ detail.label }}:</strong> {{ detail.value }}{% if not loop.last %}<br>{% endif %}{% endfor %}
              </div>
            {% endif %}
            {% if item.note %}<p style="margin-top: 6px;">{{ item.note }}</p>{% endif %}
            {% for comment in item.comments %}
              <div class="comment"><strong>{{ comment.author_name }}</strong><div>{{ comment.body }}</div><div class="meta">{{ comment.created_at }}</div></div>
            {% endfor %}
            <button class="btn ghost compact driver-delete-request" type="button" data-request-id="{{ item.id }}" style="margin-top:8px;">Remove from my list</button>
          </div>
        </details>
      {% else %}
        <p class="small" style="margin:0;">Nothing here.</p>
      {% endfor %}
    """,
                "driver_past_message_items": """
      {% if past_messages %}
        <h3 class="earlier-heading">Messages</h3>
        <div class="driver-request-list">
          {% for message in past_messages %}
            <div class="driver-past-message">
              <div class="dpm-body">{{ message.body }}</div>
              <div class="meta">{{ message.sender_name }} · {{ message.when }} · Got it {{ message.seen }}</div>
            </div>
          {% endfor %}
        </div>
      {% endif %}
    """,
                "driver_message_items": """
      {% for message in messages %}
        <section class="driver-message" role="alert">
          <div class="dm-head">{{ 'Message from your depot' if message.sender_role == 'depot' else 'Message from Dispatch' }}</div>
          <p class="dm-body">{{ message.body }}</p>
          <div class="dm-meta">{{ message.sender_name }} · {{ 'just now' if message.age == '0m' else message.age ~ ' ago' }}</div>
          <button class="btn full dm-ack" type="button" data-message-id="{{ message.id }}">Got it</button>
        </section>
      {% endfor %}
    """
            }
        ),
    ]
)


@app.route("/driver/request", methods=["POST"])
@roles_required("driver")
def create_driver_request():
    redirect_response = require_shift_profile()
    if redirect_response:
        return redirect_response
    request_type = query_one(
        "SELECT id, label, form_schema FROM request_types WHERE id = ? AND active = 1",
        (request.form.get("request_type_id"),),
    )
    if not request_type:
        flash("Choose a valid request type.")
        return redirect(url_for("driver_home"))

    schema = parse_form_schema(request_type["form_schema"])
    details, errors = collect_request_details(schema)
    supply_number = supply_number_from_details(details)
    note = request.form.get("note", "").strip()
    if schema.get("note_required") and not note:
        errors.append(f"{schema.get('note_label', 'Message')} is required.")
    if errors:
        flash(" ".join(errors))
        return redirect(url_for("driver_home"))

    profile = session["shift_profile"]
    request_id = execute(
        """
        INSERT INTO driver_requests
            (driver_user_id, driver_name, truck_number, depot_id, depot_name,
             dispatcher_group_name, request_type_id, request_type_label,
             supply_number, note, details_json, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
        """,
        (
            current_user()["id"],
            profile["driver_name"],
            profile["truck_number"],
            profile["depot_id"],
            profile["depot_name"],
            profile.get("dispatcher_group_name"),
            request_type["id"],
            request_type["label"],
            supply_number,
            note,
            json.dumps(details),
            now_iso(),
        ),
        log=[audit_entry(
            "in",
            request_type["label"],
            request_log_text(request_details_for_display(json.dumps(details), schema), supply_number, note),
            {**profile, "id": NEW_ROW_ID},
        )],
    )

    notify_dispatchers_of_request(request_id)

    # The driver page submits with fetch(). Returning a redirect made the browser
    # follow it and treat any problem rendering the destination page as a failed
    # send, even though the database insert had already succeeded. Return a clear
    # JSON acknowledgement for fetch submissions so the UI and stored request stay
    # in sync.
    if request.headers.get("X-Requested-With") == "fetch":
        created = next(
            (item for item in driver_request_rows(current_user()["id"]) if item["id"] == request_id),
            None,
        )
        response = jsonify({"ok": True, "request": created})
        response.headers["Cache-Control"] = "no-store"
        return response, 201

    flash("Request sent to Dispatch.")
    return redirect(url_for("driver_home"))


DRIVER_DONE_VISIBLE_MINUTES = 30
# Requests Dispatch never answers stop crowding the top of the driver's screen after this.
DRIVER_OPEN_VISIBLE_HOURS = 4


def driver_finished_at(row, receipt_mode):
    """When a request stopped needing the driver's attention (None while still open)."""
    if row["status"] == "done":
        return row["completed_at"] or row["acknowledged_at"] or row["created_at"]
    if receipt_mode == "ack_only" and row["status"] == "acknowledged":
        return row["acknowledged_at"] or row["created_at"]
    if receipt_mode == "none":
        # The driver never hears back on these, so treat them as finished once sent.
        return row["created_at"]
    return None


def driver_request_rows(user_id):
    # Recent Notes is a short-lived driver inbox. Items older than 24 hours are
    # automatically removed from the driver's view, while Dispatch retains its
    # operational record and comments.
    # (Filtered here rather than written to the database, so checking the list
    # never counts as a change.)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    rows = query_all(
        """
        SELECT *
        FROM driver_requests
        WHERE driver_user_id = ? AND COALESCE(driver_hidden, 0) = 0
        ORDER BY created_at DESC
        LIMIT 50
        """,
        (user_id,),
    )
    requests = []
    now = datetime.now(timezone.utc)
    for row in rows:
        if (row["created_at"] or "") < cutoff:
            continue
        item = enrich_request_item(row)
        finished_at = parse_iso(driver_finished_at(row, item["receipt_mode"]))
        item["is_open"] = finished_at is None
        if item["is_open"]:
            created = parse_iso(row["created_at"])
            item["on_top"] = not created or now - created < timedelta(hours=DRIVER_OPEN_VISIBLE_HOURS)
        else:
            item["on_top"] = now - finished_at < timedelta(minutes=DRIVER_DONE_VISIBLE_MINUTES)
        item["comments"] = rows_to_dicts(
            query_all(
                """
                SELECT author_name, body, created_at
                FROM request_comments
                WHERE request_id = ? AND visible_to_driver = 1
                ORDER BY created_at
                """,
                (row["id"],),
            )
        ) if item["receipt_mode"] != "none" else []
        for comment in item["comments"]:
            comment["created_at"] = format_local_datetime(comment["created_at"])
        item["latest_reply"] = item["comments"][-1]["body"] if item["comments"] else ""
        requests.append(item)
    # Open requests first, then ones that have just finished; newest first within each.
    requests.sort(key=lambda item: not item["is_open"])
    return requests


@app.route("/driver/request/<int:request_id>/delete", methods=["POST"])
@roles_required("driver")
def hide_driver_request(request_id):
    item = query_one(
        "SELECT id FROM driver_requests WHERE id = ? AND driver_user_id = ?",
        (request_id, current_user()["id"]),
    )
    if not item:
        abort(404)
    execute("UPDATE driver_requests SET driver_hidden = 1 WHERE id = ?", (request_id,))
    if request.headers.get("X-Requested-With") == "fetch":
        response = jsonify({"ok": True})
        response.headers["Cache-Control"] = "no-store"
        return response
    flash("Request removed from Recent Notes.")
    return redirect(url_for("driver_home"))


@app.route("/api/driver/requests")
@roles_required("driver")
def driver_requests_api():
    user = current_user()
    user_id = user["id"]
    record_driver_seen(user_id)
    requests = driver_request_rows(user_id)
    top = [item for item in requests if item["on_top"]]
    earlier = [item for item in requests if not item["on_top"]]
    past_messages = driver_past_messages(user_id)
    response = jsonify({
        "ok": True,
        "requests": requests,
        "messages_html": render_template_string("{% include 'driver_message_items' %}", messages=driver_open_messages(user_id)),
        "open_html": render_template_string("{% include 'driver_request_items' %}", items=top),
        "earlier_html": render_template_string("{% include 'driver_request_items' %}", items=earlier),
        "open_count": len(top),
        "earlier_count": len(earlier),
        "past_messages_html": render_template_string("{% include 'driver_past_message_items' %}", past_messages=past_messages),
        "past_message_count": len(past_messages),
        "notices": app_notices_for(user),
        "dispatch_online": dispatch_online_for_depot((session.get("shift_profile") or {}).get("depot_id")),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


def dispatch_request_rows(filters):
    params = []
    clauses = []
    if filters.get("status"):
        clauses.append("r.status = ?")
        params.append(filters["status"])
    if filters.get("depot_id"):
        clauses.append("r.depot_id = ?")
        params.append(filters["depot_id"])
    if filters.get("group_names"):
        placeholders = ",".join("?" for _ in filters["group_names"])
        clauses.append(f"r.dispatcher_group_name IN ({placeholders})")
        params.extend(filters["group_names"])
    if filters.get("search"):
        clauses.append("(r.driver_name LIKE ? OR r.truck_number LIKE ? OR r.supply_number LIKE ? OR r.note LIKE ?)")
        term = f"%{filters['search']}%"
        params.extend([term, term, term, term])

    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    rows = query_all(
        f"""
        SELECT r.*
        FROM driver_requests r
        {where}
        ORDER BY
          CASE r.status WHEN 'new' THEN 1 WHEN 'acknowledged' THEN 2 ELSE 3 END,
          r.created_at DESC
        LIMIT 200
        """,
        params,
    )
    return rows


def saved_dispatch_group_names(user_id):
    rows = query_all(
        """
        SELECT g.name
        FROM dispatch_preferences p
        JOIN dispatcher_groups g ON g.id = p.dispatcher_group_id
        WHERE p.user_id = ? AND g.active = 1
        ORDER BY g.sort_order, g.name
        """,
        (user_id,),
    )
    return [row["name"] for row in rows]


def active_desk():
    """The regions this phone's dispatcher confirmed, or None if not confirmed / expired."""
    desk = session.get("desk")
    if not desk or desk_expired(desk.get("started_at")):
        return None
    return desk


def default_desk_group_ids(user):
    desk = session.get("desk")
    if desk and desk.get("group_ids"):
        return [int(x) for x in desk["group_ids"]]
    if session.get("last_desk_group_ids"):  # what they ticked last time
        return [int(x) for x in session["last_desk_group_ids"]]
    if user["default_desk_profile_id"]:
        for profile in desk_profile_options():
            if profile["id"] == user["default_desk_profile_id"]:
                return [int(g["id"]) for g in profile["groups"]]
    saved = set(saved_dispatch_group_names(user["id"]))
    return [g["id"] for g in group_options() if g["name"] in saved]


def usual_region_ids(user):
    """The regions this person's board starts with: the ones they're on duty for on this
    phone, else their usual desk, else the usual regions they saved. Empty means everything."""
    desk = active_desk()
    if desk:
        return valid_group_ids(desk["group_ids"])
    if user["role"] not in {"dispatch", "admin"}:
        return []
    for profile in desk_profile_options():
        if profile["id"] == user["default_desk_profile_id"]:
            return valid_group_ids(profile["group_ids"])
    saved = set(saved_dispatch_group_names(user["id"]))
    return sorted(group["id"] for group in group_options() if group["name"] in saved)


def remember_board_regions(user, group_ids):
    """Note which regions the board is showing, for other pages and for coming back to it."""
    now_showing = {"board_regions": sorted(group_ids), "board_usual": usual_region_ids(user)}
    for key, value in now_showing.items():
        if session.get(key) != value:
            session[key] = value


def board_region_ids(user):
    """The regions on this person's board (an empty list means the board shows everything)."""
    usual = usual_region_ids(user)
    # What they last had on the board, unless their usual regions have been changed since.
    if "board_regions" in session and session.get("board_usual", []) == usual:
        ids = valid_group_ids(session["board_regions"])
        if ids or not session["board_regions"]:
            return ids
    return usual


def requested_board_regions(user):
    """The regions to open the board with, and whether the address already says so.
    If it doesn't, the board opens as they left it."""
    named = valid_group_ids(request.args.getlist("group_id"))
    if named:
        return named, True
    desk_id = request.args.get("profile_id")
    if desk_id:
        return next((valid_group_ids(p["group_ids"]) for p in desk_profile_options() if str(p["id"]) == desk_id), []), True
    if desk_id == "" or request.args.get("regions") == "all":
        return [], True  # they asked for everything
    ids = board_region_ids(user)
    # A notification they tapped may be for a region the board wasn't showing.
    return (valid_group_ids([*ids, request.args.get("also", "")]) if ids else []), False


def board_url(group_ids, **filters):
    """The board's full address. It names its regions, so an open board can't change
    regions because another one was opened."""
    regions = {"group_id": group_ids} if group_ids else {"regions": "all"}
    return url_for("dispatch_dashboard", **{name: value for name, value in filters.items() if value}, **regions)


def board_alert_url(group_name):
    """Where tapping a notification goes: their board, with this region added if it wasn't showing."""
    group = query_one("SELECT id FROM dispatcher_groups WHERE name = ?", (group_name,)) if group_name else None
    return url_for("dispatch_dashboard", also=group["id"] if group else None)


def region_scope(user, endpoint, **keep):
    """Which regions a page shows: the ones on this person's board, unless they ask for all.

    keep: the page's other settings, so switching regions doesn't lose them.
    """
    # The board's own link names its regions, in case two boards are open side by side.
    named = valid_group_ids(request.args.getlist("group_id"))
    ids = named or board_region_ids(user)
    names = [group["name"] for group in group_options() if group["id"] in ids]
    keep = {name: value for name, value in keep.items() if value}
    if named:
        keep["group_id"] = named
    show_all = not names or request.args.get("regions") == "all"
    urls = {"board_url": url_for(endpoint, **keep), "all_url": url_for(endpoint, regions="all", **keep)}
    return {
        "label": ", ".join(names) if len(names) <= 2 else f"{len(names)} regions",  # "" = the board shows everything
        "title": ", ".join(names),
        "all": show_all,
        "ids": [] if show_all else ids,
        "here_url": urls["all_url"] if names and show_all else urls["board_url"],
        "back_url": url_for("dispatch_dashboard", group_id=named),
        **urls,
    }


@app.route("/dispatch/start", methods=["GET", "POST"])
@roles_required("dispatch", "admin")
def dispatch_start():
    """Phone dispatchers confirm which regions they are covering this shift."""
    user = current_user()
    if request.method == "POST":
        group_ids = valid_group_ids(request.form.getlist("group_id"))
        if not group_ids:
            flash("Choose at least one region.")
            return redirect(url_for("dispatch_start"))
        session["desk"] = {"group_ids": group_ids, "started_at": now_iso()}
        session["last_desk_group_ids"] = group_ids
        session.pop("board_regions", None)  # a new shift starts with the regions they just chose
        endpoint = request.form.get("endpoint") or session.get("push_endpoint")
        set_subscription_duty(user["id"], endpoint, group_ids)
        return redirect(url_for("dispatch_dashboard"))
    expired = bool(session.get("desk")) and not active_desk()
    body = """
    <section class="hero"><div>
      <h1>Start dispatching</h1>
      <p>Choose the regions you're covering. You'll get notifications for new requests in these regions until you tap Off duty, or for {{ hours }} hours.</p>
    </div></section>
    {% if expired %}<div class="flash">Your last session has ended. Confirm your regions to carry on.</div>{% endif %}
    <section class="panel" style="max-width:640px;">
      <form method="post" id="desk-form">
        <input type="hidden" name="endpoint" id="desk-endpoint">
        <div class="region-tiles">
          {% for group in groups %}
            <label class="region-tile"><input type="checkbox" name="group_id" value="{{ group.id }}" {% if group.id in selected %}checked{% endif %}> {{ group.name }}</label>
          {% endfor %}
        </div>
        <p class="small" id="desk-push-note"></p>
        <button class="btn full" type="submit" id="desk-start" style="min-height:58px;font-size:18px;">Start</button>
      </form>
    </section>
    <script>
      (function () {
        const form = document.getElementById("desk-form");
        const note = document.getElementById("desk-push-note");
        const state = QD.state();
        if (QD.messages[state]) note.textContent = QD.messages[state];
        let submitting = false;
        form.addEventListener("submit", async (event) => {
          if (submitting) return;
          event.preventDefault();
          if (!form.querySelector("input[name=group_id]:checked")) { note.textContent = "Choose at least one region."; return; }
          const button = document.getElementById("desk-start");
          button.disabled = true; button.textContent = "Starting...";
          // Asking here, on the tap, is what lets iPhone and Android show the permission prompt.
          const result = await QD.subscribe().catch(QD.explain);
          if (result.endpoint) document.getElementById("desk-endpoint").value = result.endpoint;
          else if (result.error === "failed" && !window.confirm(QD.describe(result) + " Start dispatching without notifications?")) {
            button.disabled = false; button.textContent = "Start"; note.textContent = QD.describe(result); return;
          }
          submitting = true;
          form.submit();
        });
      })();
    </script>
    """
    return render_page(
        "Start dispatching",
        body,
        groups=group_options(),
        selected=default_desk_group_ids(user),
        expired=expired,
        hours=int(app.config["DESK_HOURS"]) if app.config["DESK_HOURS"] == int(app.config["DESK_HOURS"]) else app.config["DESK_HOURS"],
    )


@app.route("/dispatch/off-duty", methods=["POST"])
@roles_required("dispatch", "admin")
def dispatch_off_duty():
    session.pop("desk", None)
    endpoint = request.form.get("endpoint") or session.get("push_endpoint")
    set_subscription_duty(current_user()["id"], endpoint, None)
    flash("You're off duty. Notifications are off on this phone.")
    return redirect(url_for("dispatch_start"))


def pending_access_requests(group_ids=None):
    """Drivers waiting for access, for depots in these regions (none chosen = all)."""
    wanted = {str(g) for g in (group_ids or [])}
    rows = rows_to_dicts(query_all(
        """
        SELECT u.id, u.display_name, u.driver_number, u.created_at, d.name AS depot_name,
               d.dispatcher_group_id AS group_id
        FROM users u
        LEFT JOIN depots d ON d.id = u.home_depot_id
        WHERE COALESCE(u.access_role, u.role) = 'driver' AND u.access_status = 'pending'
        ORDER BY u.id
        """
    ))
    now = datetime.now(timezone.utc)
    items = []
    for row in rows:
        if wanted and row["group_id"] is not None and str(row["group_id"]) not in wanted:
            continue
        created = parse_iso(row["created_at"])
        row["ago"] = time_ago((now - created).total_seconds()) if created else ""
        items.append(row)
    return items


def notify_dispatchers_of_access_request(user_id):
    row = query_one(
        """
        SELECT u.display_name, u.driver_number, d.name AS depot_name, g.name AS group_name
        FROM users u
        LEFT JOIN depots d ON d.id = u.home_depot_id
        LEFT JOIN dispatcher_groups g ON g.id = d.dispatcher_group_id
        WHERE u.id = ?
        """,
        (user_id,),
    )
    if not row:
        return
    send_push(
        on_duty_subscriptions(row["group_name"]),
        {
            "title": f"Access request: {row['display_name']}",
            "body": f"{row['depot_name'] or 'No depot'} · driver #{row['driver_number']}. Approve it on the board.",
            "url": board_alert_url(row["group_name"]),
            "tag": f"access-{user_id}",
        },
    )


@app.route("/dispatch/access/<int:user_id>/<action>", methods=["POST"])
@roles_required("dispatch", "admin")
def dispatch_access_decision(user_id, action):
    """Dispatchers can approve or decline driver access requests from the board."""
    if action not in {"approve", "reject"}:
        abort(404)
    target = query_one(
        "SELECT id, display_name FROM users WHERE id = ? AND COALESCE(access_role, role) = 'driver' AND access_status = 'pending'",
        (user_id,),
    )
    return_to = safe_return_path(request.form.get("return_to")) or url_for("dispatch_dashboard")
    if not target:
        flash("That request has already been dealt with.")
        return redirect(return_to)
    if action == "approve":
        execute(
            "UPDATE users SET active=1, access_status='approved', reviewed_at=?, reviewed_by=? WHERE id=?",
            (now_iso(), current_user()["id"], user_id),
        )
        flash(f"{target['display_name']} can now log in.")
    else:
        execute(
            "UPDATE users SET active=0, access_status='rejected', reviewed_at=?, reviewed_by=? WHERE id=?",
            (now_iso(), current_user()["id"], user_id),
        )
        flash(f"{target['display_name']}'s access request was declined.")
    return redirect(return_to)


@app.route("/dispatch/alerts")
@roles_required("dispatch", "admin")
def dispatch_alerts():
    return dispatch_alerts_response()


def dispatch_alerts_response(as_page=False):
    """New requests for the PC board's page notifications.

    The open board asks for this every few seconds, so it is kept small and quick.
    Same rule as phone notifications: requests in the chosen regions, plus any
    request that has no region. The board asks at its own address (/dispatch with a
    "dispatch-check" header), because some work web filters block addresses with
    words like "alerts" in them.
    """
    payload = pc_alert_payload(set(request.args.getlist("group_id")))
    response = jsonify(ok=True, **payload)
    if as_page:
        # Backup route: same answer, sent the way the board refresh is (as a web page).
        response = app.response_class(response.get_data(as_text=True), mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    return response


def pc_alert_cookie_groups():
    """Regions a PC board wants pop-ups for, from the qd_pc_regions cookie ("1.7")."""
    raw = request.cookies.get("qd_pc_regions", "")
    return {part for part in raw.split(".") if part.isdigit()}


def pc_alert_payload(wanted):
    """New requests (and access requests) in the given regions, for PC pop-ups."""
    record_dispatch_presence(current_user()["id"], "alerts", wanted)
    names = {row["name"] for row in query_all("SELECT id, name FROM dispatcher_groups") if str(row["id"]) in wanted}
    rows = query_all("SELECT * FROM driver_requests WHERE status = 'new' ORDER BY id DESC LIMIT 200")
    alerts = []
    skipped = {}
    for item in rows:
        group = item["dispatcher_group_name"]
        if group and group not in names:
            skipped[group] = skipped.get(group, 0) + 1
            continue
        title, body = request_alert_text(item)
        alerts.append({"id": item["id"], "title": title, "body": body})
    for person in pending_access_requests(wanted):
        alerts.insert(0, {
            "id": f"access-{person['id']}",
            "title": f"Access request: {person['display_name']}",
            "body": f"{person['depot_name'] or 'No depot'} · driver #{person['driver_number']}. Approve it on the board.",
        })
    # "skipped" and "regions" only feed the board's troubleshooting log.
    return {"requests": alerts[:50], "skipped": skipped, "regions": sorted(names)}


@app.route("/dispatch")
@roles_required("dispatch", "admin")
def dispatch_dashboard():
    if request.headers.get("X-Requested-With") == "dispatch-check":
        return dispatch_alerts_response()
    if request.args.get("pc_check") == "1":
        return dispatch_alerts_response(as_page=True)
    pc_alert_groups = pc_alert_cookie_groups()
    user = current_user()
    desk = active_desk()
    selected_group_ids, in_address = requested_board_regions(user)
    if not in_address and request.headers.get("X-Requested-With") != "dispatch-refresh":
        # Open the board at its full address. Its own refresh must ask for the very address the
        # page was opened with (some work PCs block any other), so scripts must not change it later.
        kept = {name: request.args.get(name) for name in ("view", "status", "depot_id", "search")}
        return redirect(board_url(selected_group_ids, **kept))
    selected_group_names = [group["name"] for group in group_options() if group["id"] in selected_group_ids]
    # Show the desk's name in the filters when the board matches one.
    matching_desks = [
        str(profile["id"]) for profile in desk_profile_options()
        if selected_group_ids and valid_group_ids(profile["group_ids"]) == selected_group_ids
    ]
    profile_id = request.args.get("profile_id", "")
    if profile_id not in matching_desks:
        profile_id = matching_desks[0] if matching_desks else ""

    filters = {
        "status": request.args.get("status", ""),
        "depot_id": request.args.get("depot_id", ""),
        "search": request.args.get("search", "").strip(),
        "group_names": selected_group_names,
    }
    view_mode = request.args.get("view", "active")
    if view_mode in {"combined", "separate"}:
        view_mode = "full" if view_mode == "combined" else "active"
    if view_mode not in {"active", "full"}:
        view_mode = "active"
    requests = []
    for row in dispatch_request_rows(filters):
        requests.append(enrich_request_item(row))
    comments_by_request = {}
    if requests:
        ids = [str(row["id"]) for row in requests]
        placeholders = ",".join("?" for _ in ids)
        for comment in query_all(
            f"""
            SELECT *
            FROM request_comments
            WHERE request_id IN ({placeholders})
            ORDER BY created_at
            """,
            ids,
        ):
            comments_by_request.setdefault(comment["request_id"], []).append(comment)

    selected_group_set = {str(group_id) for group_id in selected_group_ids}
    saved_names = set(saved_dispatch_group_names(user["id"]))
    here_url = board_url(selected_group_ids, view=view_mode, status=filters["status"], depot_id=filters["depot_id"], search=filters["search"])
    usual = usual_region_ids(user)
    if not request.args.get("search") and not request.args.get("depot_id"):
        record_dispatch_presence(user["id"], "board", selected_group_set)
    if request.headers.get("X-Requested-With") != "dispatch-refresh":
        remember_board_regions(user, selected_group_ids)
    reach = driver_reach(item["driver_user_id"] for item in requests)
    for item in requests:
        item["reach"] = reach.get(item["driver_user_id"], "off")
        item["reach_label"] = DRIVER_REACH_LABELS[item["reach"]]
    active_requests = [item for item in requests if item["status"] != "done"]
    done_requests = [item for item in requests if item["status"] == "done"]
    visible_requests = requests if view_mode == "full" else active_requests
    board_regions = [{"id": g["id"], "name": g["name"]} for g in group_options() if str(g["id"]) in selected_group_set]
    dense_body = """
    {% macro request_table(rows, title='') %}
      {% if title %}<h2 style="margin: 16px 0 8px;">{{ title }}</h2>{% endif %}
      <div class="table-wrap">
        <table class="dispatch-table">
          <thead>
            <tr>
              <th>Age</th>
              <th class="select-col">Select</th>
              <th>Time</th>
              <th>Queue</th>
              <th>Depot</th>
              <th>Truck</th>
              <th>Driver</th>
              <th>Supply No</th>
              <th>Request</th>
              <th>Details</th>
              <th>Notes</th>
              <th>Status</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {% for item in rows %}
              <tr class="dispatch-row {{ item.row_class }}" data-request-id="{{ item.id }}" data-request-status="{{ item.status }}" data-request-title="#{{ item.id }} - {{ item.request_type_label }}" data-driver-id="{{ item.driver_user_id or '' }}" data-driver-name="{{ item.driver_name }}">
                <td class="c-age"><strong>{{ item.age }}</strong></td>
                <td class="select-cell c-select">
                  <input form="bulk-delete-done-form" class="done-select" type="checkbox" name="request_id" value="{{ item.id }}" aria-label="Select request {{ item.id }}">
                </td>
                <td class="c-time">{{ item.created_at.replace('T', ' ').replace('Z', '') }}</td>
                <td class="c-queue"><span class="queue-pill">{{ item.dispatcher_group_name or 'Unassigned' }}</span></td>
                <td class="c-depot">{{ item.depot_name }}</td>
                <td class="c-truck"><span class="m-label">Truck </span>{{ item.truck_number }}</td>
                <td class="c-driver"><span class="reach-dot {{ item.reach }}" title="{{ item.reach_label }}"></span>{{ item.driver_name }}</td>
                <td class="c-supply{% if not item.supply_number %} m-empty{% endif %}"><span class="m-label">Supply </span><strong>{{ item.supply_number or '-' }}</strong></td>
                <td class="c-request"><strong>{{ item.request_type_label }}</strong></td>
                <td class="c-details{% if not item.details_summary %} m-empty{% endif %}"><div class="cell-clip">{{ item.details_summary or '-' }}</div></td>
                <td class="c-notes"><div class="cell-clip">
                  {% set comments = comments_by_request.get(item.id, []) %}
                  {% if item.note %}
                    <div><strong>Driver:</strong> {{ item.note }}</div>
                  {% endif %}
                  {% if comments %}
                    <div><strong>Dispatch:</strong> {{ comments[-1].body }}</div>
                  {% endif %}
                  {% if not item.note and not comments %}
                    <span class="small">No notes</span>
                  {% endif %}
                </div>                </td>
                <td class="c-status"><span class="m-status {{ item.status }}">{{ item.status|title }}</span></td>
                <td class="c-action">
                  <div class="action-pills">
                    <form method="post" action="{{ url_for('reset_request', request_id=item.id) }}">
                      <button class="action-pill n" title="Restore to new" {% if item.status == 'new' %}disabled{% endif %}>N<span class="pill-text">ew</span></button>
                    </form>
                    {% if item.status == 'done' %}
                    <form method="post" action="{{ url_for('restore_acknowledged', request_id=item.id) }}">
                      <button class="action-pill a" title="Back to Acknowledged">A<span class="pill-text">cknowledged</span></button>
                    </form>
                    {% else %}
                    <form method="post" action="{{ url_for('acknowledge_request', request_id=item.id) }}">
                      <button class="action-pill a" title="Acknowledge driver" {% if not item.can_acknowledge %}disabled{% endif %}>A<span class="pill-text">cknowledge</span></button>
                    </form>
                    {% endif %}
                    <form method="post" action="{{ url_for('complete_request', request_id=item.id) }}">
                      <button class="action-pill d" title="Complete or clear" {% if not item.can_complete %}disabled{% endif %}>D<span class="pill-text">one</span></button>
                    </form>
                    <button class="row-more" type="button" title="Note, move or delete" aria-label="More actions for request {{ item.id }}">&#8943;</button>
                  </div>
                </td>
              </tr>
            {% else %}
              <tr><td colspan="13">No requests match the current filters.</td></tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    {% endmacro %}
    <section class="desk-bar phone-only" id="desk-bar">
      <div class="desk-text">
        {% if desk %}
          <strong>On duty: {{ desk_names|join(', ') }}</strong><span id="desk-push-state">Notifications until {{ desk_until }}</span>
        {% else %}
          <strong>Not on duty</strong>
        {% endif %}
      </div>
      <a class="btn ghost" href="{{ url_for('dispatch_start') }}">Change</a>
      <form method="post" action="{{ url_for('dispatch_off_duty') }}"><button class="btn red" type="submit">Off duty</button></form>
    </section>
    {% if desk %}
    <script>
      (async function () {
        if (!QD.isPhone) return;
        const label = document.getElementById("desk-push-state");
        const state = QD.state();
        const sub = state === "allowed" ? await QD.currentSubscription() : null;
        if (!sub) label.textContent = state === "install" ? "Notifications need the app installed (Share, Add to Home Screen)." : "Notifications are off on this phone - you'll only see requests here.";
      })();
    </script>
    {% endif %}
    <section class="push-card pc-only" id="pc-push">
      <div class="push-text" id="pc-push-text"><strong>PC notifications: off</strong>Get a pop-up on this computer when a new request arrives.</div>
      <button class="btn" type="button" id="pc-push-on">Turn on</button>
      <button class="btn ghost" type="button" id="pc-push-test" hidden>Test</button>
      <button class="btn ghost" type="button" id="pc-push-off" hidden>Turn off</button>
      <div class="pc-push-last small" id="pc-push-last" hidden></div>
      <div class="pc-push-warn" id="pc-push-warn" hidden></div>
      <div class="pc-push-board small" id="pc-push-board" hidden>Your board is showing <strong id="pc-push-board-names"></strong>. <button class="link-btn" type="button" id="pc-push-match">Notify me about that instead</button></div>
      <label class="pc-push-stay small" id="pc-push-stay-wrap" hidden>Pop-ups stay on screen for
        <select id="pc-push-stay">
          <option value="5">5 seconds</option>
          <option value="10">10 seconds</option>
          <option value="30">30 seconds</option>
          <option value="60">1 minute</option>
          <option value="0">Until I click them</option>
        </select>
      </label>
    </section>
    <div class="modal-backdrop" id="pc-push-modal">
      <div class="modal">
        <div class="item-head"><h2>PC notifications</h2><button class="btn ghost" type="button" id="pc-push-cancel">Cancel</button></div>
        <p>{% if board_regions %}The regions on your board are ticked. Change them if you need to.{% else %}Which regions should this computer notify you about?{% endif %} Keep this board open in a tab (it can be in the background or minimised). Notifications switch off by themselves after {{ desk_hours }} hours.</p>
        <div class="region-tiles" id="pc-push-regions">
          {% for group in groups %}
            <label class="region-tile"><input type="checkbox" value="{{ group.id }}" data-name="{{ group.name }}" {% if group.id in notify_defaults %}checked{% endif %}> {{ group.name }}</label>
          {% endfor %}
        </div>
        <label class="region-tile" style="margin-top:10px;"><input type="checkbox" id="pc-push-sound" checked> Play a sound too</label>
        <p class="small" id="pc-push-note"></p>
        <button class="btn full" type="button" id="pc-push-confirm">Turn on notifications</button>
      </div>
    </div>
    {% if pc_alerts %}<script type="application/json" id="pc-alert-data">{{ pc_alerts|tojson }}</script>{% endif %}
    <script>
      // PC notifications come from this open page (not the background helper, which
      // some work networks block). The page checks for new requests every few seconds,
      // even in a background tab, and shows a normal Windows pop-up.
      (function () {
        if (QD.isPhone) return;
        // The settings live in the bell drop-down in the top bar, not on the page.
        const bellMenu = document.getElementById("bell-menu");
        if (bellMenu) {
          document.getElementById("bell-panel").appendChild(document.getElementById("pc-push"));
          bellMenu.hidden = false;
        }
        const STORE = "qd-pc-alerts", SEEN = "qd-pc-alerts-seen";
        const HOURS = {{ desk_hours }};
        const text = document.getElementById("pc-push-text");
        const on = document.getElementById("pc-push-on");
        const off = document.getElementById("pc-push-off");
        const test = document.getElementById("pc-push-test");
        const modal = document.getElementById("pc-push-modal");
        const note = document.getElementById("pc-push-note");
        const escape = (v) => String(v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
        const baseTitle = document.title;
        const last = document.getElementById("pc-push-last");
        const warn = document.getElementById("pc-push-warn");
        const PAUSE = "qd-pc-alerts-paused";
        const BOARD = {{ board_regions|tojson }};  // the regions this board is showing (none = everything)
        const boardNote = document.getElementById("pc-push-board");
        let unread = 0, audio = null, checking = false, lastTick = 0;
        const LOG = "qd-pc-alerts-log";
        let hiddenTicks = 0, lastWorkerTick = 0, checkStarted = 0;
        localStorage.removeItem(LOG);  // the old on-screen troubleshooting log
        // Notes for whoever is fixing things (browser console, F12); nothing is shown on screen.
        function log(message) { console.info("[PC notifications] " + message); }

        // How long each pop-up stays on screen (0 = until clicked). Saved on this computer.
        const STAY = "qd-pc-popup-seconds";
        const stayPicker = document.getElementById("pc-push-stay");
        const stayWrap = document.getElementById("pc-push-stay-wrap");
        function staySeconds() {
          const value = localStorage.getItem(STAY);
          return value === null ? 10 : Number(value) || 0;
        }
        stayPicker.value = String(staySeconds());
        stayPicker.addEventListener("change", () => localStorage.setItem(STAY, stayPicker.value));
        // Open pop-ups and when to close them. Closed by a timer and, in case Chrome
        // slows timers in a background tab, on each check too.
        let openPops = [];
        function closeExpired() {
          const now = Date.now();
          openPops = openPops.filter((pop) => {
            if (pop.until > now) return true;
            try { pop.shown.close(); } catch (_) {}
            return false;
          });
        }

        function settings() {
          try {
            const value = JSON.parse(localStorage.getItem(STORE) || "null");
            if (value && value.until > Date.now() && value.groups.length) return value;
          } catch (_) {}
          return null;
        }
        function seen() {
          try { return new Set(JSON.parse(localStorage.getItem(SEEN) || "[]").map(String)); } catch (_) { return new Set(); }
        }
        function saveSeen(ids) { localStorage.setItem(SEEN, JSON.stringify([...ids].slice(-300))); }
        function supported() { return "Notification" in window; }

        // A short two-tone alert made in the browser (no sound file to download).
        function unlockSound() {
          try {
            if (!audio) audio = new (window.AudioContext || window.webkitAudioContext)();
            if (audio.state === "suspended") audio.resume();
          } catch (_) { audio = null; }
        }
        function beep() {
          if (!audio) return;
          if (audio.state === "suspended") audio.resume();
          [0, 0.22].forEach((delay, i) => {
            const osc = audio.createOscillator(), gain = audio.createGain();
            osc.frequency.value = i ? 1046 : 784;
            gain.gain.setValueAtTime(0.0001, audio.currentTime + delay);
            gain.gain.exponentialRampToValueAtTime(0.4, audio.currentTime + delay + 0.02);
            gain.gain.exponentialRampToValueAtTime(0.0001, audio.currentTime + delay + 0.2);
            osc.connect(gain).connect(audio.destination);
            osc.start(audio.currentTime + delay);
            osc.stop(audio.currentTime + delay + 0.21);
          });
        }
        // Browsers only allow sound after the person has clicked something on the page.
        document.addEventListener("pointerdown", unlockSound, {once: true});
        document.addEventListener("keydown", unlockSound, {once: true});

        function popUp(alert, current) {
          if (current.sound) beep();
          try {
            // Each pop-up gets its own label (a repeat label is merged silently, with no banner).
            // It's kept on screen (so Windows doesn't hide it early), then closed after the
            // time chosen on the card, unless that's "Until I click them".
            const shown = new Notification(alert.title, {
              body: alert.body, tag: "qd-" + alert.id + "-" + Date.now(), requireInteraction: true,
              icon: "{{ url_for('static', filename='icons/icon-192.png') }}"
            });
            shown.onclick = () => { window.focus(); shown.close(); };
            const seconds = staySeconds();
            if (seconds) {
              openPops.push({shown, until: Date.now() + seconds * 1000});
              setTimeout(closeExpired, seconds * 1000 + 50);
            }
            shown.onshow = () => log("Pop-up shown: " + alert.title + (document.hidden ? " (board in background)" : ""));
            shown.onerror = () => log("Pop-up refused by the browser: " + alert.title);
          } catch (error) {
            log("Pop-up failed: " + alert.title + " - " + (error && error.message || error));
          }
        }
        // Tab icon with a red count badge, so a new request shows even when this isn't the front tab.
        const iconLinks = [...document.querySelectorAll('link[rel="icon"]')];
        const iconImage = new Image();
        iconImage.src = "{{ url_for('static', filename='icons/favicon-32.png') }}";
        let badgeLink = null;
        function setBadge(count) {
          if (!count) {
            if (badgeLink) { badgeLink.remove(); badgeLink = null; }
            iconLinks.forEach((link) => { if (!link.parentNode) document.head.appendChild(link); });
            return;
          }
          const canvas = document.createElement("canvas");
          canvas.width = canvas.height = 64;
          const ctx = canvas.getContext("2d");
          try { ctx.drawImage(iconImage, 0, 0, 64, 64); } catch (_) {}
          ctx.fillStyle = "#dc2626";
          ctx.beginPath(); ctx.arc(42, 22, 22, 0, Math.PI * 2); ctx.fill();
          ctx.lineWidth = 4; ctx.strokeStyle = "#fff"; ctx.stroke();
          ctx.fillStyle = "#fff"; ctx.font = "bold 30px Arial, sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
          ctx.fillText(count > 9 ? "9+" : String(count), 42, 24);
          iconLinks.forEach((link) => link.remove());
          if (!badgeLink) { badgeLink = document.createElement("link"); badgeLink.rel = "icon"; document.head.appendChild(badgeLink); }
          badgeLink.type = "image/png";
          badgeLink.href = canvas.toDataURL("image/png");
        }
        function showCount() {
          document.title = unread ? "(" + unread + ") \u26a0 New request - " + baseTitle : baseTitle;
          if (bellMenu) bellMenu.dataset.unread = unread ? String(unread) : "";
          setBadge(unread);
        }
        // Clear the count once someone is actually looking at the board (clicked into it, or it has focus).
        function cleared() { if (unread && !document.hidden && document.hasFocus()) { unread = 0; showCount(); } }
        window.addEventListener("focus", () => { cleared(); check(); });
        document.addEventListener("pointerdown", cleared);
        document.addEventListener("visibilitychange", () => { if (!document.hidden) { cleared(); check(); } });

        // Chrome can pause ("freeze") background tabs to save memory or power. A paused board
        // can't check for requests, so record it and say so on the card.
        function notePause(from, to) {
          if (!settings() || to - from < 45000) return;
          localStorage.setItem(PAUSE, JSON.stringify({from: from, to: to}));
          showPause();
        }
        function showPause() {
          let pause = null;
          try { pause = JSON.parse(localStorage.getItem(PAUSE) || "null"); } catch (_) {}
          if (!pause || !settings()) { warn.hidden = true; return; }
          const time = (ms) => new Date(ms).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
          const mins = Math.max(1, Math.round((pause.to - pause.from) / 60000));
          warn.innerHTML = "<strong>Chrome paused this board in the background (" + time(pause.from) + " to " + time(pause.to) + ", about " + mins + " min), so pop-ups couldn't arrive then.</strong>"
            + "To stop it: open <code>chrome://settings/performance</code>, find <b>Always keep these sites active</b>, click <b>Add</b> and enter <code>" + escape(location.hostname) + "</code>. "
            + "Keep this board in its own Chrome window too, not minimised behind other tabs. "
            + '<button type="button" class="link-btn" id="pc-push-warn-ok">OK, hide this</button>';
          warn.hidden = false;
          document.getElementById("pc-push-warn-ok").onclick = () => { localStorage.removeItem(PAUSE); warn.hidden = true; };
        }
        document.addEventListener("freeze", () => { localStorage.setItem("qd-pc-alerts-frozen", String(Date.now())); log("Chrome froze this tab"); });
        document.addEventListener("resume", () => {
          const at = Number(localStorage.getItem("qd-pc-alerts-frozen") || 0);
          if (at) notePause(at, Date.now());
          check();
        });

        // The pop-up data rides inside the board's own refresh: some work PCs block
        // every other request from the page (even at the same address). The regions
        // wanted travel in a cookie, so the refresh request itself doesn't change.
        const COOKIE = "qd_pc_regions";
        let latest = null, primeNext = false;
        function syncCookie() {
          const current = settings();
          document.cookie = current
            ? COOKIE + "=" + current.groups.join(".") + "; path=/; max-age=" + Math.max(60, Math.round((current.until - Date.now()) / 1000)) + "; SameSite=Lax"
            : COOKIE + "=; path=/; max-age=0; SameSite=Lax";
        }
        function readData(doc) {
          const element = doc && doc.getElementById("pc-alert-data");
          if (!element) return null;
          try { return JSON.parse(element.textContent); } catch (_) { return null; }
        }
        // Called when the board can't update: say so, because no request pop-ups can arrive.
        window.qdBoardTrouble = (title, body) => {
          const current = settings();
          if (current && supported() && Notification.permission === "granted") popUp({id: "trouble", title: title, body: body}, current);
        };
        window.qdUnread = () => unread;
        // Called by the board refresh with the new page (or null when nothing changed).
        window.qdPcAlertData = (doc) => {
          if (doc) latest = readData(doc);
          deliver(latest);
        };
        function deliver(data) {
          const current = settings();
          if (!data || !current || !supported() || Notification.permission !== "granted") return;
          last.textContent = "Last checked " + new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}) + " (every few seconds)";
          last.hidden = false;
          const skipped = Object.entries(data.skipped || {}).map(([name, count]) => count + " in " + name).join(", ");
          const summary = "Checks OK: " + (data.requests || []).length + " waiting in your regions (" + ((data.regions || []).join(", ") || "none matched") + ")" + (skipped ? "; not notifying " + skipped + " (region not ticked)" : "");
          if (summary !== deliver.lastSummary) { log(summary); deliver.lastSummary = summary; }
          const ids = seen();
          let fresh = 0;
          const titles = [];
          for (const alert of (data.requests || []).slice().reverse()) {
            if (ids.has(String(alert.id))) continue;
            ids.add(String(alert.id));
            if (!primeNext) { popUp(alert, current); titles.push(alert.title); fresh++; }
          }
          saveSeen(ids);
          if (primeNext) { primeNext = false; return; }  // just turned on: what's waiting is already on the board
          if (fresh) {
            unread += fresh; showCount();
            log(fresh + " new: " + titles.join(", ") + (document.hidden ? " (board in background)" : ""));
          }
        }
        async function check() {
          closeExpired();
          // A long gap between ticks means the page itself was paused (not a slow server).
          const tick = Date.now();
          if (lastTick) notePause(lastTick, tick);
          if (lastTick && tick - lastTick > 45000) log("Board was paused for " + Math.round((tick - lastTick) / 1000) + "s (no checks then)");
          lastTick = tick;
          if (document.hidden) {
            hiddenTicks++;
            if (hiddenTicks === 1 || hiddenTicks % 15 === 0) log("Checking in the background (" + (Date.now() - lastWorkerTick < 10000 ? "background timer" : "normal timer only") + ", " + hiddenTicks + " checks so far)");
          } else if (hiddenTicks) {
            log("Back on the board after " + hiddenTicks + " background checks");
            hiddenTicks = 0;
          }
          const current = settings();
          if (checking && Date.now() - checkStarted > 30000) { log("A check was stuck for 30s; starting again"); checking = false; }
          if (!current || checking) return;
          if (Notification.permission !== "granted") {
            if (!check.warned) { log("Notifications aren't allowed for this site (" + Notification.permission + ")"); check.warned = true; }
            return;
          }
          checking = true;
          checkStarted = Date.now();
          try {
            syncCookie();
            // Refresh the board now (even in a background tab); it hands the data to deliver().
            const result = window.refreshDispatchBoard ? await window.refreshDispatchBoard(true) : "error: board script missing";
            if (result && result.indexOf("error") === 0) throw new Error(result.slice(7));
            if (result === "ok" && check.lastError) { log("Checks working again"); check.lastError = null; }
          } catch (error) {
            // Network blip or the server waking up: try again on the next tick.
            const message = (error && error.message) || String(error);
            if (message !== check.lastError) log("Check failed: " + message + (/fetch/i.test(message) ? " (blocked or no connection)" : ""));
            else check.repeats = (check.repeats || 0) + 1;
            check.lastError = message;
            return;
          } finally {
            checking = false;
          }
        }

        // Notifications never move to other regions by themselves (someone may only be having a
        // quick look at another board), so say when they differ and offer to match them.
        function showBoardNote(current) {
          const same = (a, b) => a.map(String).sort().join() === b.map(String).sort().join();
          boardNote.hidden = !current || !BOARD.length || same(current.groups, BOARD.map((region) => region.id));
          document.getElementById("pc-push-board-names").textContent = BOARD.map((region) => region.name).join(", ");
        }
        document.getElementById("pc-push-match").addEventListener("click", () => {
          const current = settings();
          if (!current) { render(); return; }
          current.groups = BOARD.map((region) => String(region.id));
          current.names = BOARD.map((region) => region.name);
          localStorage.setItem(STORE, JSON.stringify(current));
          primeNext = true;  // what's already waiting there is on the board
          latest = null;
          syncCookie();
          render();
        });

        function render() {
          const current = settings();
          boardNote.hidden = true;
          if (!supported()) {
            text.innerHTML = "<strong>PC notifications: off</strong>This browser can't show notifications.";
            on.hidden = off.hidden = test.hidden = true; return;
          }
          if (Notification.permission === "denied") {
            text.innerHTML = "<strong>PC notifications: off</strong>Notifications are blocked for this site. Click the icon at the left of the address bar, allow Notifications, then reload.";
            on.hidden = off.hidden = test.hidden = true;
            if (bellMenu) bellMenu.classList.remove("on");
            return;
          }
          if (current) {
            const until = new Date(current.until).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
            text.innerHTML = "<strong>PC notifications: on</strong>" + escape(current.names.join(", ")) + " - until " + escape(until) + (current.sound ? " - with sound" : "") + ". Keep this board open in a tab.";
            on.hidden = true; off.hidden = false; test.hidden = false;
            stayWrap.hidden = false;
            if (bellMenu) bellMenu.classList.add("on");
          } else {
            text.innerHTML = "<strong>PC notifications: off</strong>Get a pop-up on this computer when a new request arrives.";
            on.hidden = false; off.hidden = true; test.hidden = true;
            last.hidden = true; stayWrap.hidden = true;
            if (bellMenu) bellMenu.classList.remove("on");
          }
          showBoardNote(current);
          showPause();
        }

        on.addEventListener("click", () => {
          if (bellMenu) bellMenu.open = false;
          note.textContent = ""; unlockSound();
          // Always start from the board's regions, not from ticks left over from last time.
          document.querySelectorAll("#pc-push-regions input").forEach((box) => { box.checked = box.defaultChecked; });
          modal.style.display = "flex";
        });
        document.getElementById("pc-push-cancel").addEventListener("click", () => { modal.style.display = "none"; });
        document.getElementById("pc-push-confirm").addEventListener("click", async () => {
          const boxes = [...document.querySelectorAll("#pc-push-regions input:checked")];
          if (!boxes.length) { note.textContent = "Choose at least one region."; return; }
          unlockSound();
          const permission = await Notification.requestPermission();
          if (permission !== "granted") { note.textContent = "Notifications weren't allowed. Click the icon at the left of the address bar, allow Notifications, then try again."; return; }
          const current = {
            groups: boxes.map((b) => b.value), names: boxes.map((b) => b.dataset.name),
            sound: document.getElementById("pc-push-sound").checked, until: Date.now() + HOURS * 3600 * 1000
          };
          localStorage.setItem(STORE, JSON.stringify(current));
          // Requests already waiting are on the board; only pop up for new ones from now on.
          primeNext = true;
          syncCookie();
          modal.style.display = "none";
          render();
        });
        off.addEventListener("click", () => { localStorage.removeItem(STORE); syncCookie(); render(); });
        test.addEventListener("click", () => {
          const current = settings() || {sound: true};
          unlockSound();
          log("Test clicked");
          popUp({id: "test", title: "QuickDispatch test", body: "PC notifications are working. The tab icon shows a red count until you click back into the board."}, current);
          unread += 1; showCount();
        });

        // Ticks come from a tiny background worker because Chrome slows down timers in
        // hidden tabs to as little as once a minute; worker timers keep their pace.
        let ticks = null;
        try {
          const code = "setInterval(function () { postMessage(0); }, 4000);";
          ticks = new Worker(URL.createObjectURL(new Blob([code], {type: "text/javascript"})));
          ticks.onmessage = () => { lastWorkerTick = Date.now(); check(); };
          ticks.onerror = () => log("Background timer blocked; using the normal timer");
        } catch (_) { log("Background timer unavailable; using the normal timer"); }
        // A plain timer as well, in case the worker is blocked. Two ticks are harmless: check() skips overlaps.
        setInterval(check, 4000);
        setInterval(() => { render(); syncCookie(); }, 60000);  // shows "off" once the time runs out
        render();
        syncCookie();
        latest = readData(document);
        // If the board reloaded itself, keep the count of new requests and the sound going.
        unread = Number(sessionStorage.getItem("qd-board-reloaded")) || 0;
        if (unread) showCount();
        if (sessionStorage.getItem("qd-board-reloaded") && (settings() || {}).sound) unlockSound();
        if (settings()) log("Board opened (notifications version 6: using the board refresh)");
        deliver(latest);
        check();
      })();
    </script>
    <script>
      // Phones must confirm their regions before using the board.
      if (QD.isPhone && !{{ 'true' if desk else 'false' }}) window.location.replace("{{ url_for('dispatch_start') }}");
    </script>
    {% set ns = namespace(bits=[], regions=[]) %}
    {% for group in groups if group.id|string in selected_group_set %}{% set ns.regions = ns.regions + [group.name] %}{% endfor %}
    {% if ns.regions %}{% set ns.bits = ns.bits + [(ns.regions|join(', ')) if ns.regions|length <= 2 else (ns.regions|length ~ ' regions')] %}{% endif %}
    {% if filters.status %}{% set ns.bits = ns.bits + [filters.status|title] %}{% endif %}
    {% for depot in depots if filters.depot_id|string == depot.id|string %}{% set ns.bits = ns.bits + [depot.name] %}{% endfor %}
    {% if filters.search %}{% set ns.bits = ns.bits + ['"' ~ filters.search ~ '"'] %}{% endif %}
    <section class="dispatch-tools">
      <div class="tools-row">
        <div class="segmented">
          <a class="{% if view_mode == 'active' %}active{% endif %}" title="Hides Done requests" href="{{ board_url(selected_group_ids, view='active', status=filters.status, depot_id=filters.depot_id, search=filters.search) }}">Active only</a>
          <a class="{% if view_mode == 'full' %}active{% endif %}" title="New, Acknowledged and Done" href="{{ board_url(selected_group_ids, view='full', status=filters.status, depot_id=filters.depot_id, search=filters.search) }}">Full list</a>
        </div>
        <details class="filter-panel" id="dispatch-filters">
          <summary class="btn ghost compact filter-toggle" title="Change regions, status, depot or search">Showing: <strong>{{ ns.bits|join(' · ') if ns.bits else 'everything' }}</strong> &#9662;</summary>
          <div class="filter-drop">
        <form class="inline" method="get">
            <input type="hidden" name="view" value="{{ view_mode }}">
            <select id="desk-profile-select" name="profile_id" style="width: 220px;">
              <option value="">Custom view</option>
              {% for profile in desk_profiles %}
                <option value="{{ profile.id }}" {% if profile_id|string == profile.id|string %}selected{% endif %}>{{ profile.name }}</option>
              {% endfor %}
            </select>
            <select name="status" style="width: 150px;">
              <option value="">All statuses</option>
              {% for status in ['new', 'acknowledged', 'done'] %}
                <option value="{{ status }}" {% if filters.status == status %}selected{% endif %}>{{ status|title }}</option>
              {% endfor %}
            </select>
            <select name="depot_id" style="width: 180px;">
              <option value="">All depots</option>
              {% for depot in depots %}
                <option value="{{ depot.id }}" {% if filters.depot_id|string == depot.id|string %}selected{% endif %}>{{ depot.name }}</option>
              {% endfor %}
            </select>
            <input name="search" value="{{ filters.search }}" placeholder="Driver, truck, note" style="width: 220px;">
            <span class="inline" style="max-width: 560px;">
              {% for group in groups %}
                <label class="chip">
                  <input type="checkbox" name="group_id" value="{{ group.id }}" style="width: auto; min-height: 0;" {% if group.id|string in selected_group_set %}checked{% endif %}>
                  {{ group.name }}
                </label>
              {% endfor %}
            </span>
            <button class="btn" type="submit">Filter</button>
            {% if usual %}<a class="btn ghost" href="{{ board_url(usual, view=view_mode) }}">My usual regions</a>{% endif %}
            <a class="btn ghost" href="{{ board_url([], view=view_mode) }}">{{ 'Show everything' if usual else 'Clear' }}</a>
          </form>
            <div class="filter-drop-foot">
      <div class="pc-only"><p class="small" style="margin:0 0 6px;">Your usual regions, for when you log in:</p>
        <form method="post" action="{{ url_for('save_dispatch_preferences') }}" >
          <div class="inline">
            {% for group in groups %}
              <label class="chip">
                <input type="checkbox" name="group_id" value="{{ group.id }}" style="width: auto; min-height: 0;" {% if group.id|string in selected_group_set or (not selected_group_set and group.name in saved_names) %}checked{% endif %}>
                {{ group.name }}
              </label>
            {% endfor %}
            <button class="btn secondary" type="submit">Save as my usual</button>
          </div>
        </form>
      </div>
            </div>
          </div>
        </details>
        <button id="multi-select-toggle" class="btn ghost compact" type="button" title="Tick requests to delete them">Select</button>
        <a class="btn compact" href="{{ url_for('dispatch_messages', group_id=selected_group_set|sort) }}">Message a driver</a>
        <a class="btn ghost compact" href="{{ url_for('dispatch_notices', group_id=selected_group_set|sort) }}" title="Messages at the top of drivers' screens, for a region or a depot">Driver notices{% if notices_on %} <span class="tab-count warn">{{ notices_on }} on</span>{% endif %}</a>
        <a class="btn ghost compact" href="{{ url_for('dispatch_drivers') }}" title="Who's on the app now, and who'll get a notification"><span class="reach-dot app"></span>Drivers on now: {{ drivers_on }}</a>
        <span class="live-indicator" id="dispatch-live-status">Live</span>
      </div>
      <form id="bulk-delete-done-form" class="bulk-delete-tools" method="post" action="{{ url_for('bulk_delete_done_requests') }}" onsubmit="return confirm('Delete the selected requests? This will remove their comments too.');">
        <button id="bulk-delete-done-button" class="btn red compact" type="submit" disabled>Delete selected</button>
        <button id="multi-select-cancel" class="btn ghost compact" type="button">Cancel</button>
      </form>
    </section>
    <div id="cell-pop" class="cell-pop" hidden></div>
    <div class="board-alert" id="board-alert" role="alert" hidden>
      <span><strong id="board-alert-title"></strong> <span id="board-alert-text"></span></span>
      <button class="btn red compact" type="button" id="board-alert-button">Reload now</button>
    </div>
    <section id="dispatch-board">
      {% if access_requests %}
        <div class="access-strip">
          <div class="access-title">Drivers asking for access <span class="count-dot">{{ access_requests|length }}</span><small>Check the name and driver number before approving.</small></div>
          {% for person in access_requests %}
            <div class="access-row">
              <span><strong>{{ person.display_name }}</strong> · #{{ person.driver_number }} · {{ person.depot_name or 'No depot' }}{% if person.ago %} · <span class="muted">asked {{ person.ago }}</span>{% endif %}</span>
              <form method="post" action="{{ url_for('dispatch_access_decision', user_id=person.id, action='approve') }}">
                <input type="hidden" name="return_to" value="{{ here_url }}">
                <button class="btn compact" type="submit">Approve</button>
              </form>
              <form method="post" action="{{ url_for('dispatch_access_decision', user_id=person.id, action='reject') }}" onsubmit="return confirm('Decline access for {{ person.display_name|e }}?');">
                <input type="hidden" name="return_to" value="{{ here_url }}">
                <button class="btn ghost compact" type="submit">Decline</button>
              </form>
            </div>
          {% endfor %}
        </div>
      {% endif %}
      {{ request_table(visible_requests) }}
    </section>
    <div class="context-menu" id="queue-menu">
      <button id="queue-menu-message" class="btn full" type="button" style="margin-bottom: 8px;">Message driver</button>
      <button id="queue-menu-note" class="btn ghost full" type="button" style="margin-bottom: 10px;">Add dispatcher note</button>
      <form id="queue-menu-form" method="post">
        <h3 style="margin-bottom: 10px;">Reassign queue</h3>
        <div class="field">
          <label for="queue-menu-group">Queue</label>
          <select id="queue-menu-group" name="dispatcher_group_id" required>
            {% for group in groups %}
              <option value="{{ group.id }}">{{ group.name }}</option>
            {% endfor %}
          </select>
        </div>
        <button class="btn full" type="submit">Move request</button>
      </form>
      <form id="queue-menu-delete-form" method="post" style="margin-top: 8px;" onsubmit="return confirm('Delete this request? This will remove its comments too.');">
        <button id="queue-menu-delete-button" class="btn red full" type="submit">Delete request</button>
      </form>
    </div>
    <div class="modal-backdrop" id="message-modal">
      <div class="modal">
        <form id="message-modal-form" method="post" action="{{ url_for('dispatch_messages') }}">
          <div class="item-head">
            <h2 id="message-modal-title">Message driver</h2>
            <button class="btn ghost" id="message-modal-close" type="button">Close</button>
          </div>
          <input type="hidden" name="driver_user_id" id="message-modal-driver">
          <input type="hidden" name="request_id" id="message-modal-request">
          <input type="hidden" name="return_to" value="{{ here_url }}">
          <p class="small">It stays at the top of the driver's screen until they tap Got it.</p>
          <div class="field">
            <label for="message-modal-body">Message</label>
            <textarea id="message-modal-body" name="body" required maxlength="500" placeholder="For example: Please call the depot when you're stopped."></textarea>
          </div>
          <button class="btn full" type="submit">Send to driver</button>
        </form>
      </div>
    </div>
    <div class="modal-backdrop" id="note-modal">
      <div class="modal">
        <form id="note-modal-form" method="post">
          <div class="item-head">
            <h2 id="note-modal-title">Add dispatcher note</h2>
            <button class="btn ghost" id="note-modal-close" type="button">Close</button>
          </div>
          <div class="field">
            <label for="dispatcher-note">Dispatcher note</label>
            <textarea id="dispatcher-note" name="note" required placeholder="Internal note for Dispatch"></textarea>
          </div>
          <button class="btn full" type="submit">Save note</button>
        </form>
      </div>
    </div>
    <script>
      // On a phone, start with the filters folded away so the requests come first.
      if (window.matchMedia("(max-width: 820px)").matches) document.getElementById("dispatch-filters").open = false;
      let lastBoardHtml = document.getElementById("dispatch-board").innerHTML;
      let lastBoardEtag = "";
      const queueMenu = document.getElementById("queue-menu");
      const queueMenuForm = document.getElementById("queue-menu-form");
      const queueMenuDeleteForm = document.getElementById("queue-menu-delete-form");
      const queueMenuDeleteButton = document.getElementById("queue-menu-delete-button");
      const bulkDeleteDoneButton = document.getElementById("bulk-delete-done-button");
      const multiSelectToggle = document.getElementById("multi-select-toggle");
      const multiSelectCancel = document.getElementById("multi-select-cancel");
      const noteModal = document.getElementById("note-modal");
      const noteModalForm = document.getElementById("note-modal-form");
      const noteModalTitle = document.getElementById("note-modal-title");
      const noteModalClose = document.getElementById("note-modal-close");
      const dispatcherNote = document.getElementById("dispatcher-note");
      const messageModal = document.getElementById("message-modal");
      const messageBody = document.getElementById("message-modal-body");
      function openMessageModal(row) {
        hideQueueMenu();
        document.getElementById("message-modal-driver").value = row.dataset.driverId;
        document.getElementById("message-modal-request").value = row.dataset.requestId;
        document.getElementById("message-modal-title").textContent = `Message ${row.dataset.driverName}`;
        messageBody.value = "";
        messageModal.style.display = "flex";
        messageBody.focus();
      }
      function closeMessageModal() {
        messageModal.style.display = "none";
      }
      function selectedDoneCount() {
        return document.querySelectorAll(".done-select:checked").length;
      }
      function updateBulkDeleteButton() {
        if (!bulkDeleteDoneButton) return;
        const count = selectedDoneCount();
        bulkDeleteDoneButton.disabled = count === 0;
        bulkDeleteDoneButton.textContent = count ? `Delete selected (${count})` : "Delete selected";
      }
      function setMultiSelectMode(active) {
        document.body.classList.toggle("multi-select-active", active);
        if (multiSelectToggle) {
          multiSelectToggle.textContent = active ? "Selecting…" : "Select";
          multiSelectToggle.classList.toggle("secondary", active);
        }
        if (!active) {
          document.querySelectorAll(".done-select").forEach((input) => {
            input.checked = false;
          });
          if (pendingBoard !== null) { showBoard(pendingBoard); showBoardState(); }
        }
        updateBulkDeleteButton();
      }
      function hideQueueMenu() {
        queueMenu.style.display = "none";
      }
      function openNoteModal(row) {
        hideQueueMenu();
        noteModalForm.action = `/dispatch/request/${row.dataset.requestId}/note`;
        noteModalTitle.textContent = `Add dispatcher note - ${row.dataset.requestTitle}`;
        dispatcherNote.value = "";
        noteModal.style.display = "flex";
        dispatcherNote.focus();
      }
      function closeNoteModal() {
        noteModal.style.display = "none";
      }
      let queueMenuRow = null;
      function openQueueMenu(row, event) {
        queueMenuRow = row;
        queueMenuForm.action = `/dispatch/request/${row.dataset.requestId}/reassign`;
        queueMenuDeleteForm.action = `/dispatch/request/${row.dataset.requestId}/delete`;
        const messageButton = document.getElementById("queue-menu-message");
        messageButton.disabled = !row.dataset.driverId;
        messageButton.textContent = row.dataset.driverId ? `Message ${row.dataset.driverName}` : "Driver account removed";
        queueMenu.style.display = "block";
        const maxLeft = window.innerWidth - queueMenu.offsetWidth - 12;
        const maxTop = window.innerHeight - queueMenu.offsetHeight - 12;
        queueMenu.style.left = Math.max(8, Math.min(event.clientX, maxLeft)) + "px";
        queueMenu.style.top = Math.max(8, Math.min(event.clientY, maxTop)) + "px";
      }
      document.addEventListener("contextmenu", (event) => {
        const row = event.target.closest(".dispatch-row");
        if (!row) return;
        event.preventDefault();
        openQueueMenu(row, event);
      });
      // Phones have no right-click or double-click, so each request has a "..." button.
      document.addEventListener("click", (event) => {
        const more = event.target.closest(".row-more");
        if (!more) return;
        event.stopPropagation();
        openQueueMenu(more.closest(".dispatch-row"), event);
      }, true);
      document.getElementById("queue-menu-message").addEventListener("click", () => {
        if (queueMenuRow && queueMenuRow.dataset.driverId) openMessageModal(queueMenuRow);
      });
      document.getElementById("message-modal-close").addEventListener("click", closeMessageModal);
      messageModal.addEventListener("click", (event) => {
        if (event.target === messageModal) closeMessageModal();
      });
      document.getElementById("queue-menu-note").addEventListener("click", () => {
        if (queueMenuRow) openNoteModal(queueMenuRow);
      });
      document.addEventListener("dblclick", (event) => {
        if (event.target.closest("button, a, input, select, textarea, form")) return;
        const row = event.target.closest(".dispatch-row");
        if (row) openNoteModal(row);
      });
      document.addEventListener("click", (event) => {
        if (!event.target.closest("#queue-menu")) hideQueueMenu();
      });
      document.addEventListener("change", (event) => {
        if (event.target.classList && event.target.classList.contains("done-select")) {
          updateBulkDeleteButton();
        }
      });
      if (multiSelectToggle) {
        multiSelectToggle.addEventListener("click", () => {
          setMultiSelectMode(!document.body.classList.contains("multi-select-active"));
        });
      }
      if (multiSelectCancel) {
        multiSelectCancel.addEventListener("click", () => setMultiSelectMode(false));
      }
      noteModalClose.addEventListener("click", closeNoteModal);
      noteModal.addEventListener("click", (event) => {
        if (event.target === noteModal) closeNoteModal();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
          hideQueueMenu();
          closeNoteModal();
          closeMessageModal();
        }
      });
      const deskProfileSelect = document.getElementById("desk-profile-select");
      if (deskProfileSelect) {
        deskProfileSelect.addEventListener("change", () => {
          const form = deskProfileSelect.form;
          form.querySelectorAll('input[name="group_id"]').forEach((input) => {
            input.checked = false;
          });
          form.requestSubmit();
        });
        // Ticking regions by hand is no longer that desk.
        deskProfileSelect.form.addEventListener("change", (event) => {
          if (event.target.name === "group_id") deskProfileSelect.value = "";
        });
      }
      // --- Keeping the board up to date ---
      // The check asks for exactly the address this page was opened with. Some work PCs block
      // page scripts from asking for any other, so don't change the address after loading.
      const CHECK_LIMIT = 15000;  // give up on a check that gets no answer
      const RELOADED = "qd-board-reloaded";
      const reloadedItself = !!sessionStorage.getItem(RELOADED);
      const boardCheck = { run: 0, started: 0, abort: null };
      const boardTrouble = { since: 0, kind: "", told: false, reloading: false, probed: 0 };
      let lastHiddenRefresh = 0, lastUpdate = new Date(), pendingBoard = null;
      const clockTime = (date) => date.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
      function selecting() { return document.body.classList.contains("multi-select-active"); }

      function showBoardState() {
        const status = document.getElementById("dispatch-live-status");
        const alertBox = document.getElementById("board-alert");
        const failing = boardTrouble.since ? Date.now() - boardTrouble.since : 0;
        const loggedOut = boardTrouble.kind === "login";
        const bad = boardTrouble.since && (loggedOut || failing > 40000);
        const waiting = !bad && (failing > 5000 || pendingBoard !== null);
        status.className = "live-indicator" + (bad ? " bad" : waiting ? " wait" : "");
        status.textContent = bad ? "Not updating" : failing > 5000 ? "Reconnecting…" : pendingBoard !== null ? "Paused while selecting" : "Live · " + clockTime(lastUpdate);
        alertBox.hidden = !bad;
        if (!bad) return;
        document.getElementById("board-alert-title").textContent = loggedOut ? "You've been logged out." : "This board isn't updating.";
        document.getElementById("board-alert-text").textContent = (loggedOut ? "New requests won't show until you log in again." : "New requests won't show until it reconnects. It keeps trying by itself.") + " Last update " + clockTime(lastUpdate) + ".";
        document.getElementById("board-alert-button").textContent = loggedOut ? "Log in" : "Reload now";
      }
      document.getElementById("board-alert-button").addEventListener("click", () => {
        if (boardTrouble.kind === "login") window.location.href = "{{ url_for('login') }}"; else window.location.reload();
      });
      function boardIsLive() {
        lastUpdate = new Date();
        boardTrouble.since = 0; boardTrouble.kind = ""; boardTrouble.told = false;
        sessionStorage.removeItem(RELOADED);
        showBoardState();
      }
      function boardFailed(kind, since) {
        if (!boardTrouble.since) boardTrouble.since = since;
        boardTrouble.kind = kind;
        showBoardState();
      }
      // Runs with every check, whether or not the last one was answered.
      function lookAfterBoard() {
        if (!boardTrouble.since) return;
        showBoardState();
        const failing = Date.now() - boardTrouble.since, loggedOut = boardTrouble.kind === "login";
        if (!boardTrouble.told && (loggedOut || failing > 60000) && window.qdBoardTrouble) {
          boardTrouble.told = true;
          window.qdBoardTrouble(loggedOut ? "You've been logged out of QuickDispatch" : "QuickDispatch isn't updating", "New requests won't show or pop up. Open the board to fix it.");
        }
        // The server is answering, so reloading wouldn't help; the next checks will catch up.
        if (loggedOut || boardTrouble.kind === "server") return;
        if (failing > (reloadedItself ? 60000 : 30000)) reloadBoard(failing);
      }
      // Checks can fail while the page itself still loads, so do what a person would: reload it.
      async function reloadBoard(failing) {
        const field = document.activeElement && document.activeElement.matches("input, textarea, select");
        const open = document.querySelector("#dispatch-filters[open], .modal-backdrop[style*='flex']");
        if (boardTrouble.reloading || navigator.onLine === false || field || open || selecting() || queueMenu.style.display === "block") return;
        if (Date.now() - boardTrouble.probed < 10000) return;
        boardTrouble.probed = Date.now();
        // With no connection at all, reloading would lose the board, so see if a small picture loads.
        const reachable = await new Promise((done) => {
          const picture = new Image();
          picture.onload = () => done(true); picture.onerror = () => done(false);
          setTimeout(() => done(false), 8000);
          picture.src = "{{ url_for('static', filename='icons/favicon-32.png') }}?check=" + Date.now();
        });
        // Pictures may be blocked too. After 2 minutes try anyway, if the page can come back by itself.
        const comesBack = !document.hidden || (navigator.serviceWorker && navigator.serviceWorker.controller);
        if (!boardTrouble.since || (!reachable && (failing < 120000 || !comesBack))) return;
        boardTrouble.reloading = true;
        sessionStorage.setItem(RELOADED, String(window.qdUnread ? window.qdUnread() : 0));
        window.location.reload();
      }

      function showBoard(html) {
        pendingBoard = null;
        if (html === lastBoardHtml) return;
        // Rows moving while someone ticks requests to delete could make them tick the wrong one.
        if (selecting()) { pendingBoard = html; return; }
        lastBoardHtml = html;
        hideCellPop();
        document.getElementById("dispatch-board").innerHTML = html;
        updateBulkDeleteButton();
      }
      function popUpNewRequests(doc) {
        // A problem with a pop-up mustn't look like a failed check.
        try { if (window.qdPcAlertData) window.qdPcAlertData(doc); } catch (error) { console.error(error); }
      }
      // Returns "ok", "skipped" or "error: ..." (the PC pop-ups use this).
      async function refreshDispatchBoard(force) {
        if (boardCheck.started) {
          if (Date.now() - boardCheck.started < CHECK_LIMIT) { lookAfterBoard(); return "skipped"; }
          // No answer came. Forget that check, or every later one would wait for it.
          boardFailed("network", boardCheck.started);
          if (boardCheck.abort) boardCheck.abort.abort();
        }
        lookAfterBoard();
        // In a background tab, refresh every 15 seconds so the board is current when you look.
        if (document.hidden && force !== true) {
          if (Date.now() - lastHiddenRefresh < 15000) { boardCheck.started = 0; return "skipped"; }
        }
        if (document.hidden) lastHiddenRefresh = Date.now();
        const run = ++boardCheck.run, started = Date.now();
        const abort = window.AbortController ? new AbortController() : null;
        boardCheck.started = started; boardCheck.abort = abort;
        const timer = setTimeout(() => { if (abort) abort.abort(); }, CHECK_LIMIT);
        let kind = "network";
        try {
          const headers = { "X-Requested-With": "dispatch-refresh" };
          if (lastBoardEtag) headers["If-None-Match"] = lastBoardEtag;
          const options = { cache: "no-store", headers: headers };
          if (abort) options.signal = abort.signal;
          const response = await fetch(window.location.href, options);
          if (run !== boardCheck.run) return "skipped";
          if (response.status === 304) {
            boardIsLive();
            popUpNewRequests(null);
            return "ok";
          }
          if (!response.ok) { kind = "server"; throw new Error("server said " + response.status); }
          const html = await response.text();
          if (run !== boardCheck.run) return "skipped";
          const doc = new DOMParser().parseFromString(html, "text/html");
          const nextBoard = doc.getElementById("dispatch-board");
          if (!nextBoard) {
            if (response.redirected && new URL(response.url).origin === window.location.origin) kind = "login";
            throw new Error(kind === "login" ? "logged out" : "the answer wasn't the board");
          }
          // Only now: noting it before the whole page arrived would make the server answer
          // "nothing new" about changes this board never got.
          lastBoardEtag = response.headers.get("ETag") || "";
          showBoard(nextBoard.innerHTML);
          boardIsLive();
          popUpNewRequests(doc);
          return "ok";
        } catch (error) {
          if (run !== boardCheck.run) return "skipped";
          boardFailed(kind, started);
          return "error: " + (abort && abort.signal.aborted ? "no answer after " + CHECK_LIMIT / 1000 + " seconds" : (error && error.message) || error);
        } finally {
          clearTimeout(timer);
          if (run === boardCheck.run) boardCheck.started = 0;
        }
      }
      updateBulkDeleteButton();
      window.refreshDispatchBoard = refreshDispatchBoard;
      setInterval(refreshDispatchBoard, 3000);
      document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshDispatchBoard(true); });
      // Close the filter drop-down when clicking elsewhere.
      document.addEventListener("click", (event) => {
        const panel = document.getElementById("dispatch-filters");
        if (panel.open && !panel.contains(event.target)) panel.open = false;
      });
      // Hovering a cut-off note or details cell shows the full text.
      const cellPop = document.getElementById("cell-pop");
      let cellPopFor = null;
      function hideCellPop() { cellPop.hidden = true; cellPopFor = null; }
      document.addEventListener("mouseover", (event) => {
        const cell = event.target.closest(".cell-clip");
        if (cell === cellPopFor) return;
        if (!cell || cell.scrollHeight <= cell.clientHeight + 1) { hideCellPop(); return; }
        cellPopFor = cell;
        cellPop.innerHTML = cell.innerHTML;
        cellPop.hidden = false;
        const box = cell.getBoundingClientRect();
        const width = cellPop.offsetWidth;
        cellPop.style.left = Math.max(8, Math.min(box.left, window.innerWidth - width - 8)) + "px";
        const below = box.bottom + 6;
        cellPop.style.top = (below + cellPop.offsetHeight < window.innerHeight ? below : Math.max(8, box.top - cellPop.offsetHeight - 6)) + "px";
      });
      window.addEventListener("scroll", hideCellPop, true);
    </script>
    """
    html = render_page(
        "Dispatch",
        dense_body,
        requests=requests,
        comments_by_request=comments_by_request,
        depots=depot_options(),
        groups=group_options(),
        filters=filters,
        selected_group_set=selected_group_set,
        selected_group_ids=selected_group_ids,
        here_url=here_url,
        board_url=board_url,
        usual=usual,
        saved_names=saved_names,
        profile_id=profile_id,
        desk_profiles=desk_profile_options(),
        view_mode=view_mode,
        active_requests=active_requests,
        done_requests=done_requests,
        visible_requests=visible_requests,
        user=user,
        desk=desk,
        desk_names=[g["name"] for g in group_options() if desk and g["id"] in desk["group_ids"]],
        desk_until=desk_expires_at(desk["started_at"]) if desk else "",
        board_regions=board_regions,
        # PC notifications start with the board's regions. If the board shows everything,
        # they start with the person's usual ones.
        notify_defaults=[region["id"] for region in board_regions] or default_desk_group_ids(user),
        desk_hours=int(app.config["DESK_HOURS"]) if app.config["DESK_HOURS"] == int(app.config["DESK_HOURS"]) else app.config["DESK_HOURS"],
        push_on=push_enabled(),
        drivers_on=drivers_on_now_count(),
        notices_on=sum(1 for notice in notices_on_board(driver_notices(), selected_group_set) if notice["on"]),
        access_requests=pending_access_requests(selected_group_set),
        # PC pop-up data rides inside the board page and its refresh, because some
        # work PCs block every other kind of request from the page.
        pc_alerts=pc_alert_payload(pc_alert_groups) if pc_alert_groups else None,
    )
    if request.headers.get("X-Requested-With") != "dispatch-refresh":
        return html
    # The open board asks every few seconds. When nothing has changed, answer
    # "no change" (a few bytes) instead of sending the whole page again.
    etag = '"' + hashlib.sha1(html.encode("utf-8")).hexdigest() + '"'
    if request.headers.get("If-None-Match") == etag:
        response = app.response_class(status=304)
    else:
        response = app.response_class(html, mimetype="text/html")
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-store"
    return response
    body = """
    <section class="hero">
      <div>
        <h1>Dispatch dashboard</h1>
        <p>Review incoming driver requests, add notes, acknowledge, and complete.</p>
      </div>
    </section>
    <section class="panel" style="margin-bottom: 16px;">
      <form class="grid three" method="get">
        <div class="field">
          <label for="status">Status</label>
          <select id="status" name="status">
            <option value="">All statuses</option>
            {% for status in ['new', 'acknowledged', 'done'] %}
              <option value="{{ status }}" {% if filters.status == status %}selected{% endif %}>{{ status|title }}</option>
            {% endfor %}
          </select>
        </div>
        <div class="field">
          <label for="depot_id">Depot</label>
          <select id="depot_id" name="depot_id">
            <option value="">All depots</option>
            {% for depot in depots %}
              <option value="{{ depot.id }}" {% if filters.depot_id|string == depot.id|string %}selected{% endif %}>{{ depot.name }}</option>
            {% endfor %}
          </select>
        </div>
        <div class="field">
          <label for="search">Search</label>
          <input id="search" name="search" value="{{ filters.search }}" placeholder="Driver, truck, note">
        </div>
        <div class="field" style="grid-column: 1 / -1;">
          <label>Dispatcher groups</label>
          <div class="inline">
            {% for group in groups %}
              <label class="chip" style="font-weight: 700;">
                <input type="checkbox" name="group_id" value="{{ group.id }}" style="width: auto; min-height: 0;"
                  {% if group.id|string in selected_group_set or (not selected_group_set and group.name in saved_names) %}checked{% endif %}>
                {{ group.name }}
              </label>
            {% endfor %}
          </div>
        </div>
        <div class="inline">
          <button class="btn" type="submit">Apply filters</button>
          <a class="btn ghost" href="{{ url_for('dispatch_dashboard') }}">Clear</a>
        </div>
      </form>
      {% if user.role == 'dispatch' %}
        <form method="post" action="{{ url_for('save_dispatch_preferences') }}" style="margin-top: 12px;">
          <div class="inline">
            {% for group in groups %}
              <label class="chip">
                <input type="checkbox" name="group_id" value="{{ group.id }}" style="width: auto; min-height: 0;" {% if group.name in saved_names %}checked{% endif %}>
                {{ group.name }}
              </label>
            {% endfor %}
            <button class="btn secondary" type="submit">Save my default regions</button>
          </div>
        </form>
      {% endif %}
    </section>
    <section class="list">
      {% for item in requests %}
        <article class="item">
          <div class="item-head">
            <div>
              <strong>#{{ item.id }} · {{ item.request_type_label }}</strong>
              <div class="meta">{{ item.driver_name }} · Truck {{ item.truck_number }} · {{ item.depot_name }} · {{ item.dispatcher_group_name or 'Unassigned' }}</div>
              <div class="meta">Created {{ item.created_at }}</div>
            </div>
            <span class="status {{ item.status }}">{{ item.status|title }}</span>
          </div>
          {% if item.details %}
            <div class="meta" style="margin-top: 8px;">
              {% for detail in item.details %}
                <strong>{{ detail.label }}:</strong> {{ detail.value }}{% if not loop.last %}<br>{% endif %}
              {% endfor %}
            </div>
          {% endif %}
          {% if item.note %}<p>{{ item.note }}</p>{% endif %}
          {% for comment in comments_by_request.get(item.id, []) %}
            <div class="comment">
              <strong>{{ comment.author_name }}</strong>
              <div>{{ comment.body }}</div>
              <div class="meta">{{ comment.created_at }}</div>
            </div>
          {% endfor %}
          <div class="split-actions" style="margin-top: 12px;">
            {% if item.status == 'new' %}
              <form method="post" action="{{ url_for('acknowledge_request', request_id=item.id) }}" class="inline">
                <input name="comment" placeholder="Comment to driver" style="min-width: min(340px, 100%);">
                <button class="btn amber" type="submit">Acknowledge</button>
              </form>
            {% endif %}
            {% if item.status in ['new', 'acknowledged'] %}
              <form method="post" action="{{ url_for('complete_request', request_id=item.id) }}" class="inline">
                <input name="comment" placeholder="Completion comment" style="min-width: min(340px, 100%);">
                <button class="btn green" type="submit">Mark done</button>
              </form>
            {% endif %}
          </div>
        </article>
      {% else %}
        <article class="item"><p>No requests match the current filters.</p></article>
      {% endfor %}
    </section>
    """
    return render_page(
        "Dispatch",
        body,
        requests=requests,
        comments_by_request=comments_by_request,
        depots=depot_options(),
        groups=group_options(),
        filters=filters,
        selected_group_set=selected_group_set,
        saved_names=saved_names,
        user=user,
    )


@app.route("/dispatch/preferences", methods=["POST"])
@roles_required("dispatch", "admin")
def save_dispatch_preferences():
    user = current_user()
    selected = valid_group_ids(request.form.getlist("group_id"))
    with closing(get_db()) as db:
        db.execute("DELETE FROM dispatch_preferences WHERE user_id = ?", (user["id"],))
        for group_id in selected:
            db.execute(
                """
                INSERT OR IGNORE INTO dispatch_preferences (user_id, dispatcher_group_id)
                VALUES (?, ?)
                """,
                (user["id"], group_id),
            )
        # This choice replaces the usual desk, which would otherwise win and hide it.
        db.execute("UPDATE users SET default_desk_profile_id = NULL WHERE id = ?", (user["id"],))
        db.commit()
    flash("Saved as your usual regions." if selected else "You have no usual regions now.")
    return redirect(board_url(selected))


@app.route("/dispatch/request/<int:request_id>/reassign", methods=["POST"])
@roles_required("dispatch", "admin")
def reassign_request(request_id):
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    group = query_one(
        "SELECT id, name FROM dispatcher_groups WHERE id = ? AND active = 1",
        (request.form.get("dispatcher_group_id"),),
    )
    if not group:
        flash("Choose a valid queue.")
        return redirect(request.referrer or url_for("dispatch_dashboard"))
    moved = item["dispatcher_group_name"] != group["name"]
    execute(
        "UPDATE driver_requests SET dispatcher_group_name = ? WHERE id = ?",
        (group["name"], request_id),
        log=[audit_entry(
            "action",
            "Moved to another region",
            f"{item['request_type_label']}, from {item['dispatcher_group_name'] or 'Unassigned'} to {group['name']}",
            item,
        )] if moved else None,
    )
    if moved:
        add_request_comment(
            request_id,
            f"Queue changed from {item['dispatcher_group_name'] or 'Unassigned'} to {group['name']}.",
            visible_to_driver=False,
        )
        notify_dispatchers_of_request(request_id)  # tell whoever covers the new queue
    return redirect(request.referrer or url_for("dispatch_dashboard"))


@app.route("/dispatch/request/<int:request_id>/note", methods=["POST"])
@roles_required("dispatch", "admin")
def add_dispatch_note(request_id):
    item = query_one("SELECT id FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    note = request.form.get("note", "").strip()
    if not note:
        flash("Enter a note before saving.")
        return redirect(request.referrer or url_for("dispatch_dashboard"))
    add_request_comment(request_id, note, visible_to_driver=False)
    return redirect(request.referrer or url_for("dispatch_dashboard"))


@app.route("/dispatch/request/<int:request_id>/delete", methods=["POST"])
@roles_required("dispatch", "admin")
def delete_done_request(request_id):
    """Delete a request, whatever its status (it used to have to be Done first)."""
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    execute("DELETE FROM driver_requests WHERE id = ?", (request_id,), log=[deleted_request_entry(item)])
    return redirect(request.referrer or url_for("dispatch_dashboard"))


@app.route("/dispatch/requests/delete-done", methods=["POST"])
@roles_required("dispatch", "admin")
def bulk_delete_done_requests():
    request_ids = [
        int(value)
        for value in request.form.getlist("request_id")
        if value.isdigit()
    ]
    if not request_ids:
        flash("Select one or more requests to delete.")
        return redirect(request.referrer or url_for("dispatch_dashboard"))
    placeholders = ",".join("?" for _ in request_ids)
    items = query_all(f"SELECT * FROM driver_requests WHERE id IN ({placeholders}) ORDER BY id", request_ids)
    # Any status can be deleted. execute() also clears the page cache.
    execute(
        f"DELETE FROM driver_requests WHERE id IN ({placeholders})",
        request_ids,
        log=[deleted_request_entry(item) for item in items],
    )
    return redirect(request.referrer or url_for("dispatch_dashboard"))


def add_request_comment(request_id, body, visible_to_driver=True, log=None):
    comment = body.strip()
    if not comment:
        return
    user = current_user()
    execute(
        """
        INSERT INTO request_comments
            (request_id, user_id, author_name, body, visible_to_driver, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            request_id,
            user["id"],
            user["display_name"],
            comment,
            1 if visible_to_driver else 0,
            now_iso(),
        ),
        log=log,
    )
    if visible_to_driver:
        notify_driver_of_reply(request_id, comment)


# ---------------------------------------------------------------------------
# Push notifications
#
# Phones and PCs that switch notifications on register a "subscription" with
# the server. Drivers are notified when dispatch replies to them or puts up a
# notice for their depot. Dispatchers
# are notified about new requests only for the regions they confirmed they are
# covering, and only until that choice expires (DESK_HOURS).
# ---------------------------------------------------------------------------

_push_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")


def push_enabled():
    return bool(webpush and app.config.get("VAPID_PUBLIC_KEY") and app.config.get("VAPID_PRIVATE_KEY"))


def push_subject():
    if app.config.get("VAPID_SUBJECT"):
        return app.config["VAPID_SUBJECT"]
    host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
    return f"https://{host}" if host else "https://quickdispatch.example.com"


def desk_expired(started_at):
    started = parse_iso(started_at)
    if not started:
        return True
    return datetime.now(timezone.utc) - started > timedelta(hours=app.config["DESK_HOURS"])


def desk_expires_at(started_at):
    started = parse_iso(started_at)
    if not started:
        return ""
    return format_local_datetime(
        (started + timedelta(hours=app.config["DESK_HOURS"])).isoformat().replace("+00:00", "Z")
    )


def deliver_push(subscription, payload):
    """Send one notification. Runs in a background thread so pages stay fast."""
    sender = app.config.get("PUSH_SENDER")  # tests swap in a fake sender
    if sender:
        sender(subscription, payload)
        return
    try:
        webpush(
            subscription_info={
                "endpoint": subscription["endpoint"],
                "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]},
            },
            data=json.dumps(payload),
            vapid_private_key=app.config["VAPID_PRIVATE_KEY"],
            vapid_claims={"sub": push_subject()},
            ttl=4 * 3600,
            headers={"Urgency": "high"},
            timeout=10,
        )
        # Note it once a day at most: a notice can go to a lot of phones at once.
        if (subscription.get("last_used_at") or "")[:10] != now_iso()[:10]:
            execute("UPDATE push_subscriptions SET last_used_at = ? WHERE id = ?", (now_iso(), subscription["id"]))
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):  # the phone/browser unsubscribed or was reset
            execute("DELETE FROM push_subscriptions WHERE id = ?", (subscription["id"],))
        else:
            print(f"Push failed ({status}): {exc}", file=sys.stderr, flush=True)
    except Exception as exc:  # never let a notification problem break the app
        print(f"Push failed: {exc}", file=sys.stderr, flush=True)


def push_ready():
    return push_enabled() or bool(app.config.get("PUSH_SENDER"))


def send_push(subscriptions, payload):
    if not push_ready():
        return
    for subscription in subscriptions:
        sub = dict(subscription)
        if app.config.get("PUSH_SYNC"):
            deliver_push(sub, payload)
        else:
            _push_executor.submit(deliver_push, sub, payload)


def on_duty_subscriptions(group_name):
    """Dispatcher devices currently covering this queue (all on-duty ones if unassigned)."""
    group = query_one("SELECT id FROM dispatcher_groups WHERE name = ?", (group_name,)) if group_name else None
    rows = query_all(
        """
        SELECT s.*
        FROM push_subscriptions s
        JOIN users u ON u.id = s.user_id
        WHERE u.active = 1 AND u.role IN ('dispatch', 'admin') AND s.duty_started_at IS NOT NULL
        """
    )
    matches = []
    for row in rows:
        if desk_expired(row["duty_started_at"]):
            continue
        try:
            group_ids = {int(x) for x in json.loads(row["duty_group_ids"] or "[]")}
        except (ValueError, TypeError):
            group_ids = set()
        if group is None or group["id"] in group_ids:
            matches.append(row)
    return matches


def request_alert_text(item):
    """Title and body of the notification for a new driver request (phone and PC)."""
    title = f"{item['request_type_label']} - Truck {item['truck_number']}"
    body = f"{item['driver_name']} - {item['depot_name']}"
    if item["supply_number"]:
        body += f" - Supply {item['supply_number']}"
    if item["note"]:
        body += f"\n{item['note']}"
    return title, body


def notify_dispatchers_of_request(request_id):
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        return
    title, body = request_alert_text(item)
    send_push(
        on_duty_subscriptions(item["dispatcher_group_name"]),
        {"title": title, "body": body, "url": board_alert_url(item["dispatcher_group_name"]), "tag": f"request-{request_id}"},
    )


def notify_driver_of_reply(request_id, message):
    item = query_one(
        "SELECT driver_user_id, request_type_label FROM driver_requests WHERE id = ?", (request_id,)
    )
    if not item or not item["driver_user_id"]:
        return
    subscriptions = query_all(
        "SELECT * FROM push_subscriptions WHERE user_id = ?", (item["driver_user_id"],)
    )
    send_push(
        subscriptions,
        {
            "title": f"Dispatch: {item['request_type_label']}",
            "body": message,
            "url": url_for("driver_home"),
            "tag": f"reply-{request_id}",
        },
    )


def save_push_subscription(user_id, data, device_kind):
    endpoint = (data or {}).get("endpoint", "")
    keys = (data or {}).get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        return None
    device_kind = "pc" if device_kind == "pc" else "phone"
    existing = query_one("SELECT id, user_id FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    if existing:
        if existing["user_id"] != user_id:
            # Same phone, different person logged in: start fresh with no regions.
            execute(
                "UPDATE push_subscriptions SET user_id = ?, p256dh = ?, auth = ?, device_kind = ?, "
                "duty_group_ids = NULL, duty_started_at = NULL WHERE id = ?",
                (user_id, keys["p256dh"], keys["auth"], device_kind, existing["id"]),
            )
        else:
            execute(
                "UPDATE push_subscriptions SET p256dh = ?, auth = ?, device_kind = ? WHERE id = ?",
                (keys["p256dh"], keys["auth"], device_kind, existing["id"]),
            )
    else:
        execute(
            "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, device_kind, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, endpoint, keys["p256dh"], keys["auth"], device_kind, now_iso()),
        )
    session["push_endpoint"] = endpoint
    return endpoint


def set_subscription_duty(user_id, endpoint, group_ids):
    """group_ids=None switches this device off duty."""
    if not endpoint:
        return
    if group_ids is None:
        execute(
            "UPDATE push_subscriptions SET duty_group_ids = NULL, duty_started_at = NULL "
            "WHERE endpoint = ? AND user_id = ?",
            (endpoint, user_id),
        )
    else:
        execute(
            "UPDATE push_subscriptions SET duty_group_ids = ?, duty_started_at = ? "
            "WHERE endpoint = ? AND user_id = ?",
            (json.dumps(sorted(group_ids)), now_iso(), endpoint, user_id),
        )


def valid_group_ids(raw_ids):
    ids = {int(x) for x in raw_ids if str(x).isdigit()}
    if not ids:
        return []
    active = {row["id"] for row in query_all("SELECT id FROM dispatcher_groups WHERE active = 1")}
    return sorted(ids & active)


@app.route("/push/subscribe", methods=["POST"])
@login_required
def push_subscribe():
    data = request.get_json(silent=True) or {}
    endpoint = save_push_subscription(current_user()["id"], data.get("subscription"), data.get("device_kind"))
    if not endpoint:
        return jsonify(ok=False, error="Invalid subscription"), 400
    return jsonify(ok=True)


@app.route("/push/unsubscribe", methods=["POST"])
@login_required
def push_unsubscribe():
    endpoint = (request.get_json(silent=True) or {}).get("endpoint", "")
    execute(
        "DELETE FROM push_subscriptions WHERE endpoint = ? AND user_id = ?",
        (endpoint, current_user()["id"]),
    )
    return jsonify(ok=True)


@app.route("/push/status", methods=["POST"])
@login_required
def push_status():
    endpoint = (request.get_json(silent=True) or {}).get("endpoint", "")
    row = query_one(
        "SELECT duty_group_ids, duty_started_at FROM push_subscriptions WHERE endpoint = ? AND user_id = ?",
        (endpoint, current_user()["id"]),
    )
    if not row:
        return jsonify(ok=True, subscribed=False, on_duty=False)
    on_duty = bool(row["duty_started_at"]) and not desk_expired(row["duty_started_at"])
    names = []
    if on_duty:
        ids = json.loads(row["duty_group_ids"] or "[]")
        names = [g["name"] for g in group_options() if g["id"] in ids]
    return jsonify(
        ok=True,
        subscribed=True,
        on_duty=on_duty,
        groups=names,
        until=desk_expires_at(row["duty_started_at"]) if on_duty else "",
    )


@app.route("/push/duty", methods=["POST"])
@roles_required("dispatch", "admin")
def push_duty():
    """PC notifications switch: on for chosen regions, or off."""
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint", "")
    if data.get("off"):
        set_subscription_duty(current_user()["id"], endpoint, None)
        return jsonify(ok=True)
    group_ids = valid_group_ids(data.get("group_ids") or [])
    if not group_ids:
        return jsonify(ok=False, error="Choose at least one region."), 400
    set_subscription_duty(current_user()["id"], endpoint, group_ids)
    return jsonify(ok=True)


def request_receipt_mode(request_id):
    row = query_one(
        """
        SELECT rt.form_schema
        FROM driver_requests r
        LEFT JOIN request_types rt ON rt.id = r.request_type_id
        WHERE r.id = ?
        """,
        (request_id,),
    )
    if not row:
        return None
    return receipt_mode_for_schema(parse_form_schema(row["form_schema"]))


@app.route("/dispatch/request/<int:request_id>/reset", methods=["POST"])
@roles_required("dispatch", "admin")
def reset_request(request_id):
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    execute(
        """
        UPDATE driver_requests
        SET status = 'new', acknowledged_at = NULL, completed_at = NULL
        WHERE id = ?
        """,
        (request_id,),
        log=[audit_entry("action", "Put back to New", item["request_type_label"], item)] if item["status"] != "new" else None,
    )
    return redirect(request.referrer or url_for("dispatch_dashboard"))


@app.route("/dispatch/request/<int:request_id>/restore-acknowledged", methods=["POST"])
@roles_required("dispatch", "admin")
def restore_acknowledged(request_id):
    """Done -> back to Acknowledged (no message to the driver)."""
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    if item["status"] == "done":
        execute(
            """
            UPDATE driver_requests
            SET status = 'acknowledged', acknowledged_at = COALESCE(acknowledged_at, ?), completed_at = NULL
            WHERE id = ?
            """,
            (now_iso(), request_id),
            log=[audit_entry("action", "Back to Acknowledged", item["request_type_label"], item)],
        )
    return redirect(request.referrer or url_for("dispatch_dashboard"))


@app.route("/dispatch/request/<int:request_id>/acknowledge", methods=["POST"])
@roles_required("dispatch", "admin")
def acknowledge_request(request_id):
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    receipt_mode = request_receipt_mode(request_id)
    if receipt_mode in {None, "none"}:
        flash("This request type does not send a driver acknowledgement.")
        return redirect(request.referrer or url_for("dispatch_dashboard"))
    reply = request.form.get("comment", "Dispatch has acknowledged this request.").strip()
    if item["status"] == "new":
        execute(
            """
            UPDATE driver_requests
            SET status = 'acknowledged', acknowledged_at = ?
            WHERE id = ?
            """,
            (now_iso(), request_id),
            # With a reply, the reply's own line below says it was acknowledged.
            log=None if reply else [audit_entry("action", "Acknowledged, no reply sent", item["request_type_label"], item)],
        )
    add_request_comment(
        request_id,
        reply,
        log=[audit_entry("out", f"Reply to {item['request_type_label']} (acknowledged)", reply, item)],
    )
    return redirect(request.referrer or url_for("dispatch_dashboard"))


@app.route("/dispatch/request/<int:request_id>/complete", methods=["POST"])
@roles_required("dispatch", "admin")
def complete_request(request_id):
    item = query_one("SELECT * FROM driver_requests WHERE id = ?", (request_id,))
    if not item:
        abort(404)
    receipt_mode = request_receipt_mode(request_id)
    reply = ""
    if receipt_mode == "ack_done":
        reply = request.form.get("comment", "Dispatch has completed this request.").strip()
    execute(
        """
        UPDATE driver_requests
        SET status = 'done',
            acknowledged_at = COALESCE(acknowledged_at, ?),
            completed_at = ?
        WHERE id = ?
        """,
        (now_iso(), now_iso(), request_id),
        # With a reply, the reply's own line below says it was marked Done.
        log=None if reply else [audit_entry("action", "Marked Done, no reply sent", item["request_type_label"], item)],
    )
    if reply:
        add_request_comment(
            request_id,
            reply,
            log=[audit_entry("out", f"Reply to {item['request_type_label']} (done)", reply, item)],
        )
    return redirect(request.referrer or url_for("dispatch_dashboard"))


DRIVER_MESSAGE_MAX_LENGTH = 500

# --- Who's around -------------------------------------------------------------
# The dispatch board and the driver screen already check in every few seconds.
# Those check-ins are noted (at most every 30-60 seconds, to spare the database)
# so each side can see whether the other is there.
DISPATCH_ONLINE_MINUTES = 2
DRIVER_ONLINE_MINUTES = 3
# Kept in memory, not the database, so check-ins never wake the database.
# After a restart it fills again within seconds as boards and phones check in.
DISPATCH_PRESENCE = {}  # (user_id, source) -> (set of region ids, time.time())
DRIVER_SEEN = {}  # user_id -> {"at": time.time(), "truck": ..., "depot": ..., "started": when their shift began}

# Which shift is on now, so notices don't buzz people who are at home asleep.
DAY_SHIFT_START = 5  # o'clock, portal time; the night shift is the rest
NIGHT_SHIFT_START = 17
EARLY_START_HOURS = 2  # starting this much before the shift still counts as that shift


def record_dispatch_presence(user_id, source, group_ids):
    """A dispatcher's board (or PC notifications) is open, covering these regions (none = all)."""
    DISPATCH_PRESENCE[(user_id, source)] = ({str(g) for g in group_ids if str(g).isdigit()}, time.time())


def record_driver_seen(user_id):
    profile = session.get("shift_profile") or {}
    DRIVER_SEEN[user_id] = {
        "at": time.time(),
        "truck": profile.get("truck_number") or "",
        "depot": profile.get("depot_name") or "",
        "started": shift_started_at(profile),
    }


def local_now():
    return datetime.now(portal_timezone())


def current_shift():
    """The shift that's on now: its name, when it began, and that hour in words."""
    now = local_now()
    hour = DAY_SHIFT_START if DAY_SHIFT_START <= now.hour < NIGHT_SHIFT_START else NIGHT_SHIFT_START
    start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if start > now:  # after midnight, the night shift began yesterday
        start -= timedelta(days=1)
    return {
        "name": "day" if hour == DAY_SHIFT_START else "night",
        "start": start,
        "from": f"{(hour - 1) % 12 + 1}{'am' if hour < 12 else 'pm'}",
    }


def drivers_on_shift(shift):
    """Drivers who started work this shift. Someone finishing the last one doesn't count,
    even if they're still using the app."""
    earliest = shift["start"] - timedelta(hours=EARLY_START_HOURS)
    started = {i: parse_iso(seen.get("started")) for i, seen in list(DRIVER_SEEN.items())}
    on = {i for i, at in started.items() if at and at >= earliest}
    # The list above is only in memory. After the app restarts, phones that are closed are
    # missing from it, so also count drivers whose first request lately was this shift.
    lately = utc_iso(local_now() - timedelta(hours=app.config["SHIFT_HOURS"]))
    for row in query_all(
        """
        SELECT driver_user_id, MIN(created_at) AS first_at
        FROM driver_requests
        WHERE driver_user_id IS NOT NULL AND created_at >= ?
        GROUP BY driver_user_id
        """,
        (lately,),
    ):
        if not started.get(row["driver_user_id"]) and parse_iso(row["first_at"]) >= shift["start"]:
            on.add(row["driver_user_id"])
    return on


def driver_last_seen(user_id):
    return (DRIVER_SEEN.get(user_id) or {}).get("at", 0)


def drivers_on_now_count(user=None):
    cutoff = time.time() - DRIVER_ONLINE_MINUTES * 60
    on = {i for i, seen in list(DRIVER_SEEN.items()) if seen.get("at", 0) >= cutoff}
    if not on:
        return 0
    if user is not None and message_depot_scope(user) is not None:
        on &= {d["id"] for d in message_driver_options(user)}
    return len(on)


def time_ago(seconds):
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    return f"{hours}h ago" if hours < 24 else f"{hours // 24}d ago"


DRIVER_GROUPS = [
    ("app", "On the app now", "Sees a message straight away."),
    ("push", "Will get a notification", "App closed, but their phone will ping."),
    ("off", "Not reachable in the app", "Won't see it until they open the app. Phone them if it matters now."),
]


def drivers_running_in(group_ids):
    """Drivers whose current shift is from a depot in these regions, wherever their home depot is."""
    depots = {depot["name"] for depot in depot_options(active_only=False) if depot["group_id"] in group_ids}
    cutoff = time.time() - app.config["SHIFT_HOURS"] * 3600
    return {i for i, seen in list(DRIVER_SEEN.items()) if seen.get("at", 0) >= cutoff and seen.get("depot") in depots}


def driver_roster(user, group_ids=None, always=None):
    """Drivers this person can message, grouped by how reachable they are right now.

    group_ids: only drivers based in, or running from, these regions (none = everyone).
    always: a driver to include whatever their region (the one already picked).
    """
    drivers = message_driver_options(user)
    if group_ids:
        running = drivers_running_in(group_ids)
        drivers = [d for d in drivers if d["region_id"] in group_ids or d["id"] in running or d["id"] == always]
    drivers = with_reach(drivers)
    now = time.time()
    for driver in drivers:
        seen = DRIVER_SEEN.get(driver["id"]) or {}
        driver["truck"] = seen.get("truck", "") if driver["reach"] == "app" else ""
        driver["where"] = (seen.get("depot") if driver["reach"] == "app" else "") or driver["depot_name"] or ""
        driver["last_on"] = time_ago(now - seen["at"]) if seen.get("at") else ""
        bits = []
        if driver["truck"]:
            bits.append(f"Truck {driver['truck']}")
        if driver["reach"] != "app" and driver["last_on"]:
            bits.append(f"Last on {driver['last_on']}")
        driver["detail"] = " · ".join(bits)
    groups = []
    for key, title, hint in DRIVER_GROUPS:
        members = sorted((d for d in drivers if d["reach"] == key), key=lambda d: d["display_name"].lower())
        groups.append({"key": key, "title": title, "hint": hint, "drivers": members})
    return groups


def dispatch_online_for_depot(depot_id):
    """Is someone on Dispatch for this depot's region right now?

    Yes if a dispatcher has the board (or PC notifications) open showing that region
    (or all regions), or a phone dispatcher is on duty for it.
    """
    row = query_one(
        """
        SELECT d.dispatcher_group_id AS group_id, g.name AS group_name
        FROM depots d LEFT JOIN dispatcher_groups g ON g.id = d.dispatcher_group_id
        WHERE d.id = ?
        """,
        (depot_id,),
    ) if depot_id else None
    group_id = row["group_id"] if row else None
    cutoff = time.time() - DISPATCH_ONLINE_MINUTES * 60
    for ids, seen in list(DISPATCH_PRESENCE.values()):
        if seen >= cutoff and (not ids or group_id is None or str(group_id) in ids):
            return True
    return bool(on_duty_subscriptions(row["group_name"] if row else None))


DRIVER_REACH_LABELS = {
    "app": "App open now",
    "push": "App closed, but gets notifications",
    "off": "Not in the app and no notifications - phone them",
}


def driver_reach(driver_ids):
    """For each driver: 'app' (app open), 'push' (can get a notification) or 'off'."""
    ids = sorted({int(i) for i in driver_ids if i})
    if not ids:
        return {}
    cutoff = time.time() - DRIVER_ONLINE_MINUTES * 60
    reach = {i: "off" for i in ids}
    for row in query_all("SELECT DISTINCT user_id FROM push_subscriptions"):
        if row["user_id"] in reach:
            reach[row["user_id"]] = "push"
    for i in ids:
        if driver_last_seen(i) >= cutoff:
            reach[i] = "app"
    return reach


def message_depot_scope(user):
    """Depot users can only message drivers based at their own depots (None = no limit)."""
    if user["role"] == "depot":
        return permitted_depot_ids(user)
    return None


def message_driver_options(user):
    """Active drivers this person can send a message to."""
    scope = message_depot_scope(user)
    if scope is not None and not scope:
        return []
    where = ""
    params = []
    if scope is not None:
        where = f" AND u.home_depot_id IN ({','.join('?' for _ in scope)})"
        params = list(scope)
    return rows_to_dicts(query_all(
        f"""
        SELECT u.id, u.display_name, u.driver_number, d.name AS depot_name, d.dispatcher_group_id AS region_id
        FROM users u
        LEFT JOIN depots d ON d.id = u.home_depot_id
        WHERE COALESCE(u.access_role, u.role) = 'driver' AND u.active = 1{where}
        ORDER BY u.display_name, u.driver_number
        """,
        params,
    ))


def with_reach(drivers):
    reach = driver_reach(driver["id"] for driver in drivers)
    for driver in drivers:
        driver["reach"] = reach.get(driver["id"], "off")
    return drivers


def driver_past_messages(user_id):
    """Messages the driver has already tapped Got it on, from the last 24 hours."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    items = rows_to_dicts(query_all(
        """
        SELECT id, sender_name, sender_role, body, created_at, acknowledged_at
        FROM driver_messages
        WHERE driver_user_id = ? AND acknowledged_at IS NOT NULL
        ORDER BY id DESC
        LIMIT 100
        """,
        (user_id,),
    ))
    # The 24-hour cut is made here, not in the query, so the same query repeats
    # and can be answered from memory.
    items = [item for item in items if (item["created_at"] or "") >= cutoff]
    for item in items:
        item["when"] = format_local_datetime(item["created_at"])
        item["seen"] = format_local_datetime(item["acknowledged_at"])[-5:]
    return items


def driver_open_messages(user_id):
    """Messages from Dispatch the driver hasn't tapped "Got it" on yet."""
    items = rows_to_dicts(query_all(
        """
        SELECT id, sender_name, sender_role, body, created_at
        FROM driver_messages
        WHERE driver_user_id = ? AND acknowledged_at IS NULL
        ORDER BY id DESC
        """,
        (user_id,),
    ))
    for item in items:
        item["when"] = format_local_datetime(item["created_at"])
        item["age"] = format_age(item["created_at"])
    return items


def message_heading(sender_role):
    return "Message from your depot" if sender_role == "depot" else "Message from Dispatch"


def notify_driver_of_message(driver_user_id, message_id, body, sender_role=None):
    subscriptions = query_all("SELECT * FROM push_subscriptions WHERE user_id = ?", (driver_user_id,))
    send_push(
        subscriptions,
        {
            "title": message_heading(sender_role),
            "body": body,
            "url": url_for("driver_home"),
            "tag": f"message-{message_id}",
        },
    )


@app.route("/dispatch/messages", methods=["GET", "POST"])
@roles_required("dispatch", "admin", "depot")
def dispatch_messages():
    user = current_user()
    scope = message_depot_scope(user)
    if request.method == "POST":
        return_to = safe_return_path(request.form.get("return_to")) or url_for("dispatch_messages")
        body = request.form.get("body", "").strip()
        driver = query_one(
            """
            SELECT u.id, u.display_name, u.home_depot_id, d.name AS depot_name
            FROM users u LEFT JOIN depots d ON d.id = u.home_depot_id
            WHERE u.id = ? AND COALESCE(u.access_role, u.role) = 'driver' AND u.active = 1
            """,
            (request.form.get("driver_user_id") or 0,),
        )
        if driver and scope is not None and driver["home_depot_id"] not in scope:
            driver = None
        request_id = request.form.get("request_id") or None
        if request_id and not query_one("SELECT id FROM driver_requests WHERE id = ?", (request_id,)):
            request_id = None
        if not driver:
            flash("Choose a driver to send the message to.")
        elif not body:
            flash("Type a message first.")
        elif len(body) > DRIVER_MESSAGE_MAX_LENGTH:
            flash(f"Please keep messages under {DRIVER_MESSAGE_MAX_LENGTH} characters.")
        else:
            message_id = execute(
                """
                INSERT INTO driver_messages (driver_user_id, sender_user_id, sender_name, sender_role, body, request_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (driver["id"], user["id"], user["display_name"], user["role"], body, request_id, now_iso()),
                log=[audit_entry(
                    "out",
                    "Message",
                    body,
                    {"driver_name": driver["display_name"], "depot_name": driver["depot_name"], "id": request_id},
                )],
            )
            notify_driver_of_message(driver["id"], message_id, body, user["role"])
            flash(f"Message sent to {driver['display_name']}. It stays on their screen until they tap Got it.")
        return redirect(return_to)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    where = ""
    params = [cutoff]
    if scope is not None:
        # Depot users see messages to their own depots' drivers, from anyone.
        where = f" AND u.home_depot_id IN ({','.join('?' for _ in scope) or 'NULL'})"
        params += list(scope)
        regions = None
    else:
        regions = region_scope(user, "dispatch_messages")
        if regions["ids"]:
            running = sorted(drivers_running_in(regions["ids"]))
            where = (
                f" AND (d.dispatcher_group_id IN ({','.join('?' for _ in regions['ids'])})"
                f" OR u.id IN ({','.join('?' for _ in running) or 'NULL'}))"
            )
            params += regions["ids"] + running
    sent = rows_to_dicts(query_all(
        f"""
        SELECT m.*, u.display_name AS driver_name, u.driver_number
        FROM driver_messages m
        LEFT JOIN users u ON u.id = m.driver_user_id
        LEFT JOIN depots d ON d.id = u.home_depot_id
        WHERE m.created_at >= ?{where}
        ORDER BY m.id DESC
        LIMIT 200
        """,
        params,
    ))
    for item in sent:
        item["when"] = format_local_datetime(item["created_at"])
        item["seen"] = format_local_datetime(item["acknowledged_at"]) if item["acknowledged_at"] else ""
    body = """
    <section class="hero">
      <div>
        <h1>Messages to drivers</h1>
        <p>A message stays at the top of the driver's screen until they tap <strong>Got it</strong>. Their phone also gets a notification if they've turned notifications on.</p>
      </div>
      {% if user.role == 'depot' %}<a class="btn ghost" href="{{ url_for('depot_access_dashboard') }}">Back to depot people</a>{% else %}<a class="btn ghost" href="{{ regions.back_url }}">Back to board</a>{% endif %}
    </section>
    {% if regions %}{% include "region_switch" %}{% endif %}
    <div class="grid two">
      <section class="panel">
        <div class="item-head"><h2 style="margin:0">New message</h2><a class="btn ghost compact" href="{{ url_for('dispatch_drivers') }}">Who's on now</a></div>
        <form method="post">
          {% if regions %}<input type="hidden" name="return_to" value="{{ regions.here_url }}">{% endif %}
          {% include "driver_picker" %}
          <div class="field">
            <label for="message-body">Message</label>
            <textarea id="message-body" name="body" rows="4" maxlength="{{ max_length }}" required placeholder="For example: Please call the depot when you're stopped."></textarea>
          </div>
          <p id="pick-warning" class="pick-warning" hidden></p>
          <button class="btn full" type="submit">Send to driver</button>
        </form>
      </section>
      <section class="panel">
        <h2>Sent in the last 7 days</h2>
        <div class="list">
          {% for item in sent %}
            <article class="item">
              <div class="item-head">
                <strong>{{ item.driver_name or 'Removed driver' }}</strong>
                {% if item.seen %}<span class="status-badge active">Got it {{ item.seen[-5:] }}</span>{% else %}<span class="status-badge pending">Not seen yet</span>{% endif %}
              </div>
              <p style="margin:6px 0;white-space:pre-wrap;">{{ item.body }}</p>
              <div class="meta">From {{ item.sender_name }} · {{ item.when }}{% if item.request_id %} · About request #{{ item.request_id }}{% endif %}</div>
            </article>
          {% else %}
            <div class="item"><p>{% if regions and regions.ids %}No messages to these drivers yet.{% else %}No messages sent yet.{% endif %}</p></div>
          {% endfor %}
        </div>
      </section>
    </div>
    """
    try:
        chosen = int(request.args.get("driver", 0))
    except ValueError:
        chosen = 0
    return render_page(
        "Driver messages",
        body,
        groups=driver_roster(user, regions["ids"] if regions else None, always=chosen),
        regions=regions,
        user=user,
        sent=sent,
        chosen=chosen,
        max_length=DRIVER_MESSAGE_MAX_LENGTH,
    )


def notice_log(direction, event, notice):
    """Audit log lines for a notice: one for each region it's for, so it shows on each region's log."""
    regions = {group["id"]: group["name"] for group in group_options(active_only=False)}
    depots = {depot["id"]: depot for depot in depot_options(active_only=False)}
    lines = []
    for region_id in [None] if notice["everyone"] or not notice["in_regions"] else notice["in_regions"]:
        where = notice_where(notice, regions, depots, region_id)
        about = {"dispatcher_group_name": regions.get(region_id)}
        if direction == "out":
            about["driver_name"] = "every driver" if notice["everyone"] else f"drivers: {where}"
        else:
            event = f"Took down a notice ({where})"
        lines.append(audit_entry(direction, event, notice["text"], about))
    return lines


@app.route("/dispatch/notices", methods=["GET", "POST"])
@roles_required("dispatch", "admin")
def dispatch_notices():
    """Messages at the top of drivers' screens, for whole regions or single depots."""
    user = current_user()
    notices = driver_notices()
    editing = next((n for n in notices if n["id"] == request.values.get("edit")), None)
    regions = region_scope(user, "dispatch_notices", edit=editing["id"] if editing else None)
    form = editing or {"text": "", "everyone": False, "regions": [], "depots": []}
    max_length = max(DRIVER_NOTICE_MAX_LENGTH, len(form["text"]))  # a carried-over one may be longer
    problem = ""
    if request.method == "POST":
        everyone = bool(request.form.get("everyone"))
        region_ids = [] if everyone else valid_group_ids(request.form.getlist("region"))
        depot_ids = [] if everyone else [
            depot["id"] for depot in depot_options()
            if str(depot["id"]) in request.form.getlist("depot") and depot["group_id"] not in region_ids
        ]
        form = {
            "text": request.form.get("text", "").replace("\r\n", "\n").strip(),
            "everyone": everyone, "regions": region_ids, "depots": depot_ids,
        }
        if not form["text"]:
            problem = "Type the notice first."
        elif len(form["text"]) > max_length:
            problem = f"Please keep notices under {max_length} characters."
        elif not (everyone or region_ids or depot_ids):
            problem = "Choose who sees it."
        else:
            notice_id = editing["id"] if editing else os.urandom(6).hex()
            notice = describe_notices([{**form, "id": notice_id, "on": True, "by": user["display_name"], "at": now_iso()}])[0]
            others = [n for n in notices if n["id"] != notice_id]
            save_driver_notices([notice, *others], log=notice_log("out", "Notice", notice))
            told = notify_drivers_of_notice(notice, notify_choice("none"))
            flash(f"Showing to: {notice['where']}. It stays up until you take it down.{told}")
            return redirect(region_scope(user, "dispatch_notices")["here_url"])
    # The regions on the board, plus any others the notice being changed is already for.
    shown = [
        {**group, "depots": [depot for depot in depot_options() if depot["group_id"] == group["id"]]}
        for group in rows_to_dicts(group_options())
        if regions["all"] or group["id"] in regions["ids"] or (editing and group["id"] in editing["in_regions"])
    ]
    for group in shown:
        group["open"] = len(shown) <= 2 or any(depot["id"] in form["depots"] for depot in group["depots"])
    here = notices_on_board(notices, regions["ids"])
    for notice in here:
        notice["when"] = format_local_datetime(notice["at"])
    body = """
    <section class="hero">
      <div>
        <h1>Driver notices</h1>
        <p>A notice sits at the top of the driver's screen until you take it down. To reach just one driver, <a href="{{ url_for('dispatch_messages') }}">send a message</a> instead.</p>
      </div>
      <a class="btn ghost" href="{{ regions.back_url }}">Back to board</a>
    </section>
    {% include "region_switch" %}
    {% macro notice_card(notice) %}
      <article class="item notice-card">
        <p class="notice-words">{{ notice.text }}</p>
        <div class="notice-for">{{ notice.where }}</div>
        <div class="meta">{% if notice.by %}{{ notice.by }} · {{ notice.when }}{% else %}Set in Admin{% endif %}</div>
        <div class="notice-actions">
          {% if notice.on %}
            <form method="post" action="{{ url_for('dispatch_notice_action', notice_id=notice.id, action='down') }}"><input type="hidden" name="return_to" value="{{ done_url }}"><button class="btn red compact" type="submit">Take down</button></form>
          {% else %}
            {% if push_on %}<details class="notice-again"><summary class="btn compact">Show again</summary>{% endif %}
            <form method="post" action="{{ url_for('dispatch_notice_action', notice_id=notice.id, action='up') }}"><input type="hidden" name="return_to" value="{{ done_url }}">
              {% if push_on %}
                <span class="small">Send a notification to:</span>
                <button class="btn compact" type="submit" name="notify" value="shift">{{ shift.name|title }} shift</button>
                <button class="btn ghost compact" type="submit" name="notify" value="everyone">Everyone</button>
                <button class="btn ghost compact" type="submit" name="notify" value="none">Nobody</button>
              {% else %}<button class="btn compact" type="submit">Show again</button>{% endif %}
            </form>
            {% if push_on %}</details>{% endif %}
          {% endif %}
          <a class="btn ghost compact" href="{{ url_for('dispatch_notices', edit=notice.id, group_id=request.args.getlist('group_id'), regions='all' if regions.label and regions.all else None) }}">Change</a>
          {% if not notice.on %}
            <form method="post" action="{{ url_for('dispatch_notice_action', notice_id=notice.id, action='delete') }}"><input type="hidden" name="return_to" value="{{ done_url }}"><button class="btn ghost compact" type="submit">Delete</button></form>
          {% endif %}
        </div>
      </article>
    {% endmacro %}
    <div class="grid two notices-page">
      <section class="panel">
        <h2>{{ 'Change notice' if editing else 'New notice' }}</h2>
        <form method="post" id="notice-form" action="{{ regions.here_url }}">
          {% if editing %}<input type="hidden" name="edit" value="{{ editing.id }}">{% endif %}
          <div class="field">
            <label for="notice-text">Notice</label>
            <textarea id="notice-text" name="text" rows="3" maxlength="{{ max_length }}" required placeholder="For example: Factory is full. Wait at the gate until you're called.">{{ form.text }}</textarea>
          </div>
          <div class="field">
            <label>Who sees it</label>
            {% if regions.all or form.everyone %}
              <label class="notice-all"><input type="checkbox" name="everyone" value="1" id="notice-everyone" data-label="Every driver" {% if form.everyone %}checked{% endif %}> Every driver, every region</label>
            {% endif %}
            <div class="notice-regions{{ ' many' if shown|length > 2 }}">
            {% for region in shown %}
              <div class="notice-region">
                <label class="notice-all"><input type="checkbox" name="region" value="{{ region.id }}" data-label="All of {{ region.name }}" {% if region.id in form.regions %}checked{% endif %}> All of {{ region.name }}</label>
                {% if region.depots %}
                  <details {% if region.open %}open{% endif %}>
                    <summary>Or pick depots ({{ region.depots|length }})</summary>
                    <div class="notice-depots">
                      {% for depot in region.depots %}<label class="chip"><input type="checkbox" name="depot" value="{{ depot.id }}" data-label="{{ depot.name }}" {% if depot.id in form.depots %}checked{% endif %}> {{ depot.name }}</label>{% endfor %}
                    </div>
                  </details>
                {% endif %}
              </div>
            {% endfor %}
            </div>
          </div>
          {% if push_on %}
            <div class="field notice-tell" role="radiogroup" aria-label="Send a notification to">
              <label>Send a notification to</label>
              <label class="switch-row"><input type="radio" name="notify" value="shift" {% if notify == 'shift' %}checked{% endif %}> <span><strong>{{ shift.name|title }} shift only</strong><small>Those drivers, if they started around {{ shift.from }} or later.</small></span></label>
              <label class="switch-row"><input type="radio" name="notify" value="everyone" {% if notify == 'everyone' %}checked{% endif %}> <span><strong>Everyone</strong><small>Those drivers, even if they're off shift.</small></span></label>
              <label class="switch-row"><input type="radio" name="notify" value="none" {% if notify == 'none' %}checked{% endif %}> <span><strong>Nobody</strong><small>Just show it in the app.</small></span></label>
            </div>
          {% endif %}
          <p class="notice-will" id="notice-will" role="status">{{ problem }}</p>
          <div class="notice-actions">
            <button class="btn" type="submit">{{ 'Save and show' if editing else 'Show to drivers' }}</button>
            {% if editing %}<a class="btn ghost" href="{{ done_url }}">Cancel</a>{% endif %}
          </div>
        </form>
      </section>
      <section class="panel">
        <h2>Showing now</h2>
        <div class="list">
          {% for notice in here if notice.on %}{{ notice_card(notice) }}{% else %}<div class="item"><p style="margin:0">No notices showing{{ ' for your board' if not regions.all else '' }}.</p></div>{% endfor %}
        </div>
        {% set down = here|rejectattr('on')|list %}
        {% if down %}
          <details class="notice-down">
            <summary>Taken down ({{ down|length }})</summary>
            <div class="list">{% for notice in down %}{{ notice_card(notice) }}{% endfor %}</div>
          </details>
        {% endif %}
      </section>
    </div>
    <script>
      (function () {
        const form = document.getElementById("notice-form");
        const will = document.getElementById("notice-will");
        const everyone = document.getElementById("notice-everyone");
        const areas = [...form.querySelectorAll(".notice-region")];
        // "All of a region" covers its depots, so they can't be ticked separately.
        function update() {
          const all = Boolean(everyone && everyone.checked);
          const names = all ? [everyone.dataset.label] : [];
          areas.forEach((area) => {
            const region = area.querySelector("input[name=region]");
            region.disabled = all;
            if (!all && region.checked) names.push(region.dataset.label);
            area.querySelectorAll("input[name=depot]").forEach((depot) => {
              depot.disabled = all || region.checked;
              if (!depot.disabled && depot.checked) names.push(depot.dataset.label);
            });
          });
          will.textContent = names.length ? "Will show to: " + names.join(", ") : "";
          will.classList.remove("problem");
          return names.length;
        }
        form.addEventListener("change", update);
        form.addEventListener("submit", (event) => {
          if (update()) return;
          event.preventDefault();
          will.textContent = "Choose who sees it.";
          will.classList.add("problem");
        });
        if (will.textContent) will.classList.add("problem"); else update();
      })();
    </script>
    """
    return render_page(
        "Driver notices",
        body,
        regions=regions,
        editing=editing,
        form=form,
        problem=problem,
        push_on=push_ready(),
        shift=current_shift(),
        # Changing a notice starts on "Nobody", so fixing a typo doesn't buzz every phone again.
        notify=notify_choice("none") if request.method == "POST" else ("none" if editing else "shift"),
        shown=shown,
        here=here,
        max_length=max_length,
        done_url=region_scope(user, "dispatch_notices")["here_url"],
    )


@app.route("/dispatch/notices/<notice_id>/<action>", methods=["POST"])
@roles_required("dispatch", "admin")
def dispatch_notice_action(notice_id, action):
    if action not in {"up", "down", "delete"}:
        abort(404)
    notices = driver_notices()
    notice = next((n for n in notices if n["id"] == notice_id), None)
    others = [n for n in notices if n["id"] != notice_id]
    if not notice:
        flash("That notice has already been deleted.")
    elif action == "delete" and not notice["on"]:
        save_driver_notices(others)
        flash("Notice deleted.")
    elif action == "down" and notice["on"]:
        save_driver_notices([{**notice, "on": False}, *others], log=notice_log("action", "", notice))
        flash("Notice taken down.")
    elif action == "up" and not notice["on"]:
        notice = {**notice, "on": True, "by": current_user()["display_name"], "at": now_iso()}
        save_driver_notices([notice, *others], log=notice_log("out", "Notice", notice))
        flash(f"Showing to: {notice['where']}. It stays up until you take it down.{notify_drivers_of_notice(notice, notify_choice('shift'))}")
    return redirect(safe_return_path(request.form.get("return_to")) or url_for("dispatch_notices"))


@app.route("/dispatch/drivers")
@roles_required("dispatch", "admin", "depot")
def dispatch_drivers():
    user = current_user()
    body = """
    <section class="hero">
      <div>
        <h1>Drivers</h1>
        <p>Who's on the app right now, and who'll get a message. Updates every 30 seconds.</p>
      </div>
      <div class="actions">
        <a class="btn" href="{{ url_for('dispatch_messages') }}">Message a driver</a>
        {% if user.role == 'depot' %}<a class="btn ghost" href="{{ url_for('depot_access_dashboard') }}">Back to depot people</a>{% else %}<a class="btn ghost" href="{{ url_for('dispatch_dashboard') }}">Back to board</a>{% endif %}
      </div>
    </section>
    <section class="panel">
      <input id="roster-search" type="search" placeholder="Search name, depot or truck" autocomplete="off" style="max-width:340px">
      {% for group in groups %}
        <details class="roster-group" data-group="{{ group.key }}">
          <summary><h2><span class="reach-dot {{ group.key }}"></span>{{ group.title }} <span class="muted">({{ group.drivers|length }})</span></h2></summary>
          <p class="muted roster-hint">{{ group.hint }}</p>
          {% if group.drivers %}
            <div class="table-wrap"><table class="roster">
              <thead><tr><th>Driver</th>{% if group.key == 'app' %}<th>Truck</th><th>Running from</th><th>Active</th>{% else %}<th>Home depot</th><th>Last on app</th>{% endif %}<th></th></tr></thead>
              <tbody>
              {% for driver in group.drivers %}
                <tr data-search="{{ (driver.display_name ~ ' ' ~ (driver.driver_number or '') ~ ' ' ~ driver.where ~ ' ' ~ (driver.depot_name or '') ~ ' ' ~ driver.truck)|lower }}">
                  <td><strong>{{ driver.display_name }}</strong></td>
                  {% if group.key == 'app' %}<td>{{ driver.truck or '-' }}</td><td>{{ driver.where or '-' }}</td><td>{{ driver.last_on }}</td>
                  {% else %}<td>{{ driver.depot_name or '-' }}</td><td>{{ driver.last_on or '-' }}</td>{% endif %}
                  <td style="text-align:right"><a class="btn ghost compact" href="{{ url_for('dispatch_messages', driver=driver.id) }}">Message</a></td>
                </tr>
              {% endfor %}
              </tbody>
            </table></div>
          {% else %}
            <p class="muted">Nobody right now.</p>
          {% endif %}
        </details>
      {% endfor %}
      <p id="roster-none" class="muted" hidden style="margin:14px 0 0">No drivers match.</p>
    </section>
    <script>
      (function () {
        const search = document.getElementById("roster-search");
        const groups = [...document.querySelectorAll(".roster-group")];
        // Lists start closed, but the page's own refresh keeps open the ones you opened.
        const OPEN_KEY = "drivers-open";
        const reopen = (sessionStorage.getItem(OPEN_KEY) || "").split(" ");
        sessionStorage.removeItem(OPEN_KEY);
        groups.forEach((g) => { if (reopen.includes(g.dataset.group)) g.open = true; });
        let openBefore = null;  // which lists were open before searching
        search.addEventListener("input", () => {
          const q = search.value.trim().toLowerCase();
          if (q && !openBefore) openBefore = groups.filter((g) => g.open);
          let shown = 0;
          groups.forEach((g) => {
            let matches = 0;
            g.querySelectorAll("tbody tr").forEach((tr) => { tr.hidden = Boolean(q) && !tr.dataset.search.includes(q); if (!tr.hidden) matches++; });
            g.hidden = Boolean(q) && !matches;
            if (q) g.open = matches > 0;
            shown += matches;
          });
          if (!q && openBefore) { groups.forEach((g) => { g.open = openBefore.includes(g); }); openBefore = null; }
          document.getElementById("roster-none").hidden = !q || shown > 0;
        });
        setInterval(() => {
          if (search.value || document.visibilityState !== "visible") return;
          sessionStorage.setItem(OPEN_KEY, groups.filter((g) => g.open).map((g) => g.dataset.group).join(" "));
          location.reload();
        }, 30000);
      })();
    </script>
    """
    return render_page("Drivers", body, groups=driver_roster(user), user=user)


@app.route("/driver/messages/<int:message_id>/ack", methods=["POST"])
@roles_required("driver")
def acknowledge_driver_message(message_id):
    user = current_user()
    message = query_one(
        "SELECT body, request_id FROM driver_messages WHERE id = ? AND driver_user_id = ? AND acknowledged_at IS NULL",
        (message_id, user["id"]),
    )
    if message:
        profile = session.get("shift_profile") or {"driver_name": user["display_name"]}
        execute(
            "UPDATE driver_messages SET acknowledged_at = ? WHERE id = ? AND driver_user_id = ? AND acknowledged_at IS NULL",
            (now_iso(), message_id, user["id"]),
            log=[audit_entry("action", "Tapped Got it", message["body"], {**profile, "id": message["request_id"]})],
        )
    if wants_json():
        return jsonify(ok=True)
    return redirect(url_for("driver_home"))


# --- Audit log ------------------------------------------------------------------
# A lasting record of messages in and out, and of who changed or deleted a request.
# The app only ever adds lines to it. The one thing that removes them is their age
# (30 days unless an admin changes it on the Audit log page).
AUDIT_DAYS_DEFAULT = 30
AUDIT_DAYS_MIN = 7
AUDIT_DAYS_MAX = 730
AUDIT_PAGE_SIZE = 100
AUDIT_SHOW = [("all", "All"), ("in", "Incoming"), ("out", "Outgoing"), ("action", "Actions")]
AUDIT_DAYS_SQL = "SELECT value FROM app_settings WHERE setting = 'audit_days'"
AUDIT_COLUMNS = [
    "created_at", "direction", "event", "actor_name", "actor_login", "actor_role",
    "driver_name", "truck_number", "depot_name", "region_name", "request_id", "body",
]
AUDIT_SEARCH_COLUMNS = ["actor_name", "actor_login", "driver_name", "truck_number", "depot_name", "region_name", "event", "body"]
NEW_ROW_ID = "new row"  # stands in for the id of the request being saved in the same step
_audit_cleared = {}  # which database had its old lines cleared, and on what day


def audit_entry(direction, event, body="", about=None):
    """One line for the log. direction: "in" (from a driver), "out" (to a driver) or "action".

    about: the request (or the driver's shift details) the line is about.
    """
    user = current_user()
    about = dict(about) if about else {}
    return {
        "created_at": now_iso(),
        "direction": direction,
        "event": event,
        "actor_name": user["display_name"],
        "actor_login": user["username"],
        "actor_role": user["role"],
        "driver_name": about.get("driver_name") or "",
        "truck_number": about.get("truck_number") or "",
        "depot_name": about.get("depot_name") or "",
        "region_name": about.get("dispatcher_group_name") or "",
        "request_id": about.get("id"),
        "body": (body or "").strip(),
    }


def request_log_text(details, supply_number, note):
    """Everything the driver put in a request, as one piece of text."""
    parts = [details_summary(details), f"Supply {supply_number}" if supply_number else "", note]
    return "\n".join(part.strip() for part in parts if part and part.strip())


def deleted_request_entry(row):
    item = enrich_request_item(row)
    sent = request_log_text(item["details"], item["supply_number"], item["note"])
    return audit_entry(
        "action",
        "Deleted a request",
        f"{item['request_type_label']}, sent {item['created_at']}" + (f"\n{sent}" if sent else ""),
        row,
    )


def write_audit_entries(db, entries, new_row_id=None):
    """Add lines using a connection that's already open; the caller saves (commits) them."""
    for entry in entries:
        values = [new_row_id if entry[name] == NEW_ROW_ID else entry[name] for name in AUDIT_COLUMNS]
        db.execute(
            f"INSERT INTO audit_log ({', '.join(AUDIT_COLUMNS)}) VALUES ({', '.join('?' for _ in AUDIT_COLUMNS)})",
            values,
        )
    # Old lines are cleared once a day, along with a line that's being written anyway,
    # so clearing never wakes the database by itself.
    today = audit_cutoff(0)
    if _audit_cleared.get(database_identity()) != today:
        clear_old_audit_entries(db, clean_audit_days(db.execute(AUDIT_DAYS_SQL).fetchone()))
        _audit_cleared[database_identity()] = today


def clean_audit_days(row):
    try:
        days = int(row["value"])
    except (TypeError, ValueError):
        days = AUDIT_DAYS_DEFAULT
    return min(max(days, AUDIT_DAYS_MIN), AUDIT_DAYS_MAX)


def audit_days():
    return clean_audit_days(query_one(AUDIT_DAYS_SQL))


def utc_iso(value):
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def audit_cutoff(days):
    """Lines from before this are too old. It only moves once a day, so opening the
    log again asks the same question and can be answered from memory."""
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return utc_iso(today - timedelta(days=days))


def clear_old_audit_entries(db, days):
    db.execute("DELETE FROM audit_log WHERE created_at < ?", (audit_cutoff(days),))


def audit_day_range(day):
    """A day picked on the page (portal time) as two stored times, or None."""
    try:
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=portal_timezone())
        return utc_iso(start), utc_iso(start + timedelta(days=1))
    except (ValueError, OverflowError):
        return None


def audit_region_filter(group_ids):
    """SQL for lines about these regions. Lines keep the region's name from the time, so if
    that region has since been renamed or deleted, the depot decides. Lines about no
    region or depot at all always show."""
    regions = group_options(active_only=False)
    names = [region["name"] for region in regions if region["id"] in group_ids]
    current = [region["name"] for region in regions]
    depots = [depot["name"] for depot in depot_options(active_only=False) if depot["group_id"] in group_ids]

    def marks(values):
        return ",".join("?" for _ in values) or "NULL"

    sql = (
        f"(region_name IN ({marks(names)}) OR (region_name NOT IN ({marks(current)})"
        f" AND (depot_name = '' OR depot_name IN ({marks(depots)}))))"
    )
    return sql, names + current + depots


def audit_rows(days, show="all", search="", day="", before=0, group_ids=None):
    """One page of the log, newest first, plus one extra line if there are more."""
    where = ["created_at >= ?"]
    params = [audit_cutoff(days)]
    if group_ids:
        sql, values = audit_region_filter(group_ids)
        where.append(sql)
        params += values
    if show != "all":
        where.append("direction = ?")
        params.append(show)
    if search:
        pattern = "%" + re.sub(r"([!%_])", r"!\1", search) + "%"
        matches = [f"{column} LIKE ? ESCAPE '!'" for column in AUDIT_SEARCH_COLUMNS]
        params += [pattern] * len(matches)
        number = search.lstrip("#")
        if re.fullmatch(r"[0-9]{1,9}", number):
            matches.append("request_id = ?")
            params.append(int(number))
        where.append("(" + " OR ".join(matches) + ")")
    day_range = audit_day_range(day)
    if day_range:
        where.append("created_at >= ? AND created_at < ?")
        params += day_range
    if before:
        where.append("id < ?")
        params.append(before)
    return rows_to_dicts(query_all(
        f"SELECT * FROM audit_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT {AUDIT_PAGE_SIZE + 1}",
        params,
    ))


def audit_day_label(value):
    day = value.date()
    today = datetime.now(portal_timezone()).date()
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return f"{value:%A} {day.day} {value:%B %Y}"


@app.route("/audit-log")
@roles_required("dispatch", "admin")
def audit_log():
    show = request.args.get("show", "all")
    if show not in dict(AUDIT_SHOW):
        show = "all"
    search = request.args.get("q", "").replace("\x00", "").strip()[:80]
    day = request.args.get("day", "").strip()
    if not audit_day_range(day):
        day = ""
    before = request.args.get("before", "")
    before = int(before) if re.fullmatch(r"[0-9]{1,9}", before) else 0
    days = audit_days()
    regions = region_scope(current_user(), "audit_log", show=show, q=search, day=day)
    rows = audit_rows(days, show, search, day, before, regions["ids"])
    older = rows[AUDIT_PAGE_SIZE - 1]["id"] if len(rows) > AUDIT_PAGE_SIZE else None
    by_day = []
    for row in rows[:AUDIT_PAGE_SIZE]:
        when = parse_iso(row["created_at"]).astimezone(portal_timezone())
        row["time"] = f"{when:%H:%M}"
        by_driver = row["actor_role"] == "driver"
        # Drivers type their own name for each shift, so show the account too if it differs.
        row["who"] = (row["driver_name"] if by_driver else "") or row["actor_name"]
        row["account"] = row["actor_name"] if row["who"] != row["actor_name"] else ""
        row["about_driver"] = "" if by_driver or row["direction"] == "out" else row["driver_name"]
        label = audit_day_label(when)
        if not by_day or by_day[-1]["label"] != label:
            by_day.append({"label": label, "rows": []})
        by_day[-1]["rows"].append(row)
    body = """
    <section class="hero audit-hero">
      <div>
        <h1>Audit log</h1>
        <p>Messages in and out, and who changed or deleted a request. Newest first.</p>
      </div>
    </section>
    {% include "region_switch" %}
    {% set all = 'all' if regions.label and regions.all else None %}
    <section class="panel tight audit-tools">
      <nav class="segmented" aria-label="What to show">
        {% for key, label in choices %}<a class="{{ 'active' if key == show }}" href="{{ url_for('audit_log', show=key, q=search or None, day=day or None, regions=all) }}">{{ label }}</a>{% endfor %}
      </nav>
      <form method="get">
        <input type="hidden" name="show" value="{{ show }}">
        {% if all %}<input type="hidden" name="regions" value="all">{% endif %}
        <input type="search" name="q" value="{{ search }}" maxlength="80" placeholder="Name, truck, words or #number" aria-label="Search the log">
        <input type="date" name="day" value="{{ day }}" aria-label="Only this day">
        <button class="btn compact" type="submit">Find</button>
        {% if search or day %}<a class="btn ghost compact" href="{{ url_for('audit_log', show=show, regions=all) }}">Clear</a>{% endif %}
      </form>
    </section>
    <section class="panel audit-panel">
      {% for group in by_day %}
        <h2 class="audit-day">{{ group.label }}</h2>
        {% for item in group.rows %}
          <article class="audit-row">
            <span class="audit-time">{{ item.time }}</span>
            <span class="audit-tag {{ item.direction }}">{{ {'in': 'In', 'out': 'Out'}.get(item.direction, 'Action') }}</span>
            <div class="audit-main">
              <div class="audit-who">
                <strong title="Login: {{ item.actor_login }}">{{ item.who }}</strong>{% if item.account %} (account: {{ item.account }}){% endif %}{% if item.actor_role == 'depot' %} (Depot){% endif %}
                {%- if item.direction == 'in' %} to Dispatch{% elif item.direction == 'out' %} to <strong>{{ item.driver_name or 'driver' }}</strong>{% endif %}
              </div>
              <div class="audit-text"><b>{{ item.event }}</b>{% if item.body %}: {{ item.body }}{% endif %}</div>
              {% set facts = [] %}
              {% if item.about_driver %}{% set _ = facts.append('Driver ' ~ item.about_driver) %}{% endif %}
              {% if item.truck_number %}{% set _ = facts.append('Truck ' ~ item.truck_number) %}{% endif %}
              {% if item.depot_name %}{% set _ = facts.append(item.depot_name) %}{% endif %}
              {% if item.region_name and item.region_name != item.depot_name %}{% set _ = facts.append(item.region_name ~ ' region') %}{% endif %}
              {% if item.request_id %}{% set _ = facts.append('Request #' ~ item.request_id) %}{% endif %}
              {% if facts %}<div class="audit-facts">{{ facts|join(' · ') }}</div>{% endif %}
            </div>
          </article>
        {% endfor %}
      {% else %}
        <p class="audit-none">{% if search or day or show != 'all' or before or regions.ids %}Nothing found. Try <a href="{{ url_for('audit_log', regions='all' if regions.label else None) }}">showing everything</a>.{% else %}Nothing yet. New messages and actions will show up here.{% endif %}</p>
      {% endfor %}
      {% if older or before %}
        <div class="audit-pages">
          {% if before %}<a class="btn ghost compact" href="{{ url_for('audit_log', show=show, q=search or None, day=day or None, regions=all) }}">Back to newest</a>{% endif %}
          {% if older %}<a class="btn ghost compact" href="{{ url_for('audit_log', show=show, q=search or None, day=day or None, before=older, regions=all) }}">Older</a>{% endif %}
        </div>
      {% endif %}
    </section>
    <div class="audit-keep">
      <span>Kept for <strong>{{ days }} days</strong>, then cleared automatically.</span>
      {% if user.role == 'admin' %}
        <details>
          <summary>Change</summary>
          <form method="post" action="{{ url_for('audit_log_keep') }}" onsubmit="return Number(this.days.value) >= {{ days }} || confirm('Anything older than ' + this.days.value + ' days will be deleted for good. Continue?');">
            <label for="audit-days">Days to keep ({{ days_min }} to {{ days_max }})</label>
            <input id="audit-days" name="days" type="number" inputmode="numeric" min="{{ days_min }}" max="{{ days_max }}" value="{{ days }}" required>
            <button class="btn compact" type="submit">Save</button>
          </form>
        </details>
      {% endif %}
    </div>
    """
    return render_page(
        "Audit log",
        body,
        by_day=by_day,
        regions=regions,
        choices=AUDIT_SHOW,
        show=show,
        search=search,
        day=day,
        before=before,
        older=older,
        days=days,
        days_min=AUDIT_DAYS_MIN,
        days_max=AUDIT_DAYS_MAX,
        user=current_user(),
    )


@app.route("/audit-log/keep", methods=["POST"])
@roles_required("admin")
def audit_log_keep():
    """Admins choose how many days the log goes back. The change itself is logged."""
    raw = request.form.get("days", "").strip()
    days = int(raw) if re.fullmatch(r"[0-9]{1,4}", raw) else 0
    if not AUDIT_DAYS_MIN <= days <= AUDIT_DAYS_MAX:
        flash(f"Choose between {AUDIT_DAYS_MIN} and {AUDIT_DAYS_MAX} days.")
        return redirect(url_for("audit_log"))
    old = audit_days()
    if days != old:
        execute(
            "INSERT INTO app_settings (setting, value) VALUES ('audit_days', ?) "
            "ON CONFLICT (setting) DO UPDATE SET value = excluded.value",
            (str(days),),
            log=[audit_entry("action", "Changed how long the log is kept", f"From {old} days to {days} days")],
        )
        execute("DELETE FROM audit_log WHERE created_at < ?", (audit_cutoff(days),))
    flash(f"The log now keeps {days} days.")
    return redirect(url_for("audit_log"))


FEEDBACK_KINDS = ["Something's broken", "Confusing", "Idea", "Other"]
FEEDBACK_MAX_LENGTH = 2000


def safe_return_path(value):
    """Only send people back to a page on this site."""
    value = (value or "").strip()
    if value.startswith("/") and not value.startswith("//") and "\\" not in value and len(value) <= 500:
        return value
    return ""


@app.route("/feedback", methods=["GET", "POST"])
@login_required
def send_feedback():
    user = current_user()
    came_from = safe_return_path(request.values.get("from"))
    if request.method == "POST":
        kind = request.form.get("kind", "")
        message = request.form.get("message", "").strip()
        if kind not in FEEDBACK_KINDS:
            kind = "Other"
        if not message:
            flash("Please write a few words about what happened.")
        elif len(message) > FEEDBACK_MAX_LENGTH:
            flash(f"Please keep it under {FEEDBACK_MAX_LENGTH} characters.")
        else:
            context = ""
            profile = session.get("shift_profile") or {}
            if user["role"] == "driver" and profile:
                context = f"Truck {profile.get('truck_number', '')} · {profile.get('depot_name', '')}"
            elif user["role"] == "driver" and user["driver_number"]:
                context = f"Driver {user['driver_number']}"
            context = " · ".join(part for part in [context, device_label()] if part)
            execute(
                """
                INSERT INTO feedback (user_id, author_name, author_role, kind, message, page, context, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'new', ?)
                """,
                (user["id"], user["display_name"], user["role"], kind, message, came_from, context, now_iso()),
            )
            flash("Thanks! Your feedback has been sent to the admins.")
            return redirect(came_from or url_for("index"))
    body = """
    <section class="panel" style="max-width:620px;margin:auto;">
      <h1>Send feedback</h1>
      <p>Tell us what's broken, confusing, or what would make QuickDispatch better. It goes straight to the admins.</p>
      <form method="post">
        <input type="hidden" name="from" value="{{ came_from }}">
        <div class="feedback-kinds">
          {% for kind in kinds %}
            <label><input type="radio" name="kind" value="{{ kind }}" {% if loop.first %}checked{% endif %}> {{ kind }}</label>
          {% endfor %}
        </div>
        <div class="field">
          <label for="feedback-message">What happened?</label>
          <textarea id="feedback-message" name="message" rows="6" maxlength="{{ max_length }}" required placeholder="For example: I tapped Send and nothing happened."></textarea>
        </div>
        <p class="small">Your name and the page you came from are sent with it.</p>
        <button class="btn full" type="submit">Send feedback</button>
        <a class="btn ghost full" style="margin-top:10px;" href="{{ came_from or url_for('index') }}">Cancel</a>
      </form>
    </section>
    """
    return render_page("Feedback", body, kinds=FEEDBACK_KINDS, came_from=came_from, max_length=FEEDBACK_MAX_LENGTH)


def device_label():
    """A rough, readable device name so admins know where a problem happened."""
    agent = request.headers.get("User-Agent", "")
    if "iPhone" in agent or "iPad" in agent:
        device = "iPhone/iPad"
    elif "Android" in agent:
        device = "Android"
    elif "Windows" in agent:
        device = "Windows PC"
    elif "Macintosh" in agent:
        device = "Mac"
    else:
        device = ""
    if "Edg/" in agent:
        browser = "Edge"
    elif "CriOS" in agent or "Chrome/" in agent:
        browser = "Chrome"
    elif "Safari/" in agent:
        browser = "Safari"
    elif "Firefox/" in agent:
        browser = "Firefox"
    else:
        browser = ""
    return " ".join(part for part in [device, browser] if part)


@app.route("/admin/feedback")
@roles_required("admin")
def admin_feedback():
    show = request.args.get("show", "new")
    if show not in {"new", "all"}:
        show = "new"
    where = "WHERE status = 'new'" if show == "new" else ""
    items = [dict(row) for row in query_all(f"SELECT * FROM feedback {where} ORDER BY id DESC LIMIT 300")]
    for item in items:
        item["when"] = format_local_datetime(item["created_at"])
        item["age"] = format_age(item["created_at"])
    counts = query_one("SELECT COUNT(*) AS total, SUM(CASE WHEN status = 'new' THEN 1 ELSE 0 END) AS new_count FROM feedback")
    body = """
    <section class="hero">
      <div>
        <h1>Feedback</h1>
        <p>What drivers and dispatchers have sent from the Feedback link. Newest first.</p>
      </div>
      <div class="inline">
        <a class="btn {% if show != 'new' %}ghost{% endif %}" href="{{ url_for('admin_feedback', show='new') }}">To review ({{ counts.new_count or 0 }})</a>
        <a class="btn {% if show != 'all' %}ghost{% endif %}" href="{{ url_for('admin_feedback', show='all') }}">All ({{ counts.total or 0 }})</a>
      </div>
    </section>
    <section class="panel">
      <div class="list">
        {% for item in items %}
          <article class="item feedback-item {{ item.status }}">
            <div class="item-head">
              <strong>{{ item.kind }}</strong>
              <span class="status-badge {% if item.status == 'new' %}pending{% else %}active{% endif %}">{{ 'To review' if item.status == 'new' else 'Reviewed' }}</span>
            </div>
            <p class="feedback-message">{{ item.message }}</p>
            <div class="meta">
              {{ item.author_name }} · {{ item.author_role|title }} · {{ item.when }} ({{ item.age }} ago)
              {% if item.context %}<br>{{ item.context }}{% endif %}
              {% if item.page %}<br>Sent from {{ item.page }}{% endif %}
            </div>
            <div class="inline" style="margin-top:10px;gap:8px;">
              <form method="post" action="{{ url_for('admin_feedback_status', feedback_id=item.id) }}">
                <input type="hidden" name="show" value="{{ show }}">
                <input type="hidden" name="status" value="{{ 'reviewed' if item.status == 'new' else 'new' }}">
                <button class="btn compact {% if item.status != 'new' %}ghost{% endif %}" type="submit">{{ 'Mark reviewed' if item.status == 'new' else 'Move back to review' }}</button>
              </form>
              <form method="post" action="{{ url_for('admin_feedback_delete', feedback_id=item.id) }}" onsubmit="return confirm('Delete this feedback for good?');">
                <input type="hidden" name="show" value="{{ show }}">
                <button class="btn ghost compact" type="submit">Delete</button>
              </form>
            </div>
          </article>
        {% else %}
          <div class="item"><p>{{ 'Nothing to review. New feedback will show up here.' if show == 'new' else 'No feedback yet.' }}</p></div>
        {% endfor %}
      </div>
    </section>
    """
    return render_page("Feedback", body, items=items, show=show, counts=counts)


@app.route("/admin/feedback/<int:feedback_id>/status", methods=["POST"])
@roles_required("admin")
def admin_feedback_status(feedback_id):
    status = "reviewed" if request.form.get("status") == "reviewed" else "new"
    execute(
        "UPDATE feedback SET status = ?, reviewed_at = ? WHERE id = ?",
        (status, now_iso() if status == "reviewed" else None, feedback_id),
    )
    return redirect(url_for("admin_feedback", show=request.form.get("show", "new")))


@app.route("/admin/feedback/<int:feedback_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_feedback_delete(feedback_id):
    execute("DELETE FROM feedback WHERE id = ?", (feedback_id,))
    flash("Feedback deleted.")
    return redirect(url_for("admin_feedback", show=request.form.get("show", "new")))


@app.route("/admin")
@roles_required("admin")
def admin_dashboard():
    users = [dict(row) for row in query_all("""
        SELECT u.*, COALESCE(u.access_role, u.role) AS effective_role,
               d.name AS home_depot_name
        FROM users u
        LEFT JOIN depots d ON d.id = u.home_depot_id
        ORDER BY u.active DESC, effective_role, COALESCE(d.name, ''), u.display_name
    """)]
    depots_by_user = {}
    for row in query_all("SELECT user_id, depot_id FROM user_depots"):
        depots_by_user.setdefault(row["user_id"], []).append(row["depot_id"])
    for item in users:
        item["depot_ids"] = depots_by_user.get(item["id"], [])
    pending_rows = query_all("""
        SELECT home_depot_id, COUNT(*) AS pending_count
        FROM users
        WHERE COALESCE(access_role, role) = 'driver' AND access_status = 'pending' AND active = 0
        GROUP BY home_depot_id
    """)
    pending_by_depot = {row["home_depot_id"]: row["pending_count"] for row in pending_rows}
    total_pending = sum(pending_by_depot.values())
    admin_body = """
    <section class="hero admin-hero">
      <div>
        <h1>Admin</h1>
        <p>Set up the buttons drivers tap, who can log in, and how depots route to Dispatch.</p>
      </div>
    </section>

    <details class="panel notice-panel">
      <summary>
        <strong>Login screen message</strong>
        <span class="status-badge {{ 'active' if notice.on else '' }}">{{ 'On' if notice.on else 'Off' }}</span>
      </summary>
      <form method="post" action="{{ url_for('admin_save_notice') }}">
        <label class="switch-row"><input type="checkbox" name="login_on" {% if notice.on %}checked{% endif %}> <span><strong>Show it</strong><small>Everyone opening the app sees it before logging in.</small></span></label>
        <div class="field"><textarea name="login_text" maxlength="500" rows="3" aria-label="Login screen message" placeholder="Welcome to the testing team! Log in with your driver number.">{{ notice.text }}</textarea></div>
        <button class="btn" type="submit">Save message</button>
      </form>
      <p class="small notice-moved">Messages for drivers once they're logged in are now on the Dispatch board: <a href="{{ url_for('dispatch_notices') }}">Driver notices</a>.</p>
    </details>

    <nav class="admin-tabs" id="admin-tabs">
      <a href="#buttons" data-tab="buttons">Request buttons <span class="tab-count">{{ request_types|length }}</span></a>
      <a href="#users" data-tab="users">People {% if access_requests %}<span class="tab-count warn">{{ access_requests|length }} waiting</span>{% else %}<span class="tab-count">{{ users|length }}</span>{% endif %}</a>
      <a href="#setup" data-tab="setup">Regions &amp; depots</a>
    </nav>

    {# ===================== REQUEST BUTTONS ===================== #}
    <section class="admin-pane" data-pane="buttons">
      <div class="pane-head">
        <div>
          <h2>Request buttons</h2>
          <p>What drivers see on their phone, top to bottom. Hidden buttons stay here so you can bring them back.</p>
        </div>
        <form class="new-tile" method="post" action="{{ url_for('admin_create_request_type') }}">
          <input name="label" placeholder="New button, e.g. Road closed" maxlength="60" required aria-label="New button name">
          <button class="btn" type="submit">Add button</button>
        </form>
      </div>
      <div class="tile-list">
        {% for item in request_types %}
          <div class="tile-row{% if not item.active %} is-hidden{% endif %}">
            <div class="tile-order">
              <form method="post" action="{{ url_for('admin_move_request_type', type_id=item.id, direction='up') }}"><button class="icon-btn" type="submit" title="Move up" {% if loop.first %}disabled{% endif %}>↑</button></form>
              <form method="post" action="{{ url_for('admin_move_request_type', type_id=item.id, direction='down') }}"><button class="icon-btn" type="submit" title="Move down" {% if loop.last %}disabled{% endif %}>↓</button></form>
            </div>
            <a class="tile-chip" href="{{ url_for('admin_edit_request_type', type_id=item.id) }}" style="background:{{ item.button_color }};">{{ item.label }}</a>
            <div class="tile-info">
              <a href="{{ url_for('admin_edit_request_type', type_id=item.id) }}"><strong>{{ item.label }}</strong></a>
              <span>{{ item.question_summary }}</span>
              <span>Driver sees: {{ item.receipt_steps }}</span>
            </div>
            <form method="post" action="{{ url_for('admin_toggle_request_type', type_id=item.id) }}" class="tile-vis">
              <button type="submit" class="vis-toggle{% if item.active %} on{% endif %}" title="{{ 'Hide from drivers' if item.active else 'Show to drivers' }}"><span class="knob"></span>{{ 'Showing' if item.active else 'Hidden' }}</button>
            </form>
            <a class="btn ghost compact" href="{{ url_for('admin_edit_request_type', type_id=item.id) }}">Edit</a>
          </div>
        {% else %}
          <div class="item"><p>No request buttons yet. Add one above.</p></div>
        {% endfor %}
      </div>
    </section>

    {# ===================== PEOPLE ===================== #}
    <section class="admin-pane" data-pane="users" id="users-pane">
      {% if access_requests %}
        <div class="panel access-panel">
          <h2>Waiting for access <span class="tab-count warn">{{ access_requests|length }}</span></h2>
          {% for req in access_requests %}
            <div class="access-row">
              <span><strong>{{ req.display_name }}</strong> · Driver {{ req.driver_number or '?' }} · {{ req.depot_name or 'No depot' }} <small>{{ req.ago }}</small></span>
              <form method="post" action="{{ url_for('dispatch_access_decision', user_id=req.id, action='approve') }}"><input type="hidden" name="return_to" value="{{ url_for('admin_dashboard') }}#users"><button class="btn green compact" type="submit">Approve</button></form>
              <form method="post" action="{{ url_for('dispatch_access_decision', user_id=req.id, action='reject') }}" data-msg="Decline {{ req.display_name }}?" onsubmit="return confirm(this.dataset.msg);"><input type="hidden" name="return_to" value="{{ url_for('admin_dashboard') }}#users"><button class="btn ghost compact" type="submit">Decline</button></form>
            </div>
          {% endfor %}
        </div>
      {% endif %}

      <div class="pane-head">
        <div>
          <h2>People</h2>
          <p>Tap someone to change their details, reset their password, or switch them off.</p>
        </div>
        <button class="btn" type="button" id="add-person-btn">Add a person</button>
      </div>

      <form method="post" action="{{ url_for('admin_create_user') }}" class="panel add-person" id="add-person" hidden>
        <h3>Add a person</h3>
        <div class="grid three">
          <div class="field"><label>What do they do?</label>
            <select name="role" data-role-select>
              <option value="driver">Driver</option>
              <option value="dispatch">Dispatcher</option>
              <option value="depot">Depot staff (sees their depots, can message drivers)</option>
              <option value="admin">Admin (everything)</option>
            </select></div>
          <div class="field"><label>Name</label><input name="display_name" required placeholder="e.g. Sam Taylor"></div>
          <div class="field"><label data-username-label>Driver number</label><input name="username" required autocomplete="off" placeholder="They log in with this"></div>
          <div class="field"><label>Temporary password</label>
            <div class="inline nowrap"><input name="password" required autocomplete="off" id="new-pass"><button class="btn ghost compact" type="button" id="make-pass">Make one</button></div>
            <small class="small">They'll be asked to change it the first time they log in.</small></div>
        </div>
        <div class="inline"><button class="btn" type="submit">Add person</button><button class="btn ghost" type="button" id="add-person-cancel">Cancel</button></div>
      </form>

      <div class="people-tools">
        <input id="people-search" type="search" placeholder="Search name or driver number" aria-label="Search people">
        <div class="seg" id="people-filter">
          <button type="button" data-filter="all" class="on">Everyone</button>
          <button type="button" data-filter="driver">Drivers</button>
          <button type="button" data-filter="dispatch">Dispatch</button>
          <button type="button" data-filter="depot">Depot</button>
          <button type="button" data-filter="admin">Admins</button>
          <button type="button" data-filter="off">Switched off</button>
        </div>
      </div>

      {% macro user_record(item) %}
        <details class="compact-record person" data-role="{{ item.effective_role }}" data-on="{{ 1 if item.active else 0 }}" data-search="{{ (item.display_name ~ ' ' ~ item.username ~ ' ' ~ (item.driver_number or ''))|lower }}">
          <summary>
            <span class="record-title"><strong>{{ item.display_name }}</strong><span>{{ item.username }}</span></span>
            <span>{% if item.effective_role == 'driver' %}{{ item.home_depot_name or 'No home depot' }}{% elif item.effective_role == 'depot' %}{{ item.depot_ids|length }} depot{{ '' if item.depot_ids|length == 1 else 's' }}{% else %}{{ {'dispatch':'Dispatcher','admin':'Admin'}[item.effective_role] }}{% endif %}</span>
            <span class="status-badge {{ 'active' if item.active else ('pending' if item.access_status == 'pending' else 'inactive') }}">{{ 'Active' if item.active else ('Waiting' if item.access_status == 'pending' else 'Switched off') }}</span>
          </summary>
          <div class="record-body">
            <form id="user-save-{{ item.id }}" method="post" action="{{ url_for('admin_update_user', user_id=item.id) }}" class="grid three">
              <div class="field"><label>Name</label><input name="display_name" value="{{ item.display_name }}" required></div>
              <div class="field"><label>Logs in as</label><input name="username" value="{{ item.username }}" required></div>
              <div class="field"><label>Role</label><select name="role" data-role-select>{% for role, name in [('driver','Driver'),('dispatch','Dispatcher'),('depot','Depot staff'),('admin','Admin')] %}<option value="{{ role }}" {% if item.effective_role == role %}selected{% endif %}>{{ name }}</option>{% endfor %}</select></div>
              <div class="field" data-for-role="driver"><label>Home depot</label><select name="home_depot_id"><option value="">None</option>{% for depot in depots_all %}<option value="{{ depot.id }}" {% if item.home_depot_id == depot.id %}selected{% endif %}>{{ depot.name }}</option>{% endfor %}</select></div>
              <div class="field" data-for-role="dispatch admin"><label>Usual desk</label><select name="default_desk_profile_id"><option value="">None, they pick each time</option>{% for profile in desk_profiles %}<option value="{{ profile.id }}" {% if item.default_desk_profile_id == profile.id %}selected{% endif %}>{{ profile.name }}</option>{% endfor %}</select></div>
            </form>
            {% if item.effective_role == 'depot' %}
              <form method="post" action="{{ url_for('admin_assign_user_depots', user_id=item.id) }}" class="depot-access">
                <label>Depots they look after</label>
                <div class="choice-tiles">{% for depot in depots_all %}<label class="chip"><input type="checkbox" name="depot_id" value="{{ depot.id }}" style="width:auto;min-height:0;" {% if depot.id in item.depot_ids %}checked{% endif %}> {{ depot.name }}</label>{% endfor %}</div>
                <button class="btn secondary compact" type="submit">Save depots</button>
              </form>
            {% endif %}
            <div class="record-actions">
              <button class="btn" form="user-save-{{ item.id }}" type="submit">Save</button>
              <details class="reset-pass"><summary class="btn ghost">Reset password</summary><form method="post" action="{{ url_for('admin_reset_password', user_id=item.id) }}" class="inline"><input name="password" placeholder="New temporary password" required autocomplete="off"><button class="btn amber" type="submit">Set it</button></form></details>
              <span class="spacer"></span>
              <form method="post" action="{{ url_for('admin_toggle_user', user_id=item.id) }}"><button class="btn ghost" type="submit">{{ 'Switch off' if item.active else 'Switch back on' }}</button></form>
              <form method="post" action="{{ url_for('admin_delete_user', user_id=item.id) }}" data-msg="Delete {{ item.display_name }} for good? Requests they sent are kept. To just stop them logging in, use Switch off instead." onsubmit="return confirm(this.dataset.msg);"><button class="btn red" type="submit">Delete</button></form>
            </div>
          </div>
        </details>
      {% endmacro %}

      {% set drivers = users|selectattr('effective_role', 'equalto', 'driver')|list %}
      {% macro people_group(key, title, people) %}
        <details class="people-group" data-group="{{ key }}">
          <summary id="admin-{{ key }}">{{ title }} <span class="tab-count people-count">{{ people|length }}</span></summary>
          {% for item in people %}{{ user_record(item) }}{% endfor %}
        </details>
      {% endmacro %}
      <div class="people-list" id="people-list">
        {% for role_key, role_label in [('admin','Admins'), ('dispatch','Dispatchers'), ('depot','Depot staff')] %}
          {% set role_users = users|selectattr('effective_role', 'equalto', role_key)|list %}
          {% if role_users %}
            {{ people_group(role_key, role_label, role_users) }}
          {% endif %}
        {% endfor %}
        {% for depot in depots_all %}
          {% set depot_drivers = drivers|selectattr('home_depot_id', 'equalto', depot.id)|list %}
          {% if depot_drivers %}
            {{ people_group('driver-depot-' ~ depot.id, 'Drivers · ' ~ depot.name, depot_drivers) }}
          {% endif %}
        {% endfor %}
        {% set unassigned_drivers = drivers|selectattr('home_depot_id', 'none')|list %}
        {% if unassigned_drivers %}
          {{ people_group('driver-no-depot', 'Drivers · no home depot', unassigned_drivers) }}
        {% endif %}
        <p class="small empty-group" id="people-none" hidden>Nobody matches.</p>
      </div>
    </section>

    {# ===================== REGIONS & DEPOTS ===================== #}
    <section class="admin-pane" data-pane="setup">
      <div class="pane-head"><div><h2>Regions &amp; depots</h2><p>Each depot belongs to a region. Dispatchers pick the regions they're watching, and see requests from those depots.</p></div></div>

      <div class="setup-grid">
        <div class="panel" id="depots">
          <h3>Depots</h3>
          <p class="small">Drivers pick their depot at the start of a shift. Requests go to that depot's region.</p>
          {% for depot in depots_all %}
            <details class="compact-record setup-row">
              <summary><span class="record-title"><strong>{{ depot.name }}</strong><span>→ {{ depot.group_name or 'No region' }}</span></span>{% if pending_by_depot.get(depot.id, 0) %}<span class="status-badge pending">{{ pending_by_depot.get(depot.id, 0) }} waiting</span>{% else %}<span></span>{% endif %}<span class="status-badge {{ 'active' if depot.active else 'inactive' }}">{{ 'In use' if depot.active else 'Hidden' }}</span></summary>
              <div class="record-body">
                <form id="depot-save-{{ depot.id }}" method="post" action="{{ url_for('admin_update_depot', depot_id=depot.id) }}" class="grid three">
                  <div class="field"><label>Name</label><input name="name" value="{{ depot.name }}" required></div>
                  <div class="field"><label>Region</label><select name="dispatcher_group_id">{% for group in groups_all %}<option value="{{ group.id }}" {% if depot.group_id == group.id %}selected{% endif %}>{{ group.name }}</option>{% endfor %}</select></div>
                  <div class="field"><label>Position in lists</label><input name="sort_order" type="number" value="{{ depot.sort_order }}"></div>
                  <label class="switch-row"><input type="checkbox" name="active" {% if depot.active %}checked{% endif %}> <span><strong>Drivers can pick it</strong></span></label>
                </form>
                <div class="record-actions"><button class="btn" form="depot-save-{{ depot.id }}" type="submit">Save</button><span class="spacer"></span><form method="post" action="{{ url_for('admin_delete_depot', depot_id=depot.id) }}" data-msg="Delete {{ depot.name }}? Requests already sent are kept. Untick Drivers can pick it to just hide it." onsubmit="return confirm(this.dataset.msg);"><button class="btn red" type="submit">Delete</button></form></div>
              </div>
            </details>
          {% endfor %}
          <form method="post" action="{{ url_for('admin_create_depot') }}" class="add-inline">
            <input name="name" placeholder="New depot name" required aria-label="New depot name">
            <select name="dispatcher_group_id" aria-label="Region">{% for group in groups_all %}<option value="{{ group.id }}">{{ group.name }}</option>{% endfor %}</select>
            <input type="hidden" name="sort_order" value="100">
            <button class="btn secondary" type="submit">Add depot</button>
          </form>
        </div>

        <div>
          <div class="panel" id="queues">
            <h3>Regions</h3>
            <p class="small">The groups dispatchers watch on the board.</p>
            {% for item in groups_all %}
              <details class="compact-record setup-row">
                <summary><span class="record-title"><strong>{{ item.name }}</strong><span>{{ depots_all|selectattr('group_id', 'equalto', item.id)|list|length }} depots</span></span><span></span><span class="status-badge {{ 'active' if item.active else 'inactive' }}">{{ 'In use' if item.active else 'Hidden' }}</span></summary>
                <div class="record-body">
                  <form id="queue-save-{{ item.id }}" method="post" action="{{ url_for('admin_update_group', group_id=item.id) }}" class="grid three">
                    <div class="field"><label>Name</label><input name="name" value="{{ item.name }}" required></div>
                    <div class="field"><label>Position</label><input name="sort_order" type="number" value="{{ item.sort_order }}"></div>
                    <label class="switch-row"><input type="checkbox" name="active" {% if item.active %}checked{% endif %}> <span><strong>In use</strong></span></label>
                  </form>
                  <div class="record-actions"><button class="btn" form="queue-save-{{ item.id }}" type="submit">Save</button><span class="spacer"></span><form method="post" action="{{ url_for('admin_delete_group', group_id=item.id) }}" data-msg="Delete region {{ item.name }}? Its depots will have no region until you move them." onsubmit="return confirm(this.dataset.msg);"><button class="btn red" type="submit">Delete</button></form></div>
                </div>
              </details>
            {% endfor %}
            <form method="post" action="{{ url_for('admin_create_group') }}" class="add-inline">
              <input name="name" placeholder="New region name" required aria-label="New region name">
              <input type="hidden" name="sort_order" value="100">
              <button class="btn secondary" type="submit">Add region</button>
            </form>
          </div>

          <div class="panel" id="desk-profiles">
            <h3>Desks</h3>
            <p class="small">A saved set of regions, so a dispatcher can pick “North desk” instead of ticking regions each time.</p>
            {% for profile in desk_profiles %}
              <details class="compact-record setup-row">
                <summary><span class="record-title"><strong>{{ profile.name }}</strong><span>{{ profile.group_names|join(', ') or 'No regions' }}</span></span><span></span><span class="status-badge {{ 'active' if profile.active else 'inactive' }}">{{ 'In use' if profile.active else 'Hidden' }}</span></summary>
                <div class="record-body">
                  <form id="desk-save-{{ profile.id }}" method="post" action="{{ url_for('admin_update_desk_profile', profile_id=profile.id) }}">
                    <div class="grid two-even"><div class="field"><label>Name</label><input name="name" value="{{ profile.name }}" required></div><div class="field"><label>Description</label><input name="description" value="{{ profile.description or '' }}"></div></div>
                    <input type="hidden" name="sort_order" value="{{ profile.sort_order }}">
                    <div class="field"><label>Regions</label><div class="choice-tiles">{% for group in groups_all %}<label class="chip"><input type="checkbox" name="group_id" value="{{ group.id }}" style="width:auto;min-height:0;" {% if group.id in profile.group_ids %}checked{% endif %}> {{ group.name }}</label>{% endfor %}</div></div>
                    <label class="switch-row"><input type="checkbox" name="active" {% if profile.active %}checked{% endif %}> <span><strong>In use</strong></span></label>
                  </form>
                  <div class="record-actions"><button class="btn" form="desk-save-{{ profile.id }}" type="submit">Save</button><span class="spacer"></span><form method="post" action="{{ url_for('admin_delete_desk_profile', profile_id=profile.id) }}" onsubmit="return confirm('Delete this desk?');"><button class="btn red" type="submit">Delete</button></form></div>
                </div>
              </details>
            {% endfor %}
            <details class="add-desk"><summary class="btn secondary compact">Add desk</summary>
              <form method="post" action="{{ url_for('admin_create_desk_profile') }}" style="margin-top:10px;">
                <div class="grid two-even"><div class="field"><label>Name</label><input name="name" required></div><div class="field"><label>Description</label><input name="description"></div></div>
                <input type="hidden" name="sort_order" value="100">
                <div class="field"><label>Regions</label><div class="choice-tiles">{% for group in groups_all %}<label class="chip"><input type="checkbox" name="group_id" value="{{ group.id }}" style="width:auto;min-height:0;"> {{ group.name }}</label>{% endfor %}</div></div>
                <button class="btn" type="submit">Add desk</button>
              </form>
            </details>
          </div>
        </div>
      </div>
    </section>

    <script>
    (function () {
      const TAB_FOR = {buttons: "buttons", "driver-flows": "buttons", users: "users", setup: "setup", queues: "setup", depots: "setup", "desk-profiles": "setup"};
      const tabs = document.getElementById("admin-tabs");
      document.body.classList.add("js-tabs");
      function show(name, scrollTo) {
        if (!document.querySelector(`[data-pane="${name}"]`)) name = "buttons";
        document.querySelectorAll(".admin-pane").forEach((p) => p.classList.toggle("on", p.dataset.pane === name));
        tabs.querySelectorAll("a").forEach((a) => a.classList.toggle("on", a.dataset.tab === name));
        localStorage.setItem("admin-tab", name);
        const target = scrollTo && document.getElementById(scrollTo);
        if (target && target.closest(".people-group")) target.closest(".people-group").open = true;
        if (target && !["buttons", "users", "setup"].includes(scrollTo)) target.scrollIntoView({block: "start"});
        else window.scrollTo(0, 0);
      }
      function fromHash() {
        const hash = location.hash.slice(1);
        if (hash.startsWith("admin-driver-depot-")) return show("users", hash);
        show(TAB_FOR[hash] || localStorage.getItem("admin-tab") || "buttons", hash);
      }
      tabs.addEventListener("click", (e) => {
        const a = e.target.closest("a[data-tab]"); if (!a) return;
        e.preventDefault(); history.replaceState(null, "", "#" + a.dataset.tab); show(a.dataset.tab);
      });
      window.addEventListener("hashchange", fromHash);
      fromHash();

      // Role-dependent fields: only show home depot for drivers, desk for dispatchers and admins.
      function syncRole(select) {
        const scope = select.closest("form");
        scope.querySelectorAll("[data-for-role]").forEach((el) => el.hidden = !el.dataset.forRole.split(" ").includes(select.value));
        const label = scope.querySelector("[data-username-label]");
        if (label) label.textContent = select.value === "driver" ? "Driver number" : "Username";
      }
      document.querySelectorAll("[data-role-select]").forEach((s) => { syncRole(s); s.addEventListener("change", () => syncRole(s)); });

      // Add a person
      const addForm = document.getElementById("add-person");
      document.getElementById("add-person-btn").addEventListener("click", () => { addForm.hidden = false; addForm.querySelector('[name="display_name"]').focus(); });
      document.getElementById("add-person-cancel").addEventListener("click", () => { addForm.hidden = true; });
      document.getElementById("make-pass").addEventListener("click", () => {
        const words = ["milk", "truck", "tanker", "farm", "depot", "route", "cow", "paddock"];
        document.getElementById("new-pass").value = words[Math.floor(Math.random() * words.length)] + "-" + (1000 + Math.floor(Math.random() * 9000));
      });

      // Search and filter
      const search = document.getElementById("people-search");
      const peopleList = document.getElementById("people-list");
      const peopleGroups = [...peopleList.querySelectorAll(".people-group")];
      // Lists start closed. After saving someone, the lists that were open open again.
      const OPEN_KEY = "admin-people-open";
      const reopen = (sessionStorage.getItem(OPEN_KEY) || "").split(" ");
      sessionStorage.removeItem(OPEN_KEY);
      peopleGroups.forEach((g) => { if (reopen.includes(g.dataset.group)) g.open = true; });
      peopleList.addEventListener("submit", (e) => {
        if (!e.defaultPrevented) sessionStorage.setItem(OPEN_KEY, peopleGroups.filter((g) => g.open).map((g) => g.dataset.group).join(" "));
      });
      let filter = "all";
      let openBefore = null;  // which lists were open before searching
      function applyPeople() {
        const q = search.value.trim().toLowerCase();
        const narrowed = Boolean(q) || filter !== "all";
        if (narrowed && !openBefore) openBefore = peopleGroups.filter((g) => g.open);
        let shown = 0;
        peopleGroups.forEach((g) => {
          let groupShown = 0;
          g.querySelectorAll(".person").forEach((p) => {
            const matchFilter = filter === "all" || (filter === "off" ? p.dataset.on === "0" : p.dataset.role === filter);
            const ok = matchFilter && (!q || p.dataset.search.includes(q));
            p.hidden = !ok; if (ok) groupShown++;
          });
          g.hidden = !groupShown; shown += groupShown;
          g.querySelector(".people-count").textContent = groupShown;
        });
        // A search opens the lists with a match; a filter that leaves one list opens it.
        const left = peopleGroups.filter((g) => !g.hidden);
        if (narrowed) left.forEach((g) => { g.open = q.length > 1 || left.length === 1; });
        else if (openBefore) { peopleGroups.forEach((g) => { g.open = openBefore.includes(g); }); openBefore = null; }
        document.getElementById("people-none").hidden = shown > 0;
      }
      search.addEventListener("input", applyPeople);
      document.getElementById("people-filter").addEventListener("click", (e) => {
        const b = e.target.closest("[data-filter]"); if (!b) return;
        filter = b.dataset.filter;
        document.querySelectorAll("#people-filter button").forEach((x) => x.classList.toggle("on", x === b));
        applyPeople();
      });
    })();
    </script>
    """
    return render_page(
        "Admin",
        admin_body,
        users=users,
        request_types=request_type_admin_rows(),
        groups_all=group_options(active_only=False),
        depots_all=depot_options(active_only=False),
        desk_profiles=desk_profile_options(active_only=False),
        pending_by_depot=pending_by_depot,
        access_requests=pending_access_requests(),
        notice=get_login_notice(),
    )


@app.route("/notice")
@login_required
def current_notice():
    """Open pages check this every 30 seconds so a new notice shows without a reload."""
    texts = app_notices_for(current_user())
    # "text" is for pages that were already open when the app was updated.
    response = jsonify(texts=texts, text="\n\n".join(texts) or None)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/admin/notice", methods=["POST"])
@roles_required("admin")
def admin_save_notice():
    text = request.form.get("login_text", "").strip()[:500]
    on = bool(request.form.get("login_on"))
    save_setting("notice", {**(read_setting("notice", dict) or {}), "login_text": text, "login_on": on})
    flash("Login screen message is " + ("on." if on and text else "off.") + (" An empty message stays off." if on and not text else ""))
    return redirect(url_for("admin_dashboard"))


def require_form_values(*names):
    values = {name: request.form.get(name, "").strip() for name in names}
    if any(not values[name] for name in names):
        flash("Please complete all required fields.")
        return None
    return values


def schema_with_receipt(existing_raw, receipt_mode):
    schema = parse_form_schema(existing_raw)
    schema["receipt_mode"] = receipt_mode if receipt_mode in {"none", "ack_only", "ack_done"} else "none"
    return json.dumps(schema)


def slugify_key(value):
    cleaned = []
    previous_underscore = False
    for char in (value or "").lower():
        if char.isalnum():
            cleaned.append(char)
            previous_underscore = False
        elif not previous_underscore:
            cleaned.append("_")
            previous_underscore = True
    key = "".join(cleaned).strip("_")
    return key or "field"


def get_request_type_admin(type_id):
    row = query_one(
        "SELECT id, label, active, sort_order, button_color, form_schema FROM request_types WHERE id = ?",
        (type_id,),
    )
    if not row:
        abort(404)
    item = dict(row)
    item["button_color"] = sanitize_color(item.get("button_color"))
    item["form_schema"] = parse_form_schema(item.get("form_schema"))
    item["receipt_mode"] = receipt_mode_for_schema(item["form_schema"])
    return item


@app.route("/admin/users/create", methods=["POST"])
@roles_required("admin")
def admin_create_user():
    values = require_form_values("username", "display_name", "password", "role")
    if not values or values["role"] not in {"driver", "dispatch", "depot", "admin"}:
        return redirect(url_for("admin_dashboard") + "#users")
    storage_role = "driver" if values["role"] == "depot" else values["role"]
    access_role = "depot" if values["role"] == "depot" else None
    try:
        execute(
            """
            INSERT INTO users
                (username, display_name, password_hash, role, access_role, active, access_status, created_at)
            VALUES (?, ?, ?, ?, ?, 1, 'approved', ?)
            """,
            (
                values["username"],
                values["display_name"],
                generate_password_hash(values["password"]),
                storage_role,
                access_role,
                now_iso(),
            ),
        )
        new_user = query_one("SELECT id FROM users WHERE username = ?", (values["username"],))
        if new_user:
            execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (new_user["id"],))
        flash("User created with a temporary password.")
    except IntegrityError:
        flash("That username is already in use.")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/users/<int:user_id>/update", methods=["POST"])
@roles_required("admin")
def admin_update_user(user_id):
    values = require_form_values("username", "display_name", "role")
    if not values or values["role"] not in {"driver", "dispatch", "depot", "admin"}:
        return redirect(url_for("admin_dashboard") + "#users")
    storage_role = "driver" if values["role"] == "depot" else values["role"]
    access_role = "depot" if values["role"] == "depot" else None
    try:
        execute(
            """
            UPDATE users
            SET username = ?, display_name = ?, role = ?, access_role = ?,
                driver_number = CASE WHEN ? = 'driver' THEN ? ELSE driver_number END,
                home_depot_id = CASE WHEN ? = 'driver' THEN ? ELSE home_depot_id END,
                default_desk_profile_id = CASE WHEN ? = 'dispatch' THEN ? ELSE default_desk_profile_id END
            WHERE id = ?
            """,
            (values["username"], values["display_name"], storage_role, access_role, values["role"], values["username"], values["role"], request.form.get("home_depot_id") or None, "dispatch" if values["role"] == "admin" else values["role"], request.form.get("default_desk_profile_id") or None, user_id),  # admins can have a usual desk too
        )
        flash("User updated.")
    except IntegrityError:
        flash("That username is already in use.")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/users/<int:user_id>/reset-password", methods=["POST"])
@roles_required("admin")
def admin_reset_password(user_id):
    password = request.form.get("password", "")
    if not password:
        flash("Enter a new password.")
    else:
        execute(
            "UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?",
            (generate_password_hash(password), user_id),
        )
        flash("Password reset.")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/users/<int:user_id>/toggle", methods=["POST"])
@roles_required("admin")
def admin_toggle_user(user_id):
    if user_id == current_user()["id"]:
        flash("You cannot disable your own account while logged in.")
    else:
        target = query_one(
            "SELECT active, COALESCE(access_role, role) AS effective_role FROM users WHERE id = ?",
            (user_id,),
        )
        if not target:
            abort(404)
        new_active = 0 if target["active"] else 1
        if new_active and target["effective_role"] == "driver":
            execute(
                """
                UPDATE users
                SET active = 1, access_status = 'approved',
                    reviewed_at = ?, reviewed_by = ?
                WHERE id = ?
                """,
                (now_iso(), current_user()["id"], user_id),
            )
            flash("Driver activated and approved.")
        else:
            execute("UPDATE users SET active = ? WHERE id = ?", (new_active, user_id))
            flash("User status updated.")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_user(user_id):
    if user_id == current_user()["id"]:
        flash("You cannot delete your own account while logged in.")
    else:
        execute("DELETE FROM users WHERE id = ?", (user_id,))
        flash("User deleted. Existing request history is kept.")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/request-types/create", methods=["POST"])
@roles_required("admin")
def admin_create_request_type():
    label = request.form.get("label", "").strip()[:60]
    existing = request_type_options(active_only=False)
    last = max([int(row["sort_order"] or 0) for row in existing] or [0])
    sort_order = int(request.form.get("sort_order") or (last + 10))
    palette = ["#2563eb", "#4f46e5", "#7c3aed", "#db2777", "#dc2626", "#b86b00", "#138a57", "#0f766e", "#0891b2", "#334155"]
    button_color = sanitize_color(request.form.get("button_color") or palette[len(existing) % len(palette)])
    form_schema = schema_with_receipt(None, request.form.get("receipt_mode", "none"))
    if label:
        try:
            type_id = execute(
                """
                INSERT INTO request_types
                    (label, sort_order, active, button_color, form_schema)
                VALUES (?, ?, 1, ?, ?)
                """,
                (label, sort_order, button_color, form_schema),
            )
            flash("Button added, and showing to drivers. Add any questions below, then Save.")
            return redirect(url_for("admin_edit_request_type", type_id=type_id))
        except IntegrityError:
            flash("There's already a button with that name.")
    return redirect(url_for("admin_dashboard") + "#buttons")


@app.route("/admin/request-types/<int:type_id>/edit")
@roles_required("admin")
def admin_edit_request_type(type_id):
    item = get_request_type_admin(type_id)
    schema = item["form_schema"]
    tile = {
        "id": item["id"],
        "label": item["label"],
        "button_color": item["button_color"],
        "active": bool(item["active"]),
        "receipt_mode": item["receipt_mode"],
        "note_label": schema.get("note_label") or "",
        "note_required": bool(schema.get("note_required")),
        "fields": schema.get("fields", []),
    }
    body = """
    <section class="hero tile-hero">
      <div>
        <a class="back-link" href="{{ url_for('admin_dashboard') }}#buttons">← All request buttons</a>
        <h1>Edit request button</h1>
        <p>What the driver taps, the questions they're asked, and what they see after sending.</p>
      </div>
    </section>
    <div class="tile-editor">
      <div class="tile-main">
        <section class="panel">
          <h2>The button</h2>
          <div class="tile-settings">
            <div class="field">
              <label for="t-label">Button text</label>
              <input id="t-label" maxlength="60" autocomplete="off">
            </div>
            <div class="field">
              <label>Colour</label>
              <div class="swatches" id="t-swatches"></div>
            </div>
            <label class="switch-row"><input type="checkbox" id="t-active"> <span><strong>Show this button to drivers</strong><small>Untick to hide it without deleting anything.</small></span></label>
          </div>
        </section>

        <section class="panel">
          <div class="item-head" style="align-items:flex-start">
            <div>
              <h2 style="margin-bottom:4px">Questions</h2>
              <p class="small" style="margin:0">Drivers answer these one at a time. Add a follow-up under an answer to only ask it when that answer is picked.</p>
            </div>
          </div>
          <div id="q-tree" class="q-tree"></div>
          <button class="btn ghost" type="button" id="q-add-root">+ Add a question</button>
        </section>

        <section class="panel">
          <h2>After the questions</h2>
          <div class="field">
            <label>Once it's sent, the driver sees</label>
            <div class="receipt-cards" id="t-receipt">
              {% for value, title, hint in receipt_choices %}
                <label class="receipt-card"><input type="radio" name="receipt" value="{{ value }}"><span><strong>{{ title }}</strong><small>{{ hint }}</small></span></label>
              {% endfor %}
            </div>
          </div>
          <div class="grid two-even">
            <div class="field">
              <label for="t-note-label">Note box heading</label>
              <input id="t-note-label" maxlength="60" placeholder="Optional note">
            </div>
            <label class="switch-row" style="align-self:end"><input type="checkbox" id="t-note-required"> <span><strong>Driver must type a note</strong><small>Otherwise the note is optional.</small></span></label>
          </div>
        </section>

        <section class="panel danger-zone">
          <h2>Other actions</h2>
          <div class="inline">
            <form method="post" action="{{ url_for('admin_duplicate_request_type', type_id=tile.id) }}" data-guard><button class="btn ghost" type="submit">Make a copy</button></form>
            <form method="post" action="{{ url_for('admin_delete_request_type', type_id=tile.id) }}" data-guard onsubmit="return confirm('Delete this button for good? Requests already sent keep their details. To just take it off drivers\\' screens, untick Show this button to drivers instead.');"><button class="btn red" type="submit">Delete for good</button></form>
          </div>
          <p class="small" style="margin:8px 0 0">Requests already sent keep all their details either way.</p>
        </section>
      </div>

      <aside class="tile-side">
        <div class="phone-preview">
          <div class="phone-top">Driver's phone preview <button type="button" class="link-btn" id="p-restart">Start again</button></div>
          <div class="phone-screen" id="p-screen"></div>
        </div>
        <p class="small center">Tap through it like a driver would. Nothing is sent.</p>
      </aside>
    </div>

    <div class="save-bar" id="save-bar">
      <div class="shell save-inner">
        <span id="save-state" class="save-state">All changes saved</span>
        <div class="inline">
          <button class="btn ghost" type="button" id="save-discard" hidden>Undo changes</button>
          <button class="btn" type="button" id="save-go" disabled>Save</button>
        </div>
      </div>
    </div>

    <script>
    (function () {
      const SAVE_URL = {{ url_for('admin_save_request_type', type_id=tile.id)|tojson }};
      const SWATCHES = ["#2563eb", "#4f46e5", "#7c3aed", "#db2777", "#dc2626", "#b86b00", "#138a57", "#0f766e", "#0891b2", "#334155"];
      const TYPES = [["choice", "Pick from options"], ["yes_no", "Yes / No"], ["text", "Short text"], ["number", "Number"], ["note", "Longer note"]];
      const TYPE_NAMES = Object.fromEntries(TYPES);
      const original = {{ tile|tojson }};
      let tile, open = new Set(), counter = 0, dirty = false;

      const $ = (id) => document.getElementById(id);
      const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

      function load(source) {
        const fields = (source.fields || []).map((f) => ({
          key: f.name, label: f.label || "", type: TYPE_NAMES[f.type] ? f.type : "choice",
          required: !!f.required, choices: (f.choices || []).slice(),
          supply: f.name === "supply_number",
          parent: f.show_when ? {key: f.show_when.field, equals: f.show_when.equals} : null,
        }));
        // A follow-up whose answer no longer exists would never be asked: show it as a normal question, flagged.
        fields.forEach((f, i) => {
          if (!f.parent) return;
          const p = fields.slice(0, i).find((x) => x.key === f.parent.key);
          if (!p || !options(p).includes(f.parent.equals)) { f.parent = null; f.broken = true; }
        });
        tile = {label: source.label, button_color: source.button_color, active: source.active,
                receipt_mode: source.receipt_mode, note_label: source.note_label || "",
                note_required: !!source.note_required, fields};
      }
      function options(f) { return f.type === "yes_no" ? ["Yes", "No"] : (f.type === "choice" ? f.choices : []); }
      function kids(f, answer) { return tile.fields.filter((x) => x.parent && x.parent.key === f.key && x.parent.equals === answer); }
      function siblings(f) { return tile.fields.filter((x) => f.parent ? (x.parent && x.parent.key === f.parent.key && x.parent.equals === f.parent.equals) : !x.parent); }
      function descendants(f) {
        let out = [];
        options(f).forEach((a) => kids(f, a).forEach((k) => { out.push(k); out = out.concat(descendants(k)); }));
        return out;
      }
      function ordered() {
        const out = [];
        const walk = (f) => { out.push(f); options(f).forEach((a) => kids(f, a).forEach(walk)); };
        tile.fields.filter((f) => !f.parent).forEach(walk);
        return out;
      }
      function removeFields(list) { const gone = new Set(list); tile.fields = tile.fields.filter((f) => !gone.has(f)); }
      function changed() { dirty = true; paintSave(); preview(); }

      // ---------- question tree ----------
      function renderTree() {
        const roots = tile.fields.filter((f) => !f.parent);
        $("q-tree").innerHTML = roots.length ? roots.map((f, i) => card(f, String(i + 1))).join("")
          : '<div class="q-empty">No questions. Tapping the button goes straight to the "Send to Dispatch" step.</div>';
      }
      function card(f, num) {
        const sib = siblings(f), idx = sib.indexOf(f);
        const isOpen = open.has(f.key);
        const sub = [TYPE_NAMES[f.type], f.required ? "Must answer" : "Optional"];
        if (f.supply) sub.push("Supply number");
        let html = `<div class="q-card${isOpen ? " open" : ""}" data-key="${esc(f.key)}">
          <div class="q-head">
            <span class="q-num">${num}</span>
            <button type="button" class="q-title" data-act="toggle"><span class="q-label${f.label ? "" : " untitled"}">${f.label ? esc(f.label) : "Untitled question"}</span><small>${sub.join(" · ")}</small></button>
            <div class="q-tools">
              <button type="button" class="icon-btn" data-act="up" title="Move up" ${idx === 0 ? "disabled" : ""}>↑</button>
              <button type="button" class="icon-btn" data-act="down" title="Move down" ${idx === sib.length - 1 ? "disabled" : ""}>↓</button>
              <button type="button" class="icon-btn" data-act="toggle" title="${isOpen ? "Close" : "Edit"}">${isOpen ? "Done" : "Edit"}</button>
              <button type="button" class="icon-btn danger" data-act="delete" title="Delete question">✕</button>
            </div>
          </div>`;
        if (f.broken) html += `<div class="q-warn">This used to be a follow-up to an answer that no longer exists, so drivers were never asked it. It's now asked every time. Delete it if you don't need it.</div>`;
        if (isOpen) html += editor(f);
        const opts = options(f);
        if (opts.length) {
          let n = 0;
          const branches = opts.map((a) => {
            const list = kids(f, a);
            if (!list.length) return "";
            return `<div class="branch"><div class="branch-label">If <strong>${esc(a || "(blank option)")}</strong></div>${list.map((k) => card(k, num + "." + (++n))).join("")}</div>`;
          }).join("");
          html += branches;
          const named = opts.map((a, ai) => [a, ai]).filter(([a]) => a.trim());
          if (named.length) html += `<div class="follow-add"><span>Follow-up question if:</span>${named.map(([a, ai]) => `<button type="button" class="chip-btn" data-act="follow" data-answer="${ai}">+ ${esc(a)}</button>`).join("")}</div>`;
        }
        return html + "</div>";
      }
      function editor(f) {
        const otherSupply = tile.fields.some((x) => x !== f && x.supply);
        let html = `<div class="q-body">
          <div class="field"><label>Question</label><input data-in="label" maxlength="120" value="${esc(f.label)}" placeholder="e.g. How much milk was left?"></div>
          <div class="field"><label>Answer type</label><div class="seg">${TYPES.map(([v, n]) => `<button type="button" data-act="type" data-type="${v}" class="${f.type === v ? "on" : ""}">${n}</button>`).join("")}</div></div>`;
        if (f.type === "choice") {
          html += `<div class="field"><label>Options the driver can tap</label><div class="opt-list">${f.choices.map((c, ci) => `
            <div class="opt-row"><input data-opt="${ci}" value="${esc(c)}" maxlength="60" placeholder="Option ${ci + 1}">
              <button type="button" class="icon-btn" data-act="opt-up" data-i="${ci}" ${ci === 0 ? "disabled" : ""} title="Move up">↑</button>
              <button type="button" class="icon-btn" data-act="opt-down" data-i="${ci}" ${ci === f.choices.length - 1 ? "disabled" : ""} title="Move down">↓</button>
              <button type="button" class="icon-btn danger" data-act="opt-del" data-i="${ci}" title="Remove option">✕</button></div>`).join("")}
            </div><button type="button" class="link-btn" data-act="opt-add">+ Add option</button></div>`;
        }
        html += `<label class="switch-row"><input type="checkbox" data-in="required" ${f.required ? "checked" : ""}> <span><strong>Driver must answer</strong><small>Otherwise they can skip it.</small></span></label>`;
        if ((f.type === "text" || f.type === "number") && (!otherSupply || f.supply)) {
          html += `<label class="switch-row"><input type="checkbox" data-in="supply" ${f.supply ? "checked" : ""}> <span><strong>This is the supply number</strong><small>Shows in the Supply No column on the board, numbers only.</small></span></label>`;
        }
        return html + "</div>";
      }
      function find(el) { const c = el.closest(".q-card"); return c && tile.fields.find((f) => f.key === c.dataset.key); }

      $("q-tree").addEventListener("click", (e) => {
        const btn = e.target.closest("[data-act]");
        if (!btn) return;
        const f = find(btn); if (!f) return;
        const act = btn.dataset.act;
        if (act === "toggle") { open.has(f.key) ? open.delete(f.key) : open.add(f.key); return renderTree(); }
        if (act === "up" || act === "down") {
          const sib = siblings(f), i = sib.indexOf(f), other = sib[act === "up" ? i - 1 : i + 1];
          if (!other) return;
          const a = tile.fields.indexOf(f), b = tile.fields.indexOf(other);
          [tile.fields[a], tile.fields[b]] = [tile.fields[b], tile.fields[a]];
        } else if (act === "delete") {
          const sub = descendants(f);
          const what = f.label ? `"${f.label}"` : "this question";
          if (!confirm(sub.length ? `Delete ${what} and its ${sub.length} follow-up question${sub.length === 1 ? "" : "s"}?` : `Delete ${what}?`)) return;
          removeFields([f, ...sub]);
        } else if (act === "follow") {
          const answer = options(f)[Number(btn.dataset.answer)];
          addQuestion({key: f.key, equals: answer});
          return;
        } else if (act === "type") {
          const to = btn.dataset.type;
          if (to === f.type) return;
          const nextOptions = to === "yes_no" ? ["Yes", "No"] : (to === "choice" ? (f.type === "yes_no" ? ["Yes", "No"] : f.choices) : []);
          const lost = options(f).filter((a) => !nextOptions.includes(a)).flatMap((a) => kids(f, a).flatMap((k) => [k, ...descendants(k)]));
          if (lost.length && !confirm(`Changing the answer type removes ${lost.length} follow-up question${lost.length === 1 ? "" : "s"}. Carry on?`)) return;
          removeFields(lost);
          if (to === "choice") f.choices = nextOptions.length ? nextOptions.slice() : ["", ""];
          f.type = to;
          if (to !== "text" && to !== "number") f.supply = false;
        } else if (act === "opt-add") {
          f.choices.push("");
          renderTree(); changed();
          const inputs = $("q-tree").querySelectorAll(`.q-card[data-key="${CSS.escape(f.key)}"] > .q-body [data-opt]`);
          inputs[inputs.length - 1]?.focus();
          return;
        } else if (act === "opt-del") {
          const i = Number(btn.dataset.i), answer = f.choices[i];
          const lost = kids(f, answer).flatMap((k) => [k, ...descendants(k)]);
          if (lost.length && !confirm(`Remove "${answer}" and its ${lost.length} follow-up question${lost.length === 1 ? "" : "s"}?`)) return;
          removeFields(lost);
          f.choices.splice(i, 1);
        } else if (act === "opt-up" || act === "opt-down") {
          const i = Number(btn.dataset.i), j = act === "opt-up" ? i - 1 : i + 1;
          [f.choices[i], f.choices[j]] = [f.choices[j], f.choices[i]];
        }
        renderTree(); changed();
      });
      $("q-tree").addEventListener("input", (e) => {
        const f = find(e.target); if (!f) return;
        if (e.target.dataset.in === "label") {
          f.label = e.target.value;
          const t = e.target.closest(".q-card").querySelector(".q-label");
          t.textContent = f.label || "Untitled question";
          t.classList.toggle("untitled", !f.label);
          if (!tile.fields.some((x) => x.supply) && /^\\s*supply\\s*(no|number|#)?\\.?\\s*$/i.test(f.label) && (f.type === "text" || f.type === "number")) { f.supply = true; renderTree(); focusLabel(f); }
        } else if (e.target.dataset.opt !== undefined) {
          const i = Number(e.target.dataset.opt), old = f.choices[i];
          f.choices[i] = e.target.value;
          tile.fields.forEach((k) => { if (k.parent && k.parent.key === f.key && k.parent.equals === old) k.parent.equals = e.target.value; });
        }
        changed();
      });
      $("q-tree").addEventListener("change", (e) => {
        const f = find(e.target); if (!f) return;
        if (e.target.dataset.in === "required") f.required = e.target.checked;
        if (e.target.dataset.in === "supply") { tile.fields.forEach((x) => x.supply = false); f.supply = e.target.checked; }
        if (e.target.dataset.opt !== undefined || e.target.dataset.in) { renderTree(); changed(); }
      });
      function focusLabel(f) { $("q-tree").querySelector(`.q-card[data-key="${CSS.escape(f.key)}"] [data-in="label"]`)?.focus(); }
      function addQuestion(parent) {
        const f = {key: "new_" + (++counter), label: "", type: "choice", required: true, choices: ["", ""], supply: false, parent};
        tile.fields.push(f);
        open.add(f.key);
        renderTree(); changed(); focusLabel(f);
      }
      $("q-add-root").addEventListener("click", () => addQuestion(null));

      // ---------- button settings ----------
      function renderSettings() {
        $("t-label").value = tile.label;
        $("t-active").checked = tile.active;
        $("t-note-label").value = tile.note_label;
        $("t-note-required").checked = tile.note_required;
        document.querySelectorAll('#t-receipt input').forEach((r) => r.checked = r.value === tile.receipt_mode);
        const custom = !SWATCHES.includes(tile.button_color.toLowerCase());
        $("t-swatches").innerHTML = SWATCHES.map((c) => `<button type="button" class="swatch${tile.button_color.toLowerCase() === c ? " on" : ""}" data-color="${c}" style="background:${c}" title="${c}"></button>`).join("")
          + `<label class="swatch custom${custom ? " on" : ""}" title="Pick any colour" style="${custom ? "background:" + tile.button_color : ""}"><input type="color" id="t-color" value="${tile.button_color}">+</label>`;
      }
      $("t-label").addEventListener("input", (e) => { tile.label = e.target.value; changed(); });
      $("t-active").addEventListener("change", (e) => { tile.active = e.target.checked; changed(); });
      $("t-note-label").addEventListener("input", (e) => { tile.note_label = e.target.value; changed(); });
      $("t-note-required").addEventListener("change", (e) => { tile.note_required = e.target.checked; changed(); });
      $("t-receipt").addEventListener("change", (e) => { tile.receipt_mode = e.target.value; changed(); });
      $("t-swatches").addEventListener("click", (e) => { const b = e.target.closest("[data-color]"); if (!b) return; tile.button_color = b.dataset.color; renderSettings(); changed(); });
      $("t-swatches").addEventListener("input", (e) => { if (e.target.id !== "t-color") return; tile.button_color = e.target.value; e.target.parentElement.style.background = e.target.value; document.querySelectorAll(".swatch").forEach((s) => s.classList.toggle("on", s.classList.contains("custom"))); changed(); });

      // ---------- live preview ----------
      let pv = {step: -1, answers: {}};
      function visibleQuestions() {
        return ordered().filter((f) => {
          let p = f.parent, child = f;
          while (p) {
            if (pv.answers[p.key] !== p.equals) return false;
            const parent = tile.fields.find((x) => x.key === p.key);
            p = parent && parent.parent;
          }
          return true;
        });
      }
      function preview() {
        const screen = $("p-screen");
        const qs = visibleQuestions();
        const color = tile.button_color;
        if (pv.step < 0) {
          screen.innerHTML = `<div class="p-h">What do you need?</div><button type="button" class="p-tile" style="background:${esc(color)}" data-p="start">${esc(tile.label || "Button text")}</button>${tile.active ? "" : '<div class="p-hidden">Hidden from drivers at the moment</div>'}`;
          return;
        }
        if (pv.step > qs.length) pv.step = qs.length;
        const back = `<div class="p-bar"><button type="button" class="p-back" data-p="back">${pv.step === 0 ? "All options" : "Back"}</button><span>${pv.step < qs.length ? `Question ${pv.step + 1} of ${qs.length}` : "Review"}</span></div><div class="p-title">${esc(tile.label)}</div>`;
        if (pv.step < qs.length) {
          const f = qs[pv.step];
          let body = `<div class="p-q">${esc(f.label || "Untitled question")}${f.required ? "" : ' <span class="p-opt">Optional</span>'}</div>`;
          if (options(f).length) {
            body += options(f).map((a) => `<button type="button" class="p-ans${pv.answers[f.key] === a ? " on" : ""}" data-p="answer" data-v="${esc(a)}">${esc(a || "(blank option)")}</button>`).join("");
            if (!f.required) body += `<button type="button" class="p-skip" data-p="answer" data-v="">Skip</button>`;
          } else {
            body += f.type === "note" ? `<textarea class="p-in" rows="3" placeholder="Type a short note"></textarea>` : `<input class="p-in" ${f.type === "number" || f.supply ? 'inputmode="numeric" placeholder="123"' : 'placeholder="Type here"'}>`;
            body += `<button type="button" class="p-next" data-p="next">Continue</button>`;
          }
          screen.innerHTML = back + body;
        } else {
          const rows = qs.filter((f) => pv.answers[f.key]).map((f) => `<div class="p-row"><span>${esc(f.label)}</span><strong>${esc(pv.answers[f.key])}</strong></div>`).join("");
          screen.innerHTML = back + `<div class="p-review">${rows || '<p>No extra details required.</p>'}<div class="p-note-label">${esc(tile.note_label || (tile.note_required ? "Note" : "Optional note"))}${tile.note_required ? " *" : ""}</div><div class="p-note"></div></div><button type="button" class="p-send" data-p="sent">Send to Dispatch</button>`;
        }
      }
      $("p-screen").addEventListener("click", (e) => {
        const b = e.target.closest("[data-p]"); if (!b) return;
        const qs = visibleQuestions();
        const act = b.dataset.p;
        if (act === "start") { pv = {step: 0, answers: {}}; }
        else if (act === "back") { pv.step -= 1; }
        else if (act === "answer") { pv.answers[qs[pv.step].key] = b.dataset.v; pv.step += 1; }
        else if (act === "next") { pv.answers[qs[pv.step].key] = $("p-screen").querySelector(".p-in").value.trim(); pv.step += 1; }
        else if (act === "sent") {
          const steps = {none: "Sent", ack_only: "Sent → Acknowledged", ack_done: "Sent → Acknowledged → Done"}[tile.receipt_mode];
          $("p-screen").innerHTML = `<div class="p-done">✓ Sent to Dispatch</div><p class="p-small">Driver will see: <strong>${steps}</strong></p><button type="button" class="p-back" data-p="restart">Start again</button>`;
          return;
        } else if (act === "restart") { pv = {step: -1, answers: {}}; }
        preview();
      });
      $("p-restart").addEventListener("click", () => { pv = {step: -1, answers: {}}; preview(); });

      // ---------- saving ----------
      function paintSave(message, kind) {
        $("save-go").disabled = !dirty;
        $("save-discard").hidden = !dirty;
        $("save-bar").classList.toggle("dirty", dirty);
        const state = $("save-state");
        state.className = "save-state" + (kind ? " " + kind : "");
        state.innerHTML = message || (dirty ? "You have unsaved changes" : "All changes saved");
      }
      async function save() {
        if (!dirty) return;
        $("save-go").disabled = true; $("save-go").textContent = "Saving…";
        const payload = {
          label: tile.label, button_color: tile.button_color, active: tile.active, receipt_mode: tile.receipt_mode,
          note_label: tile.note_label, note_required: tile.note_required,
          fields: ordered().map((f) => ({key: f.key, label: f.label, type: f.type, required: f.required, choices: f.type === "choice" ? f.choices : [], supply: !!f.supply, parent: f.parent})),
        };
        try {
          const response = await fetch(SAVE_URL, {method: "POST", headers: {"Content-Type": "application/json", "X-Requested-With": "fetch"}, body: JSON.stringify(payload)});
          const result = await response.json();
          $("save-go").textContent = "Save";
          if (!result.ok) { $("save-go").disabled = false; return paintSave("Not saved: " + result.errors.map(esc).join(" "), "bad"); }
          const openLabels = new Set(tile.fields.filter((f) => open.has(f.key)).map((f) => f.label));
          load(result.tile);
          open = new Set(tile.fields.filter((f) => openLabels.has(f.label)).map((f) => f.key));
          Object.assign(original, result.tile);
          dirty = false; renderAll(); paintSave("Saved ✓", "good");
        } catch (err) {
          $("save-go").textContent = "Save"; $("save-go").disabled = false;
          paintSave("Couldn't save. Check your connection and try again.", "bad");
        }
      }
      $("save-go").addEventListener("click", save);
      $("save-discard").addEventListener("click", () => {
        if (!confirm("Undo all changes since the last save?")) return;
        load(original); open.clear(); dirty = false; renderAll(); paintSave();
      });
      document.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); save(); } });
      window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
      document.querySelectorAll("[data-guard]").forEach((form) => form.addEventListener("submit", (e) => {
        if (dirty && !confirm("You have unsaved changes. Leave without saving them?")) { e.preventDefault(); e.stopImmediatePropagation(); return; }
        dirty = false;
      }, true));

      function renderAll() { renderSettings(); renderTree(); preview(); }
      load(original); renderAll(); paintSave();
    })();
    </script>
    """
    return render_page("Edit request button", body, tile=tile, receipt_choices=RECEIPT_CHOICES)


RECEIPT_CHOICES = [
    ("none", "Sent", "Nothing more. Good for FYI notes Dispatch doesn't need to answer."),
    ("ack_only", "Sent → Acknowledged", "Dispatch taps Acknowledge and the driver sees it's been seen."),
    ("ack_done", "Sent → Acknowledged → Done", "For jobs Dispatch carries out, like CIP changes."),
]
TILE_FIELD_TYPES = {"choice", "yes_no", "text", "number", "note"}
FIELD_NAME_PATTERN = re.compile(r"^[a-z0-9_]{1,60}$")


def clean_tile_payload(payload, existing_schema):
    """Check a request button sent by the editor and turn it into what's stored.

    The editor sends the questions in the order drivers meet them, each with a
    temporary key. Follow-ups point at their parent's key and the answer that
    triggers them. Returns (label, colour, active, schema, errors).
    """
    errors = []
    label = str(payload.get("label") or "").strip()[:60]
    if not label:
        errors.append("Give the button some text.")
    color = sanitize_color(payload.get("button_color"))
    active = 1 if payload.get("active") else 0
    receipt = payload.get("receipt_mode") if payload.get("receipt_mode") in {"none", "ack_only", "ack_done"} else "none"
    existing_names = {f.get("name") for f in existing_schema.get("fields", [])}
    raw_fields = payload.get("fields") or []
    if not isinstance(raw_fields, list) or len(raw_fields) > 40:
        return label, color, active, None, ["Too many questions (40 at most)."]
    fields, key_to_field, used = [], {}, set()
    supply_taken = False
    for number, raw in enumerate(raw_fields, start=1):
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("label") or "").strip()[:120]
        kind = raw.get("type") if raw.get("type") in TILE_FIELD_TYPES else "choice"
        if not text:
            errors.append(f"Question {number} has no text.")
            text = f"Question {number}"
        field = {"label": text, "type": kind, "required": bool(raw.get("required"))}
        if kind == "choice":
            seen, choices = set(), []
            for choice in raw.get("choices") or []:
                choice = str(choice).strip()[:60]
                if choice and choice.lower() not in seen:
                    seen.add(choice.lower())
                    choices.append(choice)
                elif choice:
                    errors.append(f'"{text}" has "{choice}" twice.')
            if not choices:
                errors.append(f'"{text}" needs at least one option.')
            if len(choices) > 30:
                errors.append(f'"{text}" has too many options (30 at most).')
            field["choices"] = choices
        key = str(raw.get("key") or "")
        if raw.get("supply") and kind in {"text", "number"} and not supply_taken:
            name = "supply_number"
            supply_taken = True
        elif key in existing_names and FIELD_NAME_PATTERN.match(key) and key not in used and key != "supply_number":
            name = key
        else:
            base = slugify_key(text)[:50] or "question"
            if base == "supply_number":
                base = "supply_number_text"
            name, suffix = base, 2
            while name in used or (name in existing_names and name != key):
                name = f"{base}_{suffix}"
                suffix += 1
        used.add(name)
        field["id"] = field["name"] = name
        parent = raw.get("parent")
        if parent:
            controller = key_to_field.get(str(parent.get("key") or ""))
            answer = str(parent.get("equals") or "").strip()
            answers = ["Yes", "No"] if controller and controller["type"] == "yes_no" else (controller or {}).get("choices", [])
            if controller and answer in answers:
                field["show_when"] = {"field": controller["name"], "equals": answer}
            else:
                errors.append(f'Follow-up "{text}" is linked to an answer that no longer exists.')
        key_to_field[key] = field
        fields.append(field)
    schema = {k: v for k, v in existing_schema.items() if k not in {"fields", "receipt_mode", "note_label", "note_required"}}
    schema.update({"version": 2, "receipt_mode": receipt, "fields": fields})
    note_label = str(payload.get("note_label") or "").strip()[:60]
    if note_label:
        schema["note_label"] = note_label
    if payload.get("note_required"):
        schema["note_required"] = True
    return label, color, active, schema, errors


@app.route("/admin/request-types/<int:type_id>/save", methods=["POST"])
@roles_required("admin")
def admin_save_request_type(type_id):
    item = get_request_type_admin(type_id)
    payload = request.get_json(silent=True) or {}
    label, color, active, schema, errors = clean_tile_payload(payload, item["form_schema"])
    if errors:
        return jsonify(ok=False, errors=errors[:6])
    try:
        execute(
            "UPDATE request_types SET label = ?, button_color = ?, active = ?, form_schema = ? WHERE id = ?",
            (label, color, active, json.dumps(schema), type_id),
        )
    except IntegrityError:
        return jsonify(ok=False, errors=[f'Another button is already called "{label}".'])
    saved = get_request_type_admin(type_id)
    return jsonify(ok=True, tile={
        "id": saved["id"],
        "label": saved["label"],
        "button_color": saved["button_color"],
        "active": bool(saved["active"]),
        "receipt_mode": saved["receipt_mode"],
        "note_label": saved["form_schema"].get("note_label") or "",
        "note_required": bool(saved["form_schema"].get("note_required")),
        "fields": saved["form_schema"].get("fields", []),
    })


@app.route("/admin/request-types/<int:type_id>/move/<direction>", methods=["POST"])
@roles_required("admin")
def admin_move_request_type(type_id, direction):
    """Move a button up or down the driver's list, then renumber them all 10, 20, 30..."""
    ids = [row["id"] for row in request_type_options(active_only=False)]
    if type_id in ids and direction in {"up", "down"}:
        i = ids.index(type_id)
        j = i - 1 if direction == "up" else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
        for position, row_id in enumerate(ids, start=1):
            execute("UPDATE request_types SET sort_order = ? WHERE id = ?", (position * 10, row_id))
    return redirect(url_for("admin_dashboard") + "#buttons")


@app.route("/admin/request-types/<int:type_id>/visibility", methods=["POST"])
@roles_required("admin")
def admin_toggle_request_type(type_id):
    row = query_one("SELECT label, active FROM request_types WHERE id = ?", (type_id,))
    if not row:
        abort(404)
    execute("UPDATE request_types SET active = ? WHERE id = ?", (0 if row["active"] else 1, type_id))
    flash(f'"{row["label"]}" is now {"hidden from" if row["active"] else "showing to"} drivers.')
    return redirect(url_for("admin_dashboard") + "#buttons")


@app.route("/admin/request-types/<int:type_id>/update", methods=["POST"])
@roles_required("admin")
def admin_update_request_type(type_id):
    existing = query_one("SELECT form_schema FROM request_types WHERE id = ?", (type_id,))
    if not existing:
        abort(404)
    execute(
        """
        UPDATE request_types
        SET label = ?, sort_order = ?, button_color = ?, form_schema = ?, active = ?
        WHERE id = ?
        """,
        (
            request.form.get("label", "").strip(),
            int(request.form.get("sort_order") or 100),
            sanitize_color(request.form.get("button_color")),
            schema_with_receipt(existing["form_schema"], request.form.get("receipt_mode", "none")),
            1 if request.form.get("active") else 0,
            type_id,
        ),
    )
    flash("Request button updated.")
    return redirect(url_for("admin_edit_request_type", type_id=type_id))


@app.route("/admin/request-types/<int:type_id>/duplicate", methods=["POST"])
@roles_required("admin")
def admin_duplicate_request_type(type_id):
    item = get_request_type_admin(type_id)
    label = f"{item['label']} Copy"
    sort_order = int(item.get("sort_order") or 100) + 1
    with get_db() as db:
        cursor = db.execute("INSERT INTO request_types (label, sort_order, active, button_color, form_schema) VALUES (?, ?, 0, ?, ?)", (label, sort_order, item["button_color"], json.dumps(item["form_schema"])))
        new_id = cursor.lastrowid
    flash("Copy made. It's hidden from drivers until you tick Show this button to drivers and Save.")
    return redirect(url_for("admin_edit_request_type", type_id=new_id))


@app.route("/admin/request-types/<int:type_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_request_type(type_id):
    execute("DELETE FROM request_types WHERE id = ?", (type_id,))
    flash("Button deleted. Requests already sent keep their details.")
    return redirect(url_for("admin_dashboard") + "#buttons")


def choices_from_form():
    return [
        line.strip()
        for line in request.form.get("choices", "").splitlines()
        if line.strip()
    ]


def save_request_schema(type_id, schema):
    execute(
        "UPDATE request_types SET form_schema = ? WHERE id = ?",
        (json.dumps(schema), type_id),
    )


@app.route("/admin/request-types/<int:type_id>/fields/add", methods=["POST"])
@roles_required("admin")
def admin_add_request_field(type_id):
    item = get_request_type_admin(type_id)
    label = request.form.get("label", "").strip()
    if not label:
        flash("Field label is required.")
        return redirect(url_for("admin_edit_request_type", type_id=type_id))
    field_type = request.form.get("type", "choice")
    allowed_types = {"choice", "yes_no", "text", "number", "note"}
    base_name = slugify_key(label) or "question"
    used_names = {field.get("name") for field in item["form_schema"].get("fields", [])}
    field_name = base_name
    suffix = 2
    while field_name in used_names:
        field_name = f"{base_name}_{suffix}"
        suffix += 1
    field = {"id": field_name, "name": field_name, "label": label, "type": field_type if field_type in allowed_types else "choice", "required": bool(request.form.get("required"))}
    if field["type"] == "choice": field["choices"] = choices_from_form()
    condition_field = request.form.get("condition_field", "").strip()
    condition_equals = request.form.get("condition_equals", "").strip()
    if condition_field and condition_equals: field["show_when"] = {"field": condition_field, "equals": condition_equals}
    item["form_schema"].setdefault("fields", []).append(field)
    save_request_schema(type_id, item["form_schema"])
    flash("Field added.")
    return redirect(url_for("admin_edit_request_type", type_id=type_id))


@app.route("/admin/request-types/<int:type_id>/fields/<int:field_index>/update", methods=["POST"])
@roles_required("admin")
def admin_update_request_field(type_id, field_index):
    item = get_request_type_admin(type_id)
    fields = item["form_schema"].setdefault("fields", [])
    if field_index < 0 or field_index >= len(fields):
        abort(404)
    existing_field = fields[field_index]
    field_type = request.form.get("type", "choice")
    allowed_types = {"choice", "yes_no", "text", "number", "note"}
    stable_name = existing_field.get("name") or slugify_key(existing_field.get("label", "question"))
    fields[field_index] = {"id": existing_field.get("id", stable_name), "name": stable_name, "label": request.form.get("label", "").strip() or "Question", "type": field_type if field_type in allowed_types else "choice", "required": bool(request.form.get("required"))}
    if fields[field_index]["type"] == "choice": fields[field_index]["choices"] = choices_from_form()
    condition_field = request.form.get("condition_field", "").strip()
    condition_equals = request.form.get("condition_equals", "").strip()
    if condition_field and condition_equals: fields[field_index]["show_when"] = {"field": condition_field, "equals": condition_equals}
    save_request_schema(type_id, item["form_schema"])
    flash("Field updated.")
    return redirect(url_for("admin_edit_request_type", type_id=type_id))


@app.route("/admin/request-types/<int:type_id>/fields/<int:field_index>/move/<direction>", methods=["POST"])
@roles_required("admin")
def admin_move_request_field(type_id, field_index, direction):
    item = get_request_type_admin(type_id)
    fields = item["form_schema"].setdefault("fields", [])
    target = field_index - 1 if direction == "up" else field_index + 1
    if 0 <= field_index < len(fields) and 0 <= target < len(fields):
        fields[field_index], fields[target] = fields[target], fields[field_index]
        save_request_schema(type_id, item["form_schema"])
    return redirect(url_for("admin_edit_request_type", type_id=type_id))


@app.route("/admin/request-types/<int:type_id>/fields/<int:field_index>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_request_field(type_id, field_index):
    item = get_request_type_admin(type_id)
    fields = item["form_schema"].setdefault("fields", [])
    if field_index < 0 or field_index >= len(fields):
        abort(404)
    fields.pop(field_index)
    save_request_schema(type_id, item["form_schema"])
    flash("Field deleted.")
    return redirect(url_for("admin_edit_request_type", type_id=type_id))


@app.route("/admin/groups/create", methods=["POST"])
@roles_required("admin")
def admin_create_group():
    name = request.form.get("name", "").strip()
    sort_order = int(request.form.get("sort_order") or 100)
    if name:
        try:
            execute(
                "INSERT INTO dispatcher_groups (name, sort_order, active) VALUES (?, ?, 1)",
                (name, sort_order),
            )
            flash("Region added.")
        except IntegrityError:
            flash("There's already a region with that name.")
    return redirect(url_for("admin_dashboard") + "#setup")


@app.route("/admin/groups/<int:group_id>/update", methods=["POST"])
@roles_required("admin")
def admin_update_group(group_id):
    execute(
        "UPDATE dispatcher_groups SET name = ?, sort_order = ?, active = ? WHERE id = ?",
        (
            request.form.get("name", "").strip(),
            int(request.form.get("sort_order") or 100),
            1 if request.form.get("active") else 0,
            group_id,
        ),
    )
    flash("Region updated.")
    return redirect(url_for("admin_dashboard") + "#setup")


@app.route("/admin/groups/<int:group_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_group(group_id):
    group = query_one("SELECT id, name FROM dispatcher_groups WHERE id = ?", (group_id,))
    if not group:
        abort(404)
    execute("DELETE FROM dispatcher_groups WHERE id = ?", (group_id,))
    flash(f"Region {group['name']} deleted. Requests already sent are kept.")
    return redirect(url_for("admin_dashboard") + "#queues")


def replace_desk_profile_groups(db, profile_id, group_ids):
    db.execute("DELETE FROM desk_profile_groups WHERE desk_profile_id = ?", (profile_id,))
    for group_id in group_ids:
        db.execute(
            """
            INSERT OR IGNORE INTO desk_profile_groups
                (desk_profile_id, dispatcher_group_id)
            VALUES (?, ?)
            """,
            (profile_id, group_id),
        )


@app.route("/admin/desk-profiles/create", methods=["POST"])
@roles_required("admin")
def admin_create_desk_profile():
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    sort_order = int(request.form.get("sort_order") or 100)
    group_ids = request.form.getlist("group_id")
    if not name:
        flash("Desk profile name is required.")
        return redirect(url_for("admin_dashboard") + "#desk-profiles")
    try:
        with closing(get_db()) as db:
            cur = db.execute(
                """
                INSERT INTO desk_profiles
                    (name, description, is_default, active, sort_order)
                VALUES (?, ?, ?, 1, ?)
                """,
                (name, description, 0, sort_order),
            )
            replace_desk_profile_groups(db, cur.lastrowid, group_ids)
            db.commit()
        flash("Desk added.")
    except IntegrityError:
        flash("That desk profile already exists.")
    return redirect(url_for("admin_dashboard") + "#desk-profiles")


@app.route("/admin/desk-profiles/<int:profile_id>/update", methods=["POST"])
@roles_required("admin")
def admin_update_desk_profile(profile_id):
    with closing(get_db()) as db:
        profile = db.execute("SELECT id FROM desk_profiles WHERE id = ?", (profile_id,)).fetchone()
        if not profile:
            abort(404)
        is_default = 0
        db.execute(
            """
            UPDATE desk_profiles
            SET name = ?, description = ?, sort_order = ?, active = ?, is_default = ?
            WHERE id = ?
            """,
            (
                request.form.get("name", "").strip(),
                request.form.get("description", "").strip(),
                int(request.form.get("sort_order") or 100),
                1 if request.form.get("active") else 0,
                is_default,
                profile_id,
            ),
        )
        replace_desk_profile_groups(db, profile_id, request.form.getlist("group_id"))
        db.commit()
    flash("Desk updated.")
    return redirect(url_for("admin_dashboard") + "#desk-profiles")


@app.route("/admin/desk-profiles/<int:profile_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_desk_profile(profile_id):
    execute("DELETE FROM desk_profiles WHERE id = ?", (profile_id,))
    flash("Desk deleted.")
    return redirect(url_for("admin_dashboard") + "#desk-profiles")


@app.route("/admin/depots/create", methods=["POST"])
@roles_required("admin")
def admin_create_depot():
    name = request.form.get("name", "").strip()
    group_id = request.form.get("dispatcher_group_id") or None
    sort_order = int(request.form.get("sort_order") or 100)
    if name:
        try:
            execute(
                """
                INSERT INTO depots
                    (name, dispatcher_group_id, sort_order, active)
                VALUES (?, ?, ?, 1)
                """,
                (name, group_id, sort_order),
            )
            flash("Depot added.")
        except IntegrityError:
            flash("That depot already exists.")
    return redirect(url_for("admin_dashboard") + "#setup")


@app.route("/admin/depots/<int:depot_id>/update", methods=["POST"])
@roles_required("admin")
def admin_update_depot(depot_id):
    execute(
        """
        UPDATE depots
        SET name = ?, dispatcher_group_id = ?, sort_order = ?, active = ?
        WHERE id = ?
        """,
        (
            request.form.get("name", "").strip(),
            request.form.get("dispatcher_group_id") or None,
            int(request.form.get("sort_order") or 100),
            1 if request.form.get("active") else 0,
            depot_id,
        ),
    )
    flash("Depot updated.")
    return redirect(url_for("admin_dashboard") + "#setup")


@app.route("/admin/depots/<int:depot_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_depot(depot_id):
    depot = query_one("SELECT id, name FROM depots WHERE id = ?", (depot_id,))
    if not depot:
        abort(404)
    execute("DELETE FROM depots WHERE id = ?", (depot_id,))
    flash(f"Depot {depot['name']} deleted. Existing request history is kept.")
    return redirect(url_for("admin_dashboard") + "#depots")


if __name__ == "__main__":
    init_db()
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), debug=True)
