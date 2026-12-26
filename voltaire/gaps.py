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
# More awake time than this around the sleep and its cost isn't the sleep's.
MAX_AWAKE_SECONDS = 5 * 60 + 30  # the longest interval, plus some slack
MAX_AWAKE_SHARE = 0.10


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


def clocks():
    """(seconds since boot, seconds of them spent suspended).

    CLOCK_BOOTTIME counts time asleep and CLOCK_MONOTONIC doesn't, so the
    difference between them is the time suspended. Neither is affected by
    clock changes. Read again if a suspend fell between the two readings.
    """
    for _attempt in range(5):
        boot = time.clock_gettime(time.CLOCK_BOOTTIME)
        monotonic = time.clock_gettime(time.CLOCK_MONOTONIC)
        if time.clock_gettime(time.CLOCK_BOOTTIME) - boot < 0.05:
            break
    return boot, boot - monotonic


def classify(prev_boot, prev_offset, clean_stop, boot, offset, gap_seconds,
             threshold):
    """Label the stretch between two samples: (kind, slept_seconds) or None.

    'sleep'       suspended for at least MIN_SLEEP_SECONDS
    'shutdown'    a new boot, and the daemon had been stopped in good order
                  (at logout or shutdown: it can't tell which)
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


def comparable(full_before, full_after):
    """True if two energy readings are on the same footing.

    A different full capacity means a battery was added, removed or
    unreadable; a missing one means there is no energy reading to compare.
    """
    if full_before is None or full_after is None:
        return full_before is full_after
    return abs(full_after - full_before) <= 0.05 * full_before


def slept_on_battery(gap):
    """True for a sleep that, as far as the record shows, used no charger."""
    if gap["kind"] != "sleep":
        return False
    if gap["ac_start"] == 1 or gap["ac_end"] == 1:
        return False
    if gap["status_start"] != "Discharging" or gap["status_end"] != "Discharging":
        return False
    # The level can only rise on a charger.
    for before, after in (("capacity_start", "capacity_end"),
                          ("energy_start_uwh", "energy_end_uwh")):
        if (gap[before] is not None and gap[after] is not None
                and gap[after] > gap[before]):
            return False
    return True


def sleep_cost(gap):
    """Charge used by a sleep: {'pct', 'watts'}, or None if it can't be said.

    That it was on battery is judged from either end. That can't rule out a
    charger connected for part of the night and removed before waking.
    'watts' is None for sleeps too short to average.
    """
    if not slept_on_battery(gap):
        return None
    readings = [gap[k] for k in ("energy_start_uwh", "energy_end_uwh",
                                 "energy_full_start_uwh", "energy_full_end_uwh")]
    if not all(readings):
        return None
    start, end, full_start, full_end = readings
    if not comparable(full_start, full_end) or end >= start:
        return None
    lost = start - end
    pct = lost / full_end * 100
    # The energy figures and the percentages should tell the same story. If
    # not, the energy is probably worked out from a voltage that has moved.
    if abs(pct - (gap["capacity_start"] - gap["capacity_end"])) > 2:
        return None
    slept, total = gap["slept_seconds"], gap["gap_seconds"]
    awake = total - slept
    if awake < -2 or awake > min(MAX_AWAKE_SECONDS, MAX_AWAKE_SHARE * slept):
        return None
    watts = (lost / 1_000_000 / (total / 3600)
             if slept >= MIN_WATTS_SECONDS else None)
    return {"pct": pct, "watts": watts}
