import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sessions import Sessions
from storage import Storage


class SessionsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Storage(Path(self.directory.name) / "samples.sqlite3", {},
                             ["ES.GetStatus", "Bat.GetStatus"])
        self.sessions = Sessions(self.store, 10)
        self.start = time.time() - 120
        self.data = {"name": "Тест BACKUP", "start": self.start, "end": self.start + 20}

    def es(self, seconds, soc, *, grid=0):
        self.store.record("ES.GetStatus", self.start + seconds, {
            "bat_soc": soc, "bat_cap": 5120, "pv_power": 0,
            "offgrid_power": 720, "ongrid_power": grid,
        }, None, interval=10)

    def test_saves_report_computed_from_database_and_keeps_test_after_reopen(self):
        for seconds, soc in ((0, 90), (10, 80), (20, 70)):
            self.es(seconds, soc)
        self.store.record("Bat.GetStatus", self.start + 7, {"bat_temp": 24}, None)
        saved = self.sessions.save({
            **self.data, "reference_wh": 5, "report": {"delivered_wh": 999}, "notes": "Нагрузка на BACKUP",
        })
        reopened = Sessions(self.store, 10).list()
        self.assertEqual(reopened, [saved])
        self.assertEqual(saved["report"]["delivered_wh"], 4)
        self.assertEqual(saved["comparison"]["ratio_percent"], 80)
        self.assertEqual(saved["comparison"]["source"], "api")
        self.assertEqual(saved["observed_temperature_c"], 24)

    def test_reopened_test_keeps_counter_warning_and_withholds_api_ratio(self):
        start = int(self.start) - 3600
        for minute in range(61):
            self.store.record("ES.GetStatus", start + minute * 60, {
                "bat_soc": 100 - minute // 3, "bat_cap": 5120, "pv_power": 0,
                "offgrid_power": (999, 1001)[minute % 2], "ongrid_power": 0,
                "total_load_energy": 7000 + min(minute, 2),
            }, None, interval=60)
        self.sessions.save({**self.data, "start": start, "end": start + 3600, "reference_wh": 1000})

        stored, = Sessions(self.store, 10).list()
        self.assertIsNone(stored["comparison"]["ratio_percent"])
        self.assertEqual(stored["report"]["delivered_wh"], 1000)
        self.assertTrue(stored["report"]["issues"])
        conflict, = stored["report"]["counter_conflicts"]
        self.assertEqual((conflict["counter_wh"], conflict["power_wh"]), (2, 1000))

    def test_meter_can_be_compared_independently_of_missing_api_points(self):
        self.es(0, 90)
        self.store.record("ES.GetStatus", self.start + 10, None, "timeout")
        self.es(20, 70)
        data = {
            **self.data, "meter_wh": 1100, "reference_wh": 1200, "comparison_confirmed": True,
            "temperature_c": 25, "load_w": 700, "manual_soc_start": 90, "manual_soc_end": 70,
        }
        saved = self.sessions.save(data)
        self.assertFalse(saved["report"]["valid_for_comparison"])
        self.assertEqual(saved["comparison"]["source"], "meter")
        self.assertAlmostEqual(saved["comparison"]["ratio_percent"], 91.6666666667)
        self.assertEqual(saved["load_w"], 700)
        self.assertIsNone(self.sessions.save({**data, "comparison_confirmed": False})["comparison"]["ratio_percent"])

    def test_meter_comparison_refuses_detected_charging(self):
        self.es(0, 90)
        self.es(10, 80, grid=-100)
        self.es(20, 70)
        saved = self.sessions.save({
            **self.data, "meter_wh": 1100, "reference_wh": 1200, "comparison_confirmed": True,
        })
        self.assertIsNone(saved["comparison"]["ratio_percent"])
        self.assertEqual(saved["comparison"]["reason"], "charging_detected")

    def test_rejects_incomplete_range_and_invalid_measurements(self):
        for patch in ({"name": ""}, {"end": None}, {"temperature_c": True}, {"reference_wh": 0},
                      {"meter_wh": float("nan")}, {"meter_wh": 10 ** 400}, {"manual_soc_start": 109},
                      {"comparison_confirmed": "true"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.sessions.save({**self.data, **patch})
        self.assertEqual(self.sessions.list(), [])

    def test_requires_energy_source_but_allows_meter_without_api_history(self):
        for inputs in (self.data, {**self.data, "meter_wh": 0}):
            with self.assertRaisesRegex(ValueError, "ваттметра"):
                self.sessions.save(inputs)
        self.assertEqual(self.sessions.list(), [])
        saved = self.sessions.save({**self.data, "meter_wh": 100, "reference_wh": 100,
                                    "comparison_confirmed": True, "manual_soc_start": 100, "manual_soc_end": 20})
        self.assertEqual(saved["comparison"]["ratio_percent"], 100)

    def test_deletes_only_the_requested_test_and_leaves_telemetry(self):
        for seconds, soc in ((0, 90), (10, 80), (20, 70)):
            self.es(seconds, soc)
        first = self.sessions.save(self.data)
        second = self.sessions.save(self.data)
        before = list(self.store.readings("ES.GetStatus", self.start, self.start + 20))

        self.assertTrue(self.sessions.delete(second["id"]))
        self.assertFalse(self.sessions.delete(second["id"]))
        self.assertEqual(Sessions(self.store, 10).list(), [first])
        self.assertEqual(list(self.store.readings("ES.GetStatus", self.start, self.start + 20)), before)
        self.assertGreater(self.sessions.save(self.data)["id"], second["id"])

    def test_concurrent_retries_return_one_immutable_session(self):
        data = {**self.data, "meter_wh": 42, "submission_id": "a" * 32}
        with ThreadPoolExecutor(max_workers=4) as pool:
            attempts = list(pool.map(self.sessions.save, [data] * 4))
        self.assertEqual(attempts, [attempts[0]] * 4)
        self.assertEqual(self.sessions.list(), [attempts[0]])
        self.es(10, 90)
        self.assertEqual(Sessions(self.store, 10).save(data), attempts[0])
        with self.assertRaises(ValueError):
            self.sessions.save({**data, "meter_wh": 43})
        copy = self.sessions.save({**data, "submission_id": "b" * 32})
        self.assertNotEqual(copy["id"], attempts[0]["id"])

    def test_adds_retry_keys_to_autoincrement_database_preserving_history(self):
        with self.store.connection() as db:
            db.execute("ALTER TABLE capacity_sessions RENAME TO scratch_sessions")
            db.execute("CREATE TABLE capacity_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot TEXT NOT NULL)")
            db.execute("INSERT INTO capacity_sessions VALUES (19, ?)", ('{"name": "До обновления"}',))
            db.execute("DROP TABLE scratch_sessions")
        sessions = Sessions(self.store, 10)
        self.assertEqual(sessions.list(), [{"id": 19, "name": "До обновления"}])
        saved = sessions.save({**self.data, "meter_wh": 5, "submission_id": "c" * 32})
        self.assertGreater(saved["id"], 19)
        for bad in ("not-a-key", 42, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sessions.save({**self.data, "meter_wh": 7, "submission_id": bad})

    def test_migrates_legacy_ids_without_reusing_deleted_ids(self):
        legacy_path = Path(self.directory.name) / "legacy.sqlite3"
        store = Storage(legacy_path, {}, ["ES.GetStatus", "Bat.GetStatus"])
        with store.connection() as db:
            db.execute("CREATE TABLE capacity_sessions (id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL)")
            db.execute("INSERT INTO capacity_sessions VALUES (7, ?)", ('{"name": "Старый тест"}',))
        sessions = Sessions(store, 10)
        self.assertEqual(sessions.list(), [{"id": 7, "name": "Старый тест"}])
        self.assertTrue(sessions.delete(7))
        self.assertGreater(Sessions(store, 10).save({**self.data, "meter_wh": 42})["id"], 7)
