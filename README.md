# Voltaire

A lightweight battery hub for Linux. Because you shouldn't need to install a compiler toolchain to see a battery graph.

## Status

**v0.1.0** — Core features complete, in daily use on Apollo (ThinkPad X13 Gen 6).

### What's Done
- Dashboard with live battery stats, drain rate (current + session average), auto-refreshing every 5s
- History with Chart.js graphs, charging/discharging colour coding, suspend gap handling, fixed time windows (24h/48h/7d)
- Health view with capacity, cycles, voltage
- Processes view with top CPU consumers and level bars (1h/24h toggle)
- Data collection daemon (systemd user service, 60s intervals, AC adapter detection)
- Live dark/light mode switching for Chart.js graphs
- Custom app icon, GNOME desktop integration
- Launched from GNOME app list or `voltaire.sh`

## Philosophy

- Minimal dependencies — no matplotlib, numpy, scipy, or scientific stack bloat
- Native GNOME look and feel via GTK4 + Libadwaita
- One app, one job: everything about your battery in one place
- Reads directly from `/sys/class/power_supply/BAT0/` — no abstraction layers

## App Layout

Voltaire is a battery hub with four views:

### Dashboard
- Current battery percentage and charging status
- Power draw in watts
- Estimated time remaining (discharge) or time to full (charging)
- Charge threshold display
- Auto-refreshes every 5 seconds

### History
- Battery level over time (24-hour, 48-hour, weekly views)
- Power draw trends
- Charging/discharging segments colour-coded (blue = on battery, green = charging)
- Smooth Chart.js graphs with tooltips
- Bundled Chart.js — no CDN dependency

### Health
- Design capacity vs. current full capacity (health percentage)
- Cycle count
- Current voltage
- Battery degradation tracking (as data accumulates over time)

### Processes
- Top battery consumers ranked by cumulative CPU time
- Configurable time window (last hour, last 24 hours)
- Per-process CPU percentage — a practical proxy for battery impact
- Relative level bars for visual comparison

## Architecture

### Data Collection Daemon
- Lightweight Python systemd user service
- Logs battery stats and top 20 processes to SQLite every 60 seconds
- Reads from `/sys/class/power_supply/BAT0/` and `/proc/`
- Database at `~/.local/share/voltaire/voltaire.db` (XDG-compliant)
- WAL mode for concurrent read/write

### UI: GTK4 + Libadwaita (Hybrid)
- Native GNOME shell: headerbar with ViewSwitcher, Adw.PreferencesGroup rows
- Embedded WebKitWebView panel for Chart.js history graphs
- Native GTK widgets for dashboard stats, health info, process list
- Best of both worlds: native chrome, beautiful charts

## Tech Stack

| Component | Technology |
|-----------|------------|
| Language | Python 3 |
| UI Framework | GTK4 + Libadwaita |
| Charts | Chart.js 4.4 (bundled, in WebKitWebView) |
| Database | SQLite (WAL mode) |
| Service | systemd user unit |
| Process Data | `/proc/` (per-process CPU time) |

## Dependencies

- `python3`, `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1` (GTK4/Libadwaita)
- `gir1.2-webkit-6.0` (WebKitGTK for Chart.js graphs)
- `sqlite3` (Python stdlib)

## Installation

```bash
# Clone
git clone https://github.com/rsembera/voltaire.git
cd voltaire

# Install the daemon
cp voltaire-daemon.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now voltaire-daemon.service

# Install desktop entry (optional)
cp voltaire.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications/

# Run
python3 -m voltaire.app
```

## Data Sources

```bash
/sys/class/power_supply/BAT0/capacity              # Battery percentage
/sys/class/power_supply/BAT0/status                 # Charging, Discharging, Full
/sys/class/power_supply/BAT0/energy_now             # Current energy (µWh)
/sys/class/power_supply/BAT0/energy_full            # Current full capacity (µWh)
/sys/class/power_supply/BAT0/energy_full_design     # Design capacity (µWh)
/sys/class/power_supply/BAT0/power_now              # Power draw (µW)
/sys/class/power_supply/BAT0/voltage_now            # Voltage (µV)
/sys/class/power_supply/BAT0/cycle_count            # Charge cycles
/sys/class/power_supply/BAT0/charge_control_start_threshold  # Charge start threshold
/sys/class/power_supply/BAT0/charge_control_end_threshold    # Charge end threshold
```

## Roadmap

### v1.0 — Essential

- **Data retention policy** — auto-prune entries older than 30 days
- **No-battery graceful handling** — friendly message on desktops without `/sys/class/power_supply/BAT0`
- **Dashboard scrolling** — scroll support for smaller windows
- **CLI entry point** — clean `voltaire` command via alias or console_scripts

### v1.1 — Nice to Have

- **Notifications** — low battery warnings, fully charged alerts
- **CSV export** — export history data for external analysis
- **Configurable sampling interval** — user-adjustable daemon frequency

### Future

- **Packaging** — `.deb` package, possibly Flatpak
- **Long-term health tracking** — graph battery capacity degradation over weeks/months
- **System tray indicator** — once GNOME/Wayland properly supports it

## Why "Voltaire"?

Volt + battery monitoring. Also, the philosopher was known for sharp wit and cutting through nonsense — much like this app cuts through dependency bloat.

---

*A Richard Sembera project, built with Claude.*
