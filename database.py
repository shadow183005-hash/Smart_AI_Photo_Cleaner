"""
SQLite storage for Smart AI Photo Cleaner.

One database file (data/photo_cleaner.db) holds everything the app needs to
remember between runs:

  settings        user preferences (scan frequency, auto sync, thresholds ...)
  devices         paired Android phones (token stored only as a SHA-256 hash)
  pairing_codes   short-lived 6-digit codes shown on the dashboard
  photos          one row per gallery photo, with metadata and sync/scan status
  photo_analysis  hash cache: analysis results keyed by the file's SHA-256
  photo_quality   blur / brightness / contrast / resolution flags per photo
  photo_matches   exact-duplicate and similar-photo pairs
  sync_runs       history of every synchronisation
  uploads         resumable transfers in progress
  scan_runs       history of every scan
  event_log       messages and errors shown on the dashboard

Every multi-step change runs inside a transaction (`with transaction() as db:`).
"""
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("PHOTO_CLEANER_DATA", os.path.join(BASE_DIR, "data"))
DB_PATH = os.path.join(DATA_DIR, "photo_cleaner.db")

SCHEMA_VERSION = 1

DEFAULT_SETTINGS = {
    "auto_sync": "0",              # automatic synchronisation ON/OFF
    "scan_frequency": "manual",    # manual, 5m, 30m, 1h, 6h, 12h, 24h, weekly
    "auto_scan_after_sync": "1",   # scan new photos as soon as a sync finishes
    "auto_sync_scope": "new",      # what automatic sync fetches: new | all
    "wifi_only": "1",              # phone syncs only on Wi-Fi
    "similarity_threshold": "10",  # max pHash Hamming distance for "similar"
    "blur_threshold": "100",       # Laplacian variance below this = blurry
    "large_file_mb": "2",          # files above this size count as large
    "dark_threshold": "40",        # mean brightness below this = too dark
    "bright_threshold": "220",     # mean brightness above this = too bright
    "low_contrast_threshold": "25",  # brightness std-dev below this = low contrast
    "min_megapixels": "0.3",       # below this = low resolution
    "next_run_at": "",             # ISO time of the next scheduled run
    "last_run_at": "",             # ISO time of the last scheduled run
    "last_successful_sync_at": "",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    id                 TEXT PRIMARY KEY,           -- random UUID
    name               TEXT NOT NULL,
    model              TEXT,
    android_version    TEXT,
    app_version        TEXT,
    token_hash         TEXT NOT NULL UNIQUE,       -- SHA-256 of the bearer token
    paired_at          TEXT NOT NULL,
    new_photo_baseline TEXT NOT NULL,              -- photos added after this count as "new"
    last_seen          TEXT,
    last_ip            TEXT,
    permission_status  TEXT DEFAULT 'unknown',     -- full | partial | denied | unknown
    network            TEXT DEFAULT 'unknown',     -- wifi | cellular | none | unknown
    phone_photo_count  INTEGER DEFAULT 0,
    pending_command    TEXT,                       -- new | all | selected | NULL
    pending_sync_id    INTEGER,
    is_active          INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS pairing_codes (
    code        TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    used        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS photos (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id      TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    media_id       TEXT NOT NULL,                  -- MediaStore _ID on the phone
    filename       TEXT NOT NULL,
    mime_type      TEXT,
    size_bytes     INTEGER,
    width          INTEGER,
    height         INTEGER,
    date_added     INTEGER,                        -- seconds since epoch (phone clock)
    date_modified  INTEGER,
    content_uri    TEXT,
    sha256         TEXT,
    local_path     TEXT,                           -- relative to the data folder
    thumb_path     TEXT,
    sync_status    TEXT NOT NULL DEFAULT 'available',
        -- available | requested | synced | modified | failed | deleted_on_device | removed_locally
    scan_status    TEXT NOT NULL DEFAULT 'not_synced',
        -- not_synced | pending | scanned | error
    version        INTEGER NOT NULL DEFAULT 1,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    last_seen_sync INTEGER,                        -- id of the last sync whose manifest listed it
    synced_at      TEXT,
    scanned_at     TEXT,
    last_error     TEXT,
    UNIQUE (device_id, media_id)
);
CREATE INDEX IF NOT EXISTS idx_photos_sha256      ON photos(sha256);
CREATE INDEX IF NOT EXISTS idx_photos_sync_status ON photos(sync_status);
CREATE INDEX IF NOT EXISTS idx_photos_scan_status ON photos(scan_status);
CREATE INDEX IF NOT EXISTS idx_photos_date_added  ON photos(date_added);

CREATE TABLE IF NOT EXISTS photo_analysis (       -- hash cache, one row per unique file content
    sha256          TEXT PRIMARY KEY,
    phash           TEXT,                          -- 64-bit perceptual hash as 16 hex chars
    blur_variance   REAL,
    brightness      REAL,
    contrast        REAL,
    width           INTEGER,
    height          INTEGER,
    size_bytes      INTEGER,
    engine_version  INTEGER NOT NULL,
    analyzed_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger            TEXT NOT NULL,              -- schedule | manual | after_sync | upload_page
    started_at         TEXT NOT NULL,
    finished_at        TEXT,
    status             TEXT NOT NULL,              -- running | success | failed
    photos_scanned     INTEGER DEFAULT 0,
    cache_hits         INTEGER DEFAULT 0,
    duplicates_found   INTEGER DEFAULT 0,
    similar_found      INTEGER DEFAULT 0,
    blurry_found       INTEGER DEFAULT 0,
    low_quality_found  INTEGER DEFAULT 0,
    error              TEXT
);

CREATE TABLE IF NOT EXISTS photo_quality (
    photo_id         INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    is_blurry        INTEGER NOT NULL DEFAULT 0,
    is_dark          INTEGER NOT NULL DEFAULT 0,
    is_bright        INTEGER NOT NULL DEFAULT 0,
    is_low_contrast  INTEGER NOT NULL DEFAULT 0,
    is_low_res       INTEGER NOT NULL DEFAULT 0,
    is_large         INTEGER NOT NULL DEFAULT 0,
    scan_id          INTEGER REFERENCES scan_runs(id) ON DELETE SET NULL,
    evaluated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quality_blurry ON photo_quality(is_blurry);

CREATE TABLE IF NOT EXISTS photo_matches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_a      INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    photo_b      INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    match_type   TEXT NOT NULL,                    -- exact | similar
    distance     INTEGER NOT NULL,                 -- 0 for exact duplicates
    scan_id      INTEGER REFERENCES scan_runs(id) ON DELETE SET NULL,
    detected_at  TEXT NOT NULL,
    CHECK (photo_a < photo_b),
    UNIQUE (photo_a, photo_b)
);
CREATE INDEX IF NOT EXISTS idx_matches_type ON photo_matches(match_type);

CREATE TABLE IF NOT EXISTS sync_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id        TEXT REFERENCES devices(id) ON DELETE SET NULL,
    mode             TEXT NOT NULL,                -- new | all | selected
    trigger          TEXT NOT NULL,                -- schedule | manual | device
    status           TEXT NOT NULL,                -- requested | running | success | partial | failed | timeout | skipped
    requested_at     TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT,
    photos_offered   INTEGER DEFAULT 0,
    photos_needed    INTEGER DEFAULT 0,
    photos_uploaded  INTEGER DEFAULT 0,
    photos_skipped   INTEGER DEFAULT 0,
    photos_failed    INTEGER DEFAULT 0,
    photos_deleted   INTEGER DEFAULT 0,
    photos_modified  INTEGER DEFAULT 0,
    bytes_received   INTEGER DEFAULT 0,
    last_activity_at TEXT,
    error            TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_runs_status ON sync_runs(status);

CREATE TABLE IF NOT EXISTS uploads (
    id               TEXT PRIMARY KEY,             -- random upload id
    device_id        TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    photo_id         INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    sync_id          INTEGER REFERENCES sync_runs(id) ON DELETE SET NULL,
    expected_size    INTEGER NOT NULL,
    expected_sha256  TEXT NOT NULL,
    received_bytes   INTEGER NOT NULL DEFAULT 0,
    temp_path        TEXT NOT NULL,
    status           TEXT NOT NULL,                -- open | complete | failed
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uploads_photo ON uploads(photo_id, status);

CREATE TABLE IF NOT EXISTS event_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    level    TEXT NOT NULL,                        -- info | warning | error
    source   TEXT NOT NULL,                        -- sync | scan | scheduler | device | settings
    message  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_log_ts ON event_log(ts);
"""

_init_lock = threading.Lock()
_initialized = False


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value):
    if not value:
        return None
    return datetime.fromisoformat(value)


def connect():
    """A new connection for the calling thread (Flask threads + scheduler + workers)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def transaction():
    """`with transaction() as db:` – commits on success, rolls back on any error."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def query(sql, params=()):
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def query_one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else None


MIGRATIONS = [
    # (table, column, definition) – columns added after the first release
    ("photos", "last_seen_sync", "INTEGER"),
    ("sync_runs", "last_activity_at", "TEXT"),
]


def _migrate(conn):
    for table, column, definition in MIGRATIONS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    global _initialized
    with _init_lock:
        if _initialized:
            return
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            _migrate(conn)
            if not conn.execute("SELECT 1 FROM schema_version").fetchone():
                conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
            ts = now_iso()
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute("INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                             (key, value, ts))
        finally:
            conn.close()
        _initialized = True


# ------------------------------------------------------------------ settings
def get_settings():
    return {r["key"]: r["value"] for r in query("SELECT key, value FROM settings")}


def get_setting(key, default=None):
    row = query_one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_settings(values, db=None):
    ts = now_iso()
    sql = ("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
           "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at")
    if db is not None:
        for k, v in values.items():
            db.execute(sql, (k, str(v), ts))
        return
    with transaction() as conn:
        for k, v in values.items():
            conn.execute(sql, (k, str(v), ts))


# ------------------------------------------------------------------ event log
def log_event(source, message, level="info", db=None):
    sql = "INSERT INTO event_log (ts, level, source, message) VALUES (?, ?, ?, ?)"
    params = (now_iso(), level, source, message[:1000])
    if db is not None:
        db.execute(sql, params)
        return
    conn = connect()
    try:
        conn.execute(sql, params)
    finally:
        conn.close()
