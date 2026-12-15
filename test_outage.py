import unittest
from datetime import datetime

from outage import estimate_outage, outage_settings
from outage_schedule import DTEK_URL, KYIV, LVIV_URL, YASNO_URL, ScheduleClient, parse_lviv


def kyiv(day, hour=0, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=KYIV).timestamp()


def telemetry(now, soc=75, capacity=5000, power=-500, age=0, state="ok"):
    readings = {"bat_soc": soc, "bat_cap": capacity, "bat_power": power}
    return {"metrics": {f"ES.GetStatus.{key}": {"value": value, "timestamp": now - age}
                        for key, value in readings.items()}, "methods": {"ES.GetStatus": {"state": state}}}


class OutageForecastTest(unittest.TestCase):
    def test_current_window_estimates_only_remaining_time_above_reserve(self):
        now = kyiv(15, 18)
        result = estimate_outage(telemetry(now), now, 5, 15, 100, (kyiv(15, 17), kyiv(15, 22)), None)
        self.assertEqual(result["status"], "enough")
        self.assertTrue(result["current"])
        self.assertEqual(result["load_source"], "measured")
        self.assertAlmostEqual(result["end_percent"], 35)
        self.assertEqual(result["margin_seconds"], 7200)

    def test_insufficient_charge_reports_when_reserve_will_be_reached(self):
        now = kyiv(15, 18)
        result = estimate_outage(telemetry(now), now, 5, 15, 100, (now, kyiv(15, 22)), 1000)
        self.assertEqual(result["status"], "short")
        self.assertIsNone(result["end_percent"])
        self.assertEqual(result["reserve_at"], kyiv(15, 21))
        self.assertEqual(result["margin_seconds"], -3600)

    def test_before_window_caps_charge_forecast_at_target_and_requires_load(self):
        now = kyiv(15, 18)
        latest = telemetry(now, soc=60, power=900)
        window = (kyiv(15, 20), kyiv(15, 23))
        result = estimate_outage(latest, now, 5, 20, 80, window, 500)
        self.assertEqual(result["status"], "enough")
        self.assertTrue(result["charging_assumed"])
        self.assertEqual(result["start_percent"], 80)
        self.assertEqual(result["end_percent"], 50)
        self.assertEqual(estimate_outage(latest, now, 5, 20, 80, window, None)["status"], "load")

    def test_udp_power_flows_are_used_only_for_the_same_poll(self):
        now = kyiv(15, 18)
        latest = telemetry(now, power=None)
        latest["methods"]["ES.GetStatus"]["timestamp"] = now
        latest["methods"]["Computed"] = {"state": "ok", "timestamp": now}
        latest["metrics"]["Computed.battery_power"] = {"value": -500, "timestamp": now}
        window = (now, kyiv(15, 22))
        result = estimate_outage(latest, now, 5, 15, 100, window, None)
        self.assertEqual(result["status"], "enough")
        self.assertEqual(result["load_w"], 500)
        self.assertEqual(result["load_source"], "estimated")
        latest["metrics"]["Computed.battery_power"]["value"] = 500
        result = estimate_outage(latest, now, 5, 15, 100, (kyiv(15, 19), kyiv(15, 22)), 500)
        self.assertTrue(result["charging_assumed"])
        self.assertEqual(result["start_percent"], 85)
        latest["methods"]["Computed"]["timestamp"] = now - 1
        self.assertEqual(estimate_outage(latest, now, 5, 15, 100, window, None)["status"], "load")

    def test_stale_refused_even_with_a_configured_load(self):
        now = kyiv(15, 18)
        for latest in (telemetry(now, age=31), telemetry(now, state="error"), telemetry(now, capacity=None)):
            with self.subTest(latest=latest):
                result = estimate_outage(latest, now, 5, 15, 100, (now, kyiv(15, 22)), 1000)
                self.assertEqual(result["status"], "telemetry")

    def test_configuration_rejects_invalid_numbers_windows_and_provider_selectors(self):
        for config in ({"mode": "off", "load_w": True}, {"mode": "off", "load_w": float("inf")},
                       {"mode": "manual", "start": kyiv(16), "end": kyiv(15)},
                       {"mode": "auto", "region": "https://example.test", "queue": "1.1"},
                       {"mode": "auto", "region": "kyiv", "queue": "x"}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                outage_settings(config)


class OutageScheduleTest(unittest.TestCase):
    def test_yasno_today_wins_and_mirror_can_extend_into_tomorrow(self):
        official = {"1.1": {"today": {"date": "2026-12-15T00:00:00+02:00", "status": "ScheduleApplies",
                                      "slots": [{"start": 1380, "end": 1440, "type": "Definite"},
                                                {"start": 1320, "end": 1380, "type": "Possible"}]}}}
        mirror = {"lastUpdateStatus": {"ok": True}, "fact": {"data": {
            str(int(kyiv(15))): {"GPV1.1": {str(hour): "no" for hour in range(1, 25)}},
            str(int(kyiv(16))): {"GPV1.1": {str(hour): "first" if hour == 1 else "yes" for hour in range(1, 25)}},
        }}}
        payloads = {YASNO_URL.format(25, 902): official, DTEK_URL.format("kyiv"): mirror}
        result = ScheduleClient(payloads.__getitem__).schedule("kyiv", "1.1", kyiv(15, 22, 30))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["windows"], [(kyiv(15, 23), kyiv(16, 0, 30))])
        self.assertFalse(result["uncertain_end"])

    def test_unknown_midnight_end_is_flagged(self):
        payload = {"1.1": {"today": {"date": "2026-12-15", "status": "ScheduleApplies",
                                     "slots": [{"start": 1380, "end": 1440, "type": "Definite"}]}}}

        def fetch(url):
            if url == YASNO_URL.format(25, 902):
                return payload
            raise OSError("schedule server unavailable")

        schedule = ScheduleClient(fetch).schedule("kyiv", "1.1", kyiv(15, 23, 15))
        self.assertTrue(schedule["uncertain_end"])

    def test_published_day_without_outages_takes_precedence_over_mirror(self):
        payloads = {
            YASNO_URL.format(25, 902): {"1.1": {"today": {"date": "2026-12-15", "status": "NoOutages"}}},
            DTEK_URL.format("kyiv"): {"lastUpdateStatus": {"ok": True}, "fact": {"data": {
                str(int(kyiv(15))): {"GPV1.1": {str(hour): "no" for hour in range(1, 25)}},
            }}},
        }
        schedule = ScheduleClient(payloads.__getitem__).schedule("kyiv", "1.1", kyiv(15, 18))
        self.assertEqual(schedule["status"], "ready")
        self.assertEqual(schedule["windows"], [])
        self.assertEqual(schedule["sources"], ["YASNO"])

    def test_mirror_preserves_a_stale_window_across_midnight(self):
        mirror = {"lastUpdateStatus": {"ok": False}, "fact": {"data": {
            str(int(kyiv(14))): {"GPV1.1": {str(hour): "no" if hour == 24 else "yes" for hour in range(1, 25)}},
            str(int(kyiv(15))): {"GPV1.1": {str(hour): "no" if hour == 1 else "yes" for hour in range(1, 25)}},
        }}}
        schedule = ScheduleClient(lambda _: mirror).schedule("kyiv-region", "1.1", kyiv(15, 0, 15))
        self.assertEqual(schedule["status"], "stale")
        self.assertEqual(schedule["windows"], [(kyiv(14, 23), kyiv(15, 1))])

    def test_emergency_stops_the_fallback(self):
        def fetch(url):
            self.assertEqual(url, YASNO_URL.format(25, 902))
            return {"1.1": {"today": {"date": "2026-12-15", "status": "EmergencyShutdowns"}}}

        schedule = ScheduleClient(fetch).schedule("kyiv", "1.1", kyiv(15, 18))
        self.assertEqual(schedule, {"status": "emergency", "sources": ["YASNO"], "windows": []})

    def test_lviv_reads_the_current_group_from_the_menu_item(self):
        html = ("<p>Графік погодинних відключень на 15.12.2026</p>"
                "<p>Група 1.1. Електроенергії немає з 18:00 до 20:30.</p>"
                "<p>Група 1.2. Електроенергії немає з 23:00 до 24:00.</p>")
        days, _, _ = parse_lviv({"name": "Today", "rawHtml": html}, "1.1")
        self.assertEqual(list(days.values()), [[(kyiv(15, 18), kyiv(15, 20, 30))]])

    def test_cache_throttles_retries_and_expire_stale_schedules(self):
        tick = 100
        requests = []

        def fetch(url):
            requests.append(url)
            if len(requests) == 1:
                return {"hydra:member": []}
            raise OSError("offline")

        client = ScheduleClient(fetch, lambda: tick)
        self.assertEqual(client.get(LVIV_URL), ({"hydra:member": []}, False))
        tick = 399
        self.assertEqual(client.get(LVIV_URL), ({"hydra:member": []}, False))
        tick = 400
        self.assertEqual(client.get(LVIV_URL), ({"hydra:member": []}, True))
        tick = 430
        self.assertEqual(client.get(LVIV_URL), ({"hydra:member": []}, True))
        self.assertEqual(len(requests), 2)
        tick = 1900
        self.assertEqual(client.get(LVIV_URL), (None, True))
