"""Tests for Voltaire's decision logic.

Covers the parts that decide things on the user's behalf and are easy to
get subtly wrong: gap AC-state inference, gap detection, notification
state, the daily capacity rollup, gap labels, sleep cost, the battery-only
process filter and database upgrades. No display or battery is needed.

Run from the repository root:

    python3 -m unittest discover -s tests -v
"""

import logging
import os
import sqlite3
import time
import unittest
from unittest import mock

import voltaire.daemon as daemon
import voltaire.database as database
from voltaire import gaps, i18n
from voltaire.app import (_describe_gap, _infer_gap_charging, _parse_rows,
                          _power_correction, _process_totals, _session_drain)
from voltaire.database import init_db

HOUR = 3600

# The daemon logs each notification it sends; keep test output readable.
logging.disable(logging.CRITICAL)


def infer(prev, resume, secs, prev_charging=False, start=None, end=100,
          ac_changed=False, ac_unknown=False):
    return _infer_gap_charging(prev, resume, secs, ac_changed, ac_unknown,
                               prev_charging, start, end)


class GapInference(unittest.TestCase):
    def test_rise_means_ac(self):
        self.assertIs(infer(60, 80, 2 * HOUR, start=75, end=80), True)

    def test_below_start_threshold_means_battery(self):
        self.assertIs(infer(80, 70, 5 * HOUR, prev_charging=True,
                            start=75, end=80), False)

    def test_held_at_ceiling_means_ac(self):
        self.assertIs(infer(80, 80, 12 * HOUR, prev_charging=True,
                            start=75, end=80), True)
        self.assertIs(infer(100, 99, 12 * HOUR, prev_charging=True), True)

    def test_drop_near_ceiling_is_not_ac(self):
        # Asleep on battery from full: still "near the ceiling" on resume.
        self.assertIs(infer(100, 97, 3 * HOUR), False)
        # Within the charge band: inconclusive over a long gap.
        self.assertIsNone(infer(80, 78, 3 * HOUR, start=75, end=80))

    def test_short_gap_falls_back_to_ac_flags(self):
        self.assertIs(infer(80, 78, 600, prev_charging=False,
                            start=75, end=80), False)
        self.assertIsNone(infer(80, 78, 600, start=75, end=80,
                                ac_changed=True))

    def test_flat_long_gap_is_uncertain(self):
        self.assertIsNone(infer(90, 90, 5 * HOUR))

    def test_zero_start_threshold_counts_as_unset(self):
        # thinkpad_acpi reports 0/100 when no thresholds are set.
        self.assertIs(infer(80, 55, 8 * HOUR, start=0, end=100), False)


def row(ts, cap=50, status="Discharging", ac=0, power=8_000_000,
        start=75, end=80):
    return {"timestamp": ts, "capacity_pct": cap, "status": status,
            "ac_online": ac, "power_now_uw": power,
            "charge_start_threshold": start, "charge_end_threshold": end}


class GapDetection(unittest.TestCase):
    ROWS_300S = [row("2026-01-01T10:00:00"), row("2026-01-01T10:05:00"),
                 row("2026-01-01T10:10:00")]

    def gaps(self, data):
        return sum(1 for p in data if p["gap"]) // 2

    def test_continuous_samples_have_no_gaps(self):
        rows = [row("2026-01-01T10:00:00"), row("2026-01-01T10:01:00"),
                row("2026-01-01T10:02:00")]
        self.assertEqual(self.gaps(_parse_rows(rows, 150.0)), 0)

    def test_suspend_is_a_gap(self):
        rows = [row("2026-01-01T10:00:00"), row("2026-01-01T12:00:00", cap=45)]
        data = _parse_rows(rows, 150.0)
        self.assertEqual(self.gaps(data), 1)
        self.assertEqual(len(data), 4)

    def test_old_samples_use_the_interval_they_were_recorded_at(self):
        # Recorded at 300s, viewed after switching to 60s (threshold 150s).
        self.assertEqual(self.gaps(_parse_rows(self.ROWS_300S, 150.0)), 2)
        history = [("2026-01-01T09:00:00", 300)]
        self.assertEqual(
            self.gaps(_parse_rows(self.ROWS_300S, 150.0, history)), 0)

    def test_power_only_plotted_while_discharging(self):
        rows = [row("2026-01-01T10:00:00"),
                row("2026-01-01T10:01:00", status="Charging", ac=1)]
        data = _parse_rows(rows, 150.0)
        self.assertEqual(data[0]["power_w"], 8.0)
        self.assertIsNone(data[1]["power_w"])


def bat(pct, status="Discharging", ac=0, start=75, end=80):
    return {"capacity_pct": pct, "status": status, "ac_online": ac,
            "charge_start_threshold": start, "charge_end_threshold": end}


class Notifications(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self._notify = daemon.notify
        daemon.notify = lambda summary, body, **kw: self.sent.append(summary)
        self.state = daemon.NotificationState(low_pct=20, critical_pct=10)

    def tearDown(self):
        daemon.notify = self._notify

    def test_low_then_critical(self):
        for pct in (25, 20, 19, 10, 9):
            self.state.check(bat(pct))
        self.assertEqual(self.sent, ["Battery Low", "Battery Critical"])

    def test_no_low_after_arriving_critical(self):
        for _ in range(3):
            self.state.check(bat(9))
        self.assertEqual(self.sent, ["Battery Critical"])

    def test_warnings_rearm_after_charging(self):
        self.state.check(bat(9))
        self.state.check(bat(30, status="Charging", ac=1))
        self.state.check(bat(15))
        self.assertEqual(self.sent, ["Battery Critical", "Battery Low"])

    def test_no_charged_alert_on_startup_at_ceiling(self):
        self.state.check(bat(80, status="Not charging", ac=1))
        self.state.check(bat(80, status="Not charging", ac=1))
        self.assertEqual(self.sent, [])

    def test_charged_alert_on_reaching_ceiling(self):
        self.state.check(bat(70, status="Charging", ac=1))
        self.state.check(bat(80, status="Charging", ac=1))
        self.state.check(bat(80, status="Not charging", ac=1))
        self.assertEqual(self.sent, ["Battery Charged"])

    def stuck(self, **kw):
        """Two checks ten minutes apart in the same on-AC-not-charging state."""
        self.state.check(bat(status="Not charging", ac=1, **kw))
        if self.state._stuck_since is not None:
            self.state._stuck_since = time.monotonic() - 700
        self.state.check(bat(status="Not charging", ac=1, **kw))
        return self.sent

    def test_stuck_charger_below_start_threshold(self):
        self.assertEqual(self.stuck(pct=40), ["Charger Not Charging"])

    def test_idle_between_thresholds_is_not_stuck(self):
        self.assertEqual(self.stuck(pct=78), [])

    def test_stuck_charger_with_zero_start_threshold(self):
        self.assertEqual(self.stuck(pct=40, start=0, end=100),
                         ["Charger Not Charging"])

    def test_end_only_limit_held_at_ceiling_is_not_stuck(self):
        self.assertEqual(self.stuck(pct=80, start=0, end=80), [])


class CapacityRollup(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        init_db(self.conn)

    def add(self, offset_minutes, energy_full=53_000_000):
        self.conn.execute(
            """INSERT INTO battery_log
                   (timestamp, capacity_pct, status, energy_full_uwh,
                    energy_full_design_uwh, cycle_count)
               VALUES (strftime('%Y-%m-%dT%H:%M:%S', 'now', '-30 days', ?),
                       80, 'Discharging', ?, 57000000, 10)""",
            (f"{offset_minutes} minutes", energy_full))

    def summary(self):
        return {r["day"]: (r["energy_full_uwh"], r["sample_count"])
                for r in self.conn.execute("SELECT * FROM capacity_daily")}

    def test_prune_does_not_degrade_finished_days(self):
        # Samples straddling the 30-day cutoff, with capacity drifting so a
        # partial re-roll would also shift the average.
        for i in range(-100, 100):
            self.add(i, 53_000_000 + i * 1000)
        daemon.rollup_capacity(self.conn)
        before = self.summary()
        daemon.prune_old_data(self.conn)
        daemon.rollup_capacity(self.conn)
        remaining = self.conn.execute(
            "SELECT COUNT(*) FROM battery_log").fetchone()[0]
        self.assertLess(remaining, 200)       # the prune did remove rows
        self.assertEqual(self.summary(), before)

    def test_todays_row_keeps_growing(self):
        self.conn.execute(
            """INSERT INTO battery_log (capacity_pct, status, energy_full_uwh)
               VALUES (80, 'Discharging', 53000000)""")
        daemon.rollup_capacity(self.conn)
        self.conn.execute(
            """INSERT INTO battery_log (capacity_pct, status, energy_full_uwh)
               VALUES (79, 'Discharging', 53000000)""")
        daemon.rollup_capacity(self.conn)
        self.assertEqual([n for _, n in self.summary().values()], [2])


def memory_db():
    conn = sqlite3.connect(":memory:")
    unittest.addModuleCleanup(conn.close)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


class GapLabels(unittest.TestCase):
    """Drives the daemon's own bookkeeping with a pretend clock and boot."""

    def setUp(self):
        self.conn = memory_db()
        self.boot, self.offset, self.clock = "boot-a", 100.0, 1000.0
        for name, value in (("boot_id", lambda: self.boot),
                            ("suspend_offset", lambda: self.offset),
                            ("boot_clock", lambda: self.clock)):
            patch = mock.patch.object(gaps, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def sample(self, ts, pct=70, energy=37_000_000, status="Discharging", ac=0,
               interval=60):
        cur = self.conn.execute(
            """INSERT INTO battery_log (timestamp, capacity_pct, status,
                                        energy_now_uwh, ac_online)
               VALUES (?, ?, ?, ?, ?)""", (ts, pct, status, energy, ac))
        daemon.record_gap(self.conn, cur.lastrowid, interval)

    def stop(self):
        self.conn.execute("UPDATE daemon_state SET clean_stop = 1")

    def kinds(self):
        return [r["kind"] for r in self.conn.execute(
            "SELECT kind FROM gap_log ORDER BY id")]

    def test_steady_sampling_is_not_labelled(self):
        self.sample("2026-01-01T10:00:00")
        self.clock += 60
        self.sample("2026-01-01T10:01:00")
        self.assertEqual(self.kinds(), [])

    def test_sleep_records_time_asleep(self):
        self.sample("2026-01-01T10:00:00")
        self.offset += 7100
        self.clock += 7200
        self.sample("2026-01-01T12:00:00", pct=62, energy=32_800_000)
        gap = self.conn.execute("SELECT * FROM gap_log").fetchone()
        self.assertEqual((gap["kind"], gap["slept_seconds"]), ("sleep", 7100))
        self.assertEqual((gap["capacity_start"], gap["capacity_end"]), (70, 62))

    def test_clock_change_during_sleep_does_not_distort_it(self):
        self.sample("2026-01-01T12:00:00")
        self.offset += 3600
        self.clock += 3660
        self.sample("2026-01-01T11:30:00", pct=66, energy=34_900_000)
        gap = self.conn.execute("SELECT * FROM gap_log").fetchone()
        self.assertEqual(gap["gap_seconds"], 3660)
        self.assertAlmostEqual(gaps.sleep_cost(gap)["watts"], 2.07, places=2)

    def test_shutdown_and_crash_are_told_apart(self):
        self.sample("2026-01-01T10:00:00")
        self.stop()
        self.boot, self.offset = "boot-b", 0.0
        self.sample("2026-01-01T12:00:00")
        self.boot = "boot-c"
        self.sample("2026-01-01T14:00:00")
        self.assertEqual(self.kinds(), ["shutdown", "unexpected"])

    def test_daemon_not_running(self):
        self.sample("2026-01-01T10:00:00")
        self.stop()
        self.clock += 3600
        self.sample("2026-01-01T11:00:00")
        self.assertEqual(self.kinds(), ["stopped"])

    def test_quick_restart_with_a_shorter_interval_is_not_a_gap(self):
        self.sample("2026-01-01T10:00:00", interval=300)
        self.stop()
        self.clock += 290
        self.sample("2026-01-01T10:04:50", interval=60)
        self.assertEqual(self.kinds(), [])

    def test_state_left_behind_by_an_older_version_is_ignored(self):
        self.sample("2026-01-01T10:00:00")
        self.conn.execute(
            """INSERT INTO battery_log (timestamp, capacity_pct, status)
               VALUES ('2026-01-02T10:00:00', 70, 'Discharging')""")
        self.boot = "boot-b"
        self.sample("2026-01-03T10:00:00")
        self.assertEqual(self.kinds(), [])

    def test_sleep_just_before_shutdown_is_still_recorded(self):
        self.sample("2026-01-01T10:00:00")
        self.offset += 3600
        reading = {k: None for k in daemon.read_battery()}
        reading.update(capacity_pct=65, status="Discharging", ac_online=0)
        with mock.patch.object(daemon, "read_battery", lambda: reading):
            daemon.record_clean_stop(self.conn, 60)
        self.assertEqual(self.kinds(), ["sleep"])
        self.assertEqual(self.conn.execute(
            "SELECT clean_stop FROM daemon_state").fetchone()[0], 1)


def sleep_gap(slept=7200, total=None, start=70, end=62, e0=37_000_000,
              e1=32_800_000, **kw):
    gap = {"kind": "sleep", "slept_seconds": slept,
           "gap_seconds": slept + 60 if total is None else total,
           "capacity_start": start, "capacity_end": end,
           "energy_start_uwh": e0, "energy_end_uwh": e1,
           "status_start": "Discharging", "status_end": "Discharging",
           "ac_start": 0, "ac_end": 0}
    gap.update(kw)
    return gap


class SleepCost(unittest.TestCase):
    def test_cost_of_a_sleep_on_battery(self):
        cost = gaps.sleep_cost(sleep_gap())
        self.assertEqual(cost["pct"], 8)
        self.assertAlmostEqual(cost["watts"], 2.08, places=2)

    def test_no_wattage_for_a_short_sleep(self):
        cost = gaps.sleep_cost(sleep_gap(slept=1700, end=69, e1=36_000_000))
        self.assertEqual((cost["pct"], cost["watts"]), (1, None))

    def test_nothing_claimed_when_a_charger_was_involved(self):
        for change in ({"ac_start": 1}, {"ac_end": 1},
                       {"status_start": "Not charging"},
                       {"status_end": "Charging"},
                       {"energy_end_uwh": 40_000_000},
                       {"energy_end_uwh": None}):
            self.assertIsNone(gaps.sleep_cost(sleep_gap(**change)), change)

    def test_long_awake_stretch_is_not_blamed_on_the_sleep(self):
        self.assertIsNone(gaps.sleep_cost(sleep_gap(total=7200 + 1800)))

    def test_only_sleep_has_a_cost(self):
        self.assertIsNone(gaps.sleep_cost(sleep_gap(kind="shutdown")))
        self.assertIsNotNone(_describe_gap(sleep_gap(kind="shutdown")))


class SessionAverage(unittest.TestCase):
    def at(self, ts, pct, energy):
        return {"timestamp": ts, "capacity_pct": pct, "energy_now_uwh": energy}

    def test_uses_energy_not_whole_percentages(self):
        # Ten minutes at 6 W: 1.0 Wh of 50, though the percentage fell by 3.
        rate = _session_drain(self.at("2026-01-01T10:00:00", 70, 35_000_000),
                              self.at("2026-01-01T10:10:00", 67, 34_000_000),
                              50_000_000)
        self.assertAlmostEqual(rate, 12.0)

    def test_falls_back_to_percentages(self):
        rate = _session_drain(self.at("2026-01-01T10:00:00", 70, None),
                              self.at("2026-01-01T11:00:00", 60, None), None)
        self.assertAlmostEqual(rate, 10.0)

    def test_too_early_to_say(self):
        self.assertIsNone(_session_drain(
            self.at("2026-01-01T10:00:00", 70, 35_000_000),
            self.at("2026-01-01T10:02:00", 70, 34_900_000), 50_000_000))


class PowerCorrection(unittest.TestCase):
    def samples(self, minutes, real_w, sensor_w, status="Discharging"):
        return [{"timestamp": f"2026-01-01T{10 + m // 60:02d}:{m % 60:02d}:00",
                 "status": status, "power_now_uw": sensor_w * 1_000_000,
                 "energy_now_uwh": 40_000_000 - real_w * 1_000_000 * m / 60}
                for m in range(minutes)]

    def test_low_reading_sensor_is_corrected(self):
        self.assertAlmostEqual(
            _power_correction(self.samples(120, 6.3, 6.0)), 1.05)

    def test_no_correction_without_enough_evidence(self):
        self.assertEqual(_power_correction(self.samples(20, 6.3, 6.0)), 1.0)
        self.assertEqual(_power_correction(
            self.samples(120, 6.3, 6.0, status="Charging")), 1.0)

    def test_implausible_data_is_ignored(self):
        self.assertEqual(_power_correction(self.samples(120, 12.0, 4.0)), 1.0)


class BatteryOnlyProcesses(unittest.TestCase):
    def test_filter_drops_time_on_ac(self):
        conn = memory_db()
        for ago, status, ac, ms in (("-30 minutes", "Discharging", 0, 100),
                                    ("-20 minutes", "Not charging", 1, 900),
                                    ("-10 minutes", "Discharging", 1, 5000)):
            conn.execute(
                """INSERT INTO battery_log (timestamp, capacity_pct, status, ac_online)
                   VALUES (strftime('%Y-%m-%dT%H:%M:%S','now',?), 70, ?, ?)""",
                (ago, status, ac))
            conn.execute(
                """INSERT INTO process_log (timestamp, pid, name, cpu_time_ms)
                   VALUES (strftime('%Y-%m-%dT%H:%M:%S','now',?), 1, 'app', ?)""",
                (ago, ms))
        total = lambda only: [r["total_cpu"] for r in
                              _process_totals(conn, "-1 hour", only)]
        self.assertEqual(total(True), [100])
        self.assertEqual(total(False), [6000])


class DatabaseUpgrades(unittest.TestCase):
    def filled(self, version):
        conn = memory_db()
        conn.execute("""INSERT INTO battery_log (capacity_pct, status)
                        VALUES (70, 'Discharging')""")
        conn.execute("""INSERT INTO process_log (pid, name, cpu_time_ms)
                        VALUES (1, 'app', 5)""")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        return conn

    def count(self, conn):
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in ("battery_log", "process_log"))

    def test_a_future_version_bump_keeps_every_row(self):
        conn = self.filled(2)
        with mock.patch.object(database, "SCHEMA_VERSION", 3):
            init_db(conn)
        self.assertEqual(self.count(conn), (1, 1))

    def test_local_time_databases_are_still_wiped(self):
        conn = self.filled(0)
        init_db(conn)
        self.assertEqual(self.count(conn), (0, 0))


class Languages(unittest.TestCase):
    def prefs(self, **env):
        with mock.patch.dict(os.environ, env, clear=True):
            return i18n._language_preferences()

    def test_czech(self):
        self.assertEqual(self.prefs(LANG="cs_CZ.UTF-8"), ["cs_CZ", "cs"])

    def test_english_first_means_english(self):
        self.assertEqual(self.prefs(LANGUAGE="en_CA:en:cs"), [])
        self.assertEqual(self.prefs(LANG="C.UTF-8"), [])


if __name__ == "__main__":
    unittest.main()
