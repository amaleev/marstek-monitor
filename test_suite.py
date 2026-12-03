import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from types import SimpleNamespace
from unittest.mock import patch

from suite import battery_summary
from server import MonitorHandler, MonitorHTTPServer, PollingSchedule, Settings
from storage import Storage


class BatterySummaryTest(unittest.TestCase):
    def test_live_discharge_forecast_and_bms_cycles(self):
        readings = {
            "ES.GetStatus.bat_soc": 50, "ES.GetStatus.bat_cap": 5120,
            "ES.GetStatus.bat_power": -200, "ES.GetStatus.ongrid_power": 0,
            "ES.GetStatus.offgrid_power": 180, "Bat.GetStatus.cycle_count": 60,
            "Modbus.GetEnergy.monthly_charge_energy": 10000,
            "Modbus.GetEnergy.monthly_discharge_energy": 8000,
        }
        metrics = {name: {"value": value, "timestamp": 100} for name, value in readings.items()}
        result = battery_summary(metrics, 100, interval=10, reserve=12, target=90)
        self.assertEqual(result["stored_wh"], 2560)
        self.assertAlmostEqual(result["usable_wh"], 1945.6)
        self.assertAlmostEqual(result["hours_to_floor"], 9.728)
        self.assertIsNone(result["hours_to_target"])
        self.assertEqual(result["round_trip_percent"], 80)
        self.assertEqual(result["conversion_efficiency_percent"], 90)
        self.assertEqual(result["modeled_health_percent"], 99)

    def test_stale_power_and_unsupported_counter_do_not_produce_estimates(self):
        readings = {
            "ES.GetStatus.bat_soc": {"value": 25, "timestamp": 100},
            "ES.GetStatus.bat_cap": {"value": 5120, "timestamp": 100},
            "ES.GetStatus.bat_power": {"value": -200, "timestamp": 1},
            "Modbus.GetEnergy.monthly_discharge_energy": {"value": 0, "timestamp": 100},
        }
        result = battery_summary(readings, 100, interval=10, reserve=25, target=100)
        self.assertEqual(result["usable_wh"], 0)
        for field in ("hours_to_floor", "hours_to_target", "round_trip_percent", "modeled_health_percent"):
            self.assertIsNone(result[field])


class EnergyHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "telemetry.sqlite3"
        self.store = Storage(path, {}, ["ES.GetStatus", "Modbus.GetEnergy"])
        self.now = datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp()
        settings = Settings("10.42.0.10", 1502, 5, 3, "", None, path, "127.0.0.1", 0, "modbus")
        polling = PollingSchedule(self.store, 5, (settings.host, settings.port), protocol="modbus")
        server = MonitorHTTPServer(settings, self.store, polling)
        self.addCleanup(server.server_close)
        self.handler = SimpleNamespace(server=server)

    def add_power(self, timestamp, *, backup=0, grid=0, dc=0, cycle=None, bypass=False):
        reading = {"offgrid_power": backup, "ongrid_power": grid, "bat_power": dc,
                   "pv_power": 0, "bat_cap": 5120, "modbus_ac_power": grid}
        if bypass:
            reading["inverter_state"] = "Сквозное питание BACKUP"
        trace = None if cycle is None else ("test", cycle, 0)
        self.store.record("ES.GetStatus", timestamp, reading, None, interval=5, poll_trace=trace)

    def history(self):
        with patch("server.time.time", return_value=self.now):
            result = MonitorHandler.suite_summary(self.handler, "energy=1&timezone=Europe%2FKyiv")
        return result.get("energy_history", {})

    def test_live_backup_updates_energy_when_station_counter_stays_zero(self):
        self.store.record("Modbus.GetEnergy", self.now - 1, {
            "daily_discharge_energy": 0, "monthly_discharge_energy": 0, "total_discharge_energy": 0,
        }, None)
        self.add_power(self.now - 35, backup=100, dc=-130, cycle=1)
        self.add_power(self.now - 30, backup=300, dc=-350, cycle=2)
        self.store.record("ES.GetStatus", self.now - 25, None, "Connection refused",
                          interval=5, poll_trace=("test", 3, 0))
        self.add_power(self.now - 20, backup=300, dc=-350, cycle=4)
        self.add_power(self.now - 15, backup=300, grid=-300, dc=-40, cycle=5, bypass=True)
        self.add_power(self.now - 10, grid=-400, dc=340, cycle=6)
        self.add_power(self.now - 5, grid=-400, dc=340, cycle=7)
        energy = self.history()
        self.assertIn("daily", energy)
        # The gap contributes nothing. Power ramps from the last confirmed
        # battery-fed reading to zero at the next confirmed bypass reading.
        backup_wh = (200 * 5 + 150 * 5) / 3600
        dc_wh = (240 * 5 + 195 * 5 + 20 * 5) / 3600
        charge_wh = (200 * 5 + 400 * 5) / 3600
        self.assertAlmostEqual(energy["daily"]["backup_wh"], backup_wh)
        self.assertAlmostEqual(energy["daily"]["grid_wh"], 0)
        self.assertAlmostEqual(energy["monthly_ratio_percent"], 100 * backup_wh / charge_wh)
        self.assertAlmostEqual(energy["equivalent_cycles"], dc_wh / 5120)
        self.assertEqual(energy["first_at"], self.now - 35)
        self.assertEqual(self.history(), energy)
        self.add_power(self.now, grid=-400, dc=340, cycle=8)
        self.assertAlmostEqual(self.history()["daily"]["charge_wh"], charge_wh + 400 * 5 / 3600)

    def test_splits_energy_at_local_midnight_and_month_boundary(self):
        midnight = datetime(2026, 11, 30, 22, tzinfo=timezone.utc).timestamp()
        self.add_power(midnight - 2, backup=100, dc=-115)
        self.add_power(midnight + 2, backup=300, dc=-315)
        self.add_power(midnight + 7, backup=650, dc=-690, grid=100)
        energy = self.history()
        self.assertIn("total", energy)
        self.assertAlmostEqual(energy["daily"]["backup_wh"], (250 * 2 + 475 * 5) / 3600)
        self.assertEqual(energy["monthly"], energy["daily"])
        self.assertAlmostEqual(energy["total"]["backup_wh"], (200 * 4 + 475 * 5) / 3600)
        self.assertAlmostEqual(energy["daily"]["grid_wh"], 50 * 5 / 3600)

    def test_idle_is_zero_and_absent_periods_are_unknown(self):
        self.add_power(self.now - 90_000)
        self.add_power(self.now - 89_995)
        energy = self.history()
        self.assertIn("daily", energy)
        self.assertIsNone(energy["daily"]["backup_wh"])
        self.assertEqual(energy["total"]["backup_wh"], 0)
        self.assertIsNone(energy["monthly_ratio_percent"])


class ControlHttpTest(unittest.TestCase):
    def test_write_requires_key_and_same_origin_before_contacting_station(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "telemetry.sqlite3"
            storage = Storage(path, {}, [])
            token = "valid_control_test_key_123456"
            settings = Settings("10.42.0.10", 1502, 5, 1, "", None, path,
                                "127.0.0.1", 0, "modbus", token)
            polling = PollingSchedule(storage, 5, (settings.host, settings.port), protocol="modbus")
            with MonitorHTTPServer(settings, storage, polling) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                worker.start()
                try:
                    with patch("suite_control.SuiteControl") as control:
                        address = f"http://127.0.0.1:{server.server_port}/api/suite/control"
                        for headers in ({}, {"Authorization": "Bearer wrong"}, {
                            "Authorization": "Bearer " + token, "Origin": "http://foreign.invalid",
                        }):
                            request = Request(address, data=b"{}", headers={"Content-Type": "application/json", **headers})
                            with self.assertRaises(HTTPError) as response:
                                urlopen(request, timeout=2).close()
                            self.assertEqual(response.exception.code, 403)
                            response.exception.close()
                        control.assert_not_called()
                        control.return_value.apply.return_value = {"settings": {}, "revision": "changed"}
                        allowed = Request(address, data=b'{"action":"test"}', headers={
                            "Content-Type": "application/json", "Authorization": "Bearer " + token,
                        })
                        with urlopen(allowed, timeout=2) as response:
                            self.assertEqual(json.load(response), {"settings": {}, "revision": "changed", "enabled": True})
                        control.return_value.apply.assert_called_once_with({"action": "test"})
                finally:
                    server.shutdown()
                    worker.join()
