"""Voltaire data collection daemon.

Reads battery stats and top processes every minute, logs to SQLite.
Designed to run as a systemd user service.
"""

import signal
import subprocess
import sys
import time
import logging

from voltaire.config import load as load_config, write_default
from voltaire.database import get_connection, init_db
from voltaire.reader import read_battery, read_processes

INTERVAL_SECONDS = 60  # overridden by config at runtime

# Notification thresholds — overridden by config at runtime
NOTIFY_LOW_PCT      = 20
NOTIFY_CRITICAL_PCT = 10

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [voltaire] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

running = True


def handle_signal(signum, frame):
    global running
    log.info("Received signal %d, shutting down...", signum)
    running = False


def notify(summary, body, urgency="normal", icon="battery"):
    """Send a desktop notification via notify-send.

    Urgency: 'low', 'normal', or 'critical'.
    Silently ignores errors (e.g. no display, notify-send not installed).
    """
    try:
        subprocess.run(
            ["notify-send", "--urgency", urgency, "--icon", icon,
             "--app-name", "Voltaire", summary, body],
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass  # notify-send not available — not a fatal error



class NotificationState:
    """Tracks notification state to prevent repeat firing.

    Each threshold is only notified once per crossing — it resets when
    the battery charges back above the threshold or transitions to charging.
    """

    def __init__(self, low_pct=20, critical_pct=10):
        self.low_pct           = low_pct
        self.critical_pct      = critical_pct
        self.low_notified      = False
        self.critical_notified = False
        self.charged_notified  = False

    def check(self, bat):
        """Evaluate battery state and fire notifications as needed."""
        pct    = bat["capacity_pct"]
        status = bat["status"] or ""
        ac     = bat["ac_online"]

        charge_end = bat.get("charge_end_threshold") or 100

        is_charging    = (ac == 1) if ac is not None else (status == "Charging")
        is_discharging = status == "Discharging"

        if is_discharging:
            if pct <= self.critical_pct and not self.critical_notified:
                notify(
                    "Battery Critical",
                    f"{pct}% remaining — plug in now.",
                    urgency="critical",
                    icon="battery-caution",
                )
                log.info("Sent critical battery notification (%d%%)", pct)
                self.critical_notified = True

            elif pct <= self.low_pct and not self.low_notified:
                notify(
                    "Battery Low",
                    f"{pct}% remaining.",
                    urgency="normal",
                    icon="battery-low",
                )
                log.info("Sent low battery notification (%d%%)", pct)
                self.low_notified = True

        if is_charging or pct > self.low_pct:
            self.low_notified = False
        if is_charging or pct > self.critical_pct:
            self.critical_notified = False

        if is_charging and pct >= charge_end and not self.charged_notified:
            notify(
                "Battery Charged",
                f"Charged to {pct}% (threshold: {charge_end}%).",
                urgency="low",
                icon="battery-full-charged",
            )
            log.info("Sent charged notification (%d%%)", pct)
            self.charged_notified = True

        if not is_charging:
            self.charged_notified = False


def collect_once(conn):
    """Perform a single data collection cycle."""
    bat = read_battery()
    if bat["capacity_pct"] is not None:
        conn.execute(
            """INSERT INTO battery_log
               (capacity_pct, status, energy_now_uwh, energy_full_uwh,
                energy_full_design_uwh, power_now_uw, voltage_now_uv,
                cycle_count, charge_start_threshold, charge_end_threshold, ac_online)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                bat["capacity_pct"],
                bat["status"],
                bat["energy_now_uwh"],
                bat["energy_full_uwh"],
                bat["energy_full_design_uwh"],
                bat["power_now_uw"],
                bat["voltage_now_uv"],
                bat["cycle_count"],
                bat["charge_start_threshold"],
                bat["charge_end_threshold"],
                bat["ac_online"],
            ),
        )

    # Process data — top 20 by CPU time
    processes = read_processes()
    for proc in processes:
        conn.execute(
            """INSERT INTO process_log (pid, name, cpu_time_ms)
               VALUES (?, ?, ?)""",
            (proc["pid"], proc["name"], proc["cpu_time_ms"]),
        )

    conn.commit()
    return bat


def main():
    """Main daemon loop."""
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # Load config, writing defaults if no file exists yet
    write_default()
    cfg = load_config()

    interval    = cfg.getint("daemon", "interval_seconds")
    notif_on    = cfg.getboolean("notifications", "enabled")
    low_pct     = cfg.getint("notifications", "low_battery_pct")
    critical_pct = cfg.getint("notifications", "critical_battery_pct")

    log.info("Notifications %s (low=%d%%, critical=%d%%)",
             "enabled" if notif_on else "disabled", low_pct, critical_pct)

    conn = get_connection()
    init_db(conn)

    # Prune old data on startup
    try:
        conn.execute("DELETE FROM battery_log WHERE timestamp < datetime('now', '-30 days', 'localtime')")
        conn.execute("DELETE FROM process_log WHERE timestamp < datetime('now', '-30 days', 'localtime')")
        conn.commit()
        log.info("Pruned entries older than 30 days")
    except Exception:
        log.exception("Error pruning old data")

    log.info("Voltaire daemon started (interval: %ds)", interval)

    notif_state = NotificationState(low_pct=low_pct, critical_pct=critical_pct)

    while running:
        try:
            bat = collect_once(conn)
            log.info("Collected battery + process snapshot")
            if bat["capacity_pct"] is not None and notif_on:
                notif_state.check(bat)
        except Exception:
            log.exception("Error during collection")

        for _ in range(interval):
            if not running:
                break
            time.sleep(1)

    conn.close()
    log.info("Voltaire daemon stopped")


if __name__ == "__main__":
    main()
