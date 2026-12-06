"""
tests/test_cli.py
─────────────────
Tests for the CLI layer.

All tests use an in-memory or temp SQLite DB — no real DB required.
Tests verify argument parsing, command routing, and output correctness.
"""

from __future__ import annotations

import sqlite3
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from cli import build_parser, main
from cli.commands import cmd_status, cmd_explain, cmd_override, cmd_report
from cli.display  import bar, fmt_age, fmt_time, fmt_datetime


# ── DB fixture ────────────────────────────────────────────────────────────────

def _make_db(tmp_dir: str) -> Path:
    """Create a minimal test database with schema + sample data."""
    db_path = Path(tmp_dir) / "test.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL,
            app_name TEXT NOT NULL,
            pid INTEGER,
            cpu_pct REAL DEFAULT 0,
            net_bytes INTEGER DEFAULT 0,
            battery_pct REAL,
            event_type TEXT DEFAULT 'snapshot',
            is_foreground INTEGER DEFAULT 0
        );
        CREATE TABLE events_hourly (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hour_bucket INTEGER NOT NULL,
            app_name TEXT NOT NULL,
            avg_cpu_pct REAL,
            total_net_bytes INTEGER,
            avg_battery_drain REAL,
            event_count INTEGER DEFAULT 0
        );
        CREATE TABLE action_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL,
            app_name TEXT NOT NULL,
            pid INTEGER,
            predicted_label TEXT,
            confidence REAL,
            action_taken TEXT NOT NULL,
            reason TEXT,
            shadow_mode INTEGER DEFAULT 1,
            battery_before REAL,
            battery_after REAL,
            reverted INTEGER DEFAULT 0,
            enforcer_cmd TEXT
        );
        CREATE TABLE user_corrections (
            app_name TEXT PRIMARY KEY,
            correction_factor REAL NOT NULL DEFAULT 1.0,
            observation_count INTEGER NOT NULL DEFAULT 0,
            last_updated_ts INTEGER
        );
    """)
    now = int(time.time())
    # Insert sample events
    for i, app in enumerate(["dropbox", "chrome", "code", "spotify"]):
        for j in range(5):
            conn.execute(
                "INSERT INTO events (timestamp, app_name, cpu_pct, battery_pct, event_type) "
                "VALUES (?, ?, ?, ?, ?)",
                (now - j*60, app, 10.0 + i*5, 80.0 - j, "snapshot"),
            )
    # Insert sample decisions
    for app, label, action in [
        ("dropbox", "idle_likely",       "throttle"),
        ("chrome",  "active_needed",     "allow"),
        ("spotify", "background_unused", "skip"),
    ]:
        conn.execute(
            "INSERT INTO action_log "
            "(timestamp, app_name, pid, predicted_label, confidence, action_taken, reason, shadow_mode) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now - 30, app, 1000, label, 0.92, action, f"test reason for {app}", 0),
        )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def sample_db(tmp_path) -> Path:
    """Minimal CLI test database with sample events and decisions."""
    return _make_db(str(tmp_path))


# ── Display tests ─────────────────────────────────────────────────────────────


def test_bar_full_value_returns_all_filled_chars():
    """bar: full value returns all filled chars"""
    b = bar(1.0, width=10)
    assert "█" * 10 in b


def test_bar_zero_value_returns_all_empty_chars():
    """bar: zero value returns all empty chars"""
    b = bar(0.0, width=10)
    assert "░" * 10 in b


def test_bar_50_pct_value_returns_half_filled():
    """bar: 50% value returns half filled"""
    b = bar(0.5, width=10)
    # Has both filled and empty parts
    assert "█" in b and "░" in b


def test_fmt_age_recent_timestamp_returns_seconds():
    """fmt_age: recent timestamp returns seconds"""
    ts = int(time.time()) - 30
    result = fmt_age(ts)
    assert "s ago" in result


def test_fmt_age_old_timestamp_returns_hours():
    """fmt_age: old timestamp returns hours"""
    ts = int(time.time()) - 7200
    result = fmt_age(ts)
    assert "h ago" in result


def test_fmt_time_returns_hh_mm_ss_format():
    """fmt_time: returns HH:MM:SS format"""
    ts = int(time.time())
    result = fmt_time(ts)
    parts = result.split(":")
    assert len(parts) == 3


# ── Parser tests ──────────────────────────────────────────────────────────────


def test_parser_status_command_is_parsed_correctly():
    """parser: status command is parsed correctly"""
    parser = build_parser()
    args = parser.parse_args(["status"])
    assert args.command == "status"
    assert args.limit == 15


def test_parser_explain_requires_an_app_name():
    """parser: explain requires an app name"""
    parser = build_parser()
    args = parser.parse_args(["explain", "dropbox"])
    assert args.command == "explain"
    assert args.app == "dropbox"


def test_parser_override_always_allow_sets_mode_correctly():
    """parser: override --always-allow sets mode correctly"""
    parser = build_parser()
    args = parser.parse_args(["override", "spotify", "--always-allow"])
    assert args.command == "override"
    assert args.app == "spotify"
    assert args.mode == "always-allow"


def test_parser_override_always_throttle_sets_mode_correctly():
    """parser: override --always-throttle sets mode correctly"""
    parser = build_parser()
    args = parser.parse_args(["override", "updater", "--always-throttle"])
    assert args.mode == "always-throttle"


def test_parser_override_reset_sets_mode_correctly():
    """parser: override --reset sets mode correctly"""
    parser = build_parser()
    args = parser.parse_args(["override", "dropbox", "--reset"])
    assert args.mode == "reset"


def test_parser_report_hours_is_parsed_correctly():
    """parser: report --hours is parsed correctly"""
    parser = build_parser()
    args = parser.parse_args(["report", "--hours", "48"])
    assert args.command == "report"
    assert args.hours == 48


def test_parser_db_flag_changes_db_path():
    """parser: --db flag changes db path"""
    parser = build_parser()
    args = parser.parse_args(["--db", "/tmp/test.db", "status"])
    assert args.db == Path("/tmp/test.db")


def test_parser_override_requires_exactly_one_mode_flag():
    """parser: override requires exactly one mode flag"""
    parser = build_parser()
    raised = False
    try:
        parser.parse_args(["override", "app"])  # no mode → error
    except SystemExit:
        raised = True
    assert raised, "Expected SystemExit when no mode given"


# ── Command tests ─────────────────────────────────────────────────────────────


def test_cmd_status_runs_without_error_on_sample_db(sample_db):
    """cmd_status: runs without error on sample DB"""
    db = sample_db
    out = StringIO()
    with patch("sys.stdout", out):
        cmd_status(db, limit=5)
    output = out.getvalue()
    assert "PowerLayer" in output or len(output) > 0


def test_cmd_explain_shows_decisions_for_known_app(sample_db):
    """cmd_explain: shows decisions for known app"""
    db = sample_db
    out = StringIO()
    with patch("sys.stdout", out):
        cmd_explain(db, "dropbox", limit=5)
    output = out.getvalue()
    assert "dropbox" in output.lower() or "Explain" in output


def test_cmd_explain_graceful_output_for_unknown_app(sample_db):
    """cmd_explain: graceful output for unknown app"""
    db = sample_db
    out = StringIO()
    with patch("sys.stdout", out):
        cmd_explain(db, "nonexistent_app_xyz", limit=5)
    output = out.getvalue()
    assert "No decisions found" in output or "nonexistent" in output.lower()


def test_cmd_override_always_allow_writes_factor_to_db(sample_db):
    """cmd_override: always-allow writes factor to DB"""
    db = sample_db
    cmd_override(db, "spotify", "always-allow")
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT correction_factor FROM user_corrections WHERE app_name='spotify'"
    ).fetchone()
    conn.close()
    assert row is not None, "Override row not found"
    assert row[0] == 3.0, f"Expected factor=3.0, got {row[0]}"


def test_cmd_override_always_throttle_writes_low_factor_to_db(sample_db):
    """cmd_override: always-throttle writes low factor to DB"""
    db = sample_db
    cmd_override(db, "updater", "always-throttle")
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT correction_factor FROM user_corrections WHERE app_name='updater'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[0] == 0.1, f"Expected factor=0.1, got {row[0]}"


def test_cmd_override_reset_writes_factor_1_0(sample_db):
    """cmd_override: reset writes factor=1.0"""
    db = sample_db
    # First set, then reset
    cmd_override(db, "dropbox", "always-allow")
    cmd_override(db, "dropbox", "reset")
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT correction_factor FROM user_corrections WHERE app_name='dropbox'"
    ).fetchone()
    conn.close()
    assert row[0] == 1.0, f"Expected 1.0 after reset, got {row[0]}"


def test_cmd_override_invalid_mode_exits_cleanly(sample_db):
    """cmd_override: invalid mode exits cleanly"""
    db = sample_db
    exited = False
    try:
        cmd_override(db, "app", "invalid-mode")
    except SystemExit:
        exited = True
    assert exited, "Expected SystemExit for invalid mode"


def test_cmd_report_runs_without_error_on_sample_db(sample_db):
    """cmd_report: runs without error on sample DB"""
    db = sample_db
    out = StringIO()
    with patch("sys.stdout", out):
        cmd_report(db, hours=24)
    output = out.getvalue()
    assert len(output) > 0


def test_cmd_report_shows_override_section_when_correction_exists(sample_db):
    """cmd_report: shows override section when correction exists"""
    db = sample_db
    cmd_override(db, "spotify", "always-allow")
    out = StringIO()
    with patch("sys.stdout", out):
        cmd_report(db, hours=24)
    output = out.getvalue()
    assert "spotify" in output.lower() or "Override" in output


# ── End-to-end main() test ────────────────────────────────────────────────────


def test_main_override_command_runs_via_entry_point(sample_db):
    """main(): override command runs via entry point"""
    db = sample_db
    out = StringIO()
    with patch("sys.stdout", out):
        main(["--db", str(db), "override", "testapp", "--always-allow"])


def test_main_report_command_runs_via_entry_point(sample_db):
    """main(): report command runs via entry point"""
    db = sample_db
    out = StringIO()
    with patch("sys.stdout", out):
        main(["--db", str(db), "report", "--hours", "1"])
