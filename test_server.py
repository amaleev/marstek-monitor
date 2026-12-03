import csv
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from server import MonitorHTTPServer, discharge_options, history_options, history_range, polling_interval, power_quality
from storage import Storage


class HistoryOptionsTest(unittest.TestCase):
    def test_raw_export_can_use_the_displayed_history_boundary(self):
        self.assertEqual(history_range("hours=1&metric=ES.GetStatus.offgrid_power&end=4000", 5000),
                         (400, 4000, 600, ["ES.GetStatus.offgrid_power"]))
        for end in ("NaN", "6000"):
            with self.subTest(end=end), self.assertRaises(ValueError):
                history_range("metric=ES.GetStatus.offgrid_power&end=" + end, 5000)

    def test_accepts_multiple_metrics_and_deduplicates_them(self):
        self.assertEqual(
            history_options("hours=0.25&points=300&metric=Computed.battery_power&metric=Computed.battery_power"),
            (0.25, 300, ["Computed.battery_power"]),
        )

    def test_rejects_nonfinite_hours_and_empty_metrics(self):
        for query in ("hours=NaN&metric=x", "hours=inf&metric=x", "hours=0.1&metric=x", "metric="):
            with self.subTest(query=query), self.assertRaises(ValueError):
                history_options(query)


class HistoryHTTPTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        method = "ES.GetStatus"
        fields = [f"channel_{index}" for index in range(76)]
        catalog = {f"{method}.{name}": {"kind": "number", "unit": "W"} for name in fields}
        store = Storage(Path(directory.name) / "samples.sqlite3", catalog, [method])
        self.store = store
        self.now = time.time()
        self.keys = [*catalog, f"{method}.firmware_extra"]
        for offset in (30, 20, 10):
            store.record(method, self.now - offset, {name: offset for name in [*fields, "firmware_extra"]}, None)

        server = MonitorHTTPServer(SimpleNamespace(web_host="127.0.0.1", web_port=0, interval=10), store, None)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def request(self, path, keys=(), params=None):
        if params is None:
            params = {"hours": 0.25, "points": 2, "end": self.now}
        query = urlencode({**params, "metric": keys}, doseq=True)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request("GET", path + "?" + query)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_chart_accepts_entire_selection_including_discovered_metrics(self):
        status, payload = self.request("/api/history", [*self.keys, self.keys[0]])
        self.assertEqual(status, 200, payload)
        history = json.loads(payload)
        self.assertEqual(history["end"], self.now)
        self.assertEqual(list(history["series"]), self.keys)
        self.assertEqual(history["series"][self.keys[-1]], [[self.now - 30, 30], [self.now - 10, 10]])

    def test_csv_preserves_raw_rows_for_entire_selection(self):
        status, payload = self.request("/api/history.csv", [*self.keys, self.keys[0]])
        self.assertEqual(status, 200, payload)
        rows = list(csv.DictReader(payload.decode("utf-8-sig").splitlines()))
        self.assertEqual([(row["metric"], row["value"]) for row in rows],
                         [(key, str(value)) for value in (30, 20, 10) for key in self.keys])

    def test_calendar_range_and_csv_use_identical_half_open_dates(self):
        key = self.keys[0]
        period = {"start": self.now - 30, "end": self.now - 10}
        status, payload = self.request("/api/history", [key], period)
        self.assertEqual(status, 200)
        history = json.loads(payload)
        self.assertEqual((history["start"], history["end"]), (period["start"], period["end"]))
        self.assertEqual([v for _, v in history["series"][key]], [30, 20])
        status, payload = self.request("/api/history.csv", [key], period)
        self.assertEqual(status, 200)
        rows = csv.DictReader(payload.decode("utf-8-sig").splitlines())
        self.assertEqual([row["value"] for row in rows], ["30", "20"])

    def test_all_time_reaches_first_row_across_multiple_years_and_methods(self):
        beginning = self.now - 3 * 366 * 86400
        self.store.record("OldMethod", beginning, {}, None)
        key = self.keys[0]
        status, payload = self.request("/api/history/bounds", params={})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"first": beginning, "last": self.now - 10})
        status, payload = self.request("/api/history", [key], {"scope": "all", "end": self.now})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["start"], beginning)
        status, payload = self.request("/api/history.csv", [key], {"start": beginning, "end": self.now})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload.decode("utf-8-sig").splitlines()), 4)

    def test_empty_database_all_time_is_empty_and_has_valid_display_bounds(self):
        with self.store.connection() as db:
            db.execute("DELETE FROM samples")
        status, payload = self.request("/api/history/bounds", params={})
        self.assertEqual((status, json.loads(payload)), (200, {"first": None, "last": None}))
        key = self.keys[0]
        status, payload = self.request("/api/history", [key], {"scope": "all"})
        self.assertEqual(status, 200)
        data = json.loads(payload)
        self.assertLess(data["start"], data["end"])
        self.assertEqual(data["series"][key], [])

    def test_invalid_calendar_ranges_return_400(self):
        for query in ({"start": "nan"}, {"start": self.now, "end": self.now}, {"start": -1},
                      {"scope": "unknown"}, {"hours": 1, "start": 1}, {"scope": "all", "start": 1}):
            with self.subTest(query=query):
                self.assertEqual(self.request("/api/history", self.keys[:1], query)[0], 400)

    def test_unknown_metric_rejects_entire_request(self):
        for path in ("/api/history", "/api/history.csv"):
            with self.subTest(path=path):
                status, payload = self.request(path, [*self.keys, "ES.GetStatus.missing"])
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(payload), {"error": "Неизвестный параметр"})


class DischargeOptionsTest(unittest.TestCase):
    def test_open_range_uses_server_time(self):
        self.assertEqual(discharge_options("start=900", now=1000), (900, 1000))
        self.assertEqual(discharge_options("start=900.5&end=975", now=1000), (900.5, 975))

    def test_rejects_invalid_or_oversized_ranges(self):
        for query in ("", "start=nan", "start=900&end=inf", "start=900&end=900",
                      "start=900&end=901&end=929", "start=1"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                discharge_options(query, now=3_000_000)


class PollingIntervalTest(unittest.TestCase):
    def test_accepts_one_second_and_custom_intervals(self):
        self.assertEqual(polling_interval({"interval": 1}), 1)
        self.assertEqual(polling_interval({"interval": 12.5}), 12.5)

    def test_rejects_out_of_range_and_invalid_values(self):
        for value in (None, {}, {"interval": True}, {"interval": "1"}, {"interval": 0.9},
                      {"interval": float("nan")}, {"interval": 86401}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                polling_interval(value)


class PowerQualityTest(unittest.TestCase):
    power = {"offgrid_power": 100, "ongrid_power": 0, "pv_power": 0}

    def test_distinguishes_rescued_replies_final_failures_and_missing_cycles(self):
        readings = [
            (110, self.power, 10, ("run", 0, 0)),
            (120, self.power, 10, ("run", 1, 3, True)),
            (130, None, 10, ("run", 2, 9, True)),
            (150, self.power, 10, ("run", 4, 9, False)),
            (160, self.power, 10, ("restart", 0, 0, False)),
        ]
        store = SimpleNamespace(readings=lambda *_: iter(readings))
        self.assertEqual(power_quality(store, 165, 10), {
            "interval": 10, "window_seconds": 900, "received": 4, "missed": 2,
            "recovered": 1, "incomplete": 0, "downtime_seconds": 10,
            "median_seconds": 10, "max_seconds": 30,
        })

    def test_reports_restart_and_trailing_downtime_and_incomplete_replies(self):
        readings = [
            (100, self.power, 10, ("run", 0, 0, False)),
            (110, {**self.power, "pv_power": None}, 10, ("run", 1, 0, False)),
            (140, self.power, 10, ("restart", 0, 0, False)),
            (150, self.power, 10, ("restart", 1, 0, False)),
        ]
        store = SimpleNamespace(readings=lambda *_: iter(readings))
        quality = power_quality(store, 175, 10)
        self.assertEqual(quality["received"], 3)
        self.assertEqual(quality["missed"], 1)
        self.assertEqual(quality["incomplete"], 1)
        self.assertEqual(quality["downtime_seconds"], 35)

    def test_successful_power_retry_does_not_add_downtime(self):
        readings = [
            (100, self.power, 10, ("run", 0, 0, False)),
            (118, self.power, 10, ("run", 1, 2, True)),
        ]
        quality = power_quality(SimpleNamespace(readings=lambda *_: iter(readings)), 123, 10)
        self.assertEqual(quality["downtime_seconds"], 0)
        self.assertEqual(quality["recovered"], 1)

    def test_modbus_attempt_causes_are_counted_even_when_the_retry_succeeds(self):
        readings = [
            (100, self.power, 5, ("run", 1, 0, False, 99.8, 1)),
            (105, self.power, 5, ("run", 2, 0, False, 104.8, 1, [])),
            (113, self.power, 5, ("run", 3, 3, True, 109.8, 3, ["timeout", "transport"])),
            (115, None, 5, ("run", 4, 3, False, 114.8, 1, ["protocol"])),
        ]
        store = SimpleNamespace(readings=lambda *_: iter(readings))
        quality = power_quality(store, 115, 5)
        self.assertEqual(quality["attempts_detail"], {
            "cycles": 3, "timeouts": 1, "transport_errors": 1, "protocol_errors": 1, "retries": 2,
        })
        self.assertEqual((quality["received"], quality["missed"], quality["recovered"]), (3, 1, 1))

    def test_downtime_is_unknown_until_there_are_attempts(self):
        quality = power_quality(SimpleNamespace(readings=lambda *_: iter(())), 123, 10)
        self.assertIsNone(quality["downtime_seconds"])


class DeleteSessionHTTPTest(unittest.TestCase):
    def test_checks_id_origin_and_existing_test_before_deleting(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Storage(Path(directory.name) / "samples.sqlite3", {}, [])
        server = MonitorHTTPServer(SimpleNamespace(web_host="127.0.0.1", web_port=0, interval=10), store, None)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        start = time.time() - 90
        session = server.sessions.save({"name": "Тест", "start": start, "end": start + 60, "meter_wh": 42})
        resource = "/api/discharge/sessions/"
        path = resource + str(session["id"])
        headers = {"Origin": f"http://127.0.0.1:{server.server_port}"}

        def delete(target, headers):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                connection.request("DELETE", target, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        for invalid in ("0", "-1", "bad", "1/2", "9223372036854775808"):
            with self.subTest(invalid=invalid):
                self.assertEqual(delete(resource + invalid, headers)[0], 400)
        self.assertEqual(delete(path, {"Origin": "https://example.invalid"})[0], 403)
        self.assertEqual(delete(path, {**headers, "Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(server.sessions.list(), [session])
        self.assertEqual(delete(path, headers), (200, {"deleted": True}))
        self.assertEqual(delete(path, headers)[0], 404)
        self.assertEqual(server.sessions.list(), [])
