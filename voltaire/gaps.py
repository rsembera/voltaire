"""What happened while Voltaire wasn't recording.

The daemon calls classify() when it takes a sample, to label the stretch
since the previous one. The app calls sleep_cost() to decide what may
honestly be said about a sleep.
"""

import time

# Shorter sleeps than this aren't worth a record.
MIN_SLEEP_SECONDS = 60
# Below this, the awake minutes at either end distort the average draw.
MIN_WATTS_SECONDS = 30 * 60
# More awake time than this inside the gap and its cost isn't the sleep's.
MAX_AWAKE_SECONDS = 5 * 60


def gap_threshold_for(interval):
    """Seconds between samples beyond which a stretch counts as a gap.

    2.5x the sampling interval tolerates one missed sample plus scheduling
    jitter without flagging a gap, with a 150s floor for short intervals.
    """
    return max(150.0, interval * 2.5)


def boot_id():
    """Identifier the kernel makes afresh at every boot."""
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def boot_clock():
    """Seconds since boot, asleep or awake. Unaffected by clock changes."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def suspend_offset():
    """Total seconds spent suspended since boot.

    CLOCK_BOOTTIME counts time asleep and CLOCK_MONOTONIC doesn't, so the
    difference between them grows only during suspend.
    """
    return (time.clock_gettime(time.CLOCK_BOOTTIME)
            - time.clock_gettime(time.CLOCK_MONOTONIC))


def classify(prev_boot, prev_offset, clean_stop, boot, offset, gap_seconds,
             threshold):
    """Label the stretch between two samples: (kind, slept_seconds) or None.

    'sleep'       suspended for at least MIN_SLEEP_SECONDS
    'shutdown'    a new boot, and the daemon had been stopped in good order
    'unexpected'  a new boot, and it hadn't: crash or power loss
    'stopped'     same boot, awake, but nothing was recorded
    """
    if boot != prev_boot:
        return ("shutdown" if clean_stop else "unexpected"), None
    slept = offset - prev_offset
    if slept >= MIN_SLEEP_SECONDS:
        return "sleep", slept
    if gap_seconds > threshold:
        return "stopped", None
    return None


def sleep_cost(gap):
    """Charge used by a sleep: {'pct', 'watts'}, or None if it can't be said.

    Only a sleep that began and ended on battery and lost energy qualifies.
    That can't rule out a charger connected for part of the night and removed
    before waking. 'watts' is None for sleeps too short to average.
    """
    if gap["kind"] != "sleep":
        return None
    if gap["ac_start"] == 1 or gap["ac_end"] == 1:
        return None
    if gap["status_start"] != "Discharging" or gap["status_end"] != "Discharging":
        return None
    if gap["energy_start_uwh"] is None or gap["energy_end_uwh"] is None:
        return None
    lost_wh = (gap["energy_start_uwh"] - gap["energy_end_uwh"]) / 1_000_000
    if lost_wh <= 0:
        return None
    slept, total = gap["slept_seconds"], gap["gap_seconds"]
    if total - slept > MAX_AWAKE_SECONDS:
        return None
    watts = lost_wh / (total / 3600) if slept >= MIN_WATTS_SECONDS else None
    return {"pct": max(0, gap["capacity_start"] - gap["capacity_end"]),
            "watts": watts}
