import json
import socketserver
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from collector import Collector, METRICS


@contextmanager
def marstek(handler):
    class Server(socketserver.BaseRequestHandler):
        def handle(self):
            packet, peer_socket = self.request
            request = json.loads(packet)
            handler(request, peer_socket, self.client_address)

    with socketserver.UDPServer(("127.0.0.1", 0), Server) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join()


def send_reply(peer_socket, address, request, **reply):
    peer_socket.sendto(json.dumps({"id": request["id"], **reply}).encode(), address)


class CollectorTest(unittest.TestCase):
    def test_prioritizes_ten_second_power_deadline_and_defers_auxiliary_reads(self):
        collector = Collector("127.0.0.1", 1111, 3, poll_interval=10)
        calls = []

        def read(method, _address, *, deadline):
            calls.append(method)
            if method == "ES.GetStatus":
                clock.return_value += 5
            return {}

        with (patch.object(collector, "_read", side_effect=read),
              patch("collector.time.monotonic") as clock):
            clock.return_value = 0
            list(collector.readings(0, deadline=10))
            self.assertEqual(calls, ["ES.GetStatus"])
            clock.return_value = 10
            clock.side_effect = None
            with patch.object(collector, "_read", return_value={}) as fast_read:
                list(collector.readings(1, deadline=20))
            self.assertEqual(fast_read.call_args_list[0].args[0], "ES.GetStatus")
            self.assertIn("Bat.GetStatus", [call.args[0] for call in fast_read.call_args_list])

    def test_fast_poll_prioritizes_power_and_spreads_out_all_other_reads(self):
        collector = Collector("127.0.0.1", 1111, 0.2, poll_interval=1)
        wire_reads = {}

        with (patch.object(collector, "_read", return_value={}),
              patch("collector.time.monotonic") as clock):
            for tick in range(65):
                clock.return_value = tick
                samples = list(collector.readings(tick))
                self.assertEqual(samples[:2], [
                    ("ES.GetStatus", {}, None), ("Computed", {"battery_power": None}, None),
                ])
                self.assertLessEqual(len(samples), 3)
                for method, _, _ in samples[2:]:
                    wire_reads.setdefault(method, []).append(tick)

        self.assertEqual(set(wire_reads), {
            "Bat.GetStatus", "ES.GetMode", "EM.GetStatus", "Wifi.GetStatus",
            "BLE.GetStatus", "Marstek.GetDevice", "PV.GetStatus",
        })
        self.assertGreater(len(wire_reads["Bat.GetStatus"]), 1)
        for left, right in zip(wire_reads["Bat.GetStatus"], wire_reads["Bat.GetStatus"][1:]):
            self.assertGreaterEqual(right - left, 15)

    def test_enabling_fast_poll_keeps_auxiliary_deadlines_from_normal_mode(self):
        collector = Collector("127.0.0.1", 1111, 0.2, poll_interval=300)

        with (patch.object(collector, "_read", return_value={}),
              patch("collector.time.monotonic") as clock):
            clock.return_value = 0
            self.assertGreater(len(list(collector.readings(0))), 3)
            collector.poll_interval = 1
            clock.return_value = 1
            self.assertEqual([method for method, _, _ in collector.readings(1)], [
                "ES.GetStatus", "Computed",
            ])
            clock.return_value = 15
            self.assertEqual([method for method, _, _ in collector.readings(15)], [
                "ES.GetStatus", "Computed", "Bat.GetStatus",
            ])

    def test_all_documented_read_methods_and_backup_power(self):
        methods = {}

        def handler(request, peer_socket, address):
            method = request["method"]
            methods[method] = request["params"]
            results = {
                "Marstek.GetDevice": {"device": "VenusD", "ble_mac": "020000000071"},
                "ES.GetStatus": {"pv_power": 0, "ongrid_power": 0, "offgrid_power": 228},
                "Bat.GetStatus": {"soc": 85, "bat_capacity": 4387, "another_field": None},
            }
            send_reply(peer_socket, address, request, result=results.get(method, {}))

        with marstek(handler) as port:
            collector = Collector("127.0.0.1", port, 0.2, ble_mac="02:00:00:00:00:71", request_spacing=0)
            results = {method: (result, error) for method, result, error in collector.readings(0)}

        self.assertEqual(set(methods), {
            "Marstek.GetDevice", "Wifi.GetStatus", "BLE.GetStatus", "Bat.GetStatus",
            "PV.GetStatus", "ES.GetStatus", "ES.GetMode", "EM.GetStatus",
        })
        self.assertEqual(methods["Marstek.GetDevice"], {"ble_mac": "020000000071"})
        self.assertEqual(results["Computed"], ({"battery_power": -228}, None))
        self.assertIsNone(results["Bat.GetStatus"][0]["another_field"])
        self.assertEqual(METRICS["Bat.GetStatus.bat_capacity"]["unit"], "Вт·ч")

    def test_wrong_source_and_request_id_are_ignored(self):
        with patch("collector.socket.socket") as open_socket:
            sock = open_socket.return_value.__enter__.return_value
            sock.recvfrom.side_effect = [
                (b'{"id":1,"result":{"soc":1}}', ("127.0.0.2", 1111)),
                (b'{"id":2,"result":{"soc":2}}', ("127.0.0.1", 1111)),
                (b'{"id":1,"result":{"soc":1e500}}', ("127.0.0.1", 1111)),
                (b'{"id":1,"result":{"soc":85}}', ("127.0.0.1", 1111)),
            ]
            collector = Collector("127.0.0.1", 1111, 0.2, request_spacing=0)
            method, result, error = next(collector.readings(1))

        self.assertEqual((method, result, error), ("ES.GetStatus", {"soc": 85}, None))

    def test_discovery_falls_back_from_configured_mac_to_wildcard(self):
        requested_macs = []

        def handler(request, peer_socket, address):
            if request["method"] != "Marstek.GetDevice":
                send_reply(peer_socket, address, request, result={})
                return
            mac = request["params"]["ble_mac"]
            requested_macs.append(mac)
            if mac == "0":
                send_reply(peer_socket, address, request, result={"ble_mac": "020000000071"})

        with marstek(handler) as port:
            collector = Collector(
                "127.0.0.1", port, 0.05, "127.0.0.1", "001122334455", request_spacing=0,
            )
            method, result, error = next(row for row in collector.readings(0) if row[0] == "Marstek.GetDevice")

        self.assertEqual(requested_macs, ["001122334455", "0"])
        self.assertEqual((method, result, error), ("Marstek.GetDevice", {"ble_mac": "020000000071"}, None))

    def test_timeout_does_not_suppress_later_read_and_nulls_are_not_zero(self):
        bat_requests = 0

        def handler(request, peer_socket, address):
            nonlocal bat_requests
            method = request["method"]
            if method == "Bat.GetStatus":
                bat_requests += 1
                if bat_requests <= 2:
                    return
            if method == "ES.GetStatus":
                send_reply(peer_socket, address, request, result={
                    "pv_power": None, "ongrid_power": 0, "offgrid_power": 228,
                })
            else:
                send_reply(peer_socket, address, request, result={"soc": 87})

        with marstek(handler) as port:
            collector = Collector("127.0.0.1", port, 0.1, broadcast="127.0.0.1", request_spacing=0)
            first = {method: (result, error) for method, result, error in collector.readings(1)}
            collector.last_method_attempt["Bat.GetStatus"] -= collector.poll_interval
            second = {method: (result, error) for method, result, error in collector.readings(2)}

        self.assertIsNone(first["Bat.GetStatus"][0])
        self.assertIsNotNone(first["Bat.GetStatus"][1])
        self.assertEqual(second["Bat.GetStatus"], ({"soc": 87}, None))
        self.assertIsNone(second["Computed"][0]["battery_power"])
        self.assertEqual(bat_requests, 3)
        self.assertEqual(collector.retry_seconds, 0)

    def test_power_timeout_retry_yields_one_successful_reading(self):
        requests = []

        def handler(request, peer_socket, address):
            if request["method"] == "ES.GetStatus":
                requests.append(request["id"])
                if len(requests) == 1:
                    return
                result = {"pv_power": 0, "ongrid_power": 0, "offgrid_power": 215}
            else:
                result = {}
            send_reply(peer_socket, address, request, result=result)

        with marstek(handler) as port:
            collector = Collector("127.0.0.1", port, 0.05, request_spacing=0)
            samples = list(collector.readings(1))
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(*requests)
        self.assertGreaterEqual(collector.retry_seconds, collector.timeout * 0.9)
        self.assertEqual([row for row in samples if row[0] == "ES.GetStatus"], [
            ("ES.GetStatus", {"pv_power": 0, "ongrid_power": 0, "offgrid_power": 215}, None),
        ])
        self.assertIn(("Computed", {"battery_power": -215}, None), samples)

    def test_power_third_attempt_yields_one_successful_reading_and_keeps_retry_trace(self):
        requests = []
        expected = {"pv_power": 0, "ongrid_power": 0, "offgrid_power": 215}

        def handler(request, peer_socket, address):
            requests.append(request["id"])
            if len(requests) == 3:
                send_reply(peer_socket, address, request, result=expected)

        with marstek(handler) as port, self.assertLogs("collector", level="INFO") as logs:
            collector = Collector("127.0.0.1", port, 0.05, poll_interval=10, request_spacing=0)
            readings = collector.readings(0, deadline=time.monotonic() + 10)
            self.assertEqual(next(readings), ("ES.GetStatus", expected, None))
            self.assertEqual(next(readings), ("Computed", {"battery_power": -215}, None))
            self.assertEqual(collector.last_read_attempts, 3)
            self.assertTrue(collector.last_read_retried)
            self.assertGreaterEqual(collector.retry_seconds, collector.timeout * 1.8)

        self.assertEqual(len(set(requests)), 3)
        self.assertEqual([record.getMessage() for record in logs.records], [
            "UDP retry ES.GetStatus: timeout",
            "UDP retry ES.GetStatus #3: recovered",
        ])

    def test_third_power_timeout_is_clipped_to_the_next_cycle(self):
        collector, result, send_count, finished, logs = self._simulate_power_timeout(deadline=8)

        self.assertEqual(result, ("ES.GetStatus", None, "Нет ответа от 127.0.0.1:1111/UDP"))
        self.assertEqual(send_count, 3)
        self.assertEqual(collector.last_read_attempts, 3)
        self.assertAlmostEqual(collector.retry_seconds, finished)
        self.assertGreater(finished, 6)
        self.assertLess(finished, 8)
        self.assertEqual(logs, ["UDP retry ES.GetStatus: timeout", "UDP retry ES.GetStatus #3: timeout"])

    def test_third_power_attempt_is_skipped_when_it_violates_next_query_spacing(self):
        collector, result, send_count, finished, logs = self._simulate_power_timeout(deadline=6.5)

        self.assertEqual(result, ("ES.GetStatus", None, "Нет ответа от 127.0.0.1:1111/UDP"))
        self.assertEqual(send_count, 2)
        self.assertEqual(collector.last_read_attempts, 2)
        self.assertEqual(finished, 6)
        self.assertEqual(logs, ["UDP retry ES.GetStatus: timeout"])

    def _simulate_power_timeout(self, *, deadline):
        collector = Collector("127.0.0.1", 1111, 3, poll_interval=10)
        with (patch("collector.socket.socket") as open_socket,
              patch("collector.time.monotonic", return_value=0) as clock,
              self.assertLogs("collector", level="INFO") as logs):
            sock = open_socket.return_value.__enter__.return_value

            def timeout(_size):
                clock.return_value += sock.settimeout.call_args.args[0]
                raise TimeoutError

            sock.recvfrom.side_effect = timeout
            result = next(collector.readings(0, deadline=deadline))
            return collector, result, sock.sendto.call_count, clock.return_value, [
                record.getMessage() for record in logs.records
            ]

    def test_returns_api_errors_for_unavailable_methods(self):
        def handler(request, peer_socket, address):
            send_reply(peer_socket, address, request, error={"code": -32601, "message": "Method not found"})

        with marstek(handler) as port:
            collector = Collector("127.0.0.1", port, 0.2, request_spacing=0)
            method, result, error = next(collector.readings(1))

        self.assertEqual(method, "ES.GetStatus")
        self.assertIsNone(result)
        self.assertIn("-32601", error)
        self.assertIn("Method not found", error)
        self.assertEqual(collector.retry_seconds, 0)
