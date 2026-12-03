import csv
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path

from storage import Storage


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "samples.sqlite3"
        self.catalog = {
            "Bat.GetStatus.soc": {
                "label": "Заряд", "unit": "%", "group": "Батарея", "kind": "number",
            },
            "Bat.GetStatus.bat_power": {
                "label": "Мощность", "unit": "Вт", "group": "Батарея", "kind": "number",
            },
        }
        self.storage = Storage(self.path, self.catalog, ["Bat.GetStatus"])

    def test_persists_values_and_retains_last_success_on_failed_poll(self):
        self.storage.record("Bat.GetStatus", 10, {"soc": "85", "flags": {"can_charge": False}}, None)
        self.storage.record("Bat.GetStatus", 15, None, "timeout")
        restarted = Storage(self.path, self.catalog, ["Bat.GetStatus"])
        latest = restarted.latest()
        self.assertEqual(latest["metrics"]["Bat.GetStatus.soc"]["value"], 85)
        self.assertEqual(latest["metrics"]["Bat.GetStatus.soc"]["timestamp"], 10)
        self.assertIs(latest["metrics"]["Bat.GetStatus.flags.can_charge"]["value"], False)
        self.assertIsNone(latest["metrics"]["Bat.GetStatus.bat_power"]["value"])
        self.assertEqual(latest["methods"]["Bat.GetStatus"]["state"], "error")
        self.assertEqual(latest["methods"]["Bat.GetStatus"]["timestamp"], 15)

    def test_history_preserves_null_boolean_and_text(self):
        self.storage.record("Bat.GetStatus", 10, {"soc": 85, "allowed": False, "mode": "Manual"}, None)
        self.storage.record("Bat.GetStatus", 20, {"soc": 84, "allowed": True, "mode": "Auto"}, None)
        self.storage.record("Bat.GetStatus", 30, None, "timeout")
        self.storage.record("Bat.GetStatus", 40, {"soc": None, "mode": "Auto"}, None)
        keys = ["Bat.GetStatus.soc", "Bat.GetStatus.allowed", "Bat.GetStatus.mode"]
        self.assertEqual(self.storage.history(keys, 0, 50, 20), {
            keys[0]: [[10, 85], [20, 84], [30, None], [40, None]],
            keys[1]: [[10, False], [20, True], [30, None], [40, None]],
            keys[2]: [[10, "Manual"], [20, "Auto"], [30, None], [40, "Auto"]],
        })

    def test_downsampling_keeps_latest_value_per_bucket(self):
        for timestamp, value in [(0, 90), (10, 89), (51, 88), (100, 87), (90, 88)]:
            self.storage.record("Bat.GetStatus", timestamp, {"soc": value}, None)
        self.assertEqual(self.storage.history(["Bat.GetStatus.soc"], 0, 100, 2), {
            "Bat.GetStatus.soc": [[10, 89], [100, 87]],
        })

    def test_chart_keeps_extrema_and_failed_sample_after_downsampling(self):
        key = "Bat.GetStatus.bat_power"
        for ts, value in ((0, 100), (10, 900), (15, None), (20, 40), (25, None), (30, 100)):
            self.storage.record("Bat.GetStatus", ts, {"bat_power": value} if value is not None else None,
                                "timeout" if value is None else None)
        data = self.storage.history_chart([key], 0, 120, 2)
        self.assertEqual(data["series"][key], [[0, 100], [10, 900], [15, None], [20, 40], [30, 100]])
        self.assertEqual(data["buckets"][key], [
            {"start": 0, "end": 60, "valid": 4, "missed": 2, "min": 40, "max": 900},
        ])
        self.assertEqual(data["gaps"][key], [[15, 15], [25, 25]])

    def test_chart_preserves_valid_run_in_bucket_between_separate_outages(self):
        key = "Bat.GetStatus.bat_power"
        for ts, value in ((100, 1000), (110, None), (120, 400), (130, 500),
                          (140, None), (150, None), (160, 0)):
            self.storage.record("Bat.GetStatus", ts, {"bat_power": value} if value is not None else None,
                                "timeout" if value is None else None)
        data = self.storage.history_chart([key], 0, 360, 1)
        self.assertIn([120, 400], data["series"][key])
        self.assertIn([130, 500], data["series"][key])
        self.assertEqual(data["gaps"][key], [[110, 110], [140, 150]])

    def test_chart_recognizes_traced_restart_but_allows_measured_retry(self):
        key = "Bat.GetStatus.soc"
        for ts, trace in ((0, ("run1", 0, 0, False)), (24, ("run1", 1, 8, True)),
                          (34, ("run2", 0, 0, False)), (44, ("run2", 1, 0, False))):
            self.storage.record("Bat.GetStatus", ts, {"soc": 90}, None, interval=10, poll_trace=trace)
        data = self.storage.history_chart([key], 0, 60, 2)
        self.assertEqual(data["gaps"][key], [[24, 34]])

    def test_chart_counts_a_known_skipped_cycle_without_an_error_row(self):
        key = "Bat.GetStatus.soc"
        for timestamp, cycle in ((0, 0), (20, 2)):
            self.storage.record("Bat.GetStatus", timestamp, {"soc": 90}, None, interval=10,
                                poll_trace=("same-run", cycle, 0))
        data = self.storage.history_chart([key], 0, 100, 2)
        self.assertEqual(data["buckets"][key][0]["missed"], 1)
        self.assertEqual(data["gaps"][key], [[0, 20]])

    def test_large_calendar_samples_edges_but_leaves_every_poll_available_in_csv(self):
        key = "Bat.GetStatus.soc"
        self.storage.max_calendar_rows_per_method = 3
        day = 86400
        for i, timestamp in enumerate((0, 1, 2, day, 2 * day, 3 * day, 4 * day - 1, 4 * day)):
            self.storage.record("Bat.GetStatus", timestamp, {"soc": i}, None, interval=10,
                                poll_trace=("run", i, 0))
        data = self.storage.history_chart([key], 0, 4 * day, 2, calendar=True)
        self.assertEqual(data["sampled"], [key])
        self.assertEqual(data["series"][key], [[0, 0], [day, 3], [2 * day, 4], [4 * day - 1, 6]])
        # A gap between the last poll of one bucket and first of the next is real.
        self.assertEqual(data["gaps"][key], [[day, 2 * day]])
        _, rows = self.storage.history_csv([key], 0, 4 * day - 1)
        self.assertEqual(len(b"".join(rows).splitlines()), 7)
        detail = self.storage.history_chart([key], 0, day, 20, calendar=True)
        self.assertEqual(detail["sampled"], [])
        self.assertEqual(detail["buckets"][key][0]["valid"], 3)
        self.assertEqual(detail["series"][key], [[0, 0], [2, 2]])

    def test_raw_csv_stream_includes_every_row_and_escapes_formulas(self):
        mode = "Bat.GetStatus.mode"
        soc = "Bat.GetStatus.soc"
        for ts, values in ((10, {"mode": " =1+1", "soc": 80}), (20, None), (60, {"mode": "Auto, steady"})):
            self.storage.record("Bat.GetStatus", ts, values, "timeout" if values is None else None)
        header, chunks = self.storage.history_csv([mode, soc], 10, 59)
        with self.assertRaises(KeyError):
            self.storage.history_csv(["missing"], 10, 59)
        rows = list(csv.DictReader(io.StringIO((header + b"".join(chunks)).decode("utf-8-sig"))))
        self.assertEqual([(row["metric"], row["value"], row["status"], row["error"]) for row in rows], [
            (mode, "' =1+1", "ok", ""),
            (soc, "80", "ok", ""),
            (mode, "", "failed", "timeout"),
            (soc, "", "failed", "timeout"),
        ])

    def test_persists_setting_and_keeps_cadence_per_sample(self):
        self.storage.record("Bat.GetStatus", 10, {"soc": 90}, None)
        self.storage.set_poll_interval(1.0)
        self.storage.record("Bat.GetStatus", 11, {"soc": 89}, None, interval=1.0,
                            poll_trace=("new-run", 1, 2.75))
        restarted = Storage(self.path, self.catalog, ["Bat.GetStatus"])
        self.assertEqual(restarted.get_poll_interval(300), 1)
        self.assertEqual(list(restarted.readings("Bat.GetStatus", 0, 15)), [
            (10, {"soc": 90}, None, None), (11, {"soc": 89}, 1, ("new-run", 1, 2.75)),
        ])

    def test_opens_preexisting_database_without_losing_samples(self):
        path = self.path.with_name("legacy.sqlite3")
        db = sqlite3.connect(path)
        with db:
            db.execute("CREATE TABLE samples (id INTEGER PRIMARY KEY, method TEXT, timestamp REAL, payload TEXT, error TEXT)")
            db.execute("INSERT INTO samples VALUES (1, 'Bat.GetStatus', 10, ?, NULL)",
                       ('{"Bat.GetStatus.soc": 85}',))
        db.close()
        upgraded = Storage(path, self.catalog, ["Bat.GetStatus"])
        self.assertEqual(list(upgraded.readings("Bat.GetStatus", 0, 15)), [(10, {"soc": 85}, None, None)])
