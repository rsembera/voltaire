"""Database schema and connection management for Voltaire."""

import sqlite3
import os
from pathlib import Path

# Schema history:
#   v1 (implicit, user_version=0): timestamps in localtime, unused cpu_pct column
#   v2: timestamps in UTC (displayed in local time by the UI), cpu_pct dropped
#
# Localtime timestamps break ordering across the DST fall-back hour. Mixing
# old localtime rows with new UTC rows would scramble the charts, so upgrading
# from v1 wipes the tables instead of migrating (pre-release test data only).
SCHEMA_VERSION = 2


def get_db_path():
    """Return path to Voltaire's SQLite database, following XDG conventions."""
    data_dir = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "voltaire"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "voltaire.db"


def get_connection(db_path=None):
    """Return a connection to the Voltaire database."""
    if db_path is None:
        db_path = get_db_path()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn):
    """Create all tables if they don't exist, wiping pre-UTC data if found."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < SCHEMA_VERSION:
        conn.executescript("""
            DROP TABLE IF EXISTS battery_log;
            DROP TABLE IF EXISTS process_log;
        """)

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS battery_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S', 'now')),
            capacity_pct INTEGER NOT NULL,
            status TEXT NOT NULL,
            energy_now_uwh INTEGER,
            energy_full_uwh INTEGER,
            energy_full_design_uwh INTEGER,
            power_now_uw INTEGER,
            voltage_now_uv INTEGER,
            cycle_count INTEGER,
            charge_start_threshold INTEGER,
            charge_end_threshold INTEGER,
            ac_online INTEGER
        );

        CREATE TABLE IF NOT EXISTS process_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S', 'now')),
            pid INTEGER NOT NULL,
            name TEXT NOT NULL,
            cpu_time_ms INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_battery_log_timestamp
            ON battery_log(timestamp);

        CREATE INDEX IF NOT EXISTS idx_process_log_timestamp
            ON process_log(timestamp);
    """)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
