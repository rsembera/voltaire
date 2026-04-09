"""Voltaire data collection daemon.

Reads battery stats and top processes every minute, logs to SQLite.
Designed to run as a systemd user service.
"""

import signal
import sys
import time
import logging

from voltaire.database import get_connection, init_db
from voltaire.reader import read_battery, read_processes

INTERVAL_SECONDS = 60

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


def collect_once(conn):
    """Perform a single data collection cycle."""
    # Battery data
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


def main():
    """Main daemon loop."""
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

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

    log.info("Voltaire daemon started (interval: %ds)", INTERVAL_SECONDS)

    while running:
        try:
            collect_once(conn)
            log.info("Collected battery + process snapshot")
        except Exception:
            log.exception("Error during collection")

        # Sleep in small increments so we can respond to signals promptly
        for _ in range(INTERVAL_SECONDS):
            if not running:
                break
            time.sleep(1)

    conn.close()
    log.info("Voltaire daemon stopped")


if __name__ == "__main__":
    main()
