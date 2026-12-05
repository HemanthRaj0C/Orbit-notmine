"""
collector/battery.py
────────────────────
Distro-agnostic battery + AC detection from /sys/class/power_supply.

* Finds every supply with type=Battery that powers the *system*
  (skips scope=Device peripherals such as wireless mice / headsets).
* Works with BAT0, BAT1, BAT2, CMB0, macsmc-battery, … — no hard-coded names.
* Laptops with two batteries (ThinkPads) are combined by energy.
* Prefers energy_now/energy_full (µWh) or charge_now/charge_full (µAh) for a
  precise fractional percentage; falls back to the integer `capacity` file.
* Returns None for the percentage when there is no battery (desktops), never
  a fake 100%.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

POWER_SUPPLY_ROOT = Path("/sys/class/power_supply")


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _read_num(path: Path) -> float | None:
    v = _read(path)
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


def find_batteries(root: Path = POWER_SUPPLY_ROOT) -> list[Path]:
    """Return system batteries (sorted by name)."""
    out: list[Path] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return out
    for d in entries:
        if _read(d / "type") != "Battery":
            continue
        if (_read(d / "scope") or "").lower() == "device":
            continue          # peripheral (mouse, keyboard, headset)
        if _read(d / "present") == "0":
            continue
        if (d / "capacity").exists() or (d / "energy_now").exists() or (d / "charge_now").exists():
            out.append(d)
    return out


def find_battery(root: Path = POWER_SUPPLY_ROOT, configured: str | None = "auto") -> Path | None:
    """Primary battery path, honouring an explicit config path when given."""
    if configured and configured != "auto":
        p = Path(configured)
        return p if p.exists() else None
    bats = find_batteries(root)
    return bats[0] if bats else None


def on_ac_power(root: Path = POWER_SUPPLY_ROOT) -> bool | None:
    """True if any mains/USB adapter is online, None if the machine has no adapters."""
    seen = False
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for d in entries:
        typ = _read(d / "type")
        if typ in ("Mains", "USB", "USB_C", "USB_PD", "USB_PD_DRP", "BrickID"):
            seen = True
            if _read(d / "online") == "1":
                return True
    return False if seen else None


@dataclass
class BatteryReading:
    percent: float | None          # 0–100, fractional when energy/charge counters exist
    energy_wh: float | None        # remaining energy (Wh), summed over batteries
    power_w: float | None          # instantaneous discharge power (W), if reported
    status: str | None             # Charging | Discharging | Full | Not charging | Unknown
    on_ac: bool | None


def _battery_numbers(d: Path) -> tuple[float | None, float | None, float | None, float | None]:
    """(now_wh, full_wh, power_w, capacity_pct) for one battery."""
    e_now, e_full = _read_num(d / "energy_now"), _read_num(d / "energy_full")
    volt = _read_num(d / "voltage_now")
    if e_now is None or e_full is None:
        c_now, c_full = _read_num(d / "charge_now"), _read_num(d / "charge_full")
        if c_now is not None and c_full is not None and volt:
            e_now, e_full = c_now * volt / 1e6, c_full * volt / 1e6   # µAh·µV → µWh
    p = _read_num(d / "power_now")
    if p is None:
        cur = _read_num(d / "current_now")
        if cur is not None and volt:
            p = cur * volt / 1e6                                      # µA·µV → µW
    cap = _read_num(d / "capacity")
    to_wh = lambda v: v / 1e6 if v is not None else None              # noqa: E731
    return to_wh(e_now), to_wh(e_full), (abs(p) / 1e6 if p is not None else None), cap


def read_battery(paths: list[Path] | None = None, root: Path = POWER_SUPPLY_ROOT) -> BatteryReading:
    paths = find_batteries(root) if paths is None else paths
    if not paths:
        return BatteryReading(None, None, None, None, on_ac_power(root))
    now_sum = full_sum = 0.0
    have_energy = True
    caps: list[float] = []
    power = 0.0
    have_power = False
    statuses: list[str] = []
    for d in paths:
        e_now, e_full, p, cap = _battery_numbers(d)
        if e_now is None or not e_full:
            have_energy = False
        else:
            now_sum += e_now
            full_sum += e_full
        if cap is not None:
            caps.append(cap)
        if p is not None:
            power += p
            have_power = True
        st = _read(d / "status")
        if st:
            statuses.append(st)
    if have_energy and full_sum > 0:
        pct = max(0.0, min(100.0, now_sum / full_sum * 100.0))
    elif caps:
        pct = sum(caps) / len(caps)
    else:
        pct = None
    status = ("Discharging" if "Discharging" in statuses
              else "Charging" if "Charging" in statuses
              else statuses[0] if statuses else None)
    return BatteryReading(
        percent=round(pct, 2) if pct is not None else None,
        energy_wh=round(now_sum, 4) if have_energy else None,
        power_w=round(power, 3) if have_power else None,
        status=status,
        on_ac=on_ac_power(root),
    )


def read_battery_pct(battery_dir: Path | None = None) -> float | None:
    """Convenience: percentage for one battery dir (or all batteries when None)."""
    return read_battery([battery_dir] if battery_dir else None).percent
