"""
policy/engine.py
────────────────
The Policy Engine — the brain that turns a model prediction into a decision.

Pipeline position:
    Collector → Model → [ Policy Engine ] → Enforcer → SQLite action_log

Responsibilities (checked in this order):
  1. Protection       — whitelist (exact or glob, case-insensitive) and
                        app-identity protection (system/session services,
                        compositor) → never throttled
  2. Hard overrides   — `orbit override X --always-allow/--always-throttle`
                        are rules, not hints: checked BEFORE the model
  3. Safety context   — foreground app, app playing audio, fullscreen app →
                        allow; unknown foreground (detection broken) → skip
  4. Model + soft correction factor
  5. Confidence gate  — stricter threshold during cold-start
  6. Shadow mode      — log "would throttle" but never act
  7. Decision logging — to action_log (callers may batch/filter via log=False)

Every Decision also carries a `vote` for the per-app state machine
(policy/state_machine.py), which owns hysteresis and the actual
throttle/release transitions:
  "throttle" → counts towards throttling
  "allow"    → counts towards releasing
  "release"  → release immediately (foreground, audio, protected, override)
  "hold"     → keep the current state (low confidence)

Decision outcomes:
  "allow"    → model says active_needed; do nothing
  "throttle" → model says idle/background with enough confidence; call enforcer
  "skip"     → confidence too low, whitelisted, or shadow mode — take no action
"""

from __future__ import annotations

import fnmatch
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── Decision dataclass ────────────────────────────────────────────────────────

@dataclass
class Decision:
    """Result of the policy engine for one process snapshot."""
    app_name:    str
    pid:         int
    label:       str          # corrected model label
    confidence:  float        # corrected model confidence
    action:      str          # "allow" | "throttle" | "skip"
    reason:      str          # human-readable explanation for CLI
    timestamp:   int = field(default_factory=lambda: int(time.time()))
    shadow_mode: bool = False
    vote:        str = "hold"     # throttle | allow | release | hold


# ── Policy Engine ─────────────────────────────────────────────────────────────

class PolicyEngine:
    """
    Stateful policy engine.  One instance per daemon run.

    Parameters
    ----------
    config   : the 'policy' section of config.yaml (dict)
    shadow   : global shadow_mode flag from config root
    db_conn  : open SQLite connection for action_log writes
    model    : PowerLayerModel instance (already loaded)
    corrector: CorrectionLayer instance
    """

    def __init__(
        self,
        config:    dict[str, Any],
        shadow:    bool,
        db_conn:   sqlite3.Connection,
        model:     Any,    # PowerLayerModel — avoid circular import
        corrector: Any,    # CorrectionLayer
    ) -> None:
        self._cfg       = config
        self._shadow    = shadow
        self._conn      = db_conn
        self._model     = model
        self._corrector = corrector

        # Whitelist: never throttle these (exact names or globs like "systemd*")
        self.set_whitelist(list(config.get("whitelist", [])) + list(config.get("extra_whitelist", [])))

        # Confidence thresholds
        self._conf_threshold       = float(config.get("confidence_threshold", 0.90))
        self._fresh_conf_threshold = float(config.get("fresh_start_confidence_threshold", 0.97))
        self._min_obs              = int(config.get("min_observations_for_personalization", 20))

        # Fail-safe: when the foreground app cannot be detected, don't throttle.
        self._require_fg = bool(config.get("require_foreground_detection", True))

        logger.info(
            "PolicyEngine ready. shadow=%s  whitelist=%d apps  "
            "conf_threshold=%.2f  fresh_threshold=%.2f",
            shadow, len(self._whitelist) + len(self._whitelist_globs),
            self._conf_threshold, self._fresh_conf_threshold,
        )

    # ── Configuration ─────────────────────────────────────────────────────────

    def set_whitelist(self, names: list[str]) -> None:
        names = [str(x).lower() for x in names if str(x).strip()]
        self._whitelist = frozenset(n for n in names if not any(c in n for c in "*?["))
        self._whitelist_globs = tuple(n for n in names if any(c in n for c in "*?["))

    def update_config(self, config: dict[str, Any]) -> None:
        """Apply a reloaded `policy` config section without restarting."""
        self.set_whitelist(list(config.get("whitelist", [])) + list(config.get("extra_whitelist", [])))
        self._conf_threshold = float(config.get("confidence_threshold", self._conf_threshold))
        self._fresh_conf_threshold = float(
            config.get("fresh_start_confidence_threshold", self._fresh_conf_threshold))
        self._min_obs = int(config.get("min_observations_for_personalization", self._min_obs))
        self._require_fg = bool(config.get("require_foreground_detection", self._require_fg))

    def is_whitelisted(self, app: str) -> bool:
        low = app.lower()
        return low in self._whitelist or any(fnmatch.fnmatchcase(low, g) for g in self._whitelist_globs)

    # ── Public interface ──────────────────────────────────────────────────────

    def decide(
        self,
        event:         dict[str, Any],
        cpu_history:   list[float] | None = None,
        history_count: int = 0,
        log:           bool = True,
    ) -> Decision:
        """
        Make (and by default log) a policy decision for one app/process event.

        Optional event keys set by the daemon's app-identity layer:
          protected (str)       reason the app must never be throttled
          foreground (bool)     app owns the focused window
          audio (bool)          app is playing sound
          fullscreen (bool)     app is fullscreen
          foreground_known (bool) False when no foreground provider works

        Returns a Decision with action ∈ {"allow", "throttle", "skip"}.
        """
        app  = str(event.get("app_name", "unknown"))
        pid  = int(event.get("pid", 0))
        mk = lambda *a, **k: self._make(*a, log=log, **k)   # noqa: E731

        # ── 1. Protection ─────────────────────────────────────────────────────
        if self.is_whitelisted(app):
            return mk(app, pid, "protected", 1.0, "skip",
                      f"whitelisted: {app} is always protected", vote="release")
        if event.get("protected"):
            return mk(app, pid, "protected", 1.0, "skip",
                      f"protected: {event['protected']}", vote="release")

        # ── 2. Hard user overrides ────────────────────────────────────────────
        mode = self._corrector.get_mode(app) if hasattr(self._corrector, "get_mode") else None
        if mode == "always-allow":
            return mk(app, pid, "active_needed", 1.0, "allow",
                      "user override: always-allow", vote="release")

        # ── 3. Safety context ─────────────────────────────────────────────────
        if event.get("foreground"):
            return mk(app, pid, "active_needed", 1.0, "allow", "foreground app", vote="release")
        if event.get("audio"):
            return mk(app, pid, "active_needed", 1.0, "allow", "playing audio", vote="release")
        if event.get("fullscreen"):
            return mk(app, pid, "active_needed", 1.0, "allow", "fullscreen", vote="release")

        if mode == "always-throttle":
            label, conf, reason = "background_unused", 1.0, "user override: always-throttle"
        else:
            if self._require_fg and event.get("foreground_known") is False:
                return mk(app, pid, "idle_likely", 0.0, "skip",
                          "foreground app unknown (no detection provider) — not throttling",
                          vote="release")

            # ── 4. Model + soft correction ───────────────────────────────────
            raw_label, raw_conf = self._model.predict(
                event, cpu_history=cpu_history, history_count=history_count
            )
            label, conf = self._corrector.apply(app, raw_label, raw_conf)

            if label == "active_needed":
                return mk(app, pid, label, conf, "allow",
                          f"model: active_needed  conf={conf:.2f}", vote="allow")

            # ── 5. Confidence gate ───────────────────────────────────────────
            threshold = (
                self._conf_threshold
                if history_count >= self._min_obs
                else self._fresh_conf_threshold
            )
            if conf < threshold:
                return mk(
                    app, pid, label, conf, "skip",
                    f"confidence too low ({conf:.2f} < {threshold:.2f}); "
                    f"history={history_count}/{self._min_obs} obs",
                    vote="hold",
                )
            reason = f"label={label}  conf={conf:.2f}  history={history_count}"

        # ── 6. Shadow mode ────────────────────────────────────────────────────
        if self._shadow:
            return mk(app, pid, label, conf, "skip",
                      f"shadow_mode: would throttle  {reason}", vote="throttle")

        # ── 7. Throttle vote ──────────────────────────────────────────────────
        return mk(app, pid, label, conf, "throttle", reason, vote="throttle")

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _make(
        self,
        app:    str,
        pid:    int,
        label:  str,
        conf:   float,
        action: str,
        reason: str,
        *,
        vote: str = "hold",
        log: bool = True,
    ) -> Decision:
        """Create a Decision and (optionally) log it to action_log."""
        d = Decision(
            app_name=app, pid=pid,
            label=label, confidence=conf,
            action=action, reason=reason,
            shadow_mode=self._shadow,
            vote=vote,
        )
        if log:
            self._log(d)
        return d

    def _log(self, d: Decision, enforcer_cmd: str | None = None,
             battery_before: float | None = None) -> None:
        """Write a Decision to the action_log SQLite table (caller owns the transaction)."""
        try:
            self._conn.execute(
                """
                INSERT INTO action_log
                    (timestamp, app_name, pid, predicted_label,
                     confidence, action_taken, reason, shadow_mode,
                     enforcer_cmd, battery_before)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (d.timestamp, d.app_name, d.pid,
                 d.label, d.confidence,
                 d.action, d.reason,
                 int(d.shadow_mode), enforcer_cmd, battery_before),
            )
            if self._conn.in_transaction and self._conn.isolation_level is not None:
                self._conn.commit()
        except Exception as exc:
            logger.warning("action_log write failed: %s", exc)

    # ── Bulk processing ───────────────────────────────────────────────────────

    def log_decision(self, d: Decision, enforcer_cmd: str | None = None,
                     battery_before: float | None = None) -> None:
        """Public logging hook for callers that decided with log=False."""
        self._log(d, enforcer_cmd=enforcer_cmd, battery_before=battery_before)

    def process_snapshot(
        self,
        events: list[dict[str, Any]],
        app_histories: dict[str, tuple[list[float], int]] | None = None,
    ) -> list[Decision]:
        """
        Process a full collector snapshot (list of process events).

        Parameters
        ----------
        events        : list of event dicts from the collector
        app_histories : optional dict of app_name → (cpu_history, history_count)
                        from the DB.  If None, all apps treated as cold-start.

        Returns
        -------
        List of Decision objects, one per event.
        """
        app_histories = app_histories or {}
        decisions = []
        throttle_count = 0

        for event in events:
            app = str(event.get("app_name", ""))
            history = app_histories.get(app, (None, 0))
            cpu_hist, hist_count = history

            d = self.decide(event, cpu_history=cpu_hist, history_count=hist_count)
            decisions.append(d)

            if d.action == "throttle":
                throttle_count += 1

        if events:
            logger.debug(
                "Snapshot: %d events → %d throttle / %d allow / %d skip",
                len(events),
                sum(1 for d in decisions if d.action == "throttle"),
                sum(1 for d in decisions if d.action == "allow"),
                sum(1 for d in decisions if d.action == "skip"),
            )

        return decisions

    # ── Diagnostics ───────────────────────────────────────────────────────────

    def get_recent_decisions(self, limit: int = 20) -> list[dict]:
        """Return the most recent action_log entries (for CLI display)."""
        try:
            rows = self._conn.execute(
                """
                SELECT timestamp, app_name, pid, predicted_label,
                       confidence, action_taken, reason, shadow_mode
                FROM   action_log
                ORDER  BY timestamp DESC
                LIMIT  ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "timestamp":   r[0],
                    "app_name":    r[1],
                    "pid":         r[2],
                    "label":       r[3],
                    "confidence":  r[4],
                    "action":      r[5],
                    "reason":      r[6],
                    "shadow_mode": bool(r[7]),
                }
                for r in rows
            ]
        except Exception as exc:
            logger.warning("action_log read failed: %s", exc)
            return []

    def stats(self) -> dict[str, int]:
        """Return summary counts from action_log."""
        try:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN action_taken='throttle' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN action_taken='allow'    THEN 1 ELSE 0 END),
                    SUM(CASE WHEN action_taken='skip'     THEN 1 ELSE 0 END),
                    SUM(CASE WHEN shadow_mode=1           THEN 1 ELSE 0 END)
                FROM action_log
                """
            ).fetchone()
            return {
                "total":    row[0] or 0,
                "throttle": row[1] or 0,
                "allow":    row[2] or 0,
                "skip":     row[3] or 0,
                "shadow":   row[4] or 0,
            }
        except Exception as exc:
            logger.warning("action_log stats failed: %s", exc)
            return {}
