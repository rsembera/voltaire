"""Read battery and process data from /sys and /proc.

Battery and AC adapter paths are re-scanned on every read rather than cached
at import time, so devices that appear or disappear at runtime (docks,
hot-swappable second batteries, the app starting before udev settles) are
picked up without a restart. A scan is a handful of small sysfs reads —
negligible next to the 5s/60s polling intervals.

Multi-battery systems (e.g. dual-battery ThinkPads) are aggregated into a
single logical battery: energies and power are summed, status is combined,
and capacity is energy-weighted across packs.
"""

import os
from pathlib import Path

POWER_SUPPLY_PATH = Path("/sys/class/power_supply")

# Clock ticks per second — constant for the life of the system; read once
# at import rather than one sysconf call per process per collection cycle.
_CLK_TCK = os.sysconf("SC_CLK_TCK")

_BATTERY_KEYS = [
    "capacity_pct", "status", "energy_now_uwh", "energy_full_uwh",
    "energy_full_design_uwh", "power_now_uw", "voltage_now_uv",
    "cycle_count", "charge_start_threshold", "charge_end_threshold",
    "ac_online",
]


def _supplies_of_type(wanted):
    """Yield power-supply paths of the given sysfs type, freshly scanned."""
    if not POWER_SUPPLY_PATH.exists():
        return
    for candidate in sorted(POWER_SUPPLY_PATH.iterdir()):
        try:
            if (candidate / "type").read_text().strip() == wanted:
                yield candidate
        except OSError:
            continue


def find_batteries():
    """Return the paths of the computer's own batteries.

    Wireless mice, keyboards and headsets appear here too, marked with scope
    "Device". Counting one would average its charge with the laptop's. Laptop
    batteries say "System" or have no scope file. Empty bays are skipped.
    """
    return [p for p in _supplies_of_type("Battery")
            if _read_str(p / "scope") != "Device"
            and _read_int(p / "present") != 0]


def read_ac_online():
    """1 if any AC adapter is online, 0 if all are offline, None if unknown.

    Some machines expose more than one Mains-type supply (a barrel jack and
    a dock, say). Reading only the first could report "unplugged" while the
    other one is powering the machine.
    """
    states = [_read_int(p / "online") for p in _supplies_of_type("Mains")]
    states = [s for s in states if s is not None]
    if not states:
        return None
    return 1 if any(s == 1 for s in states) else 0


def battery_present():
    """True if at least one battery is currently detected."""
    return bool(find_batteries())


def _read_int(filepath):
    """Read an integer from a sysfs file, returning None on failure.

    OSError covers FileNotFoundError/PermissionError as well as EIO/ENODEV,
    which sysfs can raise around suspend/resume or device removal.
    """
    try:
        return int(filepath.read_text().strip())
    except (OSError, ValueError):
        return None


def _read_str(filepath):
    """Read a string from a sysfs file, returning None on failure."""
    try:
        return filepath.read_text().strip()
    except OSError:
        return None


def _read_one_battery(bat_path):
    """Read a single battery's state, normalising charge_* to energy_*."""
    voltage_now = _read_int(bat_path / "voltage_now")
    energy_now = _read_int(bat_path / "energy_now")
    energy_full = _read_int(bat_path / "energy_full")
    energy_full_design = _read_int(bat_path / "energy_full_design")
    power_now = _read_int(bat_path / "power_now")

    # Fallback for batteries that report charge (µAh) instead of energy (µWh).
    # Convert using a reference voltage: voltage_min_design preferred (constant,
    # so the health ratio energy_full/energy_full_design stays consistent),
    # falling back to the instantaneous voltage.
    if energy_now is None or energy_full is None or energy_full_design is None:
        v_ref = _read_int(bat_path / "voltage_min_design") or voltage_now
        if v_ref:
            def _uah_to_uwh(uah):
                return uah * v_ref // 1_000_000 if uah is not None else None
            if energy_now is None:
                energy_now = _uah_to_uwh(_read_int(bat_path / "charge_now"))
            if energy_full is None:
                energy_full = _uah_to_uwh(_read_int(bat_path / "charge_full"))
            if energy_full_design is None:
                energy_full_design = _uah_to_uwh(
                    _read_int(bat_path / "charge_full_design"))

    # Fallback for batteries that report current (µA) instead of power (µW).
    if power_now is None and voltage_now:
        current_now = _read_int(bat_path / "current_now")
        if current_now is not None:
            power_now = abs(current_now) * voltage_now // 1_000_000

    return {
        "capacity_pct": _read_int(bat_path / "capacity"),
        "status": _read_str(bat_path / "status"),
        "energy_now_uwh": energy_now,
        "energy_full_uwh": energy_full,
        "energy_full_design_uwh": energy_full_design,
        "power_now_uw": power_now,
        "voltage_now_uv": voltage_now,
        "cycle_count": _read_int(bat_path / "cycle_count"),
        "charge_start_threshold": _read_int(bat_path / "charge_control_start_threshold"),
        "charge_end_threshold": _read_int(bat_path / "charge_control_end_threshold"),
    }


def _sum_or_none(values):
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def _sum_if_complete(values):
    """Sum, or None if any pack's reading is missing.

    A total that silently leaves out a pack looks like a sudden loss of
    charge.
    """
    vals = list(values)
    return None if any(v is None for v in vals) else sum(vals)


def _first_not_none(values):
    for v in values:
        if v is not None:
            return v
    return None


def read_battery():
    """Read current battery state, aggregated across all batteries.

    Returns a dict of values (all None if no battery is present).
    """
    bats = find_batteries()
    if not bats:
        return {k: None for k in _BATTERY_KEYS}

    readings = [_read_one_battery(p) for p in bats]

    energy_now = _sum_if_complete(r["energy_now_uwh"] for r in readings)
    energy_full = _sum_if_complete(r["energy_full_uwh"] for r in readings)
    energy_full_design = _sum_if_complete(r["energy_full_design_uwh"] for r in readings)
    power_now = _sum_or_none(r["power_now_uw"] for r in readings)

    # Capacity: trust the kernel's reading for a single battery; for multiple
    # batteries derive an energy-weighted total, falling back to a plain mean.
    if len(readings) == 1:
        capacity = readings[0]["capacity_pct"]
    elif energy_now is not None and energy_full:
        capacity = round(energy_now / energy_full * 100)
    else:
        # Weighted by size where the sizes are known, so that losing sight of
        # one pack's charge doesn't shift the total.
        known = [(r["capacity_pct"], r["energy_full_uwh"]) for r in readings
                 if r["capacity_pct"] is not None]
        if not known:
            capacity = None
        elif all(full for _pct, full in known):
            capacity = round(sum(pct * full for pct, full in known)
                             / sum(full for _pct, full in known))
        else:
            capacity = round(sum(pct for pct, _full in known) / len(known))

    # Status: dual-battery systems charge/discharge one pack at a time, so
    # an active state on any pack describes the system. Priority order:
    # Charging > Discharging > Not charging > Full.
    statuses = [r["status"] for r in readings if r["status"]]
    status = None
    for s in ("Charging", "Discharging", "Not charging", "Full"):
        if s in statuses:
            status = s
            break
    if status is None and statuses:
        status = statuses[0]

    return {
        "capacity_pct": capacity,
        "status": status,
        "energy_now_uwh": energy_now,
        "energy_full_uwh": energy_full,
        "energy_full_design_uwh": energy_full_design,
        "power_now_uw": power_now,
        # Display-only fields: first battery's voltage; the highest (most
        # worn) cycle count; first available thresholds.
        "voltage_now_uv": _first_not_none(r["voltage_now_uv"] for r in readings),
        "cycle_count": max((r["cycle_count"] for r in readings
                            if r["cycle_count"] is not None), default=None),
        "charge_start_threshold": _first_not_none(
            r["charge_start_threshold"] for r in readings),
        "charge_end_threshold": _first_not_none(
            r["charge_end_threshold"] for r in readings),
        "ac_online": read_ac_online(),
    }


def read_processes():
    """Read per-process CPU time from /proc. Returns list of dicts.

    Returns ALL processes with >0 cumulative CPU time. Top-N selection is
    the daemon's job — it must happen on per-interval deltas, not lifetime
    totals, or briefly-busy processes never get logged at all.
    """
    processes = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            # Read process name
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            # Read CPU time from /proc/[pid]/stat
            stat = Path(f"/proc/{pid}/stat").read_text()
            # Fields 14 and 15 are utime and stime (in clock ticks)
            fields = stat.rsplit(")", 1)[1].split()
            utime = int(fields[11])      # field 14 (utime), index 11 after comm
            stime = int(fields[12])      # field 15 (stime)
            starttime = int(fields[19])  # field 22 (starttime, ticks since boot)
            total_ticks = utime + stime
            if total_ticks == 0:
                continue
            cpu_time_ms = (total_ticks * 1000) // _CLK_TCK
            processes.append({
                "pid": pid,
                "name": comm,
                "cpu_time_ms": cpu_time_ms,
                # starttime uniquely identifies a process *incarnation* — two
                # processes can share a recycled PID, but never a PID and a
                # start tick. The daemon keys its delta tracker on both.
                "starttime": starttime,
            })
        except (OSError, ValueError, IndexError):
            # Process disappeared or unreadable — skip
            continue

    return processes
