"""Voltaire GTK4 application — main entry point."""

import sys
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk, Adw, GLib
from voltaire.reader import read_battery
from voltaire.database import get_connection, init_db


class VoltaireWindow(Adw.ApplicationWindow):
    """Main application window."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_title("Voltaire")
        self.set_default_size(480, 600)

        self.conn = get_connection()
        init_db(self.conn)

        # Main layout
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(self.box)

        # Headerbar
        header = Adw.HeaderBar()
        self.box.append(header)

        # View switcher in headerbar
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        self.box.append(self.stack)

        # Build views
        self._build_dashboard()
        self._build_health()

        # Start live updates
        self._update_dashboard()
        GLib.timeout_add_seconds(5, self._update_dashboard)

    def _build_dashboard(self):
        """Build the Dashboard view with live battery stats."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "dashboard", "Dashboard")
        self.stack.get_page(page).set_icon_name("battery-good-symbolic")

        # Clamp for comfortable width
        clamp = Adw.Clamp()
        clamp.set_maximum_size(500)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(12)
        clamp.set_margin_end(12)
        page.append(clamp)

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
        self.time_row.set_icon_name("hourglass-symbolic")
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

    def _build_health(self):
        """Build the Health view with battery health stats."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.stack.add_titled(page, "health", "Health")
        self.stack.get_page(page).set_icon_name("heart-filled-symbolic")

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

        return True  # Keep the timer running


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
