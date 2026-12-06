-- Migration 002: restriction audit trail + config-error heartbeat field.

-- ─────────────────────────────────────────────────────────────────────────────
-- One row per restriction, from apply to release (task 1.3).
-- Written in the SAME transaction as the active_restrictions row (before the
-- system is touched) and closed exactly once, with one release_reason.
-- shadow = 1 rows are restrictions the daemon WOULD have applied in shadow
-- mode (nothing was changed on the system).
-- Battery / watts deltas are OBSERVATIONAL, not causal: the whole system's
-- drain changes for many reasons while an app is restricted.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS restriction_events (
    id                           INTEGER PRIMARY KEY AUTOINCREMENT,
    app_name                     TEXT    NOT NULL,
    app_key                      TEXT,             -- app identity key (collector/appid.py); links to active_restrictions.undo.key
    unit                         TEXT,             -- systemd unit(s), comma-separated; NULL for raw-cgroup targets
    target_kind                  TEXT    NOT NULL, -- 'systemd' | 'cgroup'
    applied_at                   INTEGER NOT NULL, -- Unix epoch seconds
    released_at                  INTEGER DEFAULT NULL,
    release_reason               TEXT    DEFAULT NULL,  -- foreground | audio | fullscreen | mode_change | manual | crash_cleanup
                                                        -- | shutdown | unit_gone | policy  (reserved: max_duration | pressure)
    battery_pct_applied          REAL    DEFAULT NULL,
    battery_pct_released         REAL    DEFAULT NULL,
    watts_applied                REAL    DEFAULT NULL,  -- system discharge power; NULL when not measurable
    watts_released               REAL    DEFAULT NULL,
    on_ac_applied                INTEGER DEFAULT NULL,  -- 1 on AC, 0 on battery, NULL unknown
    cpu_seconds_while_restricted REAL    DEFAULT NULL,  -- cgroup cpu.stat usage_usec delta; NULL when unavailable
    regret                       INTEGER DEFAULT NULL,  -- 1 = released for foreground within policy.regret_window_minutes
    shadow                       INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_restr_app     ON restriction_events(app_name);
CREATE INDEX IF NOT EXISTS idx_restr_applied ON restriction_events(applied_at);
CREATE INDEX IF NOT EXISTS idx_restr_open    ON restriction_events(released_at);

-- Last config.yaml reload problem ("config error — using previous config"),
-- NULL when the running config is the file on disk.
ALTER TABLE daemon_health ADD COLUMN config_error TEXT DEFAULT NULL;
