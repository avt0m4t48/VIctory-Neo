from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parent
CLI = HERE / "summarize-frame-log.py"
summarize = runpy.run_path(str(CLI))["summarize"]
ORIGIN = datetime(2026, 12, 2, 23, 59, 50)
PINS = ("e48222a", "a1ffb9d")
MESSAGES = {pin: (HERE.parent / "tests/fixtures/neo-frame-meter" / (pin + ".txt")).read_text().split("Z", 1)[1] for pin in PINS}


def row(seconds, draws=4800, fps=40, pin=PINS[0]):
    stamp = (ORIGIN + timedelta(seconds=seconds)).isoformat(timespec="microseconds")
    message = MESSAGES[pin].replace("40.0 fps", f"{fps:.1f} fps").replace(
        "25.0 ms/frame", f"{1000 / fps:.1f} ms/frame"
    ).replace("4800 draws/frame", f"{draws} draws/frame")
    return stamp + "Z" + message


def standing(pin=PINS[0]):
    # First world is 10 s after the first record. The (80, 170] window
    # crosses midnight and contains 18 readings at 85, 90, ..., 170.
    return [row(0, 20, pin=pin), row(5, 1000, pin=pin), row(10, 1001, pin=pin)] + [
        row(t, fps=t // 5, pin=pin) for t in range(15, 176, 5)
    ]


class SummaryTests(unittest.TestCase):
    def test_emitted_formats_and_original_window(self):
        for pin in PINS:
            with self.subTest(pin=pin):
                actual = summarize(standing(pin))
                self.assertTrue(actual["offline_window_ok"], actual)
                self.assertEqual(actual["first_world_line"], 3)
                self.assertEqual(actual["first_world_utc"], "2026-12-03T00:00:00.000000Z")
                self.assertEqual(actual["first_world_after_first_trace_s"], 10)
                self.assertEqual(actual["used_readings"], 18)
                # FPS 17 through 34 inclusive. A [70,160) bug gives 24.5.
                self.assertEqual(actual["render_path_fps"], {"median": 25.5, "p25_inclusive": 21.25})

    def test_origin_and_anchor_are_distinct_from_sample_filter(self):
        rows = standing()
        rows.insert(0, row(-3).replace("victory_gpu::host:", "another_crate:"))
        rows[3] = row(10, 10000)
        actual = summarize(rows)
        self.assertEqual(actual["first_world_draws_per_frame"], 10000)
        self.assertEqual(actual["first_world_after_first_trace_s"], 13)
        self.assertTrue(actual["offline_window_ok"])

    def test_boundaries_to_microsecond(self):
        rows = standing()
        rows[rows.index(row(85, fps=17))] = row(80.000001)
        rows[rows.index(row(170, fps=34))] = row(170.000001)
        actual = summarize(rows)
        self.assertEqual(actual["used_readings"], 17)
        self.assertTrue(actual["offline_window_ok"])

    def test_draw_filter_and_sufficient_readings(self):
        rows = standing()
        for t, draws in zip(range(85, 111, 5), [999, 1000, 9999, 10000, 0, 5000]):
            rows[t // 5] = row(t, draws)
        actual = summarize(rows)
        self.assertEqual((actual["window_meter_readings"], actual["used_readings"]), (18, 15))
        self.assertEqual(actual["median_draws_per_frame"], 4800)
        self.assertTrue(actual["offline_window_ok"])
        rows[22] = row(110, 999)
        self.assert_rejected(rows, "too_few_world_readings")

    def assert_rejected(self, rows, problem):
        actual = summarize(rows)
        self.assertFalse(actual["offline_window_ok"])
        self.assertIn(problem, actual["problems"])
        self.assertIsNone(actual["render_path_fps"])
        return actual

    def test_end_coverage_independent_of_count(self):
        rows = standing()[:-2]
        rows.append(row(200).replace("victory_gpu::host:", "victory_gpu::other:"))
        self.assertEqual(self.assert_rejected(rows, "window_did_not_close")["used_readings"], 17)
        self.assertTrue(summarize(standing()[:-1])["window_closed_by_meter"])

    def test_missing_start_or_partial_beginning(self):
        self.assert_rejected([], "missing_world_reading")
        self.assert_rejected([row(0, 50), row(5, 1000)], "missing_world_reading")
        self.assert_rejected(standing()[2:], "missing_pre_world_reading")

    def test_torn_record_and_unknown_timestamps(self):
        for corrupt, problem in [
            (row(10)[:-5], "incomplete_meter_record"),
            (row(10).split("dropped")[0] + "\n", "incomplete_or_unknown_meter_record"),
            (row(10).split("Z", 1)[1], "unsupported_meter_timestamp_or_prefix"),
            ("0002" + row(10).split("Z", 1)[1], "unsupported_meter_timestamp_or_prefix"),
            (row(10).replace("12-03T", "13-03T"), "invalid_event_timestamp"),
        ]:
            with self.subTest(problem=problem):
                rows = standing()
                rows[2] = corrupt
                self.assert_rejected(rows, problem)

    def test_irrelevant_rates_and_caption(self):
        rows = standing()
        rows[1:1] = ["unrelated text 99 fps\n", row(1).replace("victory_gpu::host:", "victory_gpu::other:"),
                     row(2).split("40.0 fps")[0] + " | VIctory-NVIDIA 40 fps (frame gen 80 fps) 25.0 ms/frame 4800 draws/frame\n"]
        self.assertEqual(summarize(rows)["render_path_fps"], summarize(standing())["render_path_fps"])

    def test_clock_or_duplicate_record(self):
        for bad in (row(14), row(15)):
            rows = standing()
            rows.insert(4, bad)
            self.assert_rejected(rows, "unordered_or_duplicate_meter")

    def test_draw_median_cell_bounds(self):
        for count in (4399, 4400, 5500, 5501):
            actual = summarize(StringIO("".join(standing()).replace("4800 draws", f"{count} draws")))
            self.assertEqual(actual["offline_window_ok"], 4400 <= count <= 5500)

    def test_cli_json_exit_status_and_encoding(self):
        with TemporaryDirectory(dir=HERE) as temp:
            p = Path(temp) / "input.log"
            for data, status in [(None, 2), (b"\xff", 2), (b"", 1),
                                 ("".join(standing()).replace("\n", "\r\n").encode("utf-8-sig"), 0)]:
                if data is not None:
                    p.write_bytes(data)
                proc = subprocess.run([sys.executable, CLI, p], capture_output=True)
                self.assertEqual(proc.returncode, status, proc.stderr)
                if status < 2:
                    self.assertEqual(json.loads(proc.stdout)["offline_window_ok"], status == 0)
                else:
                    self.assertTrue(proc.stderr)
