import struct
import unittest

from suite_control import ControlConflict, ControlUnavailable, ControlWriteUncertain, SuiteControl
from test_modbus import inverter, response


class Station:
    def __init__(self, *, model=b"VNSE30", lost_write=None, ignored_write=None):
        self.registers = {
            41200: 0, 42000: 0, 42010: 0, 42011: 90, 42020: 1000, 42021: 800,
            43000: 0, 44002: 2500, 44003: 2500,
        }
        self.registers.update(enumerate(struct.unpack("!10H", model.ljust(20, b"\0")), 31000))
        self.registers.update(enumerate((1, 700, 900, 1000, 1), 43100))
        self.writes = []
        self.lost_write = lost_write
        self.ignored_write = ignored_write

    def reply(self, request, _):
        transaction, _, _, unit, function, address, word = request
        if function == 3:
            return response(request, [self.registers.get(reg, 0) for reg in range(address, address + word)])
        if function != 6:
            raise AssertionError("Unexpected function")
        self.writes.append((address, word))
        if address != self.ignored_write:
            self.registers[address] = word
        if address == self.lost_write:
            return None
        return struct.pack("!HHHBBHH", transaction, 0, 6, unit, function, address, word)


class SuiteControlTest(unittest.TestCase):
    def test_status_reads_device_and_first_schedule(self):
        station = Station()
        with inverter(station.reply) as (port, requests):
            state = SuiteControl("127.0.0.1", port, 3).read()
        self.assertEqual(state["model"], "Venus E 3.0")
        self.assertEqual(state["settings"]["backup_function"], True)
        self.assertEqual(state["settings"]["max_discharge_power"], 2500)
        self.assertEqual(state["schedules"][0]["start"], "07:00")
        self.assertEqual(state["schedules"][0]["days"], ["monday"])
        self.assertEqual({request[4] for request in requests}, {3})

    def test_stale_state_and_unknown_setting_never_write(self):
        station = Station()
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            station.registers[42020] = 1200
            with self.assertRaises(ControlConflict):
                control.apply({"setting": "set_discharge_power", "value": 1000, "revision": revision})
            with self.assertRaises(ValueError):
                control.apply({"setting": "41001", "value": 21930, "revision": revision})
        self.assertEqual(station.writes, [])

    def test_limits_are_bounded_and_write_echo_is_verified(self):
        station = Station()
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            for invalid in (0, 49, 2501):
                with self.assertRaises(ValueError):
                    control.apply({"setting": "max_charge_power", "value": invalid, "revision": revision})
            state = control.apply({"setting": "max_charge_power", "value": 1500, "revision": revision})
        self.assertEqual(station.writes, [(44002, 1500)])
        self.assertEqual(state["settings"]["max_charge_power"], 1500)

    def test_schedule_detects_overlap_and_edits_disabled_then_reenables(self):
        station = Station()
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            overlap = dict(slot=2, enabled=True, days=["monday"], start="08:00", end="10:00", power=-700)
            with self.assertRaises(ValueError):
                control.apply({"schedule": overlap, "revision": revision})
            valid = dict(slot=1, enabled=True, days=["monday"], start="08:00", end="10:00", power=-700)
            state = control.apply({"schedule": valid, "revision": revision})
        self.assertEqual(station.writes, [(43104, 0), (43101, 800), (43102, 1000), (43103, 64836), (43104, 1)])
        self.assertEqual((state["schedules"][0]["power"], state["schedules"][0]["enabled"]), (-700, True))

    def test_force_mode_and_backup_need_explicit_authority(self):
        station = Station()
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            for name, value in (("force_mode", "charge"), ("backup_function", False)):
                with self.subTest(name), self.assertRaises(ValueError):
                    control.apply({"setting": name, "value": value, "revision": revision})
        self.assertEqual(station.writes, [])

    def test_correct_echo_with_unchanged_readback_is_uncertain(self):
        station = Station(ignored_write=44003)
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            with self.assertRaises(ControlWriteUncertain):
                control.apply({"setting": "max_discharge_power", "value": 1500, "revision": revision})
        self.assertEqual(station.writes, [(44003, 1500)])
        self.assertEqual(station.registers[44003], 2500)

    def test_schedule_stays_disabled_when_partial_write_loses_echo(self):
        station = Station(lost_write=43102)
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            payload = dict(slot=1, enabled=True, days=["monday"], start="08:00", end="10:00", power=-700)
            with self.assertRaises(ControlWriteUncertain):
                control.apply({"schedule": payload, "revision": revision})
        self.assertEqual(station.writes, [(43104, 0), (43101, 800), (43102, 1000)])
        self.assertEqual(station.registers[43104], 0)

    def test_restart_requires_confirmed_action_and_never_retries_lost_echo(self):
        station = Station(lost_write=41000)
        with inverter(station.reply) as (port, _):
            control = SuiteControl("127.0.0.1", port, 3)
            revision = control.read()["revision"]
            with self.assertRaises(ValueError):
                control.apply({"action": "restart", "revision": revision})
            with self.assertRaises(ControlWriteUncertain):
                control.apply({"action": "restart", "revision": revision, "confirm": "RESTART"})
        self.assertEqual(station.writes, [(41000, 21930)])

    def test_other_model_is_rejected(self):
        station = Station(model=b"VNSE20")
        with inverter(station.reply) as (port, _):
            with self.assertRaises(ControlUnavailable):
                SuiteControl("127.0.0.1", port, 3).read()
        self.assertEqual(station.writes, [])

    def test_same_settings_on_a_different_port_need_a_new_revision(self):
        first, second = Station(), Station()
        with inverter(first.reply) as (port1, _), inverter(second.reply) as (port2, _):
            revision = SuiteControl("127.0.0.1", port1, 3).read()["revision"]
            with self.assertRaises(ControlConflict):
                SuiteControl("127.0.0.1", port2, 3).apply({
                    "setting": "max_charge_power", "value": 1500, "revision": revision,
                })
        self.assertEqual(second.writes, [])


if __name__ == "__main__":
    unittest.main()
