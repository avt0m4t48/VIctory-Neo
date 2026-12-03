"""Summarize render-path FPS in one Neo standing-run file log as JSON."""

import argparse
from datetime import datetime
import json
import re
from statistics import median, quantiles

# File layer of tracing-subscriber 0.3.23, with the module target enabled.
EVENT = re.compile(
    r"^(?P<utc>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z)"
    r" +(?P<level>TRACE|DEBUG|INFO|WARN|ERROR) (?P<target>\w+(?:::\w+)*): "
)
HOST = "victory_gpu::host"
METER_START = re.compile(r"[0-9.]+ fps,")
UNTIMED_METER = re.compile(r"^(?:\S+ +)?INFO victory_gpu::host: [0-9.]+ fps,")
READING = re.compile(
    r"(?P<fps>[0-9]{1,20}\.[0-9]) fps, [0-9]+\.[0-9] ms/frame "
    r"\([0-9]+\.[0-9] preparing: copies [^()]*\), (?P<draws>[0-9]{1,20}) draws/frame, dropped "
)
# Both pins finish with this array. A torn last record can still contain "fps".
END = re.compile(r", UAV \[[0-9]+, [0-9]+, [0-9]+, [0-9]+\]\n$")


def utc_string(stamp):
    return stamp.isoformat(timespec="microseconds") + "Z" if stamp else None


def summarize(lines):
    origin = world = last_meter = last_event = None
    world_line = world_draws = None
    pre_world = False
    in_window = 0
    fps = []
    draws = []
    errors = {}
    for number, line in enumerate(lines, 1):
        event = EVENT.match(line)
        if not event:
            if UNTIMED_METER.match(line.lstrip()):
                errors.setdefault("unsupported_meter_timestamp_or_prefix", number)
            continue
        is_meter = (
            event["target"] == HOST
            and event["level"] == "INFO"
            and METER_START.match(line, event.end())
        )
        try:
            stamp = datetime.fromisoformat(event["utc"][:-1])
        except ValueError:
            errors.setdefault("invalid_event_timestamp", number)
            continue
        if not line.endswith("\n"):
            if is_meter:
                errors.setdefault("incomplete_meter_record", number)
            continue
        if origin is None:
            origin = stamp
        last_event = max(stamp, last_event or stamp)
        if not is_meter:
            continue
        match = READING.match(line, event.end())
        if not match or not END.search(line):
            errors.setdefault("incomplete_or_unknown_meter_record", number)
            continue
        if stamp < origin or (last_meter and stamp <= last_meter):
            errors.setdefault("unordered_or_duplicate_meter", number)
        last_meter = stamp
        count = int(match["draws"])
        if world is None:
            if count <= 1000:
                pre_world = True
                continue
            world, world_line, world_draws = stamp, number, count
        elapsed = (stamp - world).total_seconds()
        if 70 < elapsed <= 160:
            in_window += 1
            if 1000 <= count <= 9999:
                fps.append(float(match["fps"]))
                draws.append(count)

    closed = world is not None and (last_meter - world).total_seconds() >= 160
    typical = median(draws) if draws else None
    problems = list(errors)
    if world is None:
        problems.append("missing_world_reading")
    elif not pre_world:
        problems.append("missing_pre_world_reading")
    if not closed:
        problems.append("window_did_not_close")
    if len(fps) < 15:
        problems.append("too_few_world_readings")
    if typical is not None and not 4400 <= typical <= 5500:
        problems.append("median_draws_outside_cell_range")
    return {
        "method": "neo-standing-render-path-v1",
        "first_trace_utc": utc_string(origin),
        "first_world_utc": utc_string(world),
        "first_world_line": world_line,
        "first_world_draws_per_frame": world_draws,
        "first_world_after_first_trace_s": (world - origin).total_seconds() if world else None,
        "pre_world_reading_seen": pre_world,
        "window_s_after_first_world": {"exclusive_start": 70, "inclusive_end": 160},
        "last_trace_utc": utc_string(last_event),
        "last_meter_utc": utc_string(last_meter),
        "window_closed_by_meter": closed,
        "inclusive_draws_filter": [1000, 9999],
        "window_meter_readings": in_window,
        "used_readings": len(fps),
        "minimum_readings": 15,
        "expected_readings": 18,
        "median_draws_per_frame": typical,
        "offline_window_ok": not problems,
        "problems": problems,
        "first_error_lines": errors,
        "render_path_fps": None if problems else {
            "median": round(median(fps), 3),
            "p25_inclusive": round(quantiles(fps, n=4, method="inclusive")[0], 3),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", help="single-run plain UTF-8 Neo file log")
    args = parser.parse_args()
    try:
        with open(args.log, encoding="utf-8-sig") as lines:
            result = summarize(lines)
    except (OSError, UnicodeError) as exc:
        parser.exit(2, f"Could not read log: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result["offline_window_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
