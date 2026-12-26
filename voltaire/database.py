"""Database schema and connection management for Voltaire."""

import logging
import sqlite3
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

# Schema history:
#   v1 (implicit, user_version=0): timestamps in localtime, unused cpu_pct column
#   v2: timestamps in UTC (displayed in local time by the UI), cpu_pct dropped
#
# Localtime timestamps break ordering across the DST fall-back hour. Mixing
# old localtime rows with new UTC rows would scramble the charts, so upgrading
# from v1 wipes the tables instead of migrating (pre-release test data only).
SCHEMA_VERSION = 2

# Databases older than this hold the local-time rows described above. They
# are the only ones an upgrade may wipe: raising SCHEMA_VERSION for any other
# reason must leave the history alone.
FIRST_UTC_VERSION = 2


_TABLES = """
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
    cpu_time_ms INTEGER NOT NULL,
    on_battery INTEGER
);

-- Long-term per-day capacity summary. Unlike battery_log, this is
-- never pruned, so the capacity-health trend survives the full life
-- of the battery. The daemon upserts into it each cycle; days are
-- grouped in local time to match how the chart presents them.
CREATE TABLE IF NOT EXISTS capacity_daily (
    day TEXT PRIMARY KEY,
    energy_full_uwh REAL,
    energy_full_design_uwh REAL,
    cycle_count INTEGER,
    sample_count INTEGER NOT NULL
);

-- Sampling-interval history: one row each time the daemon starts
-- with a different interval than last recorded. Lets the History
-- chart judge each stretch of samples against the interval it was
-- taken at. A handful of rows over the life of an install; never
-- pruned. Additive, so no schema-version bump.
CREATE TABLE IF NOT EXISTS sampling_interval (
    timestamp TEXT PRIMARY KEY
        DEFAULT (strftime('%Y-%m-%dT%H:%M:%S', 'now')),
    interval_seconds INTEGER NOT NULL
);

-- What each interruption in the samples was (see gaps.py). Starts with
-- 1.2.0: earlier gaps can't be labelled after the fact. A few rows a
-- day, never pruned. Additive, so no schema-version bump.
CREATE TABLE IF NOT EXISTS gap_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    end_sample_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    gap_seconds REAL NOT NULL,
    slept_seconds REAL,
    capacity_start INTEGER,
    capacity_end INTEGER,
    energy_start_uwh INTEGER,
    energy_end_uwh INTEGER,
    energy_full_start_uwh INTEGER,
    energy_full_end_uwh INTEGER,
    status_start TEXT,
    status_end TEXT,
    ac_start INTEGER,
    ac_end INTEGER
);

-- The daemon's circumstances at its latest sample: one row,
-- overwritten each cycle, compared with the next sample's.
CREATE TABLE IF NOT EXISTS daemon_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    sample_id INTEGER NOT NULL,
    boot_id TEXT NOT NULL,
    boot_clock REAL NOT NULL,
    suspend_offset REAL NOT NULL,
    interval_seconds INTEGER NOT NULL,
    clean_stop INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gap_log_end
    ON gap_log(end_time);

CREATE INDEX IF NOT EXISTS idx_battery_log_timestamp
    ON battery_log(timestamp);

CREATE INDEX IF NOT EXISTS idx_process_log_timestamp
    ON process_log(timestamp);
"""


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
    conn.execute("PRAGMA foreign_keys=ON")
    # Two processes share this DB (daemon writes, app reads). WAL keeps
    # readers and writers out of each other's way, but a brief lock is
    # still possible around checkpoints — wait up to 3s instead of
    # immediately raising SQLITE_BUSY.
    conn.execute("PRAGMA busy_timeout=3000")
    _enable_wal(conn)
    return conn


def _enable_wal(conn):
    """Switch to WAL mode, which sticks to the file once set.

    SQLite doesn't wait its turn for this one, so if the app and the daemon
    both open a new database at once, one of them has to try again.
    """
    for attempt in range(40):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError:
            if attempt == 39:
                raise
            time.sleep(0.05)


class NewerDatabase(RuntimeError):
    """The database was written by a later version of Voltaire."""


def _backup_before_upgrade(conn, old_version):
    """Snapshot the live database to <db>.bak. Returns True on success.

    Reads through a second connection, so it works while the caller holds the
    write lock, and includes un-checkpointed WAL pages. Written beside the
    target and moved into place, so a failure can't spoil an earlier backup.
    """
    tmp_path = None
    try:
        db_path = conn.execute("PRAGMA database_list").fetchone()[2]
        if not db_path:
            return True  # in-memory DB (tests) — nothing to back up
        bak_path, tmp_path = db_path + ".bak", db_path + ".bak.tmp"
        Path(tmp_path).unlink(missing_ok=True)
        source, dest = sqlite3.connect(db_path), sqlite3.connect(tmp_path)
        try:
            source.backup(dest)
        finally:
            dest.close()
            source.close()
        os.replace(tmp_path, bak_path)
        log.info("Backed up schema-v%d database to %s", old_version, bak_path)
        return True
    except Exception:
        log.exception("Pre-upgrade backup failed")
        return False
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)


def _statements(script):
    """Split a script into statements, leaving comments out."""
    code = "\n".join(line for line in script.splitlines()
                     if not line.strip().startswith("--"))
    return [part for part in code.split(";") if part.strip()]


def _version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _table_names(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _has_on_battery(conn):
    return any(r[1] == "on_battery"
               for r in conn.execute("PRAGMA table_info(process_log)"))


def _is_current(conn):
    """True if there is nothing to create or upgrade."""
    return (_version(conn) == SCHEMA_VERSION
            and {"battery_log", "process_log", "capacity_daily",
                 "sampling_interval", "gap_log", "daemon_state"}
            <= _table_names(conn)
            and _has_on_battery(conn))


def init_db(conn):
    """Bring the database up to date. Writes nothing if it already is.

    The app and the daemon both call this, possibly at the same moment, so the
    decision to upgrade is taken while holding the write lock. Everything
    happens in one transaction: it all takes effect, or none of it does.

    Post-1.0, schema changes should be additive. An upgrade snapshots the
    database to <db>.bak first; the one destructive upgrade (pre-UTC data)
    is refused if that snapshot can't be made. A database from a newer version
    raises NewerDatabase and is left alone.
    """
    if _is_current(conn):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = _version(conn)  # may have changed while we waited
        if version > SCHEMA_VERSION:
            raise NewerDatabase(
                "This database is from a newer version of Voltaire")
        if version < SCHEMA_VERSION and "battery_log" in _table_names(conn):
            backed_up = _backup_before_upgrade(conn, version)
            if version < FIRST_UTC_VERSION:
                if not backed_up:
                    raise RuntimeError(
                        "Not clearing the old database without a backup")
                conn.execute("DROP TABLE IF EXISTS battery_log")
                conn.execute("DROP TABLE IF EXISTS process_log")
        # One at a time: executescript() would commit the transaction.
        for statement in _statements(_TABLES):
            conn.execute(statement)
        if not _has_on_battery(conn):
            conn.execute("ALTER TABLE process_log ADD COLUMN on_battery INTEGER")
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
