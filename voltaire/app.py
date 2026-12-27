"""Voltaire GTK4 application — main entry point."""

import sys
import bisect
import math
import logging
from datetime import datetime, timedelta, timezone
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk, Adw, GLib
from voltaire.config import load as load_config, get_config_path
from voltaire.gaps import (comparable, gap_threshold_for, sleep_cost,
                           slept_on_battery)
from voltaire.i18n import N_, _, ngettext
from voltaire.reader import read_battery, battery_present
from voltaire.database import NewerDatabase, get_connection, init_db

log = logging.getLogger(__name__)

# Chart colours (GNOME palette)
COL_BATT   = (0.208, 0.518, 0.894)   # #3584e4 blue  – discharging
COL_CHRG   = (0.180, 0.757, 0.494)   # #2ec27e green – on AC (charging or held at threshold)
COL_UNKN   = (0.500, 0.500, 0.500)   # #808080 grey  – AC state uncertain
COL_POWER  = (0.902, 0.380, 0.000)   # #e66100 orange
ALPHA_FILL = 0.18

# The kernel's battery states, listed so they reach the translation catalogue.
_STATUS_NAMES = (N_("Charging"), N_("Discharging"), N_("Not charging"),
                 N_("Full"), N_("Unknown"))

PAD_L, PAD_R, PAD_T, PAD_B = 58, 48, 12, 36   # chart margins


def _ts_local(s):
    """Parse a stored UTC timestamp into an aware local datetime.

    Timestamps are stored in UTC (DST-proof ordering); the UI displays
    local time. Aware datetimes keep .timestamp() and subtraction correct.
    """
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).astimezone()


def _utc_str(dt):
    """Format an aware datetime as a stored-format UTC string for queries."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _cfg_get(cfg, getter_name, section, key, fallback):
    """Read a config value, falling back to a default on malformed input.

    configparser's own fallback only covers *missing* keys; a hand-edited
    bogus value (interval_seconds = abc) raises ValueError, which would
    otherwise stop the Preferences window from opening at all.
    """
    try:
        return getattr(cfg, getter_name)(section, key)
    except ValueError:
        return fallback


def _format_duration(seconds):
    """'57 min' below an hour, '2h 14m' from there on."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _describe_gap(gap):
    """(title, value) for a gap_log row, or None for a sleep on a charger."""
    if gap["kind"] == "sleep":
        if not slept_on_battery(gap):
            return None
        title = _("Slept {duration}").format(
            duration=_format_duration(gap["slept_seconds"]))
        cost = sleep_cost(gap)
        if cost is None:
            return title, _("cost unknown")
        value = f"−{cost['pct']:.0f}%" if cost["pct"] >= 1 else _("under 1%")
        if cost["watts"] is not None:
            value += f" · {cost['watts']:.1f} W"
        return title, value
    # Zero means the clock went backwards across the reboot. A quick restart
    # takes under a minute; "0 min" would look like a mistake.
    duration = (_format_duration(max(60, gap["gap_seconds"]))
                if gap["gap_seconds"] > 0 else "—")
    if gap["kind"] == "shutdown":
        return _("Shut down or logged out"), duration
    if gap["kind"] == "unexpected":
        return _("Ended unexpectedly"), duration
    return _("Voltaire wasn't running"), duration


def _process_totals(conn, window, battery_only):
    """CPU time per process name over the window, busiest first.

    battery_only keeps the intervals the daemon found on battery at both
    ends. Rows from before 1.2.0 don't say, and are left out.
    """
    battery_filter = "AND on_battery = 1" if battery_only else ""
    # Stored timestamps are UTC ISO-8601 with a 'T' separator; SQLite's
    # default datetime() uses a space, which breaks string comparison for
    # same-day rows ('T' sorts after space, so older rows slip through).
    return conn.execute(
        f"""SELECT name, SUM(cpu_time_ms) AS total_cpu
            FROM process_log
            WHERE timestamp > strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)
            {battery_filter}
            GROUP BY name ORDER BY total_cpu DESC LIMIT 15""",
        (window,)).fetchall()


def _process_power_known(conn, window):
    """True if any process row in the window says whether it was on battery."""
    return conn.execute(
        """SELECT 1 FROM process_log
           WHERE timestamp > strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)
             AND on_battery IS NOT NULL LIMIT 1""", (window,)).fetchone() is not None


def _interval_lookup(conn, default=60):
    """Return a function giving the sampling interval in force at a timestamp."""
    history = conn.execute(
        "SELECT timestamp, interval_seconds FROM sampling_interval"
        " ORDER BY timestamp ASC").fetchall()
    starts = [h[0] for h in history]

    def interval_at(ts):
        i = bisect.bisect_right(starts, ts) - 1
        return history[i][1] if i >= 0 else default
    return interval_at


def _seconds_between(first, last):
    """Seconds between two rows' stored timestamps."""
    return (datetime.fromisoformat(last["timestamp"])
            - datetime.fromisoformat(first["timestamp"])).total_seconds()


def _power_correction(rows, breaks, interval_at):
    """How much faster the battery really empties than its power sensor says.

    Some sensors read a few percent off the battery's own energy counter, and
    the time estimate divides one by the other. Compares the two over the
    given samples; 1.0 (no correction) until 5 Wh of use has been seen.

    breaks holds the ids of samples that follow a known interruption. Pairs
    spanning one are skipped, as are pairs further apart than the sampling
    interval explains: the sensor says nothing about time spent asleep.
    """
    counted = sensed = 0.0
    prev = None
    for row in rows:
        usable = (row["status"] == "Discharging" and row["ac_online"] != 1
                  and row["power_now_uw"] and row["energy_now_uwh"] is not None)
        if (usable and prev is not None and row["id"] not in breaks
                and comparable(prev["energy_full_uwh"], row["energy_full_uwh"])):
            seconds = _seconds_between(prev, row)
            if 0 < seconds <= interval_at(prev["timestamp"]) * 1.25 + 5:
                counted += prev["energy_now_uwh"] - row["energy_now_uwh"]
                sensed += ((prev["power_now_uw"] + row["power_now_uw"]) / 2
                           * seconds / 3600)
        prev = row if usable else None
    if counted < 5_000_000 or sensed <= 0:
        return 1.0
    # Anything further out than this is bad data, not a miscalibrated sensor.
    ratio = counted / sensed
    return ratio if 0.8 <= ratio <= 1.25 else 1.0


def _session_samples(conn, interval_at):
    """Samples of the current awake stretch on battery, oldest first.

    It starts after the last sample on AC or the last recorded interruption,
    whichever is later. Interruptions from before 1.2.0 weren't recorded, so a
    long silence between samples counts as one too. So does a clock set back or
    a battery added or removed: figures from either side can't be compared.
    """
    last_ac = conn.execute(
        """SELECT id FROM battery_log
           WHERE ac_online = 1 OR status = 'Charging'
           ORDER BY id DESC LIMIT 1""").fetchone()
    last_gap = conn.execute(
        "SELECT end_sample_id FROM gap_log ORDER BY id DESC LIMIT 1").fetchone()
    start = max(last_ac[0] + 1 if last_ac else 0, last_gap[0] if last_gap else 0)
    # IS NOT 1 (not != 1): on machines with no detected AC adapter ac_online
    # is NULL, and NULL != 1 evaluates to NULL — which would exclude every row
    # and leave the session average stuck forever.
    rows = conn.execute(
        """SELECT timestamp, capacity_pct, energy_now_uwh, energy_full_uwh
           FROM battery_log
           WHERE id >= ? AND ac_online IS NOT 1 AND status = 'Discharging'
           ORDER BY id ASC""", (start,)).fetchall()
    for i in range(len(rows) - 1, 0, -1):
        before, after = rows[i - 1], rows[i]
        seconds = _seconds_between(before, after)
        if (seconds < 0
                or seconds > gap_threshold_for(interval_at(before["timestamp"]))
                or not comparable(before["energy_full_uwh"],
                                  after["energy_full_uwh"])
                or ((before["energy_now_uwh"] is None)
                    != (after["energy_now_uwh"] is None))):
            return rows[i:]
    return rows


def _session_drain(first, last, energy_full_uwh):
    """Average drain in %/hour between two samples, or None if too early.

    Uses the energy readings, which are far finer than whole percentages;
    falls back to percentages on batteries that don't report energy.
    """
    hours = (_ts_local(last["timestamp"])
             - _ts_local(first["timestamp"])).total_seconds() / 3600
    if hours <= 0.05:
        return None
    if (first["energy_now_uwh"] is not None and last["energy_now_uwh"] is not None
            and energy_full_uwh):
        drop = ((first["energy_now_uwh"] - last["energy_now_uwh"])
                / energy_full_uwh * 100)
    else:
        drop = first["capacity_pct"] - last["capacity_pct"]
    return drop / hours if drop > 0 else None


# Inferring AC state across a data gap (suspend, crash, daemon stopped).
# Capacity movement is firmer evidence than the ac_online flag, which can read
# stale right after a crash/resume: a pack can only gain charge on AC, and a
# charger never lets a plugged pack fall below its start threshold. The
# ac_online boundary readings are only trusted across short gaps, since over a
# long one they can't witness what happened in between.
_GAP_RISE_MIN = 2       # +%: capacity climbed across the gap -> was on AC
_GAP_DROP_MIN = 3       # -%: this much drop with no thresholds set -> on battery
_GAP_CEIL_MARGIN = 3    # within this of the charge ceiling -> held there by AC
_LONG_GAP_SECONDS = 3600  # beyond this, ac_online boundary readings aren't trusted


def _infer_gap_charging(prev_cap, resume_cap, gap_secs,
                        ac_changed, ac_unknown, prev_charging,
                        charge_start=None, charge_end=100):
    """Infer AC state across a gap: True (AC), False (battery), or None (grey).

    All limits come from the caller's recorded battery thresholds, so this
    works equally for users with charge thresholds set and those who charge to
    100%. Where capacity movement is conclusive it wins; only when capacity is
    inconclusive do we fall back to the ac_online flags (short gaps) or give up
    and report uncertainty (long gaps).
    """
    delta = resume_cap - prev_cap
    # A start threshold of 0 is the firmware default for "not set"
    # (thinkpad_acpi reports 0/100) — it is not a floor to judge against.
    charge_start = charge_start or None

    # Capacity climbed — only possible on AC.
    if delta >= _GAP_RISE_MIN:
        return True
    # Fell below the charger's maintenance floor — a plugged pack can't.
    if charge_start is not None and resume_cap < charge_start:
        return False
    # Resumed pinned at (or full to) the charge ceiling without having lost
    # ground — held there by AC. A pack that visibly dropped while still near
    # the ceiling (100→97 asleep on battery) is not evidence of AC, and falls
    # through to the rules below.
    if (charge_end is not None and resume_cap >= charge_end - _GAP_CEIL_MARGIN
            and delta > -_GAP_RISE_MIN):
        return True
    # No charge thresholds to lean on, but a clear net drop — on battery.
    if charge_start is None and delta <= -_GAP_DROP_MIN:
        return False
    # Capacity inconclusive (flat, or a small dip within the charge band).
    # Trust the ac_online flags only across a short gap.
    if gap_secs <= _LONG_GAP_SECONDS and not ac_changed and not ac_unknown:
        return prev_charging
    return None


def _parse_rows(rows, gap_threshold=150.0, interval_history=()):
    """Convert DB rows to list of dicts, inserting gap sentinels.

    gap_threshold: seconds between samples beyond which the stretch is
    treated as a gap (suspend, daemon stopped). Must scale with the daemon's
    sampling interval — at the 300s maximum interval a fixed 150s cutoff
    would flag every normal sample pair as a gap.

    interval_history: (timestamp, interval_seconds) pairs, oldest first, as
    recorded by the daemon each time it starts with a different interval.
    Samples are judged against the interval in force when they were taken,
    so changing the interval doesn't turn the older history into one long
    run of "gaps". Samples older than the first record use gap_threshold.
    """
    hist_ts = [h[0] for h in interval_history]

    def threshold_at(ts):
        i = bisect.bisect_right(hist_ts, ts) - 1
        if i < 0:
            return gap_threshold
        return gap_threshold_for(interval_history[i][1])

    data = []
    prev_ts = None
    prev_ac = None  # ac_online value of the row just before the current iteration
    for row in rows:
        # power_now_uw only means "system power draw" while the battery is
        # discharging. On AC it is either the charge rate into the battery
        # (25-40W spikes that would dominate the y-axis) or a flat 0 while
        # holding at the threshold (which falsely reads as "the machine
        # draws nothing"). Neither belongs on a chart titled Power Draw, so
        # non-discharging rows carry no power value — the chart renders
        # those stretches blank, and the Battery Level chart above already
        # tells the AC story.
        if row["status"] == "Discharging":
            power_w = row["power_now_uw"] / 1_000_000 if row["power_now_uw"] else 0.0
        else:
            power_w = None
        ts = row["timestamp"]
        cur_ac = row["ac_online"]
        if prev_ts:
            try:
                t1 = _ts_local(prev_ts)
                t2 = _ts_local(ts)
                gap = (t2 - t1).total_seconds()
                if gap > max(threshold_at(prev_ts), threshold_at(ts)):
                    prev_cap      = data[-1]["capacity_pct"] if data else 0
                    resume_cap    = row["capacity_pct"]
                    prev_charging = data[-1]["charging"] if data else False
                    # AC state across the gap is inferred from capacity movement
                    # first, falling back to the ac_online flags only for short
                    # gaps (see _infer_gap_charging). was_charging may be None,
                    # which the chart renders grey.
                    ac_changed = (prev_ac is not None and cur_ac is not None
                                  and prev_ac != cur_ac)
                    ac_unknown = (prev_ac is None or cur_ac is None)
                    # Per-gap thresholds, read from the resume row, so the
                    # inference uses whatever charge limits were in effect then
                    # rather than the battery's current live setting.
                    ce = row["charge_end_threshold"] or 100
                    cs = row["charge_start_threshold"]
                    was_charging = _infer_gap_charging(
                        prev_cap, resume_cap, gap,
                        ac_changed, ac_unknown, prev_charging,
                        cs, ce)
                    data.append({"ts": t1,
                                 "capacity_pct": prev_cap, "power_w": None,
                                 "charging": was_charging, "gap": True})
                    data.append({"ts": t2,
                                 "capacity_pct": resume_cap, "power_w": None,
                                 "charging": was_charging, "gap": True})
            except ValueError:
                log.warning("Malformed timestamp in battery_log: %r or %r", prev_ts, ts)
        prev_ts = ts
        prev_ac = cur_ac
        is_charging = (cur_ac == 1) if cur_ac is not None else (row["status"] == "Charging")
        data.append({"ts": _ts_local(ts),
                     "capacity_pct": row["capacity_pct"],
                     "power_w": round(power_w, 2) if power_w is not None else None,
                     "charging": is_charging, "gap": False})
    return data


def _draw_chart(cr, width, height, data, y_min, y_max, y_label,
                dark, get_color, get_value, show_fill=True,
                t_min_override=None, t_max_override=None, hours_window=24):
    """Generic Cairo chart painter. data is list of dicts with 'ts' and a value key."""
    if not data:
        return

    txt_r, txt_g, txt_b = (0.8, 0.8, 0.8) if dark else (0.3, 0.3, 0.3)
    grid_a = 0.15 if dark else 0.10

    plot_w = width  - PAD_L - PAD_R
    plot_h = height - PAD_T - PAD_B

    t_min = t_min_override if t_min_override is not None else data[0]["ts"].timestamp()
    t_max = t_max_override if t_max_override is not None else data[-1]["ts"].timestamp()
    t_span = t_max - t_min or 1.0
    v_span = y_max - y_min or 1.0

    def tx(ts):
        return PAD_L + (ts.timestamp() - t_min) / t_span * plot_w

    def ty(v):
        return PAD_T + (1.0 - (v - y_min) / v_span) * plot_h

    # Clip drawing to the plot area so nothing bleeds into the y-axis margin
    cr.save()
    cr.rectangle(PAD_L, PAD_T, plot_w, plot_h + 1)
    cr.clip()

    # --- data line (segmented by charging colour) ---
    def _seg_color(pt):
        r, g, b = get_color(pt)
        return (r, g, b)

    segments = []
    cur_col = None
    cur_pts = []
    cur_gap = False
    for pt in data:
        v = get_value(pt)
        if v is None:
            if cur_pts:
                segments.append((cur_col, cur_pts, cur_gap))
            cur_pts = []
            cur_col = None
            cur_gap = False
            continue
        col = _seg_color(pt)
        is_gap = pt.get("gap", False)
        x, y = tx(pt["ts"]), ty(v)
        if col != cur_col or is_gap != cur_gap:
            if cur_pts:
                segments.append((cur_col, cur_pts, cur_gap))
                cur_pts = [cur_pts[-1]]
            cur_col = col
            cur_gap = is_gap
        cur_pts.append((x, y))
    if cur_pts:
        segments.append((cur_col, cur_pts, cur_gap))

    for col, pts, is_gap in segments:
        if len(pts) < 2:
            continue
        r, g, b = col
        if is_gap:
            # Dashed line + faint fill — signals "no data, this is inferred"
            cr.set_source_rgba(r, g, b, 0.07)
            cr.move_to(pts[0][0], ty(y_min))
            for px, py in pts:
                cr.line_to(px, py)
            cr.line_to(pts[-1][0], ty(y_min))
            cr.close_path()
            cr.fill()
            cr.set_dash([6.0, 4.0], 0)
            cr.set_source_rgba(r, g, b, 0.5)
            cr.set_line_width(1.5)
            cr.move_to(*pts[0])
            for px, py in pts[1:]:
                cr.line_to(px, py)
            cr.stroke()
            cr.set_dash([], 0)
        else:
            if show_fill:
                cr.set_source_rgba(r, g, b, ALPHA_FILL)
                cr.move_to(pts[0][0], ty(y_min))
                for px, py in pts:
                    cr.line_to(px, py)
                cr.line_to(pts[-1][0], ty(y_min))
                cr.close_path()
                cr.fill()
            cr.set_source_rgba(r, g, b, 0.9)
            cr.set_line_width(2.0)
            cr.move_to(*pts[0])
            for px, py in pts[1:]:
                cr.line_to(px, py)
            cr.stroke()

    cr.restore()  # end clip

    # --- grid lines & y-axis labels (drawn after restore, outside clip) ---
    cr.set_source_rgba(txt_r, txt_g, txt_b, grid_a)
    cr.set_line_width(1.0)
    n_grid = 5
    for i in range(n_grid + 1):
        v = y_min + i * (y_max - y_min) / n_grid
        y = ty(v)
        cr.move_to(PAD_L, y)
        cr.line_to(width - PAD_R, y)
        cr.stroke()
        label = f"{v:.0f}"
        cr.set_source_rgba(txt_r, txt_g, txt_b, 0.7)
        cr.select_font_face("sans", 0, 0)
        cr.set_font_size(10)
        xb, yb, tw, th = cr.text_extents(label)[:4]
        cr.move_to(PAD_L - tw - 6, y + th / 2)
        cr.show_text(label)
        cr.set_source_rgba(txt_r, txt_g, txt_b, grid_a)

    # --- x-axis time labels ---
    # Format depends on window: ≤48h → H:MM, 7d → "Mon\n4/7" style
    cr.set_font_size(10)
    cr.set_source_rgba(txt_r, txt_g, txt_b, 0.7)
    # 7d → one tick per day (8 labels); 24h/48h → 7 labels at even steps.
    # The last tick sits at the true right edge (= now); the text_x clamp
    # below keeps its text inside the drawing area. The earlier "cap at 92%"
    # workaround is gone — the overlap it fought was the y-unit label being
    # drawn at a stale current point, fixed properly above with cr.move_to.
    n_ticks = 7 if hours_window >= 168 else 6
    for i in range(n_ticks + 1):
        frac = i / n_ticks
        ts_val = t_min + frac * t_span
        x = PAD_L + frac * plot_w
        dt = datetime.fromtimestamp(ts_val)
        if hours_window >= 168:
            lbl = f"{dt.strftime('%a')} {dt.day}/{dt.month}"
        else:
            lbl = f"{dt.hour}:{dt.minute:02d}"
        xb, yb, tw, th = cr.text_extents(lbl)[:4]
        text_x = max(PAD_L, min(x - tw / 2, width - PAD_R - tw))
        cr.move_to(text_x, height - PAD_B + 14)
        cr.show_text(lbl)

    # --- y-axis unit label (rotated) ---
    cr.save()
    cr.set_source_rgba(txt_r, txt_g, txt_b, 0.5)
    cr.set_font_size(9)
    xb, yb, tw, th = cr.text_extents(y_label)[:4]
    cr.translate(10, PAD_T + plot_h / 2 + tw / 2)
    cr.rotate(-math.pi / 2)
    # move_to is required: without it, show_text draws at the stale current
    # point left over from the last x-axis label (device-fixed across the
    # translate/rotate), superimposing a rotated unit glyph onto that label.
    cr.move_to(0, 0)
    cr.show_text(y_label)
    cr.restore()


class VoltaireWindow(Adw.ApplicationWindow):
    """Main application window."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_title(_("Voltaire"))
        self.set_default_size(580, 720)

        self.conn = get_connection()
        init_db(self.conn)

        # Suspend-gap threshold derived from the daemon sampling interval —
        # refreshed whenever preferences are saved.
        self._refresh_gap_threshold()

        # EMA of power_now for the dashboard time estimate (see
        # _update_dashboard). Reset whenever charge status changes.
        self._power_ema = None
        self._ema_status = None
        self._power_factor = 1.0
        self._refresh_power_factor()
        GLib.timeout_add_seconds(3600, self._refresh_power_factor)

        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(self.box)

        header = Adw.HeaderBar()
        header.set_centering_policy(Adw.CenteringPolicy.STRICT)
        self.box.append(header)

        # Gear button — opens preferences window (left side of header)
        prefs_btn = Gtk.Button()
        prefs_btn.set_icon_name("preferences-system-symbolic")
        prefs_btn.set_tooltip_text(_("Preferences"))
        prefs_btn.connect("clicked", self._open_preferences)
        header.pack_start(prefs_btn)

        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.NARROW)
        header.set_title_widget(switcher)
        self.box.append(self.stack)

        if not battery_present():
            self._build_no_battery()
            return

        self._build_dashboard()
        self._build_history()
        self._build_health()
        self._build_processes()

        self._update_dashboard()
        GLib.timeout_add_seconds(5, self._update_dashboard)
        self._update_processes()
        GLib.timeout_add_seconds(60, self._refresh_processes_if_shown)

        self.stack.connect("notify::visible-child", self._on_tab_changed)
        # Refresh history when window is restored from minimise or brought back into focus
        self.connect("notify::is-active", self._on_window_active)

    # ------------------------------------------------------------------
    # Tab switching — history redraws on demand only
    # ------------------------------------------------------------------
    def _on_tab_changed(self, stack, pspec):
        name = stack.get_visible_child_name()
        if name == "history":
            self._load_history_data()
        elif name == "health":
            self._load_health_history()
        elif name == "processes":
            self._update_processes()

    def _on_window_active(self, window, pspec):
        # Only refresh when gaining focus, not losing it
        if self.is_active() and self.stack.get_visible_child_name() == "history":
            self._load_history_data()

    # ------------------------------------------------------------------
    # Preferences window
    # ------------------------------------------------------------------
    def _refresh_power_factor(self):
        """Recompute the sensor correction from the last week of samples."""
        rows = self.conn.execute(
            """SELECT id, timestamp, status, ac_online, power_now_uw,
                      energy_now_uwh, energy_full_uwh
               FROM battery_log
               WHERE timestamp > strftime('%Y-%m-%dT%H:%M:%S', 'now', '-7 days')
               ORDER BY id ASC""")
        breaks = {r[0] for r in self.conn.execute(
            "SELECT end_sample_id FROM gap_log")}
        self._power_factor = _power_correction(
            rows, breaks, _interval_lookup(self.conn))
        return True

    def _refresh_gap_threshold(self):
        """Derive the suspend-gap threshold from the daemon sampling interval.

        Recomputed whenever preferences are saved, since the interval is
        user-configurable up to 300s. See gaps.gap_threshold_for.
        """
        interval = _cfg_get(load_config(), "getint",
                            "daemon", "interval_seconds", 60)
        self._gap_threshold = gap_threshold_for(interval)

    def _open_preferences(self, _btn=None):
        """Open the Adw.PreferencesWindow."""
        win = Adw.PreferencesWindow()
        win.set_title(_("Voltaire Preferences"))
        win.set_transient_for(self)
        win.set_modal(True)
        win.set_default_size(520, 520)

        cfg = load_config()

        page = Adw.PreferencesPage()
        page.set_title(_("Settings"))
        page.set_icon_name("preferences-system-symbolic")
        win.add(page)

        # --- Notifications group ---
        notif_group = Adw.PreferencesGroup()
        notif_group.set_title(_("Notifications"))
        notif_group.set_description(_("Desktop alerts sent by the background daemon"))
        page.add(notif_group)

        # Enable/disable toggle
        notif_row = Adw.SwitchRow()
        notif_row.set_title(_("Enable Notifications"))
        notif_row.set_subtitle(_("Low battery warnings and charged alerts"))
        notif_row.set_active(
            _cfg_get(cfg, "getboolean", "notifications", "enabled", True))
        notif_group.add(notif_row)

        # Low battery threshold
        low_row = Adw.SpinRow.new_with_range(1, 50, 1)
        low_row.set_title(_("Low Battery Warning"))
        low_row.set_subtitle(_("Percentage at which to warn"))
        low_row.set_value(
            _cfg_get(cfg, "getint", "notifications", "low_battery_pct", 20))
        notif_group.add(low_row)

        # Critical battery threshold
        crit_row = Adw.SpinRow.new_with_range(1, 30, 1)
        crit_row.set_title(_("Critical Battery Warning"))
        crit_row.set_subtitle(_("Percentage at which to send urgent alert"))
        crit_row.set_value(
            _cfg_get(cfg, "getint", "notifications", "critical_battery_pct", 10))
        notif_group.add(crit_row)

        # --- Daemon group ---
        daemon_group = Adw.PreferencesGroup()
        daemon_group.set_title(_("Data Collection"))
        daemon_group.set_description(_("Controls the background daemon sampling rate"))
        page.add(daemon_group)

        interval_row = Adw.SpinRow.new_with_range(10, 300, 10)
        interval_row.set_title(_("Sampling Interval"))
        interval_row.set_subtitle(_("Seconds between battery readings"))
        interval_row.set_value(
            _cfg_get(cfg, "getint", "daemon", "interval_seconds", 60))
        daemon_group.add(interval_row)

        # --- Data Export group ---
        export_group = Adw.PreferencesGroup()
        export_group.set_title(_("Data Export"))
        export_group.set_description(_("Export the recorded battery samples to a CSV file"))
        page.add(export_group)

        export_row = Adw.ActionRow()
        export_row.set_title(_("Export Battery History"))
        export_row.set_subtitle(_("Every sample from the last 30 days"))
        export_btn = Gtk.Button(label=_("Export…"))
        export_btn.set_valign(Gtk.Align.CENTER)
        export_btn.connect("clicked", self._export_csv, win)
        export_row.add_suffix(export_btn)
        export_group.add(export_row)

        # --- Save button ---
        save_group = Adw.PreferencesGroup()
        page.add(save_group)

        save_row = Adw.ActionRow()
        # Row titles are Pango markup: a bare "&" fails to parse and the
        # title is dropped, so it has to be written as an entity.
        save_row.set_title(_("Apply & Restart Daemon").replace("&", "&amp;"))
        save_row.set_subtitle(_("Saves settings and restarts the background service"))
        save_btn = Gtk.Button(label=_("Apply"))
        save_btn.add_css_class("suggested-action")
        save_btn.set_valign(Gtk.Align.CENTER)
        save_btn.connect("clicked", self._save_preferences,
                         win, notif_row, low_row, crit_row, interval_row)
        save_row.add_suffix(save_btn)
        save_group.add(save_row)

        win.present()

    def _save_preferences(self, _btn, win, notif_row, low_row, crit_row, interval_row):
        """Write config file and restart the daemon via systemctl."""
        import configparser

        cfg = configparser.ConfigParser()
        cfg["daemon"] = {
            "interval_seconds": str(int(interval_row.get_value())),
        }
        low_v  = int(low_row.get_value())
        crit_v = int(crit_row.get_value())
        # Critical above low would invert the warning order (and the low
        # warning could never fire) — clamp critical down to low. The
        # daemon clamps too, in case the file is hand-edited.
        crit_v = min(crit_v, low_v)

        cfg["notifications"] = {
            "enabled":              str(notif_row.get_active()).lower(),
            "low_battery_pct":      str(low_v),
            "critical_battery_pct": str(crit_v),
        }

        config_path = get_config_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w") as f:
            cfg.write(f)
        log.info("Saved preferences to %s", config_path)

        # The history gap threshold depends on the sampling interval —
        # recompute now so the charts reflect the new setting immediately.
        self._refresh_gap_threshold()

        # Restart the daemon so it picks up the new config. If that fails,
        # keep the window open and say so — the settings are saved, but
        # nothing is using them yet.
        if self._restart_daemon():
            win.close()
        else:
            toast = Adw.Toast.new(
                _("Settings saved, but the daemon could not be restarted"))
            toast.set_timeout(6)
            win.add_toast(toast)

    def _restart_daemon(self):
        """Restart the daemon via systemctl so it picks up new config.

        Returns True if the restart succeeded.
        """
        try:
            import subprocess
            result = subprocess.run(
                ["systemctl", "--user", "restart", "voltaire-daemon.service"],
                timeout=5, check=False, capture_output=True,
            )
            if result.returncode == 0:
                log.info("Daemon restarted successfully")
                return True
            log.warning("Daemon restart returned %d: %s",
                        result.returncode, result.stderr.decode().strip())
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            log.warning("Could not restart daemon: %s", e)
        return False

    def _export_csv(self, _btn, prefs_win):
        """Open a save dialog and write all battery history to CSV."""
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Export Battery History"))
        dialog.set_initial_name(
            f"voltaire-export-{datetime.now().strftime('%Y-%m-%d')}.csv"
        )

        def on_save(d, result):
            try:
                gfile = d.save_finish(result)
            except Exception:
                return  # user cancelled
            path = gfile.get_path()
            try:
                self._write_csv(path)
                # Show a brief toast in the prefs window
                toast = Adw.Toast.new(_("Exported to {path}").format(path=path))
                toast.set_timeout(4)
                prefs_win.add_toast(toast)
                log.info("Exported battery history to %s", path)
            except Exception as e:
                log.exception("CSV export failed")
                toast = Adw.Toast.new(_("Export failed: {error}").format(error=e))
                prefs_win.add_toast(toast)

        dialog.save(prefs_win, None, on_save)

    def _write_csv(self, path):
        """Query all battery_log rows and write them to a CSV file."""
        import csv
        rows = self.conn.execute(
            """SELECT timestamp, capacity_pct, status, ac_online,
                      power_now_uw, energy_now_uwh, energy_full_uwh,
                      energy_full_design_uwh, voltage_now_uv, cycle_count,
                      charge_start_threshold, charge_end_threshold
               FROM battery_log
               ORDER BY timestamp ASC"""
        ).fetchall()

        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "timestamp_utc", "capacity_pct", "status", "ac_online",
                "power_w", "energy_now_wh", "energy_full_wh",
                "energy_full_design_wh", "voltage_v", "cycle_count",
                "charge_start_threshold", "charge_end_threshold",
            ])
            for row in rows:
                # 'is not None' — a legitimate 0 reading must not become a blank cell
                power_w        = row["power_now_uw"]   / 1_000_000 if row["power_now_uw"]   is not None else ""
                energy_now_wh  = row["energy_now_uwh"]  / 1_000_000 if row["energy_now_uwh"]  is not None else ""
                energy_full_wh = row["energy_full_uwh"] / 1_000_000 if row["energy_full_uwh"] is not None else ""
                design_wh      = row["energy_full_design_uwh"] / 1_000_000 if row["energy_full_design_uwh"] is not None else ""
                voltage_v      = row["voltage_now_uv"] / 1_000_000 if row["voltage_now_uv"] is not None else ""
                writer.writerow([
                    row["timestamp"],
                    row["capacity_pct"],
                    row["status"],
                    row["ac_online"],
                    power_w,
                    energy_now_wh,
                    energy_full_wh,
                    design_wh,
                    voltage_v,
                    row["cycle_count"],
                    row["charge_start_threshold"],
                    row["charge_end_threshold"],
                ])

    # ------------------------------------------------------------------
    # No-battery placeholder
    # ------------------------------------------------------------------
    def _build_no_battery(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        page.set_valign(Gtk.Align.CENTER)
        page.set_halign(Gtk.Align.CENTER)
        self.stack.add_titled(page, "nobattery", _("No Battery"))
        icon = Gtk.Image.new_from_icon_name("battery-missing-symbolic")
        icon.set_pixel_size(64)
        page.append(icon)
        label = Gtk.Label(label=_("No Battery Detected"))
        label.add_css_class("title-1")
        page.append(label)
        desc = Gtk.Label(
            label=_("Voltaire could not find a battery.\n"
                  "No Battery-type device found in /sys/class/power_supply/."))
        desc.add_css_class("dim-label")
        desc.set_justify(Gtk.Justification.CENTER)
        page.append(desc)

    # ------------------------------------------------------------------
    # Dashboard
    # ------------------------------------------------------------------
    def _build_dashboard(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "dashboard", _("Dashboard"))
        self.stack.get_page(page).set_icon_name("battery-good-symbolic")

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.append(scroll)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(24); clamp.set_margin_bottom(24)
        clamp.set_margin_start(12); clamp.set_margin_end(12)
        scroll.set_child(clamp)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        clamp.set_child(inner)

        self.pct_label = Gtk.Label()
        self.pct_label.add_css_class("title-1")
        self.pct_label.set_markup("<span size='48000'>—%</span>")
        inner.append(self.pct_label)

        self.status_label = Gtk.Label(label="—")
        self.status_label.add_css_class("dim-label")
        inner.append(self.status_label)

        stats_group = Adw.PreferencesGroup()
        stats_group.set_title(_("Current"))
        inner.append(stats_group)

        self.power_row = Adw.ActionRow()
        self.power_row.set_title(_("Power Draw"))
        self.power_row.set_icon_name("thunderbolt-symbolic")
        self.power_suffix_label = Gtk.Label(label="—")
        self.power_row.add_suffix(self.power_suffix_label)
        stats_group.add(self.power_row)

        self.time_row = Adw.ActionRow()
        self.time_row.set_title(_("Time Remaining"))
        self.time_row.set_icon_name("alarm-symbolic")
        self.time_suffix_label = Gtk.Label(label="—")
        self.time_row.add_suffix(self.time_suffix_label)
        stats_group.add(self.time_row)

        self.energy_row = Adw.ActionRow()
        self.energy_row.set_title(_("Energy"))
        self.energy_row.set_icon_name("battery-good-symbolic")
        self.energy_suffix_label = Gtk.Label(label="—")
        self.energy_row.add_suffix(self.energy_suffix_label)
        stats_group.add(self.energy_row)

        self.threshold_row = Adw.ActionRow()
        self.threshold_row.set_title(_("Charge Thresholds"))
        self.threshold_row.set_icon_name("preferences-other-symbolic")
        self.threshold_suffix_label = Gtk.Label(label="—")
        self.threshold_row.add_suffix(self.threshold_suffix_label)
        stats_group.add(self.threshold_row)

        drain_group = Adw.PreferencesGroup()
        drain_group.set_title(_("Drain Rate"))
        inner.append(drain_group)

        self.drain_current_row = Adw.ActionRow()
        self.drain_current_row.set_title(_("Current"))
        self.drain_current_row.set_subtitle(_("Based on current power draw"))
        self.drain_current_suffix = Gtk.Label(label="—")
        self.drain_current_row.add_suffix(self.drain_current_suffix)
        drain_group.add(self.drain_current_row)

        self.drain_session_row = Adw.ActionRow()
        self.drain_session_row.set_title(_("Session Average"))
        self.drain_session_row.set_subtitle(_("Current awake stretch on battery"))
        self.drain_session_suffix = Gtk.Label(label="—")
        self.drain_session_row.add_suffix(self.drain_session_suffix)
        drain_group.add(self.drain_session_row)

        # Hidden until there is a sleep on battery to report
        self.last_sleep_row = Adw.ActionRow()
        self.last_sleep_row.set_title(_("Last Sleep on Battery"))
        self.last_sleep_suffix = Gtk.Label()
        self.last_sleep_row.add_suffix(self.last_sleep_suffix)
        self.last_sleep_row.set_visible(False)
        drain_group.add(self.last_sleep_row)

    # ------------------------------------------------------------------
    # History — Cairo DrawingAreas, zero idle CPU
    # ------------------------------------------------------------------
    def _build_history(self):
        self.history_window = "24h"
        self._history_data = []
        self._history_power_max = 1.0
        now = datetime.now()
        self._history_t_max = now.timestamp()
        self._history_t_min = (now - timedelta(hours=24)).timestamp()

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "history", _("History"))
        self.stack.get_page(page).set_icon_name("document-open-recent-symbolic")

        # --- single header row: [buttons left] [legend centre] [timestamp right] ---
        header_row = Gtk.CenterBox()
        header_row.set_margin_top(10)
        header_row.set_margin_bottom(8)
        header_row.set_margin_start(12)
        header_row.set_margin_end(12)
        page.append(header_row)

        # Left: latest timestamp
        self._hist_timestamp = Gtk.Label(label="")
        self._hist_timestamp.add_css_class("dim-label")
        header_row.set_start_widget(self._hist_timestamp)

        # Centre: window buttons
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._hist_btns = {}
        for lbl, val in [("24 h", "24h"), ("48 h", "48h"), ("7 d", "7d")]:
            btn = Gtk.ToggleButton(label=lbl)
            btn.set_active(val == "24h")
            btn.connect("toggled", self._on_hist_window_toggled, val)
            btn_box.append(btn)
            self._hist_btns[val] = btn
        header_row.set_center_widget(btn_box)

        # Right: legend in a Grid so swatches and labels align vertically
        legend_grid = Gtk.Grid()
        legend_grid.set_column_spacing(4)
        legend_grid.set_row_spacing(2)
        legend_entries = [
            ("#3584e4", _("On Battery")),
            # "On AC" not "Charging" — the segment is green whenever the
            # adapter is connected, including when the firmware holds the
            # level flat between the charge thresholds.
            ("#2ec27e", _("On AC")),
            ("#808080", _("AC state uncertain")),
        ]
        for row_i, (color_css, text) in enumerate(legend_entries):
            swatch = Gtk.Label()
            swatch.set_markup(f'<span background="{color_css}">  </span>')
            swatch.set_halign(Gtk.Align.END)
            label = Gtk.Label(label=text)
            label.set_halign(Gtk.Align.START)
            legend_grid.attach(swatch, 0, row_i, 1, 1)
            legend_grid.attach(label,  1, row_i, 1, 1)
        header_row.set_end_widget(legend_grid)
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.append(scroll)

        chart_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        chart_box.set_margin_top(4); chart_box.set_margin_bottom(12)
        chart_box.set_margin_start(8); chart_box.set_margin_end(8)
        scroll.set_child(chart_box)

        lbl1 = Gtk.Label(label=_("Battery Level (%)"))
        lbl1.set_halign(Gtk.Align.START)
        lbl1.add_css_class("heading")
        chart_box.append(lbl1)

        self.level_area = Gtk.DrawingArea()
        self.level_area.set_size_request(-1, 220)
        self.level_area.set_vexpand(False)
        self.level_area.set_draw_func(self._draw_level_chart)
        chart_box.append(self.level_area)

        lbl2 = Gtk.Label(label=_("Power Draw (W)"))
        lbl2.set_halign(Gtk.Align.START)
        lbl2.add_css_class("heading")
        lbl2.set_margin_top(8)
        chart_box.append(lbl2)

        self.power_area = Gtk.DrawingArea()
        self.power_area.set_size_request(-1, 200)
        self.power_area.set_vexpand(False)
        self.power_area.set_draw_func(self._draw_power_chart)
        chart_box.append(self.power_area)

        self.gap_group = Adw.PreferencesGroup()
        self.gap_group.set_title(_("Sleep and Shutdowns"))
        self.gap_group.set_description(_(
            "Sleep is listed only when it began and ended on battery"))
        self.gap_group.set_margin_top(12)
        self.gap_group.set_visible(False)
        chart_box.append(self.gap_group)
        self.gap_rows = []

    def _on_hist_window_toggled(self, btn, val):
        if not btn.get_active():
            # Clicking the already-active button would leave all three
            # deselected — snap it back on, with the handler blocked so
            # there's no re-entry or highlight flicker.
            if self.history_window == val:
                btn.handler_block_by_func(self._on_hist_window_toggled)
                btn.set_active(True)
                btn.handler_unblock_by_func(self._on_hist_window_toggled)
            return
        # Deactivate the other buttons without triggering this handler again.
        for k, b in self._hist_btns.items():
            if k != val and b.get_active():
                b.handler_block_by_func(self._on_hist_window_toggled)
                b.set_active(False)
                b.handler_unblock_by_func(self._on_hist_window_toggled)
        if self.history_window == val:
            return  # already showing this window, nothing to do
        self.history_window = val
        self._load_history_data()

    def _load_history_data(self):
        """Query DB, filter to current window, store, and queue redraws."""
        hours = {"24h": 24, "48h": 48, "7d": 168}[self.history_window]
        # Aware local datetimes throughout — parsed DB rows are aware (see
        # _ts_local), and mixing naive/aware datetimes raises on subtraction.
        now = datetime.now().astimezone()
        cutoff = now - timedelta(hours=hours)
        self._history_t_min = cutoff.timestamp()
        self._history_t_max = now.timestamp()

        # NB: stored timestamps are UTC ISO-8601 with a 'T' separator — the
        # query parameter must match both the timezone and the separator, or
        # string comparison silently returns the wrong rows.
        rows = self.conn.execute(
            """SELECT timestamp, capacity_pct, power_now_uw, status, ac_online,
                      charge_start_threshold, charge_end_threshold
               FROM battery_log
               WHERE timestamp > ?
               ORDER BY timestamp ASC""",
            (_utc_str(cutoff),),
        ).fetchall()

        intervals = self.conn.execute(
            "SELECT timestamp, interval_seconds FROM sampling_interval"
            " ORDER BY timestamp ASC").fetchall()
        self._history_data = _parse_rows(rows, self._gap_threshold, intervals)

        # Anchor: find the last data point *before* the cutoff and synthesise a
        # point right at the cutoff boundary, so the line always starts at the
        # left edge of the window even when the laptop was suspended at cutoff time.
        anchor_row = self.conn.execute(
            """SELECT timestamp, capacity_pct, power_now_uw, status, ac_online,
                      charge_start_threshold, charge_end_threshold
               FROM battery_log
               WHERE timestamp <= ?
               ORDER BY timestamp DESC LIMIT 1""",
            (_utc_str(cutoff),),
        ).fetchone()
        if anchor_row:
            ac = anchor_row["ac_online"]
            is_charging = (ac == 1) if ac is not None else (anchor_row["status"] == "Charging")

            # Infer charging across the gap between anchor and first real data point.
            # Same logic as _parse_rows internal gap handling — including the
            # "AC state changed across gap → mark as uncertain" rule.
            if self._history_data:
                first = self._history_data[0]
                # Find the ac_online of the first real (non-gap) row so we can
                # check for state change across the anchor gap.
                first_real_ac = None
                for pt in self._history_data:
                    if not pt.get("gap"):
                        # We didn't carry ac_online through _parse_rows, but
                        # pt["charging"] on a non-gap row reflects it directly.
                        first_real_ac = 1 if pt["charging"] else 0
                        break

                anchor_ac = ac
                ac_changed = (anchor_ac is not None and first_real_ac is not None
                              and anchor_ac != first_real_ac)
                ac_unknown = (anchor_ac is None or first_real_ac is None)
                gap_secs = (first["ts"] - _ts_local(anchor_row["timestamp"])).total_seconds()
                # Per-gap thresholds: judge against the charge limits recorded
                # at the boundary row, not the current live battery state.
                ce = anchor_row["charge_end_threshold"] or 100
                cs = anchor_row["charge_start_threshold"]
                # Same capacity-first inference as the in-series gaps.
                charged = _infer_gap_charging(
                    anchor_row["capacity_pct"], first["capacity_pct"], gap_secs,
                    ac_changed, ac_unknown, is_charging,
                    cs, ce)
            else:
                charged = is_charging

            # Synthetic point at the cutoff boundary with last-known capacity
            anchor_pt = {
                "ts": cutoff,
                "capacity_pct": anchor_row["capacity_pct"],
                "power_w": None,
                "charging": charged,
                "gap": False,
            }

            if self._history_data and gap_secs > self._gap_threshold:
                # The window opens inside a real data gap: insert a gap
                # sentinel pair so the stretch from the cutoff to the first
                # real data point draws dashed in its inferred colour, exactly
                # like a gap in mid-chart (blue included — an inferred
                # on-battery stretch is still inferred). When sampling was
                # continuous across the cutoff there is nothing to mark.
                first = self._history_data[0]
                self._history_data.insert(0, {
                    "ts": first["ts"],
                    "capacity_pct": first["capacity_pct"],
                    "power_w": None,
                    "charging": charged,
                    "gap": True,
                })
                self._history_data.insert(0, {
                    "ts": cutoff,
                    "capacity_pct": anchor_row["capacity_pct"],
                    "power_w": None,
                    "charging": charged,
                    "gap": True,
                })

            self._history_data.insert(0, anchor_pt)

        # Compute power y-max
        power_vals = [p["power_w"] for p in self._history_data
                      if p["power_w"] is not None and not p.get("gap")]
        if power_vals:
            raw_max = max(power_vals)
            self._history_power_max = max(10.0, math.ceil(raw_max / 2) * 2)
        else:
            self._history_power_max = 10.0

        # Update timestamp label
        if self._history_data:
            latest = self._history_data[-1]["ts"]
            self._hist_timestamp.set_label(
                _("Latest: {time}").format(
                    time=f"{latest.hour}:{latest.minute:02d}"))
        else:
            self._hist_timestamp.set_label(_("No data"))

        self._load_gaps(cutoff)

        self.level_area.queue_draw()
        self.power_area.queue_draw()

    def _load_gaps(self, cutoff):
        """List what the interruptions in the current window were."""
        for old in self.gap_rows:
            self.gap_group.remove(old)
        self.gap_rows.clear()
        for gap in self.conn.execute(
                "SELECT * FROM gap_log WHERE end_time > ? ORDER BY id DESC",
                (_utc_str(cutoff),)):
            described = _describe_gap(gap)
            if not described:
                continue
            title, value = described
            start, end = _ts_local(gap["start_time"]), _ts_local(gap["end_time"])
            end_day = "" if start.date() == end.date() else f"{end:%a} "
            row = Adw.ActionRow()
            row.set_title(title)
            row.set_subtitle(f"{start:%a} {start.hour}:{start.minute:02d} – "
                             f"{end_day}{end.hour}:{end.minute:02d}")
            row.add_suffix(Gtk.Label(label=value))
            self.gap_group.add(row)
            self.gap_rows.append(row)
        self.gap_group.set_visible(bool(self.gap_rows))

    def _is_dark(self):
        return Adw.StyleManager.get_default().get_dark()

    def _draw_level_chart(self, area, cr, width, height):
        hours = {"24h": 24, "48h": 48, "7d": 168}[self.history_window]
        def _level_color(pt):
            c = pt["charging"]
            if c is None:
                return COL_UNKN
            return COL_CHRG if c else COL_BATT
        _draw_chart(
            cr, width, height, self._history_data,
            y_min=0, y_max=100, y_label="%",
            dark=self._is_dark(),
            get_color=_level_color,
            get_value=lambda pt: pt["capacity_pct"],
            show_fill=True,
            t_min_override=self._history_t_min,
            t_max_override=self._history_t_max,
            hours_window=hours,
        )

    def _draw_power_chart(self, area, cr, width, height):
        hours = {"24h": 24, "48h": 48, "7d": 168}[self.history_window]
        _draw_chart(
            cr, width, height, self._history_data,
            y_min=0, y_max=self._history_power_max, y_label="W",
            dark=self._is_dark(),
            get_color=lambda pt: COL_POWER,
            get_value=lambda pt: pt["power_w"],
            show_fill=True,
            t_min_override=self._history_t_min,
            t_max_override=self._history_t_max,
            hours_window=hours,
        )

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------
    def _build_health(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "health", _("Health"))
        self.stack.get_page(page).set_icon_name("dialog-information-symbolic")

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.append(scroll)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(24); clamp.set_margin_bottom(24)
        clamp.set_margin_start(12); clamp.set_margin_end(12)
        scroll.set_child(clamp)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        clamp.set_child(inner)

        self.health_label = Gtk.Label()
        self.health_label.add_css_class("title-1")
        self.health_label.set_markup("<span size='48000'>—%</span>")
        inner.append(self.health_label)

        self.health_desc = Gtk.Label(label=_("Battery Health"))
        self.health_desc.add_css_class("dim-label")
        inner.append(self.health_desc)

        health_group = Adw.PreferencesGroup()
        health_group.set_title(_("Battery Details"))
        inner.append(health_group)

        self.design_cap_row = Adw.ActionRow()
        self.design_cap_row.set_title(_("Design Capacity"))
        self.design_cap_suffix = Gtk.Label(label="—")
        self.design_cap_row.add_suffix(self.design_cap_suffix)
        health_group.add(self.design_cap_row)

        self.full_cap_row = Adw.ActionRow()
        self.full_cap_row.set_title(_("Current Full Capacity"))
        self.full_cap_suffix = Gtk.Label(label="—")
        self.full_cap_row.add_suffix(self.full_cap_suffix)
        health_group.add(self.full_cap_row)

        self.cycle_row = Adw.ActionRow()
        self.cycle_row.set_title(_("Charge Cycles"))
        self.cycle_suffix = Gtk.Label(label="—")
        self.cycle_row.add_suffix(self.cycle_suffix)
        health_group.add(self.cycle_row)

        self.voltage_row = Adw.ActionRow()
        self.voltage_row.set_title(_("Voltage"))
        self.voltage_suffix = Gtk.Label(label="—")
        self.voltage_row.add_suffix(self.voltage_suffix)
        health_group.add(self.voltage_row)

        # --- Health history chart ---
        hist_lbl = Gtk.Label(label=_("Full Capacity Over Time (Wh)"))
        hist_lbl.set_halign(Gtk.Align.START)
        hist_lbl.add_css_class("heading")
        hist_lbl.set_margin_top(8)
        inner.append(hist_lbl)

        self._health_chart_placeholder = Gtk.Label()
        self._health_chart_placeholder.add_css_class("dim-label")
        self._health_chart_placeholder.set_justify(Gtk.Justification.CENTER)
        self._health_chart_placeholder.set_wrap(True)

        self.health_area = Gtk.DrawingArea()
        self.health_area.set_size_request(-1, 200)
        self.health_area.set_vexpand(False)
        self.health_area.set_draw_func(self._draw_health_chart)

        # Will show one or the other depending on data availability
        inner.append(self._health_chart_placeholder)
        inner.append(self.health_area)

        # Load health history data
        self._load_health_history()

    def _load_health_history(self):
        """Load the per-day capacity rollup for the health trend chart."""
        MIN_DAYS = 7
        # Read from capacity_daily, the long-term rollup the daemon maintains.
        # It is never pruned, so this trend spans the battery's whole life
        # rather than the 30-day raw-data window. Days are already stored as
        # local calendar days, so no DATE()/localtime grouping is needed here.
        rows = self.conn.execute(
            """SELECT day, energy_full_uwh AS avg_full,
                      energy_full_design_uwh AS design
               FROM capacity_daily
               WHERE energy_full_uwh IS NOT NULL
               ORDER BY day ASC"""
        ).fetchall()

        # Design capacity anchors the chart's y-axis. Take it from the rollup
        # rows themselves (latest non-null) rather than live sysfs, so the
        # chart is judged against what was actually recorded.
        self._health_design_wh = None
        for r in reversed(rows):
            if r["design"]:
                self._health_design_wh = r["design"] / 1_000_000
                break

        if len(rows) < MIN_DAYS:
            days_left = MIN_DAYS - len(rows)
            self._health_chart_placeholder.set_label(
                ngettext(
                    "Collecting data — {days} more day needed before the capacity trend chart is available.",
                    "Collecting data — {days} more days needed before the capacity trend chart is available.",
                    days_left).format(days=days_left)
            )
            self._health_chart_placeholder.set_visible(True)
            self.health_area.set_visible(False)
            self._health_history = []
        else:
            self._health_history = [
                {"ts": datetime.fromisoformat(r["day"]),
                 "wh": r["avg_full"] / 1_000_000}
                for r in rows
            ]
            self._health_chart_placeholder.set_visible(False)
            self.health_area.set_visible(True)
            self.health_area.queue_draw()

    def _draw_health_chart(self, area, cr, width, height):
        """Draw the full-capacity trend line."""
        data = self._health_history
        if not data:
            return

        dark = self._is_dark()
        txt_r, txt_g, txt_b = (0.8, 0.8, 0.8) if dark else (0.3, 0.3, 0.3)
        grid_a = 0.15 if dark else 0.10
        r, g, b = COL_BATT  # blue line

        plot_w = width  - PAD_L - PAD_R
        plot_h = height - PAD_T - PAD_B

        wh_vals = [d["wh"] for d in data]
        wh_min = min(wh_vals)
        wh_max = max(wh_vals)
        design = getattr(self, "_health_design_wh", None)
        if design:
            # Anchor the y-axis to the band that actually matters: design
            # capacity at the top, the conventional 80%-of-design end-of-life
            # threshold near the bottom. Auto-scaling to the data's min/max
            # stretched a fraction-of-a-percent decline into a cliff; at this
            # scale the trend reads honestly relative to real degradation.
            # The floor sits slightly below 80% so the dashed threshold line
            # is visible inside the plot rather than merging with the border.
            eol = design * 0.80
            y_max = design
            y_min = design * 0.78
            # Guard rails: if the data ever escapes the band (capacity below
            # the EOL floor, or a reading above design), widen rather than clip.
            margin = max((wh_max - wh_min) * 0.2, 0.5)
            if wh_min < y_min:
                y_min = max(0, wh_min - margin)
            if wh_max > y_max:
                y_max = wh_max + margin
        else:
            # Design capacity unknown — fall back to data-driven scaling.
            eol = None
            margin = max((wh_max - wh_min) * 0.2, 0.5)
            y_min = max(0, wh_min - margin)
            y_max = wh_max + margin

        t_min = data[0]["ts"].timestamp()
        t_max = data[-1]["ts"].timestamp()
        t_span = t_max - t_min or 1.0
        v_span = y_max - y_min or 1.0

        def tx(ts): return PAD_L + (ts.timestamp() - t_min) / t_span * plot_w
        def ty(v):  return PAD_T + (1.0 - (v - y_min) / v_span) * plot_h

        # Clip
        cr.save()
        cr.rectangle(PAD_L, PAD_T, plot_w, plot_h + 1)
        cr.clip()

        # No area fill on this chart: with the y-axis anchored to the
        # design/EOL band the fill would cover most of the plot, and the
        # area under a degradation trend doesn't encode anything anyway.

        # Line + dots
        cr.set_source_rgba(r, g, b, 0.9)
        cr.set_line_width(2.0)
        cr.move_to(tx(data[0]["ts"]), ty(data[0]["wh"]))
        for pt in data[1:]:
            cr.line_to(tx(pt["ts"]), ty(pt["wh"]))
        cr.stroke()

        # Per-day dots merge into a solid bar as the never-pruned rollup
        # grows, so only draw them while the series is short enough for
        # individual days to be distinguishable.
        MAX_DOTS = 60
        if len(data) <= MAX_DOTS:
            for pt in data:
                cx, cy = tx(pt["ts"]), ty(pt["wh"])
                cr.arc(cx, cy, 3.5, 0, 2 * math.pi)
                cr.set_source_rgba(r, g, b, 0.9)
                cr.fill()

        cr.restore()

        # Grid lines + y labels
        cr.set_line_width(1.0)
        cr.select_font_face("sans", 0, 0)
        cr.set_font_size(10)
        n_grid = 4
        for i in range(n_grid + 1):
            v = y_min + i * (y_max - y_min) / n_grid
            y = ty(v)
            cr.set_source_rgba(txt_r, txt_g, txt_b, grid_a)
            cr.move_to(PAD_L, y); cr.line_to(width - PAD_R, y); cr.stroke()
            lbl = f"{v:.1f}"
            xb, yb, tw, th = cr.text_extents(lbl)[:4]
            cr.set_source_rgba(txt_r, txt_g, txt_b, 0.7)
            cr.move_to(PAD_L - tw - 6, y + th / 2)
            cr.show_text(lbl)

        # 80%-of-design reference line: the conventional end-of-life
        # threshold, drawn faint and dashed so the trend can be judged
        # against it at a glance.
        if eol is not None and y_min <= eol <= y_max:
            y_eol = ty(eol)
            cr.save()
            cr.set_source_rgba(txt_r, txt_g, txt_b, 0.35)
            cr.set_line_width(1.0)
            cr.set_dash([4.0, 4.0])
            cr.move_to(PAD_L, y_eol)
            cr.line_to(width - PAD_R, y_eol)
            cr.stroke()
            cr.restore()
            lbl = "80%"
            xb, yb, tw, th = cr.text_extents(lbl)[:4]
            cr.set_source_rgba(txt_r, txt_g, txt_b, 0.55)
            cr.move_to(width - PAD_R - tw, y_eol - 4)
            cr.show_text(lbl)

        # X labels — anchor each label to an actual data point rather than to
        # a fixed fraction of the width. Picking evenly-spaced *data indices*
        # means every label lands on a real dot and a whole calendar day, so
        # the dates read cleanly (no fractional-day rounding producing the
        # lopsided 1-then-2-day gaps) while staying evenly spread and
        # overlap-free at any span from 7 up to the full ~30-day window.
        cr.set_source_rgba(txt_r, txt_g, txt_b, 0.7)

        y_baseline = height - PAD_B + 14
        n = len(data)
        max_labels = 5
        if n <= max_labels:
            label_idxs = list(range(n))
        else:
            label_idxs = sorted({
                round(i * (n - 1) / (max_labels - 1))
                for i in range(max_labels)
            })
        for idx in label_idxs:
            dt = data[idx]["ts"]
            lbl = f"{dt.day}/{dt.month}"
            xb, yb, tw, th = cr.text_extents(lbl)[:4]
            text_x = tx(data[idx]["ts"]) - tw / 2
            # Clamp the first/last labels so they stay inside the plot
            if idx == 0 and text_x < PAD_L:
                text_x = PAD_L
            elif idx == n - 1 and text_x + tw > width - PAD_R:
                text_x = width - PAD_R - tw
            cr.move_to(text_x, y_baseline)
            cr.show_text(lbl)

        # Y-axis unit label intentionally omitted — the chart heading above
        # ("Full Capacity Over Time (Wh)") already indicates the unit, and the
        # rotated Cairo label was rendering in the wrong position anyway.

    # ------------------------------------------------------------------
    # Processes
    # ------------------------------------------------------------------
    def _build_processes(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "processes", _("Processes"))
        self.stack.get_page(page).set_icon_name("system-run-symbolic")

        top_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        top_box.set_margin_top(16); top_box.set_margin_start(12); top_box.set_margin_end(12)
        page.append(top_box)

        window_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        window_box.set_halign(Gtk.Align.CENTER)
        top_box.append(window_box)

        self.proc_time_window = "1h"
        for label, value in [(_("1 Hour"), "1h"), (_("24 Hours"), "24h")]:
            btn = Gtk.ToggleButton(label=label)
            btn.set_active(value == "1h")
            btn.connect("toggled", self._on_proc_window_toggled, value)
            window_box.append(btn)
            if value == "1h":
                self._proc_btn_1h = btn
            else:
                self._proc_btn_24h = btn

        desc = Gtk.Label(label=_("Top processes by CPU time (proxy for battery impact)"))
        desc.add_css_class("dim-label"); desc.set_wrap(True)
        top_box.append(desc)

        self.proc_battery_check = Gtk.CheckButton(
            label=_("Only count time on battery"))
        self.proc_battery_check.set_active(True)
        self.proc_battery_check.set_halign(Gtk.Align.CENTER)
        self.proc_battery_check.connect(
            "toggled", lambda _btn: self._update_processes())
        top_box.append(self.proc_battery_check)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.append(scroll)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(8); clamp.set_margin_bottom(24)
        clamp.set_margin_start(12); clamp.set_margin_end(12)
        scroll.set_child(clamp)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        clamp.set_child(inner)

        self.proc_group = Adw.PreferencesGroup()
        self.proc_group.set_title(_("Top Consumers"))
        inner.append(self.proc_group)
        self.proc_rows = []

    def _on_proc_window_toggled(self, button, value):
        if not button.get_active():
            # Same snap-back as the history toggles, handler blocked likewise
            if self.proc_time_window == value:
                button.handler_block_by_func(self._on_proc_window_toggled)
                button.set_active(True)
                button.handler_unblock_by_func(self._on_proc_window_toggled)
            return
        self.proc_time_window = value
        if value == "1h":
            self._proc_btn_24h.set_active(False)
        else:
            self._proc_btn_1h.set_active(False)
        self._update_processes()

    def _refresh_processes_if_shown(self):
        if self.stack.get_visible_child_name() == "processes":
            self._update_processes()
        return True

    def _update_processes(self):
        for row in self.proc_rows:
            self.proc_group.remove(row)
        self.proc_rows.clear()

        window = "-1 hour" if self.proc_time_window == "1h" else "-24 hours"
        battery_only = self.proc_battery_check.get_active()
        rows = _process_totals(self.conn, window, battery_only)

        if not rows:
            row = Adw.ActionRow()
            if battery_only and _process_power_known(self.conn, window):
                row.set_title(_("No time on battery in this period"))
            else:
                row.set_title(_("No data yet"))
                row.set_subtitle(_("Waiting for process snapshots to accumulate"))
            self.proc_group.add(row); self.proc_rows.append(row)
            return True

        max_cpu = rows[0]["total_cpu"] if rows else 1
        for proc_row in rows:
            name = proc_row["name"]; total_ms = proc_row["total_cpu"]
            if total_ms >= 3_600_000:
                time_str = f"{total_ms/3_600_000:.1f}h"
            elif total_ms >= 60_000:
                time_str = f"{total_ms/60_000:.1f}m"
            else:
                time_str = f"{total_ms/1000:.1f}s"

            row = Adw.ActionRow()
            row.set_title(name); row.set_subtitle(_("CPU: {time}").format(time=time_str))
            bar = Gtk.LevelBar()
            bar.set_min_value(0); bar.set_max_value(max_cpu); bar.set_value(total_ms)
            bar.set_size_request(120, -1); bar.set_valign(Gtk.Align.CENTER)
            row.add_suffix(bar)
            self.proc_group.add(row); self.proc_rows.append(row)
        return True

    # ------------------------------------------------------------------
    # Dashboard live updates
    # ------------------------------------------------------------------
    def _update_dashboard(self):
        bat = read_battery()
        if bat["capacity_pct"] is None:
            return True

        pct = bat["capacity_pct"]
        self.pct_label.set_markup(f"<span size='48000'>{pct}%</span>")

        status = bat["status"] or "Unknown"
        self.status_label.set_label(_(status))

        if bat["power_now_uw"] is not None:
            self.power_suffix_label.set_label(f"{bat['power_now_uw']/1_000_000:.1f} W")
        else:
            self.power_suffix_label.set_label("—")

        # Smooth power for the time estimate with an EMA — instantaneous
        # power_now swings with momentary load, making the raw estimate
        # bounce by hours between 5s refreshes. α=0.2 per tick ≈ a ~20s time
        # constant: responsive to genuine load changes, calm otherwise. The
        # EMA resets on status change so charging and discharging power
        # levels never blend into one meaningless average. The Power Draw
        # row above still shows the instantaneous value.
        if bat["power_now_uw"] and bat["power_now_uw"] > 0:
            if self._power_ema is None or status != self._ema_status:
                self._power_ema = float(bat["power_now_uw"])
                self._ema_status = status
            else:
                self._power_ema += 0.2 * (bat["power_now_uw"] - self._power_ema)
        else:
            self._power_ema = None
            self._ema_status = None

        if self._power_ema and bat["energy_now_uwh"]:
            if status == "Discharging":
                hours = (bat["energy_now_uwh"]
                         / (self._power_ema * self._power_factor))
                self.time_suffix_label.set_label(f"{int(hours)}h {int((hours%1)*60)}m")
                self.time_row.set_title(_("Time Remaining"))
            elif status == "Charging" and bat["energy_full_uwh"]:
                # Charge target respects the firmware end threshold — with a
                # 75–80% threshold setup the battery stops at 80%, so
                # estimating to 100% would badly overstate the time. The
                # CV-phase taper near the target is still ignored, so the
                # estimate runs slightly optimistic in the final stretch.
                charge_end = bat.get("charge_end_threshold") or 100
                target = bat["energy_full_uwh"] * charge_end / 100
                remaining = max(target - bat["energy_now_uwh"], 0)
                hours = remaining / self._power_ema
                self.time_suffix_label.set_label(f"{int(hours)}h {int((hours%1)*60)}m")
                self.time_row.set_title(_("Time to Full"))
            else:
                self.time_suffix_label.set_label("—")
                self.time_row.set_title(_("Time Remaining"))
        else:
            self.time_suffix_label.set_label("—")

        def wh(key):
            return None if bat[key] is None else bat[key] / 1_000_000

        # Every value falls back to a dash: a stale one looks like a reading.
        now, full, design = (wh("energy_now_uwh"), wh("energy_full_uwh"),
                             wh("energy_full_design_uwh"))
        self.energy_suffix_label.set_label(
            f"{now:.1f} / {full:.1f} Wh" if now is not None and full else "—")
        start, end = bat["charge_start_threshold"], bat["charge_end_threshold"]
        self.threshold_suffix_label.set_label(
            f"{start}% – {end}%" if start and end else "—")
        health = f"{full / design * 100:.1f}" if full and design else "—"
        self.health_label.set_markup(f"<span size='48000'>{health}%</span>")
        self.design_cap_suffix.set_label(f"{design:.1f} Wh" if design else "—")
        self.full_cap_suffix.set_label(f"{full:.1f} Wh" if full else "—")
        self.cycle_suffix.set_label(
            str(bat["cycle_count"]) if bat["cycle_count"] is not None else "—")
        self.voltage_suffix.set_label(
            f"{bat['voltage_now_uv'] / 1_000_000:.3f} V"
            if bat["voltage_now_uv"] is not None else "—")

        self._update_drain_rates(bat, status)
        self._update_last_sleep()
        return True

    def _update_last_sleep(self):
        """Show the most recent sleep on battery."""
        rows = self.conn.execute(
            "SELECT * FROM gap_log WHERE kind = 'sleep' ORDER BY id DESC")
        for gap in rows:
            described = _describe_gap(gap)
            if described:
                title, value = described
                when = _ts_local(gap["end_time"])
                self.last_sleep_row.set_subtitle(
                    f"{title}, {when:%a} {when.hour}:{when.minute:02d}")
                self.last_sleep_suffix.set_label(value)
                self.last_sleep_row.set_visible(True)
                return
        self.last_sleep_row.set_visible(False)

    def _update_drain_rates(self, bat, status):
        if status != "Discharging":
            # Only say "charging" when it is: on AC the pack is often idle
            # ("Not charging" between the thresholds, or "Full").
            if status == "Charging":
                idle = _("— (charging)")
            elif bat.get("ac_online") == 1:
                idle = _("— (on AC)")
            else:
                idle = "—"
            self.drain_current_suffix.set_label(idle)
            self.drain_session_suffix.set_label(idle)
            self.drain_session_row.set_subtitle(_("Current awake stretch on battery"))
            return

        if bat["power_now_uw"] and bat["energy_full_uwh"] and bat["energy_full_uwh"] > 0:
            rate = (bat["power_now_uw"] / 1_000_000) / (bat["energy_full_uwh"] / 1_000_000) * 100
            self.drain_current_suffix.set_label(f"{rate:.1f}%/hr")
            self.drain_current_row.set_subtitle(_("Based on current power draw"))
        else:
            self.drain_current_suffix.set_label("—")

        session = _session_samples(self.conn, _interval_lookup(self.conn))
        if len(session) < 2:
            self.drain_session_row.set_subtitle(
                _("Current awake stretch on battery"))
            self.drain_session_suffix.set_label(_("Calculating..."))
            return
        self.drain_session_row.set_subtitle(_("{duration} on battery").format(
            duration=_format_duration(_seconds_between(session[0], session[-1]))))
        drain = _session_drain(session[0], session[-1], bat["energy_full_uwh"])
        self.drain_session_suffix.set_label(
            f"{drain:.1f}%/hr" if drain is not None else _("Calculating..."))


# ------------------------------------------------------------------
# Application entry point
# ------------------------------------------------------------------
class VoltaireApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id="ca.lightinextension.voltaire")

    def do_activate(self):
        # Launching Voltaire while it is already running re-activates this
        # same process — present the existing window rather than building a
        # second one (with its own timers and database connection).
        win = self.props.active_window or VoltaireWindow(application=self)
        win.present()


def main():
    conn = get_connection()
    try:
        init_db(conn)
    except NewerDatabase as e:
        sys.exit(f"{e}. Please update Voltaire.")
    finally:
        conn.close()
    app = VoltaireApp()
    app.run(sys.argv)


if __name__ == "__main__":
    main()
