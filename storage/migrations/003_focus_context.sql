-- Migration 003: observation-only signals (Phase 2, group G2).
-- Nothing in these tables is read by the policy engine or the model yet.

-- ─────────────────────────────────────────────────────────────────────────────
-- Focus history (task 3.1, data part): one row per uninterrupted stint of an
-- app owning the focused window. Written only on transitions (never per cycle):
--   * focused app changes (or its fullscreen state changes) → close + open
--   * user idle beyond learning.idle_gap_seconds, screen locked, or the focused
--     window can't be detected → close, open nothing until focus is known again
--   * a row left open by a crash is closed at the daemon's last heartbeat
-- ended_at IS NULL = the stint is still running. Times are Unix epoch seconds.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS focus_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    app_name    TEXT    NOT NULL,          -- app name (collector/appid.py), e.g. 'zen'
    app_key     TEXT,                      -- app identity key (unit / process tree)
    pid         INTEGER,                   -- focused window's pid when the stint started
    started_at  INTEGER NOT NULL,
    ended_at    INTEGER DEFAULT NULL,
    fullscreen  INTEGER NOT NULL DEFAULT 0, -- 1 = the window was fullscreen for this stint
    source      TEXT                       -- foreground provider: hyprland | sway | kde | gnome | x11 | …
);

CREATE INDEX IF NOT EXISTS idx_focus_app     ON focus_events(app_name);
CREATE INDEX IF NOT EXISTS idx_focus_started ON focus_events(started_at);
CREATE INDEX IF NOT EXISTS idx_focus_open    ON focus_events(ended_at);

-- ─────────────────────────────────────────────────────────────────────────────
-- Context samples (task 3.2): the daemon builds a Context every cycle; the
-- LATEST one is written here at most once per minute (a snapshot, not an
-- average: PSI avg10/avg60 are already kernel-side moving averages).
-- NULL = not available on this machine (no battery, no PSI, idle unknown, …).
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS context_samples (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                  INTEGER NOT NULL,
    on_ac               INTEGER,           -- 1 AC, 0 battery, NULL unknown
    battery_pct         REAL,
    power_w             REAL,              -- system discharge power (W)
    idle_s              REAL,              -- seconds since last user input
    fg_app              TEXT,              -- focused app name (NULL = unknown / locked)
    fullscreen          INTEGER,
    audio_pids          INTEGER,           -- number of pids playing audio
    psi_cpu_some_avg10  REAL,
    psi_cpu_some_avg60  REAL,
    psi_mem_some_avg10  REAL,
    psi_mem_some_avg60  REAL,
    psi_mem_full_avg10  REAL,
    psi_io_some_avg10   REAL,
    psi_io_some_avg60   REAL,
    net_online          INTEGER,           -- 1 = a non-loopback link is up
    hour_of_week        INTEGER,           -- 0 = Monday 00:00–00:59 (local time) … 167
    session_locked      INTEGER            -- 1 = a screen locker is running
);

CREATE INDEX IF NOT EXISTS idx_context_ts ON context_samples(ts);
