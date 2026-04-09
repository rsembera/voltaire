"""Read battery and process data from /sys and /proc."""

from pathlib import Path


BAT_PATH = Path("/sys/class/power_supply/BAT0")


def _read_int(filepath):
    """Read an integer from a sysfs file, returning None on failure."""
    try:
        return int(filepath.read_text().strip())
    except (FileNotFoundError, ValueError, PermissionError):
        return None


def _read_str(filepath):
    """Read a string from a sysfs file, returning None on failure."""
    try:
        return filepath.read_text().strip()
    except (FileNotFoundError, PermissionError):
        return None


def read_battery():
    """Read current battery state. Returns a dict of values."""
    return {
        "capacity_pct": _read_int(BAT_PATH / "capacity"),
        "status": _read_str(BAT_PATH / "status"),
        "energy_now_uwh": _read_int(BAT_PATH / "energy_now"),
        "energy_full_uwh": _read_int(BAT_PATH / "energy_full"),
        "energy_full_design_uwh": _read_int(BAT_PATH / "energy_full_design"),
        "power_now_uw": _read_int(BAT_PATH / "power_now"),
        "voltage_now_uv": _read_int(BAT_PATH / "voltage_now"),
        "cycle_count": _read_int(BAT_PATH / "cycle_count"),
        "charge_start_threshold": _read_int(BAT_PATH / "charge_control_start_threshold"),
        "charge_end_threshold": _read_int(BAT_PATH / "charge_control_end_threshold"),
        "ac_online": _read_int(Path("/sys/class/power_supply/AC/online")),
    }


def read_processes():
    """Read per-process CPU time from /proc. Returns list of dicts.

    Only includes processes with >0 CPU time to keep the log manageable.
    """
    import os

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
            utime = int(fields[11])  # index 11 after the comm field
            stime = int(fields[12])
            total_ticks = utime + stime
            if total_ticks == 0:
                continue
            # Convert ticks to milliseconds (clock ticks are usually 100/sec)
            clk_tck = os.sysconf("SC_CLK_TCK")
            cpu_time_ms = (total_ticks * 1000) // clk_tck
            processes.append({
                "pid": pid,
                "name": comm,
                "cpu_time_ms": cpu_time_ms,
            })
        except (FileNotFoundError, PermissionError, ValueError, IndexError):
            # Process disappeared or unreadable — skip
            continue

    # Sort by CPU time descending, keep top 20
    processes.sort(key=lambda p: p["cpu_time_ms"], reverse=True)
    return processes[:20]
