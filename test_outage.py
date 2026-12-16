import unittest
from datetime import datetime

from outage import estimate_outage, outage_settings
from outage_schedule import DTEK_URL, KYIV, LVIV_URL, YASNO_URL, ScheduleClient, parse_lviv


def kyiv(day, hour=0, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=KYIV).timestamp()


def telemetry(now, soc=75, capacity=5000, power=-500, age=0, state="ok", backup=450, grid=0,
              voltage=None, voltage_age=0, voltage_state="ok", frequency=None, backup_voltage=None,
              inverter_state=None):
    readings = {"bat_soc": soc, "bat_cap": capacity, "bat_power": power,
                "offgrid_power": backup, "ongrid_power": grid, "inverter_state": inverter_state}
    metrics = {f"ES.GetStatus.{key}": {"value": value, "timestamp": now - age} for key, value in readings.items()}
    electrical = {"grid_voltage": voltage, "grid_frequency": frequency, "backup_voltage": backup_voltage}
    metrics.update({f"Modbus.GetElectrical.{key}": {"value": value, "timestamp": now - voltage_age}
                    for key, value in electrical.items()})
    methods = {"ES.GetStatus": {"state": state, "timestamp": now - age},
               "Modbus.GetElectrical": {"state": voltage_state, "timestamp": now - voltage_age}}
    return {"metrics": metrics, "methods": methods}


class OutageForecastTest(unittest.TestCase):
    def test_current_window_estimates_only_remaining_time_above_reserve(self):
        now = kyiv(15, 18)
        result = estimate_outage(telemetry(now), now, 5, 15, 100, (kyiv(15, 17), kyiv(15, 22)), None)
        self.assertEqual(result["status"], "enough")
        self.assertTrue(result["current"])
        self.assertEqual(result["load_source"], "measured")
        self.assertFalse(result["load_averaged"])
        self.assertFalse(result["grid_outage_confirmed"])
        self.assertEqual(result["runtime_seconds"], 21600)
        self.assertEqual(result["remaining_seconds"], 14400)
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

    def test_only_the_latest_poll_can_supply_live_power(self):
        now = kyiv(15, 18)
        window = (now, kyiv(15, 22))
        latest = telemetry(now)
        latest["metrics"]["ES.GetStatus.bat_power"]["timestamp"] = now - 1
        latest["methods"]["Computed"] = {"state": "ok", "timestamp": now}
        latest["metrics"]["Computed.battery_power"] = {"value": -350, "timestamp": now}
        result = estimate_outage(latest, now, 5, 15, 100, window, None)
        self.assertEqual(result["load_source"], "estimated")
        self.assertEqual(result["load_w"], 350)

        latest["metrics"]["Computed.battery_power"]["timestamp"] = now - 1
        result = estimate_outage(latest, now, 5, 15, 100, window, None)
        self.assertEqual(result["status"], "load")

    def test_live_load_and_grid_evidence_reject_previous_flow_samples(self):
        now = kyiv(15, 18)
        window = (now, kyiv(15, 22))
        for field in ("offgrid_power", "ongrid_power"):
            with self.subTest(field=field):
                latest = telemetry(now, voltage=0)
                latest["metrics"][f"ES.GetStatus.{field}"]["timestamp"] = now - 1
                result = estimate_outage(latest, now, 5, 15, 100, window, None)
                self.assertEqual(result["status"], "load")
                if field == "ongrid_power":
                    self.assertFalse(result["grid_outage_confirmed"])

    def test_stale_refused_even_with_a_configured_load(self):
        now = kyiv(15, 18)
        for latest in (telemetry(now, age=31), telemetry(now, state="error"), telemetry(now, capacity=None)):
            with self.subTest(latest=latest):
                result = estimate_outage(latest, now, 5, 15, 100, (now, kyiv(15, 22)), 1000)
                self.assertEqual(result["status"], "telemetry")

    def test_unknown_end_still_reports_runtime_with_a_valid_load(self):
        now = kyiv(15, 23, 10)
        result = estimate_outage(telemetry(now), now, 5, 15, 100, (kyiv(15, 23), kyiv(16)), 500,
                                 uncertain_end=True)
        self.assertEqual(result["status"], "unknown_end")
        self.assertEqual(result["runtime_seconds"], 21600)
        self.assertNotIn("remaining_seconds", result)
        self.assertNotIn("margin_seconds", result)

    def test_standby_draw_does_not_supply_an_outage_estimate(self):
        now = kyiv(15, 19, 45)
        window = (kyiv(15, 19), kyiv(15, 22))
        latest = telemetry(now, soc=100, capacity=5120, power=-28, backup=0)
        result = estimate_outage(latest, now, 5, 12, 100, window, None)
        self.assertEqual(result["status"], "load")
        self.assertNotIn("runtime_seconds", result)
        self.assertFalse(result["grid_outage_confirmed"])

    def test_fresh_absent_voltage_prefers_stable_live_load_during_outage(self):
        now = kyiv(15, 19, 45)
        latest = telemetry(now, power=-700, voltage=0)
        window = (kyiv(15, 19), kyiv(15, 22))
        requested = []

        def samples(start, end):
            requested.append((start, end))
            return (
                (now - 20, {"bat_power": -950, "offgrid_power": 900, "ongrid_power": 0}, 5, None),
                (now - 15, None, 5, None),
                (now - 10, {"bat_power": -400, "offgrid_power": 350, "ongrid_power": 0}, 5, None),
                (now - 5, {"bat_power": -550, "offgrid_power": 500, "ongrid_power": 0}, 5, None),
                (now, {"bat_power": -700, "offgrid_power": 450, "ongrid_power": 0}, 5, None),
            )

        result = estimate_outage(latest, now, 5, 15, 100, window, 1000, power_readings=samples)
        self.assertEqual(requested, [(now - 60, now)])
        self.assertTrue(result["grid_outage_confirmed"])
        self.assertEqual(result["load_source"], "measured")
        self.assertTrue(result["load_averaged"])
        self.assertEqual(result["load_w"], 550)
        self.assertAlmostEqual(result["runtime_seconds"], 3_000 * 3600 / 550)

    def test_present_grid_voltage_uses_only_the_configured_load(self):
        now = kyiv(15, 19, 45)
        latest = telemetry(now, voltage=230)
        window = (kyiv(15, 19), kyiv(15, 22))
        result = estimate_outage(latest, now, 5, 15, 100, window, 1000)
        self.assertFalse(result["grid_outage_confirmed"])
        self.assertEqual(result["load_source"], "configured")
        self.assertEqual(estimate_outage(latest, now, 5, 15, 100, window, None)["status"], "load")

    def test_residual_grid_voltage_with_backup_supply_confirms_outage(self):
        now = kyiv(16, 10, 23)
        window = (kyiv(16, 10), kyiv(16, 15, 30))
        for voltage in (2.3, 10.0):
            with self.subTest(voltage=voltage):
                latest = telemetry(now, soc=100, capacity=5120, power=-198, backup=162, voltage=voltage,
                                   frequency=1, backup_voltage=230.8, inverter_state="Режим BACKUP")
                for configured_load in (None, 700):
                    result = estimate_outage(latest, now, 5, 12, 100, window, configured_load)
                    self.assertTrue(result["grid_outage_confirmed"])
                    self.assertEqual(result["load_source"], "measured")
                    self.assertEqual(result["load_w"], 198)
                    self.assertEqual(result["status"], "enough")
                    self.assertAlmostEqual(result["runtime_seconds"], (5120 * 0.88) * 3600 / 198)

    def test_nonzero_grid_voltage_requires_corroborating_backup_readings(self):
        now = kyiv(16, 10, 23)
        window = (kyiv(16, 10), kyiv(16, 15, 30))
        defaults = {"voltage": 10.0, "frequency": 1, "backup_voltage": 230.8, "inverter_state": "Режим BACKUP"}
        for overrides in ({"voltage": 230}, {"frequency": 50}, {"frequency": None}, {"backup_voltage": 0},
                          {"inverter_state": "Сквозное питание BACKUP"}, {"inverter_state": None}, {"grid": -80}):
            with self.subTest(overrides=overrides):
                latest = telemetry(now, **(defaults | overrides))
                result = estimate_outage(latest, now, 5, 12, 100, window, None)
                self.assertFalse(result["grid_outage_confirmed"])
                self.assertEqual(result["status"], "load")
        for key in ("Modbus.GetElectrical.grid_frequency", "Modbus.GetElectrical.backup_voltage",
                    "ES.GetStatus.inverter_state"):
            with self.subTest(stale=key):
                latest = telemetry(now, **defaults)
                latest["metrics"][key]["timestamp"] = now - 1
                result = estimate_outage(latest, now, 5, 12, 100, window, 500)
                self.assertFalse(result["grid_outage_confirmed"])
                self.assertEqual(result["load_source"], "configured")

    def test_current_window_requires_load_observed_since_its_start(self):
        now = kyiv(15, 19, 45)
        latest = telemetry(now, age=5)
        result = estimate_outage(latest, now, 5, 15, 100, (now, kyiv(15, 22)), None)
        self.assertEqual(result["status"], "load")
        self.assertNotIn("runtime_seconds", result)

    def test_stale_or_failed_voltage_does_not_confirm_a_grid_outage(self):
        now = kyiv(15, 19, 45)
        window = (kyiv(15, 19), kyiv(15, 22))
        for latest in (telemetry(now, voltage=0, voltage_age=76),
                       telemetry(now, voltage=0, voltage_state="error"),
                       telemetry(now, voltage=0, grid=-50)):
            with self.subTest(latest=latest):
                result = estimate_outage(latest, now, 5, 15, 100, window, 1000)
                self.assertFalse(result["grid_outage_confirmed"])
                self.assertEqual(result["load_source"], "configured")

    def test_grid_readings_expire_after_their_expected_poll_and_grace(self):
        now = kyiv(16, 10, 23)
        window = (kyiv(16, 10), kyiv(16, 15, 30))
        for interval, last_fresh_age in ((5, 75), (50, 115), (300, 315), (1800, 900)):
            for age, expected in ((last_fresh_age, True), (last_fresh_age + 1, False)):
                with self.subTest(interval=interval, age=age):
                    latest = telemetry(now, voltage=2.3, voltage_age=age, frequency=1,
                                       backup_voltage=230.8, inverter_state="Режим BACKUP")
                    result = estimate_outage(latest, now, interval, 12, 100, window, 700)
                    self.assertEqual(result["grid_outage_confirmed"], expected)
                    self.assertEqual(result["load_source"], "measured" if expected else "configured")
                    self.assertEqual(result["load_w"], 500 if expected else 700)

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
        self.assertEqual(result["days"], [
            {"date": "2026-12-15", "status": "ready", "windows": [
                {"start": kyiv(15, 23), "end": kyiv(16), "uncertain_end": False, "continues": True},
            ]},
            {"date": "2026-12-16", "status": "ready", "windows": [
                {"start": kyiv(16), "end": kyiv(16, 0, 30), "uncertain_end": False, "continues": False},
            ]},
        ])

    def test_daily_schedule_keeps_elapsed_windows_and_merges_adjacent_slots(self):
        payload = {"1.1": {"today": {"date": "2026-12-15", "status": "ScheduleApplies", "slots": [
            {"start": 60, "end": 120, "type": "Definite"},
            {"start": 720, "end": 780, "type": "Definite"},
            {"start": 780, "end": 840, "type": "Definite"},
            {"start": 900, "end": 960, "type": "Possible"},
            {"start": 1080, "end": 1200, "type": "Definite"},
        ]}}}
        sources = {YASNO_URL.format(25, 902): payload, DTEK_URL.format("kyiv"): {}}
        schedule = ScheduleClient(sources.__getitem__).schedule("kyiv", "1.1", kyiv(15, 13))
        windows = [(kyiv(15, 1), kyiv(15, 2)), (kyiv(15, 12), kyiv(15, 14)), (kyiv(15, 18), kyiv(15, 20))]
        self.assertEqual(schedule["windows"], windows[1:])
        self.assertEqual(schedule["days"], [{"date": "2026-12-15", "status": "ready", "windows": [
            {"start": start, "end": end, "uncertain_end": False, "continues": False} for start, end in windows
        ]}])

    def test_lviv_distinguishes_unavailable_and_available_periods(self):
        html = (
            "<p>Графік погодинних відключень на 15.12.2026</p>"
            "<p>Група 1.1. Електроенергії немає з 05:00 до 12:00. "
            "Електроенергія є з 12:00 до 20:00. "
            "Електроенергії немає з 20:00 до 22:00.</p>"
        )
        days, _, _ = parse_lviv({"rawHtml": html}, "1.1")
        self.assertEqual(list(days.values()), [[(kyiv(15, 5), kyiv(15, 12)), (kyiv(15, 20), kyiv(15, 22))]])

    def test_lviv_partial_availability_does_not_establish_an_outage_free_day(self):
        heading = "<p>Графік погодинних відключень на 15.12.2026</p>"
        for published_on, expected in (
            ("Електроенергія є з 12:00 до 20:00.", []),
            ("Відключень не заплановано.", [[]]),
            ("Електроенергія є з 00:00 до 24:00.", [[]]),
        ):
            with self.subTest(published_on=published_on):
                html = heading + "<p>Група 1.1. " + published_on + "</p>"
                days, _, _ = parse_lviv({"rawHtml": html}, "1.1")
                self.assertEqual(list(days.values()), expected)

    def test_unknown_midnight_end_is_flagged(self):
        payload = {"1.1": {"today": {"date": "2026-12-15", "status": "ScheduleApplies",
                                     "slots": [{"start": 1380, "end": 1440, "type": "Definite"}]}}}

        def fetch(url):
            if url == YASNO_URL.format(25, 902):
                return payload
            raise OSError("schedule server unavailable")

        schedule = ScheduleClient(fetch).schedule("kyiv", "1.1", kyiv(15, 23, 15))
        self.assertTrue(schedule["uncertain_end"])
        self.assertEqual(schedule["days"], [{"date": "2026-12-15", "status": "ready", "windows": [
            {"start": kyiv(15, 23), "end": kyiv(16), "uncertain_end": True, "continues": False},
        ]}])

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
        self.assertEqual(schedule["days"], [{"date": "2026-12-15", "status": "ready", "windows": []}])

    def test_stale_following_day_only_affects_forecast_if_window_depends_on_it(self):
        official = {"1.1": {"today": {"date": "2026-12-15", "status": "ScheduleApplies", "slots": [
            {"start": 1080, "end": 1200, "type": "Definite"},
            {"start": 1380, "end": 1440, "type": "Definite"},
        ]}}}
        mirror = {"lastUpdateStatus": {"ok": False}, "fact": {"data": {
            str(int(kyiv(16))): {"GPV1.1": {str(hour): "yes" for hour in range(1, 25)}},
        }}}
        sources = {YASNO_URL.format(25, 902): official, DTEK_URL.format("kyiv"): mirror}
        client = ScheduleClient(sources.__getitem__)
        afternoon = client.schedule("kyiv", "1.1", kyiv(15, 17))
        self.assertEqual(afternoon["status"], "stale")
        self.assertFalse(afternoon["forecast_stale"])
        evening = client.schedule("kyiv", "1.1", kyiv(15, 21))
        self.assertTrue(evening["forecast_stale"])
        self.assertFalse(evening["uncertain_end"])

    def test_mirror_preserves_a_stale_window_across_midnight(self):
        mirror = {"lastUpdateStatus": {"ok": False}, "fact": {"data": {
            str(int(kyiv(14))): {"GPV1.1": {str(hour): "no" if hour == 24 else "yes" for hour in range(1, 25)}},
            str(int(kyiv(15))): {"GPV1.1": {str(hour): "no" if hour == 1 else "yes" for hour in range(1, 25)}},
        }}}
        schedule = ScheduleClient(lambda _: mirror).schedule("kyiv-region", "1.1", kyiv(15, 0, 15))
        self.assertEqual(schedule["status"], "stale")
        self.assertTrue(schedule["forecast_stale"])
        self.assertEqual(schedule["windows"], [(kyiv(14, 23), kyiv(15, 1))])

    def test_emergency_stops_the_fallback(self):
        def fetch(url):
            self.assertEqual(url, YASNO_URL.format(25, 902))
            return {"1.1": {"today": {"date": "2026-12-15", "status": "EmergencyShutdowns"}}}

        schedule = ScheduleClient(fetch).schedule("kyiv", "1.1", kyiv(15, 18))
        self.assertEqual(schedule, {"status": "emergency", "sources": ["YASNO"], "windows": [],
                                    "days": [{"date": "2026-12-15", "status": "emergency", "windows": []}]})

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
