"""
tests/test_benchmark.py
───────────────────────
evaluation/benchmark.py: regression maths, battery reading on fake sysfs,
throttle statistics, report rendering and the measurement loop (with a fake
clock, so nothing actually sleeps and no daemon is touched).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from collector import battery as battery_mod
from evaluation import benchmark
from evaluation.benchmark import (
    ChargerConnected, _get_throttle_stats, _linreg_slope, _read_battery_pct,
    generate_report, measure_phase,
)
from storage.db import log_action


# ── helpers ───────────────────────────────────────────────────────────────────

def _supply(root: Path, name: str, **files) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    for k, v in files.items():
        (d / k).write_text(f"{v}\n")
    return d


class FakeClock:
    """Stands in for the `time` module inside benchmark: sleep() advances monotonic()."""

    def __init__(self, on_sleep=None):
        self.t = 1000.0
        self.slept: list[float] = []
        self.on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s
        if self.on_sleep:
            self.on_sleep(self.t)

    def time(self) -> float:
        return 1_700_000_000.0 + self.t


def _reader_for(root: Path):
    """read_battery bound to a fake power_supply root (AC state comes from there too)."""
    real = battery_mod.read_battery
    return lambda paths=None: real(paths, root=root)


def _phase(name: str, drain, **kw) -> dict:
    d = {"phase": name, "duration_s": 600, "n_samples": 21, "start_pct": 80.0,
         "end_pct": 78.5, "drain_rate_pct_per_hour": drain, "drain_w": None,
         "avg_power_w": None, "samples": []}
    d.update(kw)
    return d


# ── _linreg_slope ─────────────────────────────────────────────────────────────

def test_linreg_slope_known_positive_slope():
    """y = 2x + 1 → slope 2"""
    xs = [0, 1, 2, 3, 4]
    assert _linreg_slope(xs, [2 * x + 1 for x in xs]) == pytest.approx(2.0)


def test_linreg_slope_known_negative_slope_with_noise():
    """noisy y ≈ -0.5x → least-squares slope close to -0.5"""
    xs = [0.0, 10.0, 20.0, 30.0, 40.0, 50.0]
    ys = [100.0, 95.2, 89.9, 85.1, 79.8, 75.0]
    assert _linreg_slope(xs, ys) == pytest.approx(-0.5, abs=0.01)


def test_linreg_slope_flat_is_zero():
    """constant y → slope 0"""
    assert _linreg_slope([0, 1, 2, 3], [5, 5, 5, 5]) == 0.0


def test_linreg_slope_two_points_is_exact():
    """two points → exact rise/run"""
    assert _linreg_slope([10, 30], [80, 70]) == pytest.approx(-0.5)


def test_linreg_slope_fewer_than_two_points_is_zero():
    """0 or 1 points → 0.0 (no slope)"""
    assert _linreg_slope([], []) == 0.0
    assert _linreg_slope([1.0], [99.0]) == 0.0


def test_linreg_slope_equal_xs_is_zero_not_division_error():
    """all xs equal (zero variance) → 0.0 instead of ZeroDivisionError"""
    assert _linreg_slope([5, 5, 5], [1, 2, 3]) == 0.0


# ── _read_battery_pct on fake sysfs ───────────────────────────────────────────

def test_read_battery_pct_from_energy_counters(tmp_path):
    """energy_now / energy_full → fractional percent (capacity ignored)"""
    bat = _supply(tmp_path, "BAT0", type="Battery", energy_now=33_000_000,
                  energy_full=44_000_000, capacity=70)
    assert _read_battery_pct(bat) == pytest.approx(75.0)


def test_read_battery_pct_from_charge_counters(tmp_path):
    """charge_now / charge_full (+ voltage_now) → fractional percent"""
    bat = _supply(tmp_path, "BAT0", type="Battery", charge_now=1_000_000,
                  charge_full=4_000_000, voltage_now=11_500_000, capacity=99)
    assert _read_battery_pct(bat) == pytest.approx(25.0)


def test_read_battery_pct_capacity_fallback(tmp_path):
    """no energy/charge counters → integer capacity file"""
    bat = _supply(tmp_path, "BAT0", type="Battery", capacity=63)
    assert _read_battery_pct(bat) == 63.0


def test_read_battery_pct_charge_without_voltage_falls_back_to_capacity(tmp_path):
    """charge counters without voltage_now cannot be converted → capacity"""
    bat = _supply(tmp_path, "BAT0", type="Battery", charge_now=1, charge_full=4, capacity=41)
    assert _read_battery_pct(bat) == 41.0


def test_read_battery_pct_empty_dir_is_none(tmp_path):
    """a battery dir without any readable value → None"""
    bat = _supply(tmp_path, "BAT0", type="Battery")
    assert _read_battery_pct(bat) is None


# ── _get_throttle_stats ───────────────────────────────────────────────────────

def _log(conn, app, action, ts):
    log_action(conn, app_name=app, pid=1, predicted_label="idle_likely", action_taken=action,
               reason="t", confidence=0.95, shadow_mode=False, battery_before=80.0)
    conn.execute("UPDATE action_log SET timestamp=? WHERE id=(SELECT MAX(id) FROM action_log)", (ts,))


def test_get_throttle_stats_counts_and_top_apps(db_conn, db_path):
    """counts throttle/allow rows after since_ts and ranks the top throttled apps"""
    since = 1_000
    for app, n in (("dropbox", 3), ("zen", 2), ("slack", 1)):
        for _ in range(n):
            _log(db_conn, app, "throttle", since + 10)
    _log(db_conn, "zen", "allow", since + 20)
    _log(db_conn, "zen", "skip", since + 20)
    _log(db_conn, "dropbox", "throttle", since - 5)          # before the window
    db_conn.commit()
    st = _get_throttle_stats(db_path, since)
    assert st == {"throttle_events": 6, "allow_events": 1,
                  "top_throttled": [("dropbox", 3), ("zen", 2), ("slack", 1)]}


def test_get_throttle_stats_top_is_limited_to_five(db_conn, db_path):
    """at most 5 apps in top_throttled"""
    for i in range(8):
        _log(db_conn, f"app{i}", "throttle", 50)
    db_conn.commit()
    assert len(_get_throttle_stats(db_path, 0)["top_throttled"]) == 5


def test_get_throttle_stats_missing_db_is_empty(tmp_path):
    """non-existent DB → {}"""
    assert _get_throttle_stats(tmp_path / "nope.db", 0) == {}


def test_get_throttle_stats_db_without_action_log_is_empty(tmp_path):
    """DB without the action_log table → {} (error swallowed)"""
    import sqlite3
    p = tmp_path / "empty.db"
    sqlite3.connect(p).close()
    assert _get_throttle_stats(p, 0) == {}


# ── generate_report ───────────────────────────────────────────────────────────

def test_generate_report_two_phases_full_summary():
    """both phases measured → summary table, improvement, both phase sections, top apps"""
    base = _phase("Phase A — Baseline (Orbit OFF)", 10.0, drain_w=8.0, avg_power_w=8.1)
    act = _phase("Phase B — Orbit Active", 8.0, drain_w=6.0, avg_power_w=6.2)
    stats = {"throttle_events": 4, "allow_events": 1, "top_throttled": [("dropbox", 3)]}
    md = generate_report(base, act, stats)
    assert md.startswith("# ⚡ Orbit — Evaluation Report")
    assert "## 🏆 Summary" in md
    assert "| Drain rate | **10.00% / hr** | **8.00% / hr** | **+20.0%** |" in md
    assert "| Est. runtime (full charge) | 10.0h | 12.5h | **+150 min** |" in md
    assert "| Avg power draw | 8.00W | 6.00W | **25.0%** |" in md
    assert "### Phase A — Baseline (Orbit OFF)" in md and "### Phase B — Orbit Active" in md
    assert "- **Avg power**: 8.10W" in md
    assert "| dropbox | 3 |" in md
    assert md.endswith("\n")


def test_generate_report_zero_baseline_drain_shows_warning():
    """baseline drain 0 (e.g. on AC) → 'could not compute' summary, no crash"""
    md = generate_report(_phase("A", 0.0), _phase("B", 0.0), {})
    assert "## ⚠ Summary" in md and "Could not compute improvement" in md
    assert "Throttle Activity" not in md


def test_generate_report_single_phase():
    """only the active phase → single-phase notice"""
    md = generate_report(None, _phase("Phase B — Orbit Active", 5.0), {})
    assert "## ℹ Single-phase measurement" in md
    assert "### Phase B — Orbit Active" in md


@pytest.mark.xfail(strict=True, raises=ZeroDivisionError,
                   reason="BUG: summary row divides 100/a without guarding a == 0 "
                          "(benchmark.py generate_report, 'Est. runtime' line)")
def test_generate_report_zero_active_drain_does_not_crash():
    """baseline > 0 and active drain exactly 0 → must not crash"""
    generate_report(_phase("A", 10.0), _phase("B", 0.0), {})


@pytest.mark.xfail(strict=True, raises=ValueError,
                   reason="BUG: measure_phase's '< 2 samples' result has no start_pct/end_pct and "
                          "generate_report formats the '?' default with :.1f")
def test_generate_report_too_few_samples_phase_does_not_crash():
    """the exact dict measure_phase returns for < 2 samples → must not crash"""
    too_few = {"phase": "Phase B — Orbit Active", "drain_rate_pct_per_hour": None, "samples": []}
    generate_report(_phase("A", 10.0), too_few, {})


@pytest.mark.xfail(strict=True, raises=TypeError,
                   reason="BUG: phase details format a None drain rate with :.3f")
def test_generate_report_none_drain_phase_does_not_crash():
    """a phase whose drain is None (other fields present) → must not crash"""
    generate_report(_phase("A", 10.0), _phase("B", None), {})


def test_main_report_only_writes_markdown_file(tmp_path):
    """--report-only re-renders saved results into the markdown report file"""
    results = tmp_path / "benchmark_results.json"
    report = tmp_path / "evaluation_report.md"
    results.write_text(json.dumps({
        "baseline": _phase("Phase A — Baseline (Orbit OFF)", 12.0),
        "active": _phase("Phase B — Orbit Active", 9.0),
        "throttle_stats": {"throttle_events": 2, "allow_events": 0, "top_throttled": []},
    }))
    with patch.object(benchmark, "_RESULTS_JSON", results), \
         patch.object(benchmark, "_REPORT_PATH", report):
        benchmark.main(["--report-only"])
    md = report.read_text()
    assert "### Phase A — Baseline (Orbit OFF)" in md and "### Phase B — Orbit Active" in md
    assert "**+25.0%**" in md


# ── measure_phase (fake clock, fake sysfs) ────────────────────────────────────

def test_measure_phase_computes_drain_from_energy_counter(tmp_path):
    """energy falls 0.01 Wh per 10 s → 3.6 W; percent slope gives %/h; runs instantly"""
    bat = _supply(tmp_path, "BAT0", type="Battery", energy_now=40_000_000,
                  energy_full=50_000_000, status="Discharging")
    _supply(tmp_path, "ADP1", type="Mains", online=0)
    start_t = 1000.0

    def drain(t):
        (bat / "energy_now").write_text(f"{int(40_000_000 - (t - start_t) * 1000)}\n")

    clock = FakeClock(on_sleep=drain)
    t0 = time.perf_counter()
    with patch.object(benchmark, "time", clock), \
         patch.object(benchmark, "read_battery", _reader_for(tmp_path)):
        res = measure_phase("P", duration_s=100, sample_interval=10, bat_path=bat)
    assert time.perf_counter() - t0 < 2
    assert res["n_samples"] == 11 and clock.slept == [10] * 10
    assert res["drain_w"] == pytest.approx(3.6, rel=1e-3)
    assert res["avg_power_w"] == pytest.approx(3.6, rel=1e-3)      # no power_now → drain_w
    # 0.001 Wh/s of 50 Wh = 0.002 %/s = 7.2 %/h
    assert res["drain_rate_pct_per_hour"] == pytest.approx(7.2, rel=1e-2)
    assert res["start_pct"] == 80.0 and res["end_pct"] < 80.0


def test_measure_phase_last_sleep_is_clipped_to_deadline(tmp_path):
    """duration not a multiple of the interval → last sleep is the remainder"""
    bat = _supply(tmp_path, "BAT0", type="Battery", capacity=50)
    clock = FakeClock()
    with patch.object(benchmark, "time", clock), \
         patch.object(benchmark, "read_battery", _reader_for(tmp_path)):
        res = measure_phase("P", duration_s=25, sample_interval=10, bat_path=bat)
    assert clock.slept == [10, 10, 5]
    assert res["drain_rate_pct_per_hour"] == 0.0 and res["drain_w"] is None


def test_measure_phase_raises_charger_connected_on_ac(tmp_path):
    """the fake power supply reports AC online → ChargerConnected"""
    bat = _supply(tmp_path, "BAT0", type="Battery", capacity=50)
    _supply(tmp_path, "AC", type="Mains", online=1)
    clock = FakeClock()
    with patch.object(benchmark, "time", clock), \
         patch.object(benchmark, "read_battery", _reader_for(tmp_path)), \
         pytest.raises(ChargerConnected, match="charger connected"):
        measure_phase("Phase A", duration_s=60, sample_interval=10, bat_path=bat)
    assert clock.slept == []                          # aborted on the very first sample


def test_measure_phase_charger_plugged_mid_phase(tmp_path):
    """AC appearing mid-phase aborts the measurement"""
    bat = _supply(tmp_path, "BAT0", type="Battery", capacity=50)
    adp = _supply(tmp_path, "ADP1", type="Mains", online=0)

    def plug(t):
        if t >= 1030:
            (adp / "online").write_text("1\n")

    clock = FakeClock(on_sleep=plug)
    with patch.object(benchmark, "time", clock), \
         patch.object(benchmark, "read_battery", _reader_for(tmp_path)), \
         pytest.raises(ChargerConnected):
        measure_phase("P", duration_s=600, sample_interval=10, bat_path=bat)
    assert clock.slept == [10, 10, 10]


def test_measure_phase_allow_ac_keeps_measuring(tmp_path):
    """allow_ac=True measures even on AC"""
    bat = _supply(tmp_path, "BAT0", type="Battery", capacity=50)
    _supply(tmp_path, "AC", type="Mains", online=1)
    with patch.object(benchmark, "time", FakeClock()), \
         patch.object(benchmark, "read_battery", _reader_for(tmp_path)):
        res = measure_phase("P", duration_s=20, sample_interval=10, bat_path=bat, allow_ac=True)
    assert res["n_samples"] == 3


def test_measure_phase_too_few_samples_returns_none_drain(tmp_path):
    """no readable percent → drain None and a warning (no exception)"""
    bat = _supply(tmp_path, "BAT0", type="Battery")
    with patch.object(benchmark, "time", FakeClock()), \
         patch.object(benchmark, "read_battery", _reader_for(tmp_path)):
        res = measure_phase("P", duration_s=20, sample_interval=10, bat_path=bat)
    assert res == {"phase": "P", "drain_rate_pct_per_hour": None, "samples": []}

