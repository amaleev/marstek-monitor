import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from server import MonitorHTTPServer, PollingSchedule, collect
from storage import Storage


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Storage(Path(directory.name) / "telemetry.sqlite3", {}, ["ES.GetStatus"])
        self.polling = PollingSchedule(self.store, 10)
        settings = SimpleNamespace(web_host="127.0.0.1", web_port=0, interval=10, timeout=1)
        self.server = MonitorHTTPServer(settings, self.store, self.polling)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as connection:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def collect_power(self, result):
        def readings(_, *, deadline):
            self.polling.stop()
            yield "ES.GetStatus", result, None

        collector = SimpleNamespace(readings=readings, retry_seconds=0, last_read_retried=False,
                                    last_read_attempts=1)
        collect(collector, self.store, self.polling, self.server.telemetry_health)

    def test_liveness_survives_a_clean_start_and_stale_telemetry(self):
        self.assertEqual(self.get("/api/health"), (200, {"ok": True}))
        status, body = self.get("/api/ready")
        self.assertEqual((status, body["status"], body["last_power_at"]), (503, "starting", None))
        with patch("server.time.monotonic", return_value=time.monotonic() + 120):
            status, body = self.get("/api/ready")
        self.assertEqual((status, body["status"]), (503, "stale"))

    def test_ready_only_after_usable_power_is_committed(self):
        self.collect_power({"offgrid_power": 0})
        status, body = self.get("/api/ready")
        self.assertEqual((status, body["status"]), (200, "ready"))
        with self.store.connection() as db:
            recorded, poll_trace = db.execute(
                "SELECT timestamp, poll_trace FROM samples WHERE method = 'ES.GetStatus'"
            ).fetchone()
        trace = json.loads(poll_trace)
        self.assertEqual(trace[1:4], [0, 0, False])
        self.assertLessEqual(trace[4], recorded)
        self.assertEqual(trace[5], 1)
        self.assertEqual(body["last_power_at"], recorded)
        with patch("server.time.monotonic", return_value=time.monotonic() + 120):
            status, body = self.get("/api/ready")
        self.assertEqual((status, body["status"], body["last_power_at"]), (503, "stale", recorded))

    def test_result_without_power_does_not_make_service_ready(self):
        self.collect_power({"bat_soc": 90, "offgrid_power": True})
        status, body = self.get("/api/ready")
        self.assertEqual((status, body["status"], body["last_power_at"]), (503, "waiting_for_power", None))

    def test_failed_write_reports_unready_without_advancing_power_timestamp(self):
        with self.store.connection() as db:
            db.execute("""
                CREATE TRIGGER reject_sample BEFORE INSERT ON samples
                BEGIN SELECT RAISE(FAIL, 'fixture write error'); END
            """)
        with self.assertLogs("marstek", level="ERROR"):
            self.collect_power({"offgrid_power": 100})
        status, body = self.get("/api/ready")
        self.assertEqual((status, body["status"], body["last_power_at"]), (503, "write_error", None))
        self.assertEqual(self.get("/api/health"), (200, {"ok": True}))


class BackupRestoreTest(unittest.TestCase):
    script = Path(__file__).with_name("database_backup.py")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "source.sqlite3"
        self.destination = Path(directory.name) / "restored.sqlite3"
        self.store = Storage(self.source, {}, ["ES.GetStatus"])
        self.store.set_poll_interval(10)

    def run_command(self, command, database, data=None):
        return subprocess.run([sys.executable, "-B", self.script, command], input=data,
                              env={**os.environ, "MARSTEK_DB": str(database)}, capture_output=True, timeout=5)

    def test_snapshot_includes_committed_wal_data_and_restores_settings(self):
        live_connection = sqlite3.connect(self.source)
        self.addCleanup(live_connection.close)
        live_connection.execute("PRAGMA wal_autocheckpoint=0")
        live_connection.execute("INSERT INTO samples(method, timestamp) VALUES('ES.GetStatus', 1000)")
        live_connection.commit()
        self.assertTrue(self.source.with_suffix(".sqlite3-wal").stat().st_size)

        backup = self.run_command("backup", self.source)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        restored = self.run_command("restore", self.destination, backup.stdout)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        with closing(sqlite3.connect(self.destination)) as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT timestamp FROM samples").fetchall(), [(1000,)])
            self.assertEqual(db.execute("SELECT value FROM monitor_settings").fetchall(), [(10,)])

    def test_backup_and_restore_do_not_carry_active_web_sessions(self):
        from auth import AuthStore

        auth = AuthStore(self.source)
        token, _ = auth.setup(auth.setup_key(), "operator", "a-long-staging-password")
        snapshot = self.run_command("backup", self.source)
        self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
        self.assertIsNotNone(auth.session(token))
        saved = self.source.with_name("snapshot.sqlite3")
        saved.write_bytes(snapshot.stdout)
        with closing(sqlite3.connect(saved)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM auth_sessions").fetchone(), (0,))

        # Simulate an older snapshot made before sessions were omitted.
        with closing(sqlite3.connect(saved)) as db, db:
            with closing(sqlite3.connect(self.source)) as source:
                row = source.execute("SELECT token_hash, expires FROM auth_sessions").fetchone()
            db.execute("INSERT INTO auth_sessions(token_hash,expires) VALUES (?,?)", row)
        restored = self.run_command("restore", self.destination, saved.read_bytes())
        self.assertEqual(restored.returncode, 0, restored.stderr)
        recovered = AuthStore(self.destination)
        self.assertIsNone(recovered.session(token))
        self.assertFalse(recovered.setup_required())
        self.assertEqual(Storage(self.destination, {}, []).get_poll_interval(5), 10)

    def test_invalid_snapshot_does_not_modify_the_destination(self):
        before = self.source.read_bytes()
        restored = self.run_command("restore", self.source, b"invalid snapshot")
        self.assertNotEqual(restored.returncode, 0)
        self.assertEqual(self.source.read_bytes(), before)
