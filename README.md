# Voltaire

A lightweight battery hub for Linux. Because you shouldn't need to install a compiler toolchain to see a battery graph.

| Dashboard | History |
|:---------:|:-------:|
| ![Dashboard](screenshots/dashboard.png) | ![History](screenshots/history.png) |
| **Health** | **Processes** |
| ![Health](screenshots/health.png) | ![Processes](screenshots/processes.png) |

## Status

**v1.2.0** — Feature-complete, in daily use since April 2026. See [debian/changelog](debian/changelog) for the bug-fix history.

### Tested on

Developed and used daily on a ThinkPad X13 Gen 6 (Intel Core Ultra) running Debian 13 "Trixie" with GNOME 48 on Wayland — GTK 4.18, Libadwaita 1.7. It should work on any distribution with GTK 4.10+ and Libadwaita 1.4+, but that is expectation, not verification. Voltaire reads `/sys/class/power_supply/` directly, so hardware whose firmware reports odd values there will show odd values here. Multi-battery aggregation is implemented but has only been exercised on single-battery machines.

### Features
- Dashboard with live battery stats, drain rate (current + session average), auto-refreshing every 5s
- History with native Cairo charts, charging/discharging colour coding, suspend gap handling, fixed time windows (24h/48h/7d)
- History anchors to last known value before the window, so the full time range always displays correctly
- Sleep report: how long each sleep on battery lasted, and what it cost in charge and average watts where that can be measured. Shutdowns, crashes and times Voltaire wasn't running are listed too
- Health view with capacity, cycles, voltage, and full capacity trend chart
- Processes view with top CPU consumers and level bars (1h/24h toggle), counting only time on battery unless told otherwise
- Data collection daemon (systemd user service, 60s intervals, AC adapter detection)
- Desktop notifications — low battery (20%), critical (10%), charged alerts, and "plugged in but not charging" warning
- Session drain rate resets automatically on plug/unplug and wake from sleep
- User config file at `~/.config/voltaire/voltaire.conf` — enable/disable notifications, adjust thresholds, set sampling interval
- Preferences window — gear icon in header bar opens an in-app settings UI; applies and restarts daemon automatically
- CSV export — export the raw battery samples (the last 30 days) from the Preferences window
- Auto-prune raw battery & process logs older than 30 days (the daily capacity rollup that feeds the health trend is kept permanently)
- Graceful "no battery" message on desktops
- English and Czech, following the system language
- Dark/light mode support via Adwaita StyleManager
- Custom app icon, GNOME desktop integration
- Launched from GNOME app list, `voltaire.sh`, or `voltaire` command
- History charts draw only on demand, with no background rendering
- History header: legend and latest-data timestamp in a clean single-row layout
- Auto-refreshes history on tab switch and window focus

## Philosophy

- Minimal dependencies — no matplotlib, numpy, scipy, or scientific stack bloat
- Native GNOME look and feel via GTK4 + Libadwaita
- One app, one job: everything about your battery in one place
- Reads directly from `/sys/class/power_supply/` — no abstraction layers

## App Layout

Voltaire is a battery hub with four views:

### Dashboard
- Current battery percentage and charging status
- Power draw in watts
- Estimated time remaining (discharge) or time to full (charging) — smoothed with a moving average so the figure doesn't bounce with momentary load, and corrected if the power sensor disagrees with the battery's energy counter; time to full targets the configured charge end threshold, not 100%
- Charge threshold display
- Session Average drain rate, calculated from the battery's energy readings, with session duration shown in subtitle
- Last Sleep on Battery: how long, charge lost and average draw
- Auto-refreshes every 5 seconds

### History
- Battery level over time (24-hour, 48-hour, weekly views)
- Power draw trends — plotted for on-battery (discharging) periods only, since that's when the battery reading reflects actual system consumption; on AC the sensor reports charge rate or zero, so those stretches are left blank rather than plotted misleadingly
- Charging/discharging segments colour-coded (blue = on battery, green = on AC — charging or held at the threshold, grey = genuinely uncertain). Across a data gap the colour is inferred from how the battery level moved, not from the AC flag alone — capacity can only rise on AC — so a gap is left grey only when the level is inconclusive (e.g. flat across a long gap)
- Suspend gap handling with charging inference across gaps; the gap threshold scales with the configured sampling interval
- Gap periods shown as dashed lines with faint fill — inferred, not measured
- Sleep and Shutdowns: what each interruption in the window was. Sleeps on a charger aren't listed. A sleep's cost is measured between the last reading before it and the first one after, so it includes a minute or two awake; if that is too large a share, or the readings disagree, it reads "cost unknown". Wattage is given only from 30 minutes up. Recorded from version 1.2.0 on
- Anchor point at window boundary extrapolated from last known reading
- Native Cairo rendering — zero idle CPU, no background compositor

### Health
- Design capacity vs. current full capacity (health percentage)
- Cycle count
- Current voltage
- Full capacity trend chart — daily average plotted over the battery's full recorded life (drawn from a permanent daily rollup, so it is not capped by the 30-day raw-data prune); the y-axis is anchored to the design-capacity-to-80% band with a dashed line at the conventional 80% end-of-life threshold, so small day-to-day variation isn't stretched into a false cliff; shows a "collecting data" message until 7 days of readings have accumulated

### Processes
- Top battery consumers ranked by CPU time used within the selected window
- Configurable time window (last hour, last 24 hours)
- "Only count time on battery" (on by default) leaves out work done while plugged in, including the interval in which the charger was connected or removed
- Per-process CPU time — a practical proxy for battery impact
- Relative level bars for visual comparison

## Configuration

Settings can be changed via the in-app preferences window (gear icon in the header bar), which saves and restarts the daemon automatically. Power users can also edit the config file directly at `~/.config/voltaire/voltaire.conf`:

```ini
[daemon]
# interval_seconds = 60

[notifications]
# enabled = true
# low_battery_pct = 20
# critical_battery_pct = 10
```

If editing manually, restart the daemon to apply: `systemctl --user restart voltaire-daemon.service`

## Architecture

### Data Collection Daemon
- Lightweight Python systemd user service
- Logs battery stats and the top 20 processes (by per-interval CPU delta) to SQLite every 60 seconds
- Reads from `/sys/class/power_supply/` and `/proc/`
- Multi-battery systems aggregated into one logical battery (summed energies, energy-weighted capacity); detection re-scans `/sys` on every read, so hotplugged batteries and adapters are picked up live
- Database at `~/.local/share/voltaire/voltaire.db` (XDG-compliant); destructive schema upgrades snapshot the database to `voltaire.db.bak` first
- Timestamps stored in UTC (DST-proof); displayed in local time
- WAL mode for concurrent read/write
- Process CPU deltas tracked per process incarnation (PID + start time), immune to PID recycling

### UI: GTK4 + Libadwaita (Native)
- Native GNOME shell throughout: headerbar with ViewSwitcher, Adw.PreferencesGroup rows
- History charts drawn with Cairo via Gtk.DrawingArea — no embedded browser, no idle CPU cost
- Dark/light mode via Adw.StyleManager

## Tech Stack

| Component | Technology |
|-----------|------------|
| Language | Python 3 |
| UI Framework | GTK4 + Libadwaita |
| Charts | Cairo (via Gtk.DrawingArea) |
| Database | SQLite (WAL mode) |
| Service | systemd user unit |
| Process Data | `/proc/` (per-process CPU time) |

## Dependencies

- `python3`, `python3-gi`, `python3-gi-cairo`, `gir1.2-gtk-4.0`, `gir1.2-adw-1` (GTK4/Libadwaita)
- `libnotify-bin` (desktop notifications, via `notify-send`)
- `sqlite3` (Python stdlib)

## Installation

### From .deb package (recommended)

Download the latest `.deb` from the [Releases page](https://github.com/rsembera/voltaire/releases), then:

```bash
sudo dpkg -i voltaire_*_all.deb
sudo apt-get install -f   # install any missing dependencies
systemctl --user enable --now voltaire-daemon.service
```

### From source

```bash
git clone https://github.com/rsembera/voltaire.git
cd voltaire

bash install.sh   # daemon, launcher, icons, translations
```

Run it from the checkout and keep the folder: Voltaire runs from there. Translations need `gettext` installed; without it the app is in English.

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

On batteries that report charge (µAh) rather than energy (µWh), Voltaire falls back to `charge_now` / `charge_full` / `charge_full_design` and `current_now`, converting to energy using `voltage_min_design` (or the instantaneous voltage if unavailable).

On systems with more than one battery, all packs are read and aggregated: energies and power draw are summed, capacity is energy-weighted, and the combined status reflects whichever pack is active (charging or discharging).

## Known Limitations

### AC state reporting on Intel Core Ultra laptops

On some recent Intel Core Ultra (Lunar Lake / Meteor Lake) laptops — including the ThinkPad X13 Gen 6 that Voltaire is developed on — the kernel can occasionally report `ac_online=0` and `status=Discharging` while the laptop is physically plugged in and actually charging. This typically happens during or after an `s2idle` suspend cycle, and is traceable to USB-C Power Delivery negotiation bugs in the platform firmware or kernel USB-C stack. Look for `typec port1-partner: PM: parent port1 should not be sleeping` in `dmesg` / `journalctl` — that's the signature.

Voltaire can only record what the kernel reports, but it doesn't take the `ac_online` flag at face value across a gap. Because a battery can only gain charge on AC — and a charger won't let a plugged pack fall below its start threshold — the History chart infers a gap's AC state from how the capacity *actually moved*, which overrides a stale or wrong `ac_online` reading at the gap boundary (exactly the failure described above). A gap is rendered in **grey** only when the capacity movement is genuinely inconclusive — for example, flat across a long gap such as a crash — making it visually obvious when the data can't support a confident interpretation. The thresholds used are the battery's own recorded charge limits, so this works whether or not charge thresholds are set.

If you still see a grey segment despite definitely being plugged in, it means the battery level didn't move enough across that gap to settle the question either way — for instance, sitting at a mid-band charge during a long crash — rather than Voltaire having mis-read anything. A plugged-in stretch where the battery actually charged, or held at its ceiling, will read green even if the kernel briefly reported `ac_online=0`.

### Sleep on battery

Voltaire samples the battery before and after a sleep, not during it. If a charger was connected for part of the night and removed again before waking, the sleep still looks like one spent entirely on battery, and its cost will read too low. Several short sleeps between two samples are reported as one.

An interruption is called "Shut down or logged out" when Voltaire was stopped in good order and the computer was restarted before it ran again. It can't tell when in between the computer was switched off.

## Translations

Voltaire follows the system language. The Czech translation, and the work that made translation possible, were contributed by Miroslav Fotyi (Dejmon). To add a language, copy `po/voltaire.pot` to `po/<language>.po`, translate it, and open a pull request.

## Contributing

Bug reports are welcome, especially from hardware other than the one it was built on — please include your laptop model, distribution, and the output of `cat /sys/class/power_supply/BAT*/uevent`. Feature requests are read but the app is deliberately small, so most will be declined. Pull requests for bug fixes are welcome; please open an issue first for anything larger.

## Why "Voltaire"?

Volt + battery monitoring. Also, the philosopher was known for sharp wit and cutting through nonsense — much like this app cuts through dependency bloat.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE) for the full text.

---

*A Richard Sembera project, built with Claude.*
