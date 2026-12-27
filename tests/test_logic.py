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
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# Expected texts below are the English ones, whatever the tester's language.
os.environ["LANGUAGE"] = "en"

import voltaire.daemon as daemon
import voltaire.database as database
import voltaire.reader as reader
from voltaire import gaps, i18n
from voltaire.app import (_describe_gap, _infer_gap_charging, _parse_rows,
                          _power_correction, _process_totals, _session_drain,
                          _session_samples)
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
                            ("clocks", lambda: (self.clock, self.offset))):
            patch = mock.patch.object(gaps, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def sample(self, ts, pct=70, energy=37_000_000, status="Discharging", ac=0,
               interval=60):
        cur = self.conn.execute(
            """INSERT INTO battery_log (timestamp, capacity_pct, status,
                                        energy_now_uwh, energy_full_uwh,
                                        ac_online)
               VALUES (?, ?, ?, ?, 53000000, ?)""", (ts, pct, status, energy, ac))
        daemon.record_gap(self.conn, cur.lastrowid, gaps.clocks(), interval)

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

    def test_downtime_is_judged_by_the_interval_before_it(self):
        self.sample("2026-01-01T10:00:00", interval=60)
        self.stop()
        self.clock += 480
        self.sample("2026-01-01T10:08:00", interval=300)
        self.assertEqual(self.kinds(), ["stopped"])

    def test_samples_from_an_older_version_break_the_chain(self):
        # 1.1.5 wrote a sample in the very same second as our last one.
        self.sample("2026-01-01T10:00:00")
        self.conn.execute(
            """INSERT INTO battery_log (timestamp, capacity_pct, status)
               VALUES ('2026-01-01T10:00:00', 70, 'Discharging')""")
        self.boot = "boot-b"
        self.sample("2026-01-03T10:00:00")
        self.assertEqual(self.kinds(), [])

    def test_clock_going_backwards_across_a_reboot_gives_no_duration(self):
        self.sample("2026-01-01T10:00:00")
        self.boot = "boot-b"
        self.sample("2026-01-01T09:00:00")
        gap = self.conn.execute("SELECT * FROM gap_log").fetchone()
        self.assertEqual(_describe_gap(gap), ("Ended unexpectedly", "—"))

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

    def test_failed_final_sample_does_not_hide_an_orderly_stop(self):
        self.sample("2026-01-01T10:00:00")
        self.conn.commit()
        self.offset += 3600
        with mock.patch.object(daemon, "read_battery", side_effect=OSError):
            daemon.record_clean_stop(self.conn, 60)
        self.assertEqual(self.conn.execute(
            "SELECT clean_stop FROM daemon_state").fetchone()[0], 1)

    def test_battery_is_read_again_if_a_suspend_interrupts(self):
        offsets = iter([0, 3600, 3600, 3600])
        reads = iter([{"n": 1}, {"n": 2}])
        with mock.patch.object(gaps, "clocks", lambda: (0, next(offsets))), \
                mock.patch.object(daemon, "read_battery", lambda: next(reads)):
            self.assertEqual(daemon.read_steady()[0], {"n": 2})

    def test_unusable_clocks_leave_the_reading(self):
        offsets = iter(range(0, 36000, 3600))
        for clocks in (lambda: (0, next(offsets)), mock.Mock(side_effect=OSError)):
            with mock.patch.object(gaps, "clocks", clocks), \
                    mock.patch.object(daemon, "read_battery", lambda: {"n": 1}):
                self.assertEqual(daemon.read_steady(), ({"n": 1}, None))


def sleep_gap(slept=7200, total=None, start=70, end=62, e0=37_000_000,
              e1=32_800_000, **kw):
    gap = {"kind": "sleep", "slept_seconds": slept,
           "gap_seconds": slept + 60 if total is None else total,
           "capacity_start": start, "capacity_end": end,
           "energy_start_uwh": e0, "energy_end_uwh": e1,
           "energy_full_start_uwh": 53_000_000,
           "energy_full_end_uwh": 53_000_000,
           "status_start": "Discharging", "status_end": "Discharging",
           "ac_start": 0, "ac_end": 0}
    gap.update(kw)
    return gap


class SleepCost(unittest.TestCase):
    def test_cost_of_a_sleep_on_battery(self):
        cost = gaps.sleep_cost(sleep_gap())
        self.assertAlmostEqual(cost["pct"], 7.9, places=1)
        self.assertAlmostEqual(cost["watts"], 2.08, places=2)

    def test_no_wattage_for_a_short_sleep(self):
        cost = gaps.sleep_cost(sleep_gap(slept=1700, end=69, e1=36_000_000))
        self.assertAlmostEqual(cost["pct"], 1.9, places=1)
        self.assertIsNone(cost["watts"])

    def test_nothing_claimed_when_a_charger_was_involved(self):
        for change in ({"ac_start": 1}, {"ac_end": 1},
                       {"status_start": "Not charging"},
                       {"status_end": "Charging"},
                       {"energy_end_uwh": 40_000_000},
                       {"energy_end_uwh": None}):
            self.assertIsNone(gaps.sleep_cost(sleep_gap(**change)), change)

    def test_awake_work_is_not_blamed_on_a_short_sleep(self):
        gap = sleep_gap(slept=60, total=360, end=68, e1=36_000_000)
        self.assertIsNone(gaps.sleep_cost(gap))
        self.assertEqual(_describe_gap(gap), ("Slept 1 min", "cost unknown"))

    def test_missing_or_removed_battery_is_not_a_loss(self):
        for change in ({"energy_full_end_uwh": 26_000_000},
                       {"energy_full_end_uwh": None}):
            self.assertIsNone(gaps.sleep_cost(sleep_gap(**change)), change)

    def test_energy_must_agree_with_the_percentage(self):
        # Converted from charge with a sagging voltage: nothing was used.
        self.assertIsNone(gaps.sleep_cost(sleep_gap(
            start=80, end=80, e0=48_000_000, e1=46_000_000,
            energy_full_start_uwh=60_000_000, energy_full_end_uwh=57_500_000)))

    def test_longest_interval_does_not_rule_out_a_long_sleep(self):
        self.assertIsNotNone(gaps.sleep_cost(sleep_gap(
            slept=28800, total=28800 + 303, end=30, e1=16_000_000)))

    def test_contradictory_readings_make_no_claim(self):
        self.assertIsNone(_describe_gap(sleep_gap(end=71)))
        self.assertIsNone(gaps.sleep_cost(sleep_gap(slept=3600, total=60)))

    def test_long_awake_stretch_is_not_blamed_on_the_sleep(self):
        self.assertIsNone(gaps.sleep_cost(sleep_gap(total=7200 + 1800)))

    def test_only_sleep_has_a_cost(self):
        self.assertIsNone(gaps.sleep_cost(sleep_gap(kind="shutdown")))
        self.assertIsNotNone(_describe_gap(sleep_gap(kind="shutdown")))

    def test_quick_restart_is_not_shown_as_no_time_at_all(self):
        self.assertEqual(_describe_gap(sleep_gap(kind="shutdown", total=53)),
                         ("Shut down or logged out", "1 min"))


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


class SessionStart(unittest.TestCase):
    def setUp(self):
        self.conn = memory_db()

    def add(self, *minutes, ac=0, status="Discharging"):
        for m in minutes:
            self.last = self.conn.execute(
                """INSERT INTO battery_log (timestamp, capacity_pct, status, ac_online)
                   VALUES (?, 70, ?, ?)""",
                (f"2026-01-01T10:{m:02d}:00", status, ac)).lastrowid

    def session(self, interval=60):
        return [r["timestamp"][14:16] for r in
                _session_samples(self.conn, lambda ts: interval)]

    def test_does_not_need_an_earlier_charge(self):
        self.add(0, 1, 2)
        self.assertEqual(self.session(), ["00", "01", "02"])

    def test_starts_after_ac(self):
        self.add(0, 1)
        self.add(2, ac=1, status="Not charging")
        self.add(3, 4)
        self.assertEqual(self.session(), ["03", "04"])

    def test_starts_after_a_short_recorded_sleep(self):
        self.add(0, 1, 3)
        self.conn.execute(
            """INSERT INTO gap_log (start_time, end_time, end_sample_id, kind,
                                    gap_seconds)
               VALUES ('', '', ?, 'sleep', 120)""", (self.last,))
        self.add(4)
        self.assertEqual(self.session(), ["03", "04"])

    def test_older_silences_use_the_interval_of_their_time(self):
        self.add(0, 5, 10)
        self.assertEqual(self.session(interval=300), ["00", "05", "10"])
        self.assertEqual(self.session(interval=60), ["10"])

    def test_clock_set_back_starts_again(self):
        self.add(4, 5, 0, 1)
        self.assertEqual(self.session(), ["00", "01"])

    def test_removed_battery_starts_again(self):
        self.add(0, 1, 2, 3)
        self.conn.execute("""UPDATE battery_log SET energy_now_uwh = 42000000,
                             energy_full_uwh = 60000000 WHERE id <= 2""")
        self.conn.execute("""UPDATE battery_log SET energy_now_uwh = 20500000,
                             energy_full_uwh = 30000000 WHERE id > 2""")
        self.assertEqual(self.session(), ["02", "03"])


class PowerCorrection(unittest.TestCase):
    def samples(self, minutes, real_w, sensor_w, status="Discharging", ac=0):
        return [{"id": m, "ac_online": ac, "energy_full_uwh": 53_000_000,
                 "timestamp": f"2026-01-01T{10 + m // 60:02d}:{m % 60:02d}:00",
                 "status": status, "power_now_uw": sensor_w * 1_000_000,
                 "energy_now_uwh": 40_000_000 - real_w * 1_000_000 * m / 60}
                for m in range(minutes)]

    def factor(self, rows, breaks=()):
        return _power_correction(rows, set(breaks), lambda ts: 60)

    def test_low_reading_sensor_is_corrected(self):
        self.assertAlmostEqual(self.factor(self.samples(120, 6.3, 6.0)), 1.05)

    def test_no_correction_without_enough_evidence(self):
        self.assertEqual(self.factor(self.samples(20, 6.3, 6.0)), 1.0)
        self.assertEqual(self.factor(
            self.samples(120, 6.3, 6.0, status="Charging")), 1.0)
        self.assertEqual(self.factor(self.samples(120, 6.3, 6.0, ac=1)), 1.0)

    def test_implausible_data_is_ignored(self):
        self.assertEqual(self.factor(self.samples(120, 12.0, 4.0)), 1.0)

    def test_removed_battery_does_not_look_like_a_bad_sensor(self):
        rows = self.samples(120, 6.0, 6.0)
        for row in rows[60:]:
            row["energy_now_uwh"] -= 1_000_000
            row["energy_full_uwh"] = 43_000_000
        self.assertAlmostEqual(self.factor(rows), 1.0)

    def test_short_sleeps_do_not_look_like_a_bad_sensor(self):
        # An accurate 6 W sensor, with a minute's sleep every fifth minute.
        rows, clock, energy = [], 0, 40_000_000
        for n in range(80):
            rows.append({"id": n, "status": "Discharging", "ac_online": 0,
                         "energy_full_uwh": 53_000_000,
                         "power_now_uw": 6_000_000, "energy_now_uwh": energy,
                         "timestamp": f"2026-01-01T{10 + clock // 60:02d}:{clock % 60:02d}:00"})
            clock += 2 if n % 5 == 4 else 1
            energy -= 100_000
        self.assertAlmostEqual(self.factor(rows), 1.0)
        breaks = range(5, 80, 5)
        self.assertAlmostEqual(_power_correction(
            rows, set(breaks), lambda ts: 300), 1.0)


def reading(**kw):
    bat = {k: None for k in reader._BATTERY_KEYS}
    bat.update(capacity_pct=70, status="Discharging", ac_online=0)
    bat.update(kw)
    return bat


class BatteryOnlyProcesses(unittest.TestCase):
    def test_only_intervals_on_battery_throughout_count(self):
        conn = memory_db()
        battery, mains = reading(), reading(status="Not charging", ac_online=1)
        cpu = 0
        daemon._last_on_battery = None
        self.addCleanup(setattr, daemon, "_last_on_battery", None)
        self.addCleanup(daemon._last_cpu_time.clear)
        # Each step's CPU time belongs to the stretch since the step before.
        for bat, used in ((mains, 0), (mains, 1000), (battery, 200),
                          (battery, 30), (reading(capacity_pct=None), 4),
                          (battery, 5), (battery, 6), (mains, 7000)):
            cpu += used
            proc = {"pid": 1, "name": "app", "cpu_time_ms": cpu, "starttime": 1}
            with mock.patch.object(daemon, "read_processes", lambda: [proc]):
                daemon.log_processes(conn, bat)
        total = lambda only: _process_totals(conn, "-1 hour", only)[0]["total_cpu"]
        self.assertEqual(total(True), 30 + 6)
        self.assertEqual(total(False), cpu)

    def test_failed_scan_makes_the_next_interval_unknown(self):
        conn = memory_db()
        daemon._last_on_battery = None
        self.addCleanup(setattr, daemon, "_last_on_battery", None)
        self.addCleanup(daemon._last_cpu_time.clear)
        proc = lambda ms: [{"pid": 1, "name": "app", "cpu_time_ms": ms, "starttime": 1}]
        with mock.patch.object(daemon, "read_processes",
                               side_effect=[proc(10), OSError, proc(59010)]):
            daemon.log_processes(conn, reading(status="Charging", ac_online=1))
            with self.assertRaises(OSError):
                daemon.log_processes(conn, reading())
            daemon.log_processes(conn, reading())
        self.assertEqual(_process_totals(conn, "-1 hour", True), [])


class SampleSafety(unittest.TestCase):
    """Whatever else fails, the battery sample must survive."""

    def setUp(self):
        self.conn = memory_db()

    def collect(self, **patches):
        with mock.patch.multiple(daemon, read_battery=reading,
                                 **{"read_processes": lambda: [], **patches}):
            daemon.collect_once(self.conn)
        self.assertFalse(self.conn.in_transaction)
        return self.conn.execute("SELECT COUNT(*) FROM battery_log").fetchone()[0]

    def test_gap_write_that_rolls_everything_back(self):
        def disk_full(conn, *_args):
            conn.execute("UPDATE battery_log SET capacity_pct = 1")
            conn.rollback()
            raise sqlite3.OperationalError("database or disk is full")
        self.assertEqual(self.collect(record_gap=disk_full), 1)

    def test_process_failure(self):
        def fail():
            raise RuntimeError
        self.assertEqual(self.collect(read_processes=fail), 1)

    def test_clock_failure(self):
        with mock.patch.object(gaps, "clocks", side_effect=OSError):
            self.assertEqual(self.collect(), 1)


class SeveralBatteries(unittest.TestCase):
    def read(self, *packs):
        packs = iter(packs)
        with mock.patch.multiple(
                reader, find_batteries=lambda: [1, 2],
                _read_one_battery=lambda _path: next(packs),
                read_ac_online=lambda: 0):
            return reader.read_battery()

    def test_unreadable_pack_is_unknown_not_empty(self):
        good = reading(energy_now_uwh=21_000_000, energy_full_uwh=30_000_000)
        bad = reading(energy_now_uwh=None, energy_full_uwh=30_000_000)
        both = self.read(good, good)
        self.assertEqual((both["capacity_pct"], both["energy_now_uwh"]),
                         (70, 42_000_000))
        one = self.read(good, bad)
        self.assertEqual((one["capacity_pct"], one["energy_now_uwh"]), (70, None))

    def test_percentage_stays_weighted_when_a_pack_is_unreadable(self):
        big = reading(capacity_pct=90, energy_now_uwh=54_000_000,
                      energy_full_uwh=60_000_000)
        small = reading(capacity_pct=10, energy_now_uwh=1_000_000,
                        energy_full_uwh=10_000_000)
        lost = {**small, "energy_now_uwh": None}
        self.assertEqual(self.read(big, small)["capacity_pct"], 79)
        self.assertEqual(self.read(big, lost)["capacity_pct"], 79)

    def test_mouse_battery_and_empty_bay_are_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            for name, files in (
                    ("BAT0", {"scope": "System", "capacity": 8}),
                    ("BAT1", {"capacity": 9}),
                    ("BAT2", {"capacity": 0, "present": 0}),
                    ("hidpp_battery_0", {"scope": "Device", "capacity": 100})):
                supply = Path(folder) / name
                supply.mkdir()
                for key, value in {"type": "Battery", **files}.items():
                    (supply / key).write_text(f"{value}\n")
            with mock.patch.object(reader, "POWER_SUPPLY_PATH", Path(folder)):
                self.assertEqual([p.name for p in reader.find_batteries()],
                                 ["BAT0", "BAT1"])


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

    def on_disk(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name) / "voltaire.db"

    def open(self, path):
        conn = database.get_connection(path)
        self.addCleanup(conn.close)
        return conn

    def test_two_first_starts_at_once_lose_nothing(self):
        path = self.on_disk()
        slow, fast = self.open(path), self.open(path)

        class Paused:
            """The slow opener, overtaken right after it first looks."""
            def __init__(self):
                self.waiting = True

            def execute(self, sql, *args):
                rows = slow.execute(sql, *args).fetchall()
                if self.waiting and "user_version" in sql:
                    self.waiting = False
                    init_db(fast)
                    fast.execute("""INSERT INTO battery_log (capacity_pct, status)
                                    VALUES (70, 'Discharging')""")
                    fast.commit()
                return mock.Mock(fetchone=lambda: rows[0] if rows else None,
                                 __iter__=lambda _s: iter(rows),
                                 spec=["fetchone", "__iter__"])

            def __getattr__(self, name):
                return getattr(slow, name)

        opener = Paused()
        init_db(opener)
        self.assertFalse(opener.waiting)
        self.assertEqual(self.count(slow), (1, 0))

    def test_new_database_opened_from_many_threads(self):
        for _round in range(20):
            path, errors = self.on_disk(), []
            start = threading.Barrier(4)

            def work():
                start.wait()
                try:
                    conn = database.get_connection(path)
                    init_db(conn)
                    conn.execute("""INSERT INTO battery_log (capacity_pct, status)
                                    VALUES (70, 'Discharging')""")
                    conn.commit()
                    conn.close()
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=work) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertEqual(self.count(self.open(path)), (4, 0))

    def test_opening_a_current_database_writes_nothing(self):
        path = self.on_disk()
        writer = self.open(path)
        init_db(writer)
        writer.execute("BEGIN IMMEDIATE")  # the daemon, mid-write
        reader_conn = self.open(path)
        reader_conn.execute("PRAGMA busy_timeout=0")
        init_db(reader_conn)  # would raise "database is locked"
        writer.rollback()

    def test_newer_database_is_left_alone(self):
        conn = self.filled(3)
        with self.assertRaises(database.NewerDatabase):
            init_db(conn)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertEqual(self.count(conn), (1, 1))

    def test_no_wipe_without_a_backup(self):
        path = self.on_disk()
        conn = self.open(path)
        init_db(conn)
        conn.execute("""INSERT INTO battery_log (capacity_pct, status)
                        VALUES (70, 'Discharging')""")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        Path(str(path) + ".bak").mkdir()
        with self.assertRaises(RuntimeError):
            init_db(conn)
        self.assertEqual(self.count(conn), (1, 0))

    def test_database_from_1_1_5_gains_what_it_lacks(self):
        conn = self.filled(2)
        conn.execute("ALTER TABLE process_log DROP COLUMN on_battery")
        conn.execute("DROP TABLE gap_log")
        conn.commit()
        init_db(conn)
        self.assertEqual(self.count(conn), (1, 1))
        conn.execute("SELECT on_battery FROM process_log")
        conn.execute("SELECT end_sample_id FROM gap_log")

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

    def test_damaged_catalogue_does_not_stop_the_daemon(self):
        with tempfile.TemporaryDirectory() as folder:
            catalogue = Path(folder) / "cs/LC_MESSAGES/voltaire.mo"
            catalogue.parent.mkdir(parents=True)
            catalogue.write_bytes(b"abc")
            result = subprocess.run(
                [sys.executable, "-c", "import voltaire.daemon"],
                env={**os.environ, "LANGUAGE": "cs",
                     "VOLTAIRE_LOCALE_DIR": folder},
                cwd=Path(__file__).parent.parent, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_english_first_means_english(self):
        self.assertEqual(self.prefs(LANGUAGE="en_CA:en:cs"), [])
        self.assertEqual(self.prefs(LANG="C.UTF-8"), [])


if __name__ == "__main__":
    unittest.main()
