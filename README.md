# Voltaire

A lightweight battery hub for Linux. Because you shouldn't need to install a compiler toolchain to see a battery graph.

## Status

**Not yet started** — project spec only.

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
- At-a-glance summary — the view you check most often

### History
- Battery level over time (24-hour, 48-hour, weekly views)
- Charge/discharge rate trends
- Smooth, animated Chart.js graphs in an embedded WebKit panel

### Health
- Design capacity vs. current full capacity (health percentage)
- Cycle count
- Current voltage
- Battery degradation over time (as data accumulates)

### Processes
- Top battery consumers ranked by cumulative CPU time
- Configurable time window (last hour, last 24 hours)
- Per-process CPU percentage — a practical proxy for battery impact
- Not iOS-level watt attribution, but genuinely useful

## Architecture

### Data Collection Daemon
- Lightweight Python systemd user service
- Logs battery stats to SQLite every few minutes
- Snapshots per-process CPU time at each interval
- Reads from `/sys/class/power_supply/BAT0/`

### UI: GTK4 + Libadwaita (Hybrid)
- Native GNOME shell: headerbar, sidebar/tab navigation, system theme support
- Embedded WebKitWebView panels for Chart.js graphs (animated, tooltips, gradient fills)
- Native GTK widgets for dashboard stats, health info, process list
- Best of both worlds: native chrome, beautiful charts

### Why Hybrid?
PyWebView wraps the entire UI in a browser engine. Going full GTK means native widgets but losing Chart.js's polished graphs. The hybrid approach uses GTK4/Libadwaita for the app shell and native widgets, with a small WebKit view only where Chart.js shines — the history graphs. No unnecessary browser engine overhead for text and labels.

## Tech Stack

| Component | Technology |
|-----------|------------|
| Language | Python 3 |
| UI Framework | GTK4 + Libadwaita |
| Charts | Chart.js (in embedded WebKitWebView) |
| Database | SQLite |
| Service | systemd user unit |
| Process Data | `/proc/` (per-process CPU time) |

## Data Sources

```bash
# Battery percentage
/sys/class/power_supply/BAT0/capacity

# Status (Charging, Discharging, Full, Not charging)
/sys/class/power_supply/BAT0/status

# Current energy (µWh)
/sys/class/power_supply/BAT0/energy_now

# Design capacity (µWh)
/sys/class/power_supply/BAT0/energy_full_design

# Current full capacity (µWh) — shows degradation
/sys/class/power_supply/BAT0/energy_full

# Power draw (µW)
/sys/class/power_supply/BAT0/power_now

# Voltage (µV)
/sys/class/power_supply/BAT0/voltage_now

# Cycle count (if available)
/sys/class/power_supply/BAT0/cycle_count
```

## Why "Voltaire"?

Volt + battery monitoring. Also, the philosopher was known for sharp wit and cutting through nonsense — much like this app cuts through dependency bloat.

---

*A Richard Sembera project, built with Claude.*
