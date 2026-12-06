"""
tests/test_policy.py
────────────────────
Tests for the PolicyEngine:
  - Whitelist bypass
  - Shadow mode (logs but never throttles)
  - Confidence gate (fresh start vs personalized threshold)
  - Cooldown guard (no re-throttle within window)
  - Correction layer integration (factor flips decision)
  - action_log writes
  - Snapshot batch processing
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from policy.engine import PolicyEngine, Decision
from model.features import LABEL_CLASSES


# ── Helpers ───────────────────────────────────────────────────────────────────

_OPEN_CONNS: list[sqlite3.Connection] = []


@pytest.fixture(autouse=True)
def _close_dbs():
    """Close every in-memory DB a test created (no unclosed-connection ResourceWarnings)."""
    yield
    while _OPEN_CONNS:
        _OPEN_CONNS.pop().close()


def _make_db() -> sqlite3.Connection:
    """Create an in-memory SQLite DB with the action_log table."""
    conn = sqlite3.connect(":memory:")
    _OPEN_CONNS.append(conn)
    conn.execute("""
        CREATE TABLE action_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       INTEGER NOT NULL,
            app_name        TEXT    NOT NULL,
            pid             INTEGER,
            predicted_label TEXT,
            confidence      REAL,
            action_taken    TEXT    NOT NULL,
            reason          TEXT,
            shadow_mode     INTEGER DEFAULT 1,
            battery_before  REAL,
            battery_after   REAL,
            reverted        INTEGER DEFAULT 0,
            enforcer_cmd    TEXT
        )
    """)
    conn.commit()
    return conn


def _make_model(label: str = "idle_likely", conf: float = 0.95) -> MagicMock:
    """Stub model that always returns a fixed (label, conf)."""
    model = MagicMock()
    model.predict.return_value = (label, conf)
    model.is_ready = True
    return model


def _make_corrector(factor: float = 1.0) -> MagicMock:
    """Stub corrector that passes through or applies a fixed factor."""
    corrector = MagicMock()
    corrector.get_mode.return_value = None
    def apply(app, label, conf):
        if factor == 1.0:
            return (label, conf)
        # Boost active_needed if factor > 1
        if factor > 1.0:
            return ("active_needed", min(conf * factor, 0.99))
        return ("background_unused", conf)
    corrector.apply.side_effect = apply
    return corrector


def _policy(
    shadow: bool = True,
    label: str = "idle_likely",
    conf: float = 0.95,
    factor: float = 1.0,
    extra_cfg: dict | None = None,
) -> tuple[PolicyEngine, sqlite3.Connection]:
    cfg = {
        "whitelist": ["systemd", "pipewire", "sshd"],
        "confidence_threshold": 0.90,
        "fresh_start_confidence_threshold": 0.97,
        "min_observations_for_personalization": 20,
        "cooldown_seconds": 60,
        **(extra_cfg or {}),
    }
    conn = _make_db()
    engine = PolicyEngine(
        config=cfg,
        shadow=shadow,
        db_conn=conn,
        model=_make_model(label, conf),
        corrector=_make_corrector(factor),
    )
    return engine, conn


def _event(app: str = "dropbox", pid: int = 1234) -> dict:
    return {
        "app_name": app, "pid": pid,
        "cpu_pct": 12.5, "battery_pct": 78.0,
        "time_since_last_foreground": 7200,
        "sync_freq_ratio": 1.2,
        "within_typical_active_hours": False,
        "cpu_pct_relative": 0.3,
        "app_category": "cloud_sync",
    }


# ── Whitelist tests ───────────────────────────────────────────────────────────


def test_whitelist_systemd_is_never_throttled():
    """whitelist: systemd is never throttled"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    d = engine.decide(_event("systemd", 1))
    assert d.action == "skip", f"Expected skip, got {d.action}"
    assert "whitelisted" in d.reason


def test_whitelist_pipewire_is_never_throttled():
    """whitelist: pipewire is never throttled"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.99)
    d = engine.decide(_event("pipewire", 2))
    assert d.action == "skip"


def test_whitelist_non_whitelisted_app_is_not_protected():
    """whitelist: non-whitelisted app is NOT protected"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.99)
    d = engine.decide(_event("dropbox", 100), history_count=30)
    # Should throttle (not whitelisted, high conf, not shadow, enough history)
    assert d.action == "throttle", f"Expected throttle, got {d.action}"


# ── Shadow mode tests ─────────────────────────────────────────────────────────


def test_shadow_mode_action_is_always_skip_even_with_high_confidence():
    """shadow mode: action is always 'skip' even with high confidence"""
    engine, _ = _policy(shadow=True, label="background_unused", conf=0.99)
    d = engine.decide(_event("dropbox", 100), history_count=50)
    assert d.action == "skip"
    assert d.shadow_mode is True


def test_shadow_mode_decision_is_still_logged_to_action_log():
    """shadow mode: decision is still logged to action_log"""
    engine, conn = _policy(shadow=True, label="idle_likely", conf=0.98)
    engine.decide(_event("dropbox", 200), history_count=50)
    count = conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0]
    assert count == 1, f"Expected 1 log entry, got {count}"


def test_shadow_false_throttle_action_is_returned():
    """shadow=False: throttle action IS returned"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.99)
    d = engine.decide(_event("dropbox", 300), history_count=30)
    assert d.action == "throttle"
    assert d.shadow_mode is False


# ── Confidence gate tests ─────────────────────────────────────────────────────


def test_fresh_start_conf_0_93_below_fresh_threshold_0_97_to_skip():
    """fresh-start: conf=0.93 below fresh threshold (0.97) → skip"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.93)
    # history_count=5 < min_observations=20 → fresh threshold applies
    d = engine.decide(_event("dropbox", 400), history_count=5)
    assert d.action == "skip", f"Expected skip, got {d.action}"
    assert "confidence too low" in d.reason


def test_fresh_start_conf_0_98_above_fresh_threshold_to_throttle():
    """fresh-start: conf=0.98 above fresh threshold → throttle"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.98)
    d = engine.decide(_event("dropbox", 401), history_count=5)
    assert d.action == "throttle", f"Expected throttle, got {d.action}"


def test_personalized_conf_0_91_above_relaxed_threshold_0_90_to_throttle():
    """personalized: conf=0.91 above relaxed threshold (0.90) → throttle"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.91)
    # history_count=25 >= 20 → relaxed threshold applies
    d = engine.decide(_event("dropbox", 402), history_count=25)
    assert d.action == "throttle", f"Expected throttle, got {d.action}"


def test_personalized_conf_0_88_below_relaxed_threshold_to_skip():
    """personalized: conf=0.88 below relaxed threshold → skip"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.88)
    d = engine.decide(_event("dropbox", 403), history_count=25)
    assert d.action == "skip"


# ── Active bypass ─────────────────────────────────────────────────────────────


def test_active_needed_always_allowed_never_throttled():
    """active_needed: always allowed, never throttled"""
    engine, _ = _policy(shadow=False, label="active_needed", conf=0.99)
    d = engine.decide(_event("firefox", 500), history_count=100)
    assert d.action == "allow", f"Expected allow, got {d.action}"


def test_active_needed_allowed_even_in_shadow_mode():
    """active_needed: allowed even in shadow mode"""
    engine, _ = _policy(shadow=True, label="active_needed", conf=0.99)
    d = engine.decide(_event("firefox", 501), history_count=0)
    assert d.action == "allow"


# ── Cooldown guard tests ──────────────────────────────────────────────────────


def test_repeat_decisions_engine_keeps_voting_throttle_no_cooldown_to_skip():
    """repeat decisions: engine keeps voting throttle (no cooldown→skip flapping)"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.99)
    d1 = engine.decide(_event("dropbox", 600), history_count=30)
    d2 = engine.decide(_event("dropbox", 600), history_count=30)
    assert d1.action == d2.action == "throttle"
    assert d1.vote == d2.vote == "throttle"


def test_different_pid_throttles_independently():
    """different PID throttles independently"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.99)
    engine.decide(_event("dropbox", 700), history_count=30)
    d = engine.decide(_event("dropbox", 701), history_count=30)
    assert d.action == "throttle", f"Expected throttle for different PID, got {d.action}"


def _mode_corrector(mode):
    c = _make_corrector()
    c.get_mode.return_value = mode
    return c

def test_override_always_allow_beats_a_0_99_background_unused_prediction():
    """override always-allow beats a 0.99 background_unused prediction"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    engine._corrector = _mode_corrector("always-allow")
    d = engine.decide(_event("spotify", 1), history_count=30)
    assert d.action == "allow" and d.vote == "release", d

def test_override_always_throttle_beats_active_prediction_when_not_foreground():
    """override always-throttle throttles even when the model says active (not foreground)"""
    engine, _ = _policy(shadow=False, label="active_needed", conf=0.95)
    engine._corrector = _mode_corrector("always-throttle")
    d = engine.decide(_event("updater", 2), history_count=0)
    assert d.action == "throttle", d

def test_override_always_throttle_never_throttles_the_foreground_app():
    """override always-throttle never throttles the FOREGROUND app"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    engine._corrector = _mode_corrector("always-throttle")
    d = engine.decide({**_event("updater", 3), "foreground": True}, history_count=30)
    assert d.action == "allow" and d.vote == "release"

def test_audio_fullscreen_apps_are_allowed_and_released_immediately():
    """audio / fullscreen apps are allowed and released immediately"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    for flag in ("audio", "fullscreen"):
        d = engine.decide({**_event("mpv", 4), flag: True}, history_count=30)
        assert d.action == "allow" and d.vote == "release", (flag, d)

def test_unknown_foreground_no_provider_to_never_throttle():
    """unknown foreground (no provider) → never throttle"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    d = engine.decide({**_event("dropbox", 5), "foreground_known": False}, history_count=30)
    assert d.action == "skip" and d.vote == "release"

def test_protected_app_system_session_service_is_skipped():
    """protected app (system/session service) is skipped"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    d = engine.decide({**_event("tracker", 6), "protected": "session service"}, history_count=30)
    assert d.action == "skip" and "protected" in d.reason

def test_whitelist_globs_match_case_insensitively_systemd_to_systemd_journald():
    """whitelist globs match case-insensitively (systemd* → systemd-journald)"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99,
                        extra_cfg={"whitelist": ["systemd*", "Hyprland"]})
    assert engine.decide(_event("systemd-journald", 7), history_count=30).action == "skip"
    assert engine.decide(_event("hyprland", 8), history_count=30).action == "skip"

def test_shadow_mode_still_votes_throttle_so_the_state_machine_can_report_would():
    """shadow mode still votes throttle (so the state machine can report 'would throttle')"""
    engine, _ = _policy(shadow=True, label="background_unused", conf=0.99)
    d = engine.decide(_event("dropbox", 9), history_count=30)
    assert d.action == "skip" and d.vote == "throttle" and d.shadow_mode

def test_low_confidence_to_hold_keep_current_state():
    """low confidence → hold (keep current state)"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.6)
    assert engine.decide(_event("zen", 10), history_count=30).vote == "hold"

def test_log_false_does_not_write_action_log():
    """log=False does not write action_log"""
    engine, conn = _policy(shadow=False, label="idle_likely", conf=0.6)
    engine.decide(_event("zen", 11), history_count=30, log=False)
    assert conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0] == 0


# ── Correction layer integration ──────────────────────────────────────────────


def test_correction_high_factor_flips_idle_to_active_prevents_throttle():
    """correction: high factor flips idle→active, prevents throttle"""
    # factor=3 → corrector returns active_needed
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.92, factor=3.0)
    d = engine.decide(_event("spotify", 800), history_count=30)
    assert d.action == "allow", f"Expected allow after correction, got {d.action}"


# ── action_log tests ──────────────────────────────────────────────────────────


def test_action_log_every_decision_is_written():
    """action_log: every decision is written"""
    engine, conn = _policy(shadow=False, label="background_unused", conf=0.99)
    for i in range(5):
        engine.decide(_event("dropbox", 900 + i), history_count=30)
    count = conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0]
    assert count == 5, f"Expected 5 entries, got {count}"


def test_action_log_throttle_row_has_correct_action_taken_column():
    """action_log: throttle row has correct action_taken column"""
    engine, conn = _policy(shadow=False, label="background_unused", conf=0.99)
    d = engine.decide(_event("updater", 950), history_count=30)
    assert d.action == "throttle"
    row = conn.execute(
        "SELECT action_taken FROM action_log WHERE app_name='updater'"
    ).fetchone()
    assert row and row[0] == "throttle"


def test_get_recent_decisions_returns_list_of_dicts():
    """get_recent_decisions: returns list of dicts"""
    engine, _ = _policy(shadow=True, label="idle_likely", conf=0.95)
    for i in range(3):
        engine.decide(_event("app", 1000 + i), history_count=30)
    recent = engine.get_recent_decisions(limit=10)
    assert len(recent) == 3
    assert all("action" in r for r in recent)


def test_stats_returns_correct_throttle_allow_skip_counts():
    """stats: returns correct throttle/allow/skip counts"""
    engine, _ = _policy(shadow=False, label="background_unused", conf=0.99)
    engine.decide(_event("dropbox", 1100), history_count=30)            # throttle
    engine.decide(_event("systemd", 1101), history_count=30)            # whitelisted → skip
    s = engine.stats()
    assert s["throttle"] == 1
    assert s["skip"] == 1


# ── Snapshot batch processing ─────────────────────────────────────────────────


def test_process_snapshot_returns_one_decision_per_event():
    """process_snapshot: returns one Decision per event"""
    engine, _ = _policy(shadow=True, label="idle_likely", conf=0.92)
    events = [_event(f"app{i}", 2000 + i) for i in range(5)]
    decisions = engine.process_snapshot(events)
    assert len(decisions) == 5
    assert all(isinstance(d, Decision) for d in decisions)


def test_process_snapshot_whitelisted_apps_get_skip_even_in_batch():
    """process_snapshot: whitelisted apps get skip even in batch"""
    engine, _ = _policy(shadow=False, label="idle_likely", conf=0.99)
    events = [
        _event("systemd", 3000),
        _event("dropbox", 3001),
    ]
    decisions = engine.process_snapshot(events, app_histories={"dropbox": (None, 30)})
    actions = {d.app_name: d.action for d in decisions}
    assert actions["systemd"] == "skip"
    assert actions["dropbox"] == "throttle"
