import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path

from collector import METRICS
from server import MonitorHTTPServer, PollingSchedule, Settings, collect
from storage import Storage


class DeviceSetupTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "telemetry.sqlite3"
        self.store = Storage(self.path, METRICS, ["ES.GetStatus", "Computed"])
        self.settings = Settings(None, 30000, 10, 0.1, "", None, self.path, "127.0.0.1", 0)
        self.polling = PollingSchedule(self.store, 10, (None, 30000))
        self.server = MonitorHTTPServer(self.settings, self.store, self.polling)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, data=None):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as connection:
            connection.request(method, path, json.dumps(data) if data is not None else None,
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def test_first_run_empty_and_persists_device_without_changing_poll_interval(self):
        self.assertEqual(self.request("GET", "/api/device"),
                         (200, {"host": None, "port": 30000, "configured": False, "managed": False, "protocol": "udp"}))
        self.assertEqual(self.request("GET", "/api/ready")[1]["status"], "setup_required")
        for address in ({"host": "hostname", "port": 1111}, {"host": "10.42.1.130", "port": True}):
            self.assertEqual(self.request("PUT", "/api/device", address)[0], 400)
        new_address = {"host": "10.42.1.130", "port": 1111}
        self.assertEqual(self.request("PUT", "/api/device", new_address),
                         (200, {**new_address, "configured": True, "managed": False, "protocol": "udp"}))
        restarted = PollingSchedule(self.store, 10, (None, 30000))
        self.assertEqual(restarted.station(), ("10.42.1.130", 1111))
        self.assertEqual(restarted.snapshot()[0], 10)

    def test_dashboard_forecast_uses_selected_threshold_and_battery_power(self):
        now = time.time()
        self.store.record("ES.GetStatus", now, {"bat_soc": 50, "bat_cap": 5000, "bat_power": -250}, None)
        self.store.record("Computed", now, {"battery_power": -100}, None)
        for reserve, expected_hours in ((10, 8), (20, 6), (55, 0)):
            query = f"reserve={reserve}&target=90"
            status, latest = self.request("GET", f"/api/latest?forecast=1&{query}")
            self.assertEqual(status, 200)
            self.assertIn("battery_forecast", latest)
            forecast = latest["battery_forecast"]
            self.assertEqual(forecast["reserve_percent"], reserve)
            self.assertEqual(forecast["hours_to_floor"], expected_hours)
            self.assertEqual(forecast["state"], "discharging" if expected_hours else "reserve_reached")
            _, suite = self.request("GET", f"/api/suite/summary?{query}")
            self.assertEqual(suite["hours_to_floor"], forecast["hours_to_floor"])

    def test_dashboard_forecast_counts_to_target_and_hides_failed_reads(self):
        values = {"bat_soc": 50, "bat_cap": 5000, "bat_power": 500}
        now = time.time()
        self.store.record("ES.GetStatus", now - 1, values, None)
        path = "/api/latest?forecast=1&reserve=10&target=75"
        status, latest = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertIn("battery_forecast", latest)
        self.assertEqual(latest["battery_forecast"]["hours_to_target"], 2.5)
        self.assertEqual(latest["battery_forecast"]["state"], "charging")

        self.store.record("ES.GetStatus", now, None, "no reply")
        status, latest = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(latest["battery_forecast"]["state"], "unavailable")
        self.assertIsNone(latest["battery_forecast"]["hours_to_target"])
        self.assertEqual(self.request("GET", "/api/latest?forecast=1&reserve=80&target=75")[0], 400)

    def test_modbus_has_its_own_persisted_endpoint(self):
        udp = ("10.42.0.10", 1111)
        default_modbus = ("10.42.0.11", 1502)
        self.store.set_station(*udp)
        self.server.settings = replace(self.settings, host=default_modbus[0], port=default_modbus[1], protocol="modbus")
        self.server.polling = PollingSchedule(self.store, 10, default_modbus, protocol="modbus")

        status, device = self.request("GET", "/api/device")
        self.assertEqual((status, device["host"], device["port"], device["protocol"]), (200, *default_modbus, "modbus"))
        changed = {"host": "10.42.1.131", "port": 502}
        self.assertEqual(self.request("PUT", "/api/device", changed)[0], 200)

        modbus = PollingSchedule(self.store, 10, default_modbus, protocol="modbus")
        self.assertEqual(modbus.station(), (changed["host"], changed["port"]))
        self.assertEqual(PollingSchedule(self.store, 10, udp).station(), udp)
        self.assertEqual(modbus.snapshot()[0], 10)

    def test_check_reads_udp_status_without_saving_or_recording_a_sample(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as station:
            station.bind(("127.0.0.1", 0))
            station.settimeout(2)
            requests = []

            def answer():
                packet, address = station.recvfrom(4096)
                message = json.loads(packet)
                requests.append(message)
                station.sendto(json.dumps({"id": message["id"], "result": {"bat_soc": 62}}).encode(), address)

            worker = threading.Thread(target=answer, daemon=True)
            worker.start()
            address = {"host": "127.0.0.1", "port": station.getsockname()[1]}
            self.assertEqual(self.request("POST", "/api/device/check", address), (200, {"ok": True, "soc": 62}))
            worker.join(2)
        self.assertEqual([(message["method"], message["params"]) for message in requests], [("ES.GetStatus", {"id": 0})])
        self.assertFalse(self.request("GET", "/api/device")[1]["configured"])
        self.assertEqual(list(self.store.readings("ES.GetStatus", 0, 2**32)), [])
