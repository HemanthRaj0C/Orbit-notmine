-- Migration 001: Orbit baseline schema (the schema.sql of Orbit 1.0).
-- All tables use INTEGER timestamps (Unix epoch seconds).
-- Applied by storage/migrations/__init__.py inside one BEGIN IMMEDIATE
-- transaction, then PRAGMA user_version = 1. Databases created before
-- versioning (user_version 0) are reshaped to exactly this schema by
-- 001_baseline.py, which runs right after this file in the same transaction.
-- NEVER edit a released migration: add a new NNN_name.sql instead.

-- ─────────────────────────────────────────────────────────────────────────────
-- Raw per-process events (high-frequency, retained max 48 hours)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   INTEGER NOT NULL,       -- Unix epoch seconds
    app_name    TEXT    NOT NULL,       -- process name (e.g. "firefox")
    pid         INTEGER,                -- PID at time of snapshot
    event_type  TEXT    NOT NULL,       -- 'foreground' | 'sync' | 'network' | 'wake' | 'idle'
    cpu_pct     REAL    DEFAULT 0.0,    -- cpu_percent() from psutil
    net_bytes   INTEGER DEFAULT NULL,   -- per-app network bytes this interval (NULL = not measured)
    battery_pct REAL    DEFAULT NULL,   -- system battery % at snapshot time (NULL when no battery)
    io_bytes    INTEGER DEFAULT NULL,   -- per-app disk read+write bytes since previous cycle
    on_ac       INTEGER DEFAULT NULL    -- 1 on AC power, 0 on battery, NULL unknown
);

CREATE INDEX IF NOT EXISTS idx_events_time    ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_app     ON events(app_name);
CREATE INDEX IF NOT EXISTS idx_events_app_ts  ON events(app_name, timestamp);

-- ─────────────────────────────────────────────────────────────────────────────
-- Hourly aggregated data (permanent long-term store, replaces raw events >48h)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events_hourly (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    hour_bucket         INTEGER NOT NULL,   -- Unix epoch of the hour floor (e.g. 1720000000)
    app_name            TEXT    NOT NULL,
    avg_cpu_pct         REAL    DEFAULT 0.0,
    total_net_bytes     INTEGER DEFAULT 0,
    avg_battery_drain   REAL    DEFAULT NULL,   -- battery % lost during the bucket (first - last reading)
    event_count         INTEGER DEFAULT 0,
    avg_battery_pct     REAL    DEFAULT NULL,   -- mean battery level during the bucket
    UNIQUE(hour_bucket, app_name)           -- prevent duplicate aggregation runs
);

CREATE INDEX IF NOT EXISTS idx_hourly_app  ON events_hourly(app_name);
CREATE INDEX IF NOT EXISTS idx_hourly_time ON events_hourly(hour_bucket);

-- ─────────────────────────────────────────────────────────────────────────────
-- Per-app user correction bias (the personalization layer — no retraining)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS user_corrections (
    app_name            TEXT    PRIMARY KEY COLLATE NOCASE,
    correction_factor   REAL    DEFAULT 1.0,    -- multiplier applied to model proba at inference (>1=protect, <1=throttle)
    observation_count   INTEGER DEFAULT 0,      -- how many override commands have been applied
    last_updated_ts     INTEGER,                 -- Unix epoch of last update
    mode                TEXT    DEFAULT NULL     -- 'always-allow' | 'always-throttle' | NULL (soft factor only)
);

-- ─────────────────────────────────────────────────────────────────────────────
-- Full audit log of every policy decision (powers `orbit explain <app>`)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS action_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       INTEGER NOT NULL,
    app_name        TEXT    NOT NULL,
    pid             INTEGER,                -- process ID at time of decision
    predicted_label TEXT,                   -- 'active_needed' | 'idle_likely' | 'background_unused'
    confidence      REAL,                   -- corrected model confidence at decision time
    action_taken    TEXT    NOT NULL,       -- 'allow' | 'throttle' | 'skip'
    reason          TEXT,                   -- human-readable explanation (for CLI explain)
    shadow_mode     INTEGER DEFAULT 1,      -- 1 = shadow mode (enforcer NOT called), 0 = enforced
    battery_before  REAL,                   -- battery % before action (for evaluation)
    battery_after   REAL,                   -- battery % after next cycle (for evaluation)
    reverted        INTEGER DEFAULT 0,      -- 1 if user ran `powerlayer override <app>`
    enforcer_cmd    TEXT                    -- exact tc/cgroup command run (for explain)
);

CREATE INDEX IF NOT EXISTS idx_action_app  ON action_log(app_name);
CREATE INDEX IF NOT EXISTS idx_action_time ON action_log(timestamp);

-- ─────────────────────────────────────────────────────────────────────────────
-- Restrictions currently applied to the system (crash-safe recovery)
-- Every throttle writes a row BEFORE touching the system; release deletes it.
-- On startup (and in `--cleanup`, used by systemd ExecStopPost) every row is
-- undone, so a crash / SIGKILL can never leave an app throttled forever.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS active_restrictions (
    target      TEXT    PRIMARY KEY,     -- 'unit:<name>' | 'pid:<pid>:<starttime>' | 'net:<iface>'
    kind        TEXT    NOT NULL,        -- 'systemd' | 'cgroup' | 'net'
    app_name    TEXT,
    applied_ts  INTEGER NOT NULL,
    undo        TEXT                     -- JSON describing how to restore the previous state
);

-- ─────────────────────────────────────────────────────────────────────────────
-- Daemon heartbeat (single row). The tray / CLI read this instead of guessing.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS daemon_health (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    pid             INTEGER,
    started_ts      INTEGER,
    last_cycle_ts   INTEGER,
    cycle           INTEGER,
    shadow_mode     INTEGER,
    capabilities    TEXT,                -- JSON: foreground/idle/cpu/net providers
    throttled_apps  TEXT,                -- JSON list of app names currently throttled
    battery_pct     REAL,
    on_ac           INTEGER,
    errors          INTEGER DEFAULT 0,
    message         TEXT
);
