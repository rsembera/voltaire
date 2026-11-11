"""Tests for Voltaire's decision logic.

Covers the parts that decide things on the user's behalf and are easy to
get subtly wrong: gap AC-state inference, gap detection, notification
state, and the daily capacity rollup. No display or battery is needed.

Run from the repository root:

    python3 -m unittest discover -s tests -v
"""

import logging
import sqlite3
import time
import unittest

import voltaire.daemon as daemon
from voltaire.app import _infer_gap_charging, _parse_rows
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


if __name__ == "__main__":
    unittest.main()
