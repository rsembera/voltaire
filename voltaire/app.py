"""Voltaire GTK4 application — main entry point."""

import sys
import json
from pathlib import Path
from datetime import datetime
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")

from gi.repository import Gtk, Adw, GLib, WebKit
from voltaire.reader import read_battery, BAT_PATH
from voltaire.database import get_connection, init_db


class VoltaireWindow(Adw.ApplicationWindow):
    """Main application window."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_title("Voltaire")
        self.set_default_size(580, 640)

        self.conn = get_connection()
        init_db(self.conn)

        # Main layout
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(self.box)

        # Headerbar
        header = Adw.HeaderBar()
        header.set_centering_policy(Adw.CenteringPolicy.STRICT)
        self.box.append(header)

        # View switcher in headerbar
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.NARROW)
        header.set_title_widget(switcher)

        self.box.append(self.stack)

        # Check if battery exists
        if BAT_PATH is None:
            self._build_no_battery()
            return

        # Build views
        self._build_dashboard()
        self._build_history()
        self._build_health()
        self._build_processes()

        # Start live updates
        self._update_dashboard()
        GLib.timeout_add_seconds(5, self._update_dashboard)
        self._update_processes()
        GLib.timeout_add_seconds(60, self._update_processes)

        # Refresh history when switching to History tab
        self.stack.connect("notify::visible-child", self._on_tab_changed)

        # Refresh history when window is unminimized/focused
        self.connect("notify::is-active", self._on_window_active)

    def _on_tab_changed(self, stack, pspec):
        """Create WebView when switching to History, destroy when leaving."""
        if stack.get_visible_child_name() == "history":
            self._create_webview()
        else:
            self._destroy_webview()

    def _on_window_active(self, window, pspec):
        """Refresh history when window gains focus."""
        if self.is_active() and self.stack.get_visible_child_name() == "history":
            if self.webview is not None:
                GLib.timeout_add(300, self._refresh_history_data)
            else:
                self._create_webview()

    def _build_no_battery(self):
        """Show a friendly message when no battery is detected."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        page.set_valign(Gtk.Align.CENTER)
        page.set_halign(Gtk.Align.CENTER)
        self.stack.add_titled(page, "nobattery", "No Battery")

        icon = Gtk.Image.new_from_icon_name("battery-missing-symbolic")
        icon.set_pixel_size(64)
        page.append(icon)

        label = Gtk.Label(label="No Battery Detected")
        label.add_css_class("title-1")
        page.append(label)

        desc = Gtk.Label(label="Voltaire could not find a battery.\nNo Battery-type device found in /sys/class/power_supply/.")
        desc.add_css_class("dim-label")
        desc.set_justify(Gtk.Justification.CENTER)
        page.append(desc)

    def _build_dashboard(self):
        """Build the Dashboard view with live battery stats."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "dashboard", "Dashboard")
        self.stack.get_page(page).set_icon_name("battery-good-symbolic")

        # Scrollable dashboard
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.append(scroll)

        # Clamp for comfortable width
        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(12)
        clamp.set_margin_end(12)
        scroll.set_child(clamp)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        clamp.set_child(inner)

        # Battery percentage — large display
        self.pct_label = Gtk.Label()
        self.pct_label.add_css_class("title-1")
        self.pct_label.set_markup("<span size='72000'>—%</span>")
        inner.append(self.pct_label)

        # Status label (Charging, Discharging, etc.)
        self.status_label = Gtk.Label(label="—")
        self.status_label.add_css_class("dim-label")
        inner.append(self.status_label)

        # Stats group
        stats_group = Adw.PreferencesGroup()
        stats_group.set_title("Current")
        inner.append(stats_group)

        # Power draw row
        self.power_row = Adw.ActionRow()
        self.power_row.set_title("Power Draw")
        self.power_row.set_icon_name("thunderbolt-symbolic")
        self.power_suffix_label = Gtk.Label(label="—")
        self.power_row.add_suffix(self.power_suffix_label)
        stats_group.add(self.power_row)

        # Time remaining row
        self.time_row = Adw.ActionRow()
        self.time_row.set_title("Time Remaining")
        self.time_row.set_icon_name("alarm-symbolic")
        self.time_suffix_label = Gtk.Label(label="—")
        self.time_row.add_suffix(self.time_suffix_label)
        stats_group.add(self.time_row)

        # Energy row
        self.energy_row = Adw.ActionRow()
        self.energy_row.set_title("Energy")
        self.energy_row.set_icon_name("battery-good-symbolic")
        self.energy_suffix_label = Gtk.Label(label="—")
        self.energy_row.add_suffix(self.energy_suffix_label)
        stats_group.add(self.energy_row)

        # Charge thresholds row
        self.threshold_row = Adw.ActionRow()
        self.threshold_row.set_title("Charge Thresholds")
        self.threshold_row.set_icon_name("preferences-other-symbolic")
        self.threshold_suffix_label = Gtk.Label(label="—")
        self.threshold_row.add_suffix(self.threshold_suffix_label)
        stats_group.add(self.threshold_row)

        # Drain rate group
        drain_group = Adw.PreferencesGroup()
        drain_group.set_title("Drain Rate")
        inner.append(drain_group)

        # Current drain rate
        self.drain_current_row = Adw.ActionRow()
        self.drain_current_row.set_title("Current")
        self.drain_current_row.set_subtitle("Based on last 10 minutes")
        self.drain_current_suffix = Gtk.Label(label="—")
        self.drain_current_row.add_suffix(self.drain_current_suffix)
        drain_group.add(self.drain_current_row)

        # Session drain rate
        self.drain_session_row = Adw.ActionRow()
        self.drain_session_row.set_title("Session Average")
        self.drain_session_row.set_subtitle("Since last unplug")
        self.drain_session_suffix = Gtk.Label(label="—")
        self.drain_session_row.add_suffix(self.drain_session_suffix)
        drain_group.add(self.drain_session_row)

    def _build_history(self):
        """Build the History view — WebView is created lazily when tab is shown."""
        self.history_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(self.history_page, "history", "History")
        self.stack.get_page(self.history_page).set_icon_name("document-open-recent-symbolic")

        self.history_window = "24h"
        self.webview = None
        self._history_refresh_id = None
        self._theme_handler_id = None

    def _create_webview(self):
        """Create and load the WebKitWebView for charts."""
        if self.webview is not None:
            return  # Already exists

        self.webview = WebKit.WebView()
        self.webview.set_vexpand(True)
        self.webview.set_hexpand(True)
        self.webview.get_settings().set_enable_javascript(True)

        # Set transparent background so it blends with the GTK theme
        from gi.repository import Gdk
        transparent = Gdk.RGBA()
        transparent.red = 0
        transparent.green = 0
        transparent.blue = 0
        transparent.alpha = 0
        self.webview.set_background_color(transparent)

        # Message handler for window changes from JS
        content_manager = self.webview.get_user_content_manager()
        content_manager.register_script_message_handler("voltaire")
        content_manager.connect("script-message-received::voltaire", self._on_history_window_change)

        self.history_page.append(self.webview)

        # Load the HTML file
        html_path = Path(__file__).parent / "ui" / "history.html"
        self.webview.load_uri(html_path.as_uri())
        self.webview.connect("load-changed", self._on_webview_load_changed)

    def _destroy_webview(self):
        """Destroy the WebKitWebView to free resources."""
        if self.webview is None:
            return

        # Stop periodic refresh
        if self._history_refresh_id is not None:
            GLib.source_remove(self._history_refresh_id)
            self._history_refresh_id = None

        self.history_page.remove(self.webview)
        self.webview = None

    def _on_webview_load_changed(self, webview, event):
        """Inject data once the page finishes loading."""
        if event == WebKit.LoadEvent.FINISHED:
            # Detect dark mode from GTK and tell JavaScript
            style_manager = Adw.StyleManager.get_default()
            self._push_dark_mode(style_manager)
            # Monitor theme changes (only connect once)
            if self._theme_handler_id is None:
                self._theme_handler_id = style_manager.connect("notify::dark", self._on_theme_changed)
            # Small delay to ensure Chart.js is fully initialized
            GLib.timeout_add(500, self._refresh_history_data)
            # Start periodic refresh (only while History is active)
            if self._history_refresh_id is not None:
                GLib.source_remove(self._history_refresh_id)
            self._history_refresh_id = GLib.timeout_add_seconds(60, self._periodic_history_refresh)

    def _periodic_history_refresh(self):
        """Refresh history data periodically."""
        if self.webview is None:
            self._history_refresh_id = None
            return False  # Stop the timer
        self._refresh_history_data()
        return True  # Keep the timer running

    def _on_theme_changed(self, style_manager, pspec):
        """Re-push dark mode flag when system theme changes."""
        if self.webview is not None:
            self._push_dark_mode(style_manager)

    def _push_dark_mode(self, style_manager):
        """Tell JavaScript whether we're in dark mode."""
        is_dark = style_manager.get_dark()
        js_dark = f"setDarkMode({str(is_dark).lower()})"
        self.webview.evaluate_javascript(js_dark, len(js_dark.encode()), None, None, None, None, None)

    def _on_history_window_change(self, content_manager, js_message):
        """Handle time window change from JavaScript."""
        try:
            value = js_message.get_js_value().to_string()
        except Exception as e:
            print(f"[voltaire] message handler error: {e}")
            return
        if value in ("24h", "48h", "7d"):
            self.history_window = value
            self._refresh_history_data()

    def _refresh_history_data(self):
        """Query the database and push data to the Chart.js charts."""
        if self.webview is None:
            return False
        # Get local timezone offset for JS-safe timestamps
        import time as _time
        _offset = _time.timezone if _time.daylight == 0 else _time.altzone
        _h = -_offset // 3600
        _m = abs(_offset) % 3600 // 60
        tz_suffix = f"{_h:+03d}:{_m:02d}"

        # Always fetch 7 days — JS handles time window filtering
        rows = self.conn.execute(
            """SELECT timestamp, capacity_pct, power_now_uw, status, ac_online
               FROM battery_log
               WHERE timestamp > datetime('now', '-7 days', 'localtime')
               ORDER BY timestamp ASC""",
        ).fetchall()

        # Get charge threshold for inference
        from voltaire.reader import read_battery
        bat = read_battery()
        charge_end = bat.get("charge_end_threshold") or 100

        data = []
        prev_ts = None
        for row in rows:
            power_w = row["power_now_uw"] / 1_000_000 if row["power_now_uw"] else 0
            ts = row["timestamp"]

            # Detect gaps > 2.5 minutes and handle suspend periods
            if prev_ts:
                try:
                    t1 = datetime.fromisoformat(prev_ts)
                    t2 = datetime.fromisoformat(ts)
                    gap = (t2 - t1).total_seconds()
                    if gap > 150:
                        prev_was_charging = data[-1]["charging"] if data else False
                        prev_cap = data[-1]["capacity_pct"] if data else 0
                        resume_cap = row["capacity_pct"]
                        # Infer charging across gap if:
                        # 1. Last data point before gap had AC plugged in, OR
                        # 2. Battery level rose across the gap, OR
                        # 3. Battery stayed near the charge threshold ceiling
                        # BUT: if battery level dropped, it was likely unplugged
                        #      during suspend, so don't mark as charging
                        level_dropped = resume_cap < prev_cap - 1 if prev_cap else False
                        level_rose = resume_cap > prev_cap + 2 if prev_cap else False
                        near_threshold = resume_cap >= charge_end - 3 and gap > 3600
                        charged_during_gap = (prev_was_charging or level_rose or near_threshold) and not level_dropped
                        was_charging = charged_during_gap
                        # Insert null power at the old timestamp to break power line
                        data.append({
                            "time": prev_ts + tz_suffix,
                            "capacity_pct": prev_cap,
                            "power_w": None,
                            "charging": was_charging,
                        })
                        # Always insert bridge point at resume to connect the line across the gap
                        data.append({
                            "time": ts + tz_suffix,
                            "capacity_pct": row["capacity_pct"],
                            "power_w": None,
                            "charging": was_charging,
                        })
                except ValueError:
                    pass

            prev_ts = ts
            # Use ac_online if available (direct hardware indicator), otherwise fall back to status
            ac = row["ac_online"]
            is_charging = ac == 1 if ac is not None else row["status"] == "Charging"
            data.append({
                "time": ts + tz_suffix,
                "capacity_pct": row["capacity_pct"],
                "power_w": round(power_w, 1),
                "charging": is_charging,
            })

        json_str = json.dumps(data)
        # Escape for embedding in JS string
        escaped = json_str.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
        js = f"updateData('{escaped}')"

        def on_js_done(webview, result, user_data):
            try:
                webview.evaluate_javascript_finish(result)
            except Exception as e:
                print(f"[voltaire] JS error: {e}")

        self.webview.evaluate_javascript(js, len(js.encode()), None, None, None, on_js_done, None)
        return True  # Keep timer running

    def _build_health(self):
        """Build the Health view with battery health stats."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "health", "Health")
        self.stack.get_page(page).set_icon_name("dialog-information-symbolic")

        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(12)
        clamp.set_margin_end(12)
        page.append(clamp)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        clamp.set_child(inner)

        # Health percentage — large display
        self.health_label = Gtk.Label()
        self.health_label.add_css_class("title-1")
        self.health_label.set_markup("<span size='72000'>—%</span>")
        inner.append(self.health_label)

        self.health_desc = Gtk.Label(label="Battery Health")
        self.health_desc.add_css_class("dim-label")
        inner.append(self.health_desc)

        # Health stats group
        health_group = Adw.PreferencesGroup()
        health_group.set_title("Battery Details")
        inner.append(health_group)

        # Design capacity
        self.design_cap_row = Adw.ActionRow()
        self.design_cap_row.set_title("Design Capacity")
        self.design_cap_suffix = Gtk.Label(label="—")
        self.design_cap_row.add_suffix(self.design_cap_suffix)
        health_group.add(self.design_cap_row)

        # Current full capacity
        self.full_cap_row = Adw.ActionRow()
        self.full_cap_row.set_title("Current Full Capacity")
        self.full_cap_suffix = Gtk.Label(label="—")
        self.full_cap_row.add_suffix(self.full_cap_suffix)
        health_group.add(self.full_cap_row)

        # Cycle count
        self.cycle_row = Adw.ActionRow()
        self.cycle_row.set_title("Charge Cycles")
        self.cycle_suffix = Gtk.Label(label="—")
        self.cycle_row.add_suffix(self.cycle_suffix)
        health_group.add(self.cycle_row)

        # Voltage
        self.voltage_row = Adw.ActionRow()
        self.voltage_row.set_title("Voltage")
        self.voltage_suffix = Gtk.Label(label="—")
        self.voltage_row.add_suffix(self.voltage_suffix)
        health_group.add(self.voltage_row)

    def _build_processes(self):
        """Build the Processes view showing top battery consumers."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "processes", "Processes")
        self.stack.get_page(page).set_icon_name("system-run-symbolic")

        # Time window selector (fixed at top)
        top_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        top_box.set_margin_top(16)
        top_box.set_margin_start(12)
        top_box.set_margin_end(12)
        page.append(top_box)

        window_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        window_box.set_halign(Gtk.Align.CENTER)
        top_box.append(window_box)

        self.proc_time_window = "1h"
        for label, value in [("1 Hour", "1h"), ("24 Hours", "24h")]:
            btn = Gtk.ToggleButton(label=label)
            btn.set_active(value == "1h")
            btn.connect("toggled", self._on_proc_window_toggled, value)
            window_box.append(btn)
            if value == "1h":
                self._proc_btn_1h = btn
            else:
                self._proc_btn_24h = btn

        desc = Gtk.Label(label="Top processes by CPU time (proxy for battery impact)")
        desc.add_css_class("dim-label")
        desc.set_wrap(True)
        top_box.append(desc)

        # Scrollable process list
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.append(scroll)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(8)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(12)
        clamp.set_margin_end(12)
        scroll.set_child(clamp)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        clamp.set_child(inner)

        self.proc_group = Adw.PreferencesGroup()
        self.proc_group.set_title("Top Consumers")
        inner.append(self.proc_group)

        self.proc_rows = []

    def _on_proc_window_toggled(self, button, value):
        """Handle time window toggle."""
        if not button.get_active():
            return
        self.proc_time_window = value
        # Deactivate the other button
        if value == "1h":
            self._proc_btn_24h.set_active(False)
        else:
            self._proc_btn_1h.set_active(False)
        self._update_processes()

    def _update_processes(self):
        """Refresh process list from database."""
        # Clear existing rows
        for row in self.proc_rows:
            self.proc_group.remove(row)
        self.proc_rows.clear()

        # Query: get most recent process snapshot and calculate relative CPU
        if self.proc_time_window == "1h":
            interval = "-1 hour"
        else:
            interval = "-24 hours"

        rows = self.conn.execute(
            """SELECT name, SUM(cpu_time_ms) as total_cpu,
                      COUNT(DISTINCT timestamp) as samples
               FROM process_log
               WHERE timestamp > datetime('now', ?, 'localtime')
               GROUP BY name
               ORDER BY total_cpu DESC
               LIMIT 15""",
            (interval,),
        ).fetchall()

        if not rows:
            row = Adw.ActionRow()
            row.set_title("No data yet")
            row.set_subtitle("Waiting for process snapshots to accumulate")
            self.proc_group.add(row)
            self.proc_rows.append(row)
            return True

        # Find the maximum for relative bar sizing
        max_cpu = rows[0]["total_cpu"] if rows else 1

        for proc_row in rows:
            name = proc_row["name"]
            total_ms = proc_row["total_cpu"]

            # Format time nicely
            if total_ms >= 3_600_000:
                time_str = f"{total_ms / 3_600_000:.1f}h"
            elif total_ms >= 60_000:
                time_str = f"{total_ms / 60_000:.1f}m"
            else:
                time_str = f"{total_ms / 1000:.1f}s"

            row = Adw.ActionRow()
            row.set_title(name)
            row.set_subtitle(f"CPU: {time_str}")

            # Relative bar using a Gtk.LevelBar
            bar = Gtk.LevelBar()
            bar.set_min_value(0)
            bar.set_max_value(max_cpu)
            bar.set_value(total_ms)
            bar.set_size_request(120, -1)
            bar.set_valign(Gtk.Align.CENTER)
            row.add_suffix(bar)

            self.proc_group.add(row)
            self.proc_rows.append(row)

        return True

    def _update_dashboard(self):
        """Refresh all live data from /sys."""
        bat = read_battery()
        if bat["capacity_pct"] is None:
            return True  # Keep timer running

        # Percentage
        pct = bat["capacity_pct"]
        self.pct_label.set_markup(f"<span size='72000'>{pct}%</span>")

        # Status
        status = bat["status"] or "Unknown"
        self.status_label.set_label(status)

        # Power draw
        if bat["power_now_uw"] is not None:
            watts = bat["power_now_uw"] / 1_000_000
            self.power_suffix_label.set_label(f"{watts:.1f} W")
        else:
            self.power_suffix_label.set_label("—")

        # Time remaining estimate
        if bat["power_now_uw"] and bat["power_now_uw"] > 0 and bat["energy_now_uwh"]:
            if status == "Discharging":
                hours = bat["energy_now_uwh"] / bat["power_now_uw"]
                h = int(hours)
                m = int((hours - h) * 60)
                self.time_suffix_label.set_label(f"{h}h {m}m")
                self.time_row.set_title("Time Remaining")
            elif status == "Charging" and bat["energy_full_uwh"]:
                remaining = bat["energy_full_uwh"] - bat["energy_now_uwh"]
                hours = remaining / bat["power_now_uw"]
                h = int(hours)
                m = int((hours - h) * 60)
                self.time_suffix_label.set_label(f"{h}h {m}m")
                self.time_row.set_title("Time to Full")
            else:
                self.time_suffix_label.set_label("—")
                self.time_row.set_title("Time Remaining")
        else:
            self.time_suffix_label.set_label("—")

        # Energy
        if bat["energy_now_uwh"] and bat["energy_full_uwh"]:
            now_wh = bat["energy_now_uwh"] / 1_000_000
            full_wh = bat["energy_full_uwh"] / 1_000_000
            self.energy_suffix_label.set_label(f"{now_wh:.1f} / {full_wh:.1f} Wh")

        # Charge thresholds
        if bat["charge_start_threshold"] and bat["charge_end_threshold"]:
            self.threshold_suffix_label.set_label(
                f"{bat['charge_start_threshold']}% – {bat['charge_end_threshold']}%"
            )

        # Health view updates
        if bat["energy_full_uwh"] and bat["energy_full_design_uwh"]:
            health = bat["energy_full_uwh"] / bat["energy_full_design_uwh"] * 100
            self.health_label.set_markup(f"<span size='72000'>{health:.1f}%</span>")

        if bat["energy_full_design_uwh"]:
            design_wh = bat["energy_full_design_uwh"] / 1_000_000
            self.design_cap_suffix.set_label(f"{design_wh:.1f} Wh")

        if bat["energy_full_uwh"]:
            full_wh = bat["energy_full_uwh"] / 1_000_000
            self.full_cap_suffix.set_label(f"{full_wh:.1f} Wh")

        if bat["cycle_count"] is not None:
            self.cycle_suffix.set_label(str(bat["cycle_count"]))

        if bat["voltage_now_uv"] is not None:
            volts = bat["voltage_now_uv"] / 1_000_000
            self.voltage_suffix.set_label(f"{volts:.3f} V")

        # Drain rate calculations (only when on battery)
        self._update_drain_rates(status)

        return True  # Keep the timer running

    def _update_drain_rates(self, status):
        """Calculate and display current and session drain rates."""
        if status != "Discharging":
            self.drain_current_suffix.set_label("— (charging)")
            self.drain_session_suffix.set_label("— (charging)")
            return

        # Current rate: use instantaneous power draw and battery capacity
        # This gives a responsive, real-time reading
        from voltaire.reader import read_battery
        bat = read_battery()
        if bat["power_now_uw"] and bat["energy_full_uwh"] and bat["energy_full_uwh"] > 0:
            power_w = bat["power_now_uw"] / 1_000_000
            energy_full_wh = bat["energy_full_uwh"] / 1_000_000
            current_rate = (power_w / energy_full_wh) * 100
            self.drain_current_suffix.set_label(f"{current_rate:.1f}%/hr")
            self.drain_current_row.set_subtitle("Based on current power draw")
        else:
            self.drain_current_suffix.set_label("—")

        # Session rate: calculate using only awake-on-battery time since last charge
        last_charged = self.conn.execute(
            """SELECT timestamp FROM battery_log
               WHERE (ac_online = 1 OR status = 'Charging')
               ORDER BY id DESC LIMIT 1""",
        ).fetchone()

        if last_charged:
            # Get all on-battery data points since last charge
            session_rows = self.conn.execute(
                """SELECT timestamp, capacity_pct FROM battery_log
                   WHERE timestamp > ? AND ac_online != 1 AND status = 'Discharging'
                   ORDER BY timestamp ASC""",
                (last_charged["timestamp"],),
            ).fetchall()

            if len(session_rows) >= 2:
                # Sum only awake intervals (gaps < 2.5 min between consecutive points)
                awake_seconds = 0
                for i in range(1, len(session_rows)):
                    t1 = datetime.fromisoformat(session_rows[i-1]["timestamp"])
                    t2 = datetime.fromisoformat(session_rows[i]["timestamp"])
                    gap = (t2 - t1).total_seconds()
                    if gap < 150:  # Only count intervals where daemon was awake
                        awake_seconds += gap
                awake_hours = awake_seconds / 3600
                drain = session_rows[0]["capacity_pct"] - session_rows[-1]["capacity_pct"]
                if awake_hours > 0.05 and drain > 0:
                    rate = drain / awake_hours
                    self.drain_session_suffix.set_label(f"{rate:.1f}%/hr")
                else:
                    self.drain_session_suffix.set_label("Calculating...")
            else:
                self.drain_session_suffix.set_label("Calculating...")
        else:
            self.drain_session_suffix.set_label("No data")


class VoltaireApp(Adw.Application):
    """Main application class."""

    def __init__(self):
        super().__init__(application_id="ca.lightinextension.voltaire")

    def do_activate(self):
        win = VoltaireWindow(application=self)
        win.present()


def main():
    app = VoltaireApp()
    app.run(sys.argv)


if __name__ == "__main__":
    main()
