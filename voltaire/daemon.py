"""Voltaire data collection daemon.

Reads battery stats and top processes every minute, logs to SQLite.
Designed to run as a systemd user service.
"""

import os
import select
import signal
import subprocess
import sys
import time
import logging
from datetime import datetime

from voltaire import gaps
from voltaire.config import load as load_config, write_default
from voltaire.database import NewerDatabase, get_connection, init_db
from voltaire.reader import read_battery, read_processes
from voltaire.i18n import _

# Number of top processes (by per-interval CPU delta) logged each cycle
TOP_N_PROCESSES = 20

# How often to prune old rows (daemon may run for months without restart)
PRUNE_INTERVAL_SECONDS = 24 * 3600

# Per-process CPU time tracker — holds the last raw cumulative cpu_time_ms
# from /proc/<pid>/stat, keyed by (pid, starttime). Keying on starttime as
# well as PID means a recycled PID (old process exits, a new one gets the
# same number) can never have a delta computed across two different
# processes. Used to compute per-interval deltas so the Processes tab
# reflects recent CPU usage rather than lifetime totals.
_last_cpu_time = {}

# Boot-clock time of the previous collection cycle, in clock ticks — the
# same unit and clock as a process's starttime in /proc/<pid>/stat. Lets
# collect_once tell a process born since the last cycle (its whole CPU time
# belongs to this interval) from one that merely predates the daemon.
_CLK_TCK = os.sysconf("SC_CLK_TCK")
_last_collect_ticks = None

# Whether the previous cycle found the machine on battery (None: unknown).
# The CPU time in a cycle covers the stretch since the previous one, so it
# counts as battery use only if both ends were on battery.
_last_on_battery = None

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
        # True until the first check() — see the start-up guard there.
        self._first_check      = True
        # Track when we first noticed "plugged in but not charging" below threshold.
        # If this persists for >10 min, fire a notification (once per occurrence).
        self._stuck_since      = None
        self._stuck_notified   = False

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
                    _("Battery Critical"),
                    _("{pct}{percent} remaining — plug in now.").format(pct=pct, percent="%"),
                    urgency="critical",
                    icon="battery-caution",
                )
                log.info("Sent critical battery notification (%d%%)", pct)
                self.critical_notified = True
                # Critical supersedes low. Without this, arriving already
                # below the critical level (resume, daemon start) sent
                # "Battery Low" one cycle after "Battery Critical".
                self.low_notified = True

            elif pct <= self.low_pct and not self.low_notified:
                notify(
                    _("Battery Low"),
                    _("{pct}{percent} remaining.").format(pct=pct, percent="%"),
                    urgency="normal",
                    icon="battery-low",
                )
                log.info("Sent low battery notification (%d%%)", pct)
                self.low_notified = True

        if is_charging or pct > self.low_pct:
            self.low_notified = False
        if is_charging or pct > self.critical_pct:
            self.critical_notified = False

        # A daemon (re)start while already sitting on AC at the ceiling is
        # not a "just finished charging" event — without this guard every
        # boot and every Preferences → Apply announced it again.
        if self._first_check:
            self._first_check = False
            if is_charging and pct >= charge_end:
                self.charged_notified = True

        if is_charging and pct >= charge_end and not self.charged_notified:
            notify(
                _("Battery Charged"),
                _("Charged to {pct}{percent} (threshold: {charge_end}{percent}).").format(pct=pct, charge_end=charge_end, percent="%"),
                urgency="low",
                icon="battery-full-charged",
            )
            log.info("Sent charged notification (%d%%)", pct)
            self.charged_notified = True

        if not is_charging:
            self.charged_notified = False

        # --- "Plugged in but not charging" check -----------------------
        # Fires when the AC adapter is connected but the battery isn't actually
        # charging AND the battery is below the user's charge-start threshold.
        # This catches: loose cable, failed USB-C PD negotiation, dead charger,
        # or any other case where the laptop thinks it's plugged in but no
        # current is actually flowing. Waits 10 minutes before firing to avoid
        # false positives during brief AC state transitions.
        # NB: status == "Discharging" with AC present deliberately counts as
        # stuck — a failed PD negotiation presents exactly this way. The
        # trade-off is that 10+ minutes of sustained load exceeding an
        # underpowered charger's output also fires; that's accepted, since
        # it's a situation worth being told about anyway.
        # A start threshold of 0 is the firmware's way of saying "not set"
        # (thinkpad_acpi reports 0/100 by default) — treat it as unset, or
        # "below the start threshold" could never be true.
        charge_start = bat.get("charge_start_threshold") or None
        ac_plugged = (ac == 1)
        # "Not charging" = AC present, but status isn't Charging and isn't Full.
        # Status can be "Not charging", "Discharging", "Unknown", etc.
        not_charging = status not in ("Charging", "Full")
        # Only flag if we're below the point where the firmware *would* charge.
        # If charge_start is unset, fall back to 5 points under the charge
        # ceiling (95% when charging to full). Measuring from the ceiling
        # keeps an end-only limit such as 80% from reading as stuck.
        threshold = charge_start if charge_start is not None else charge_end - 5
        below_start = pct < threshold

        if ac_plugged and not_charging and below_start:
            # time.monotonic() excludes suspended time on Linux, so this
            # measures 10 minutes of *observed* stuck state — a suspend in
            # the middle of the window can't fire the alert on resume.
            if self._stuck_since is None:
                self._stuck_since = time.monotonic()
            elif (time.monotonic() - self._stuck_since >= 600  # 10 minutes
                  and not self._stuck_notified):
                notify(
                    _("Charger Not Charging"),
                    _("Plugged in at {pct}{percent}, but the battery isn't charging. Check the cable and power source.").format(pct=pct, percent="%"),
                    urgency="critical",
                    icon="battery-caution",
                )
                log.info("Sent stuck-charger notification (%d%%, status=%s)", pct, status)
                self._stuck_notified = True
        else:
            # Condition cleared — reset so we can warn again next time it happens.
            self._stuck_since = None
            self._stuck_notified = False


def collect_once(conn, interval=60):
    """Perform a single data collection cycle."""
    bat, clocks = read_steady()
    if bat["capacity_pct"] is not None:
        sample_id = conn.execute(
            """INSERT INTO battery_log
               (capacity_pct, status, energy_now_uwh, energy_full_uwh,
                energy_full_design_uwh, power_now_uw, voltage_now_uv,
                cycle_count, charge_start_threshold, charge_end_threshold, ac_online)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                bat["capacity_pct"],
                # status column is NOT NULL — don't lose the whole row just
                # because the status file was momentarily unreadable
                bat["status"] or "Unknown",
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
        ).lastrowid
        # Safe on disk before anything else is attempted: no fault below can
        # cost us the sample.
        conn.commit()
        try:
            if clocks is not None:
                record_gap(conn, sample_id, clocks, interval)
            conn.commit()
        except Exception:
            conn.rollback()
            log.exception("Error labelling the gap before this sample")

    try:
        log_processes(conn, bat)
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Error logging processes")

    # Keep the long-term capacity rollup current (idempotent upsert).
    rollup_capacity(conn)
    return bat


def read_steady():
    """Read the battery and the clocks as of the same moment.

    If the machine went to sleep between the two, they describe different
    moments, so read again. The clocks are None if that keeps happening or
    they can't be read: the battery reading still counts, and only the gap
    before it goes unlabelled.
    """
    for _attempt in range(3):
        before = _clocks_or_none()
        bat = read_battery()
        after = _clocks_or_none()
        if before is None or after is None:
            return bat, None
        if after[1] - before[1] < 1:
            return bat, after
    return bat, None


def _clocks_or_none():
    try:
        return gaps.clocks()
    except OSError:
        log.exception("Could not read the clocks")
        return None


def on_battery(bat):
    """True or False, or None if there was no reading."""
    if bat["capacity_pct"] is None or bat["status"] is None:
        return None
    return bat["status"] == "Discharging" and bat["ac_online"] != 1


def log_processes(conn, bat):
    """Log the busiest processes since the previous cycle."""
    global _last_collect_ticks, _last_on_battery
    start_on_battery, _last_on_battery = _last_on_battery, None
    # Process data — cpu_time_ms from /proc/<pid>/stat is cumulative since
    # process start. Compute the per-interval *delta* for every process, THEN
    # keep the top N by delta. Selecting top-N on lifetime totals (the old
    # behaviour) meant briefly-busy processes never got logged, and PIDs
    # bouncing in and out of the top 20 kept losing their baselines.
    now_ticks = time.clock_gettime(time.CLOCK_BOOTTIME) * _CLK_TCK
    # If this fails, the start of the next interval stays unknown: its CPU
    # time will reach back past this cycle.
    processes = read_processes()
    _last_on_battery = on_battery(bat)
    ends = (start_on_battery, _last_on_battery)
    whole_interval = None if None in ends else int(all(ends))
    current_seen = set()
    deltas = []
    for proc in processes:
        key = (proc["pid"], proc["starttime"])
        current_seen.add(key)
        raw = proc["cpu_time_ms"]
        prev = _last_cpu_time.get(key)
        _last_cpu_time[key] = raw
        if prev is None:
            # First time seeing this process incarnation. (A recycled PID
            # lands here too: its starttime differs, so it gets a fresh key
            # rather than the old baseline.)
            if (_last_collect_ticks is not None
                    and proc["starttime"] >= _last_collect_ticks):
                # Born since the previous cycle: everything it has used so
                # far, it used in this interval. Skipping it (the old
                # behaviour) under-reported bursty work such as builds.
                prev = 0
            else:
                # Predates our previous cycle (the daemon has just started):
                # no baseline, so no meaningful delta until next interval.
                continue
        if raw < prev:
            # Shouldn't be possible with (pid, starttime) keying — cumulative
            # CPU time is monotonic for a single process — but guard anyway.
            continue
        delta = raw - prev
        if delta <= 0:
            continue  # process didn't use any CPU this interval
        deltas.append((proc["pid"], proc["name"], delta))

    _last_collect_ticks = now_ticks

    deltas.sort(key=lambda d: d[2], reverse=True)
    for pid, name, delta in deltas[:TOP_N_PROCESSES]:
        conn.execute(
            """INSERT INTO process_log (pid, name, cpu_time_ms, on_battery)
               VALUES (?, ?, ?, ?)""",
            (pid, name, delta, whole_interval),
        )

    # Prune dead process keys from the tracker so it doesn't grow unbounded
    dead = [key for key in _last_cpu_time if key not in current_seen]
    for key in dead:
        del _last_cpu_time[key]


def record_gap(conn, sample_id, clocks, interval):
    """Label the stretch before a new sample, then note where we are now."""
    boot, (clock, offset) = gaps.boot_id(), clocks
    new = conn.execute(
        "SELECT * FROM battery_log WHERE id = ?", (sample_id,)).fetchone()
    prev = conn.execute(
        "SELECT * FROM battery_log WHERE id < ? ORDER BY id DESC LIMIT 1",
        (sample_id,)).fetchone()
    state = conn.execute("SELECT * FROM daemon_state").fetchone()

    # The saved state must describe the previous sample. It won't after a
    # spell on 1.1.5, which records samples but knows nothing of this table.
    if state and prev and state["sample_id"] == prev["id"]:
        if boot == state["boot_id"]:
            # The wall clock may have been corrected in between (time sync
            # often follows a wake); this one can't be.
            gap_seconds = clock - state["boot_clock"]
        else:
            # Across a reboot there is only the wall clock to go by.
            gap_seconds = max(0.0, (
                datetime.fromisoformat(new["timestamp"])
                - datetime.fromisoformat(prev["timestamp"])).total_seconds())
        # Judged by the interval that sample was taken at, which is when the
        # next one was due.
        found = gaps.classify(
            state["boot_id"], state["suspend_offset"], state["clean_stop"],
            boot, offset, gap_seconds,
            gaps.gap_threshold_for(state["interval_seconds"]))
        if found:
            kind, slept = found
            conn.execute(
                """INSERT INTO gap_log
                       (start_time, end_time, end_sample_id, kind,
                        gap_seconds, slept_seconds,
                        capacity_start, capacity_end,
                        energy_start_uwh, energy_end_uwh,
                        energy_full_start_uwh, energy_full_end_uwh,
                        status_start, status_end, ac_start, ac_end)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (prev["timestamp"], new["timestamp"], sample_id, kind,
                 gap_seconds, slept,
                 prev["capacity_pct"], new["capacity_pct"],
                 prev["energy_now_uwh"], new["energy_now_uwh"],
                 prev["energy_full_uwh"], new["energy_full_uwh"],
                 prev["status"], new["status"],
                 prev["ac_online"], new["ac_online"]))

    conn.execute(
        """INSERT OR REPLACE INTO daemon_state
               (id, sample_id, boot_id, boot_clock, suspend_offset,
                interval_seconds, clean_stop)
           VALUES (1, ?, ?, ?, ?, ?, 0)""",
        (sample_id, boot, clock, offset, interval))


def record_clean_stop(conn, interval):
    """Note an orderly stop, so the next boot can tell it from a crash."""
    try:
        state = conn.execute("SELECT * FROM daemon_state").fetchone()
        # Woken and shut down again before the next sample was due: take it
        # now, or the sleep would be filed as part of the shutdown.
        if (state and state["boot_id"] == gaps.boot_id()
                and gaps.clocks()[1] - state["suspend_offset"]
                >= gaps.MIN_SLEEP_SECONDS):
            collect_once(conn, interval)
    except Exception:
        conn.rollback()
        log.exception("Error taking a final sample")
    try:
        conn.execute("UPDATE daemon_state SET clean_stop = 1")
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Error recording the stop")


def rollup_capacity(conn):
    """Upsert per-day capacity summaries into capacity_daily.

    capacity_daily is the long-term store the 30-day prune never touches, so
    the capacity-health trend survives well beyond raw battery_log retention.
    Idempotent: calling this every cycle keeps today's row current. A day's
    summary is only replaced by one built from at least as many samples, so
    once the 30-day prune starts eating into a day's raw rows, the complete
    summary stands rather than being overwritten by one computed from the
    leftover tail of that day. Days are grouped in *local* time to match how
    the chart presents them. The 31-day window lets the timestamp index
    narrow the scan.
    """
    try:
        conn.execute(
            """INSERT INTO capacity_daily
                   (day, energy_full_uwh, energy_full_design_uwh,
                    cycle_count, sample_count)
               SELECT DATE(timestamp, 'localtime') AS day,
                      AVG(CAST(energy_full_uwh AS REAL)),
                      AVG(CAST(energy_full_design_uwh AS REAL)),
                      MAX(cycle_count),
                      COUNT(*)
               FROM battery_log
               WHERE energy_full_uwh IS NOT NULL
                 AND timestamp >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-31 days')
               GROUP BY day
               ON CONFLICT(day) DO UPDATE SET
                   energy_full_uwh        = excluded.energy_full_uwh,
                   energy_full_design_uwh = excluded.energy_full_design_uwh,
                   cycle_count            = excluded.cycle_count,
                   sample_count           = excluded.sample_count
               WHERE excluded.sample_count >= capacity_daily.sample_count"""
        )
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Error rolling up daily capacity")


def record_interval(conn, interval):
    """Note the sampling interval if it differs from the last one recorded."""
    try:
        last = conn.execute(
            "SELECT interval_seconds FROM sampling_interval"
            " ORDER BY timestamp DESC LIMIT 1"
        ).fetchone()
        if last is None or last[0] != interval:
            conn.execute(
                "INSERT OR REPLACE INTO sampling_interval (interval_seconds)"
                " VALUES (?)", (interval,))
            conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Error recording sampling interval")


def prune_old_data(conn):
    """Delete rows older than 30 days.

    Use strftime with 'T' separator to match the format the daemon writes
    timestamps in (see database.py). SQLite's default datetime() uses a
    space separator, which breaks string comparison across the same day.
    Timestamps are stored in UTC (no 'localtime' modifier).
    """
    try:
        conn.execute("DELETE FROM battery_log WHERE timestamp < strftime('%Y-%m-%dT%H:%M:%S', 'now', '-30 days')")
        conn.execute("DELETE FROM process_log WHERE timestamp < strftime('%Y-%m-%dT%H:%M:%S', 'now', '-30 days')")
        conn.commit()
        log.info("Pruned entries older than 30 days")
    except Exception:
        conn.rollback()
        log.exception("Error pruning old data")


def _cfg_value(cfg, getter_name, section, key, fallback):
    """Read a config value, falling back to a default on malformed input.

    configparser's fallback= only covers *missing* keys; a present-but-bogus
    value (e.g. interval_seconds = abc) raises ValueError, which would
    otherwise crash the daemon into a systemd restart loop.
    """
    try:
        return getattr(cfg, getter_name)(section, key)
    except ValueError:
        log.warning("Invalid config value for [%s] %s — using default %r",
                    section, key, fallback)
        return fallback


def main():
    """Main daemon loop."""
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    # Self-pipe: any signal also writes a byte to this pipe, which wakes the
    # select() at the bottom of the loop at once. That lets the daemon sleep
    # through the whole interval in one go and still stop promptly, instead
    # of waking every second to poll the 'running' flag.
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)

    # Load config, writing defaults if no file exists yet
    write_default()
    cfg = load_config()

    interval     = _cfg_value(cfg, "getint", "daemon", "interval_seconds", 60)
    notif_on     = _cfg_value(cfg, "getboolean", "notifications", "enabled", True)
    low_pct      = _cfg_value(cfg, "getint", "notifications", "low_battery_pct", 20)
    critical_pct = _cfg_value(cfg, "getint", "notifications", "critical_battery_pct", 10)
    interval = max(5, interval)  # guard against zero/negative intervals
    # Critical above low would invert the warning order (low would never
    # fire — the critical branch takes precedence at lower percentages).
    # The preferences UI also clamps this, but the file can be hand-edited.
    critical_pct = min(critical_pct, low_pct)

    log.info("Notifications %s (low=%d%%, critical=%d%%)",
             "enabled" if notif_on else "disabled", low_pct, critical_pct)

    conn = get_connection()
    try:
        init_db(conn)
    except NewerDatabase as e:
        # A normal exit, so that systemd doesn't keep restarting us.
        log.error("%s. Nothing will be recorded.", e)
        conn.close()
        return
    record_interval(conn, interval)

    # Prune old data on startup, then once a day in the loop below —
    # a daemon that runs for months would otherwise never prune again.
    # Monotonic clock: a wall-clock jump (NTP correction, manual change)
    # must not trigger — or indefinitely defer — a prune cycle.
    rollup_capacity(conn)
    prune_old_data(conn)
    last_prune = time.monotonic()

    log.info("Voltaire daemon started (interval: %ds)", interval)

    notif_state = NotificationState(low_pct=low_pct, critical_pct=critical_pct)

    while running:
        try:
            bat = collect_once(conn, interval)
            log.debug("Collected battery + process snapshot")
            if bat["capacity_pct"] is not None and notif_on:
                notif_state.check(bat)
        except Exception:
            # Never sleep through the interval holding the write lock.
            conn.rollback()
            log.exception("Error during collection")

        if time.monotonic() - last_prune >= PRUNE_INTERVAL_SECONDS:
            prune_old_data(conn)
            last_prune = time.monotonic()

        if running:
            select.select([wake_r], [], [], interval)

    record_clean_stop(conn, interval)
    conn.close()
    log.info("Voltaire daemon stopped")


if __name__ == "__main__":
    main()
