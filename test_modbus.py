import socketserver
import struct
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

from collector import POWER_METHOD, ProtocolError
from modbus import ModbusCollector, ModbusConnection


@contextmanager
def inverter(reply):
    requests = []

    class Device(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                while frame := self.rfile.read(12):
                    request = struct.unpack("!HHHBBHH", frame)
                    requests.append(request)
                    response = reply(request, len(requests))
                    if response is None:
                        return
                    # Split MBAP and body: TCP may deliver several fragments.
                    self.request.sendall(response[:4])
                    self.request.sendall(response[4:])
            except ConnectionError:
                # A negative transport test can close before consuming the response.
                return

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Device) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_address[1], requests
        finally:
            server.shutdown()
            thread.join()


def response(request, values, *, transaction_offset=0):
    transaction, _, _, unit, _, _, _ = request
    body = struct.pack(f"!BB{len(values)}H", 3, 2 * len(values), *(v & 0xffff for v in values))
    return struct.pack("!HHHB", transaction + transaction_offset, 0, len(body) + 1, unit) + body


REGISTERS = {
    30000: 527,
    30001: -217,
    30006: 0,
    30007: 195,
    30100: 5255,
    30101: -42,
    30200: 401,
    30202: 121,
    30204: 115,
    30212: 1,
    30300: 1,
    30301: 2,
    30303: 64,
    30350: 0x5631,
    30400: 0x0A2A,
    30401: 0x0183,
    30402: 0x0A2A,
    30403: 0x0101,
    32105: 5120,
    32200: 2308,
    32204: 499,
    32300: 2302,
    33000: 0x01,
    33001: 0x1000,
    33003: 10,
    33005: 120,
    33007: 100,
    33009: 270,
    33011: 210,
    34002: 983,
    34003: 21,
    34004: 3,
    34007: 1 << 9,
    34008: 1 << 9,
    34009: 1 << 2,
    34011: -23,
    34012: 310,
    34013: 284,
    34014: 285,
    34015: 279,
    34016: 281,
    34017: 0x0302,
    35000: 381,
    35001: 295,
    35010: 291,
    35011: -12,
    35100: 4,
    36001: 1,
    36100: 1 << 4,
    36101: (1 << 2) | (1 << 15),
    36103: 1 << 8,
    41100: 1,
    42000: 21947,
    43000: 0,
}
REGISTERS.update({34018 + i: 3270 + i for i in range(16)})


def register_reply(request, _number):
    *_, start, count = request
    return response(request, [REGISTERS.get(address, 0) for address in range(start, start + count)])


class ModbusCollectorTest(unittest.TestCase):
    def test_suite_daily_monthly_energy_and_bms_fault_network_groups(self):
        with inverter(register_reply) as (port, requests):
            collector = ModbusCollector("127.0.0.1", port, 3, poll_interval=10)
            samples = {method: result for cycle in range(4)
                       for method, result, error in collector.readings(cycle) if error is None}
        energy = samples["Modbus.GetEnergy"]
        self.assertEqual((energy["daily_charge_energy"], energy["daily_discharge_energy"],
                          energy["monthly_charge_energy"], energy["monthly_discharge_energy"]), (1200, 1000, 2700, 2100))
        bms = samples["Modbus.GetBMS"]
        self.assertEqual((bms["ambient_temperature"], bms["sensor_3_temperature"], bms["battery_profile"]), (-2.3, 27.9, 2))
        self.assertEqual(bms["protection_1"], 512)
        self.assertIn("Короткое замыкание", bms["protection_1_details"])
        self.assertEqual(samples["Modbus.GetElectrical"]["inverter_temperature_ch12"], 38.1)
        faults = samples["Modbus.GetFaults"]
        self.assertTrue(faults["grid_waiting"])
        self.assertIn("бит 15", faults["fault_low_details"])
        self.assertIn("Частота", faults["fault_low_details"])
        system = samples["Modbus.GetSystem"]
        self.assertEqual((system["device_ip"], system["gateway_ip"], system["wifi_rssi"]), ("10.42.1.131", "10.42.1.1", -64))
        self.assertEqual((system["communication_firmware"], system["modbus_unit"], system["selftest_status"]), ("V1", 1, "Пройден"))
        self.assertIn((36100, 4), [request[-2:] for request in requests])
        self.assertNotIn((36101, 1), [request[-2:] for request in requests])
        self.assertEqual(samples["Modbus.GetWorkMode"], {"user_work_mode": "manual", "rs485_control": False})

    def test_suite_slow_diagnostics_do_not_run_at_one_second(self):
        with inverter(register_reply) as (port, requests):
            collector = ModbusCollector("127.0.0.1", port, 3, poll_interval=1)
            samples = {method: result for method, result, error in collector.readings(0) if error is None}
        self.assertIn(POWER_METHOD, samples)
        self.assertTrue({"Modbus.GetBMS", "Modbus.GetFaults", "Modbus.GetSystem"}.isdisjoint(samples))
        self.assertTrue({34007, 36000, 36100, 30300}.isdisjoint(request[-2] for request in requests))

    def test_every_diagnostic_group_is_refreshed_at_any_supported_interval(self):
        # Longest acceptable gap between two reads of one group, in seconds.
        for interval, longest_gap in ((5, 330), (30, 420), (59, 480), (60, 420), (300, 600), (3600, 3600)):
            clock = Mock()
            clock.monotonic.side_effect = lambda: clock.now
            collector = ModbusCollector("192.0.2.1", 502, 1, poll_interval=interval)
            names = ("Modbus.GetBMS", "Modbus.GetFaults", "Modbus.GetSystem", "Modbus.GetWorkMode")
            seen = {name: [0] for name in names}

            def read(_connection, _address, count, _deadline):
                clock.now += 0.09
                return (0,) * count

            with (self.subTest(interval=interval), patch("modbus.time", clock),
                  patch.object(ModbusConnection, "read", read)):
                duration = max(3600, 4 * interval)
                for cycle in range(duration // interval):
                    clock.now = 1000 + cycle * interval
                    for method, _, error in collector.readings(cycle, deadline=clock.now + interval):
                        self.assertIsNone(error)
                        if method in seen:
                            seen[method].append(cycle * interval)
                for method, times in seen.items():
                    gaps = [later - earlier for earlier, later in zip(times, [*times[1:], duration])]
                    self.assertLessEqual(max(gaps), longest_gap, method)

    def test_reads_only_fc03_and_decodes_power_battery_and_diagnostics(self):
        with inverter(register_reply) as (port, requests):
            collector = ModbusCollector("127.0.0.1", port, 3, poll_interval=10)
            samples = {method: data for method, data, error in collector.readings(0) if error is None}

        power = samples[POWER_METHOD]
        self.assertEqual((power["bat_soc"], power["bat_cap"]), (98.3, 5120))
        self.assertEqual((power["bat_power"], power["ongrid_power"], power["offgrid_power"]), (-217, 0, 195))
        self.assertEqual(samples["Computed"]["battery_power"], -195)
        self.assertEqual(samples["Bat.GetStatus"]["rated_capacity"], 5120)
        self.assertNotIn("total_load_energy", power)
        self.assertNotIn("bat_soh", samples["Bat.GetStatus"])
        self.assertNotIn("dischrg_flag", samples["Bat.GetStatus"])
        self.assertAlmostEqual(samples["Modbus.GetCells"]["cell_16_voltage"], 3.285)
        self.assertEqual(samples["Modbus.GetEnergy"]["total_discharge_energy"], 100)
        for _, protocol, length, unit, function, _, _ in requests:
            self.assertEqual((protocol, length, unit, function), (0, 6, 1, 3))

    def test_reconnects_after_socket_closes_preserving_poll_trace(self):
        def reply(request, number):
            return None if number == 1 else register_reply(request, number)

        with inverter(reply) as (port, _):
            collector = ModbusCollector("127.0.0.1", port, 1)
            readings = collector.readings(0, deadline=time.monotonic() + 2)
            try:
                method, data, error = next(readings)
                self.assertEqual(method, POWER_METHOD)
                self.assertIsNone(error)
                self.assertEqual(data["offgrid_power"], 195)
                self.assertTrue(collector.last_read_retried)
                self.assertEqual(collector.last_read_attempts, 2)
                self.assertEqual(collector.last_read_failures, ["transport"])
            finally:
                readings.close()

    def test_passthrough_does_not_appear_as_battery_discharge(self):
        def reply(request, number):
            return response(request, [6]) if request[-2] == 35100 else register_reply(request, number)

        with inverter(reply) as (port, _):
            power = ModbusCollector("127.0.0.1", port, 1).check_connection()
        self.assertEqual(power["offgrid_power"], 195)
        self.assertEqual(power["ongrid_power"], -195)
        self.assertEqual(power["modbus_ac_power"], 0)
        self.assertEqual(power["inverter_state"], "Сквозное питание BACKUP")

    def test_rejects_wrong_transaction_id(self):
        def reply(request, _number):
            return response(request, [0] * request[-1], transaction_offset=1)

        with inverter(reply) as (port, _):
            with self.assertRaisesRegex(ProtocolError, "Modbus"):
                ModbusCollector("127.0.0.1", port, 1).check_connection()

    def test_recognizes_venus_exception_with_malformed_length(self):
        def reply(request, _number):
            transaction, _, _, unit, *_ = request
            return struct.pack("!HHHBBB", transaction, 0, 4, unit, 0x83, 2)

        with inverter(reply) as (port, requests):
            with self.assertRaisesRegex(ProtocolError, "код ошибки 2"):
                ModbusCollector("127.0.0.1", port, 1).check_connection()
        self.assertEqual(len(requests), 1)

    def test_does_not_retry_across_next_poll_deadline(self):
        def reply(request, number):
            time.sleep(0.20)
            return register_reply(request, number)

        with inverter(reply) as (port, requests):
            collector = ModbusCollector("127.0.0.1", port, 0.9, poll_interval=10)
            start = time.monotonic()
            data = list(collector.readings(0, deadline=start + 0.25))
            elapsed = time.monotonic() - start
        self.assertEqual(len(requests), 1)
        self.assertEqual(collector.last_read_attempts, 1)
        self.assertEqual(collector.last_read_failures, ["timeout"])
        self.assertFalse(collector.last_read_retried)
        self.assertLess(elapsed, 0.25)
        self.assertEqual(data[0][:2], (POWER_METHOD, None))
        self.assertIn("Нет ответа", data[0][2])


if __name__ == "__main__":
    unittest.main()
