import http.client
from ipaddress import IPv4Network
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from collector import METRICS
from outage_schedule import KYIV
from server import MonitorHTTPServer, PollingSchedule, Settings
from storage import Storage


class SetupNetworkConfigTest(unittest.TestCase):
    def test_keyless_setup_requires_a_private_listener_and_source_network(self):
        with patch.dict("os.environ", {"MARSTEK_WEB_HOST": "10.42.0.1",
                                       "MARSTEK_SETUP_TRUSTED_NETWORK": "10.42.0.10/32"}, clear=True):
            self.assertEqual(Settings.from_env().setup_trusted_network, IPv4Network("10.42.0.10/32"))
        for bind, network in (("0.0.0.0", "10.42.0.10/32"),
                              ("10.42.0.1", "0.0.0.0/0"),
                              ("10.42.0.1", "10.42.0.10/24")):
            with self.subTest(bind=bind, network=network), patch.dict("os.environ", {
                "MARSTEK_WEB_HOST": bind, "MARSTEK_SETUP_TRUSTED_NETWORK": network,
            }, clear=True):
                with self.assertRaisesRegex(ValueError, "MARSTEK_SETUP_TRUSTED_NETWORK"):
                    Settings.from_env()


class WebAuthTest(unittest.TestCase):
    password = "test-only-password-84-frost"
    control_key = "test_only_control_token_value_01"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "telemetry.sqlite3"
        store = Storage(path, METRICS, ["ES.GetStatus", "Computed"])
        settings = SimpleNamespace(
            web_host="127.0.0.1", web_port=0, interval=5, timeout=1,
            host="10.42.0.10", port=1502, protocol="modbus", control_token=self.control_key,
            database=path, auth_required=True, secure_cookie=False,
        )
        polling = PollingSchedule(store, 5, (settings.host, settings.port), protocol="modbus")
        self.server = MonitorHTTPServer(settings, store, polling)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, args=(.01,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.cookie = ""
        self.csrf = ""

    def api(self, method, path, body=None, *, authenticated=False, csrf=True, headers=None):
        headers = headers or {}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        if authenticated:
            headers["Cookie"] = self.cookie
            if csrf and method not in {"GET", "HEAD"}:
                headers["X-Marstek-CSRF"] = self.csrf
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            data = response.read()
            if response.headers.get_content_type() == "application/json":
                data = json.loads(data)
            return response.status, data, response.headers
        finally:
            conn.close()

    def bootstrap(self):
        status, body, headers = self.api("POST", "/api/auth/setup", {
            "setup_key": self.server.auth.setup_key(), "username": "operator", "password": self.password,
        })
        self.assertEqual(status, 201, body)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.csrf = body["csrf_token"]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def session_cookie(self, headers):
        cookie = SimpleCookie(headers["Set-Cookie"])
        self.assertIn("marstek_session", cookie, headers["Set-Cookie"])
        return cookie["marstek_session"]

    def test_dashboard_api_and_csv_require_session(self):
        status, _, headers = self.api("GET", "/")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/login")
        self.assertEqual(self.api("GET", "/api/auth/status")[1], {"authenticated": False, "setup_required": True})
        for path in ("/api/latest", "/api/history.csv?metric=ES.GetStatus.bat_soc", "/api/suite/control",
                     "/api/device", "/api/discharge/sessions", "/api/poll/quality", "/api/outage"):
            with self.subTest(path=path):
                self.assertEqual(self.api("GET", path)[0], 401)
        self.assertEqual(self.api("GET", "/api/health")[0], 200)
        self.assertNotIn("last_power_at", self.api("GET", "/api/ready")[1])
        self.assertEqual(self.api("PUT", "/api/settings", {"interval": 10})[0], 401)

    def test_language_catalog_is_public_and_respects_validated_preference(self):
        assets = tempfile.TemporaryDirectory()
        self.addCleanup(assets.cleanup)
        root = Path(assets.name)
        for code, label in (("en", "Overview"), ("uk", "Огляд"), ("zh-Hant", "總覽")):
            (root / (code + ".json")).write_text(json.dumps({"Обзор": label}), encoding="utf-8")

        choices = (
            ({"Accept-Language": "en"}, "ru", "ru", None),
            ({"Cookie": "marstek_language=en", "Accept-Language": "uk"}, "en", "en", "Overview"),
            ({"Cookie": "marstek_language=system", "Accept-Language": "fr;q=0.8, uk-UA;q=0.9"}, "system", "uk", "Огляд"),
            ({"Cookie": "marstek_language=system", "Accept-Language": "zh-TW"}, "system", "zh-Hant", "總覽"),
            ({"Cookie": 'marstek_language="../../test_web_auth"'}, "ru", "ru", None),
        )
        with patch("server.LANGUAGE_ROOT", root, create=True):
            for request_headers, preference, locale, label in choices:
                with self.subTest(request_headers=request_headers):
                    status, body, headers = self.api("GET", "/language-catalog.js", headers=request_headers)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers.get_content_type(), "text/javascript")
                    payload = json.loads(body.decode().removeprefix("window.MarstekLanguage = ").removesuffix(";\n"))
                    self.assertEqual(payload["preference"], preference)
                    self.assertEqual(payload["locale"], locale)
                    self.assertEqual(payload["messages"].get("Обзор"), label)
        self.assertEqual(self.api("GET", "/api/latest")[0], 401)

    def test_setup_csrf_and_logout_keep_auth_and_telemetry_separate(self):
        self.assertEqual(self.api("POST", "/api/auth/setup", {
            "setup_key": "wrong", "username": "operator", "password": self.password,
        })[0], 403)
        self.bootstrap()
        self.assertEqual(self.api("GET", "/", authenticated=True)[0], 200)
        self.assertEqual(self.api("GET", "/api/latest", authenticated=True)[1]["interval"], 5)
        self.assertEqual(self.api("PUT", "/api/settings", {"interval": 10},
                                  authenticated=True, csrf=False)[0], 403)
        self.assertEqual(self.api("PUT", "/api/settings", {"interval": 10}, authenticated=True,
                                  headers={"Origin": "https://another.invalid"})[0], 403)
        self.assertEqual(self.api("PUT", "/api/settings", {"interval": 10}, authenticated=True)[0], 200)
        self.assertEqual(self.api("POST", "/api/auth/logout", {}, authenticated=True)[0], 200)
        self.assertEqual(self.api("GET", "/api/latest", authenticated=True)[0], 401)
        self.assertEqual(self.server.store.get_poll_interval(5), 10)

    def test_outage_settings_and_forecast_use_the_authenticated_dashboard_api(self):
        self.bootstrap()
        path = "/api/outage"
        self.assertEqual(self.api("GET", path, authenticated=True)[1]["status"], "off")
        now = int(time.time())
        settings = {"mode": "manual", "start": now - 3600, "end": now + 3600, "load_w": 500}
        self.assertEqual(self.api("PUT", path, settings, authenticated=True, csrf=False)[0], 403)
        self.assertEqual(self.api("PUT", path, settings, authenticated=True)[0], 200)
        self.server.store.record("ES.GetStatus", now, {"bat_soc": 60, "bat_cap": 5000, "bat_power": -700}, None)
        status, body, _ = self.api("GET", path + "?reserve=20&target=100", authenticated=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["end"], now + 3600)
        self.assertIsNone(body["schedule_timezone"])
        self.assertEqual(body["days"], [])
        self.assertEqual(body["forecast"]["reserve_percent"], 20)
        self.assertEqual(body["forecast"]["status"], "enough")
        self.assertEqual(body["forecast"]["load_w"], 500)
        self.server.store.record("ES.GetStatus", now + 0.1, None, "timeout")
        self.assertEqual(self.api("GET", path, authenticated=True)[1]["forecast"]["status"], "telemetry")
        self.assertEqual(self.api("GET", "/outage.js", authenticated=True)[0], 200)

    def test_outage_rechecks_end_publication_when_window_expires_during_fetch(self):
        self.bootstrap()
        path = "/api/outage"
        self.assertEqual(self.api("PUT", path, {"mode": "auto", "region": "kyiv", "queue": "1.1"},
                                  authenticated=True)[0], 200)
        now = datetime(2026, 12, 15, 22, 30, tzinfo=KYIV).timestamp()
        next_window = (now + 1800, now + 5400)
        pending = {"status": "ready", "sources": ["YASNO"],
                   "windows": [(now - 3600, now + 1), next_window], "uncertain_end": False, "days": []}
        daily = [{"date": "2026-12-15", "status": "ready", "windows": [
            {"start": next_window[0], "end": next_window[1], "uncertain_end": True, "continues": False},
        ]}]
        updated = {**pending, "windows": [next_window], "uncertain_end": True, "days": daily}
        with (patch("server.time", wraps=time) as clock,
              patch.object(self.server.outage_client, "schedule", side_effect=[pending, updated])):
            clock.time.side_effect = [now, now + 2]
            status, body, _ = self.api("GET", path, authenticated=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["forecast"]["start"], next_window[0])
        self.assertTrue(body["uncertain_end"])
        self.assertEqual(body["days"], daily)
        self.assertEqual(body["schedule_timezone"], "Europe/Kyiv")
        self.assertEqual(body["server_time"], now + 2)

    def test_daily_outage_reloads_on_midnight_even_without_upcoming_windows(self):
        self.bootstrap()
        path = "/api/outage"
        self.assertEqual(self.api("PUT", path, {"mode": "auto", "region": "kyiv", "queue": "1.1"},
                                  authenticated=True)[0], 200)
        midnight = datetime(2026, 12, 16, tzinfo=KYIV).timestamp()
        today = {"date": "2026-12-15", "status": "ready", "windows": []}
        tomorrow = {"date": "2026-12-16", "status": "ready", "windows": []}
        pending = {"status": "ready", "sources": ["YASNO"], "windows": [], "days": [today, tomorrow]}
        updated = {**pending, "days": [tomorrow]}
        with (patch("server.time", wraps=time) as clock,
              patch.object(self.server.outage_client, "schedule", side_effect=[pending, updated])):
            clock.time.side_effect = [midnight - 1, midnight]
            status, body, _ = self.api("GET", path, authenticated=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["days"], [tomorrow])
        self.assertEqual(body["server_time"], midnight)

    def test_finite_session_lifetimes_set_matching_cookie_max_age(self):
        self.bootstrap()
        status, profile, _ = self.api("GET", "/api/auth/status", authenticated=True)
        self.assertEqual(status, 200)
        self.assertEqual(profile.get("session_ttl"), 43200)

        for ttl in (86400, 604800, 2592000, 7776000, 43200):
            with self.subTest(ttl=ttl):
                status, profile, headers = self.api("POST", "/api/auth/session", {"session_ttl": ttl},
                                                    authenticated=True)
                self.assertEqual(status, 200, profile)
                self.assertEqual(profile["session_ttl"], ttl)
                cookie = self.session_cookie(headers)
                self.assertEqual(cookie["max-age"], str(ttl))
                self.assertEqual(f"{cookie.key}={cookie.value}", self.cookie)

    def test_session_lifetime_requires_authenticated_csrf_and_a_supported_integer(self):
        self.bootstrap()
        path = "/api/auth/session"
        preference = {"session_ttl": 0}
        self.assertEqual(self.api("POST", path, preference)[0], 401)
        self.assertEqual(self.api("POST", path, preference, authenticated=True, csrf=False)[0], 403)
        for payload in ({}, {"session_ttl": None}, {"session_ttl": False}, {"session_ttl": "0"},
                        {"session_ttl": 0.0}, {"session_ttl": -1}, {"session_ttl": 3600}):
            with self.subTest(payload=payload):
                self.assertEqual(self.api("POST", path, payload, authenticated=True)[0], 400)
        self.assertEqual(self.api("GET", "/api/auth/status", authenticated=True)[1]["session_ttl"], 43200)

    def test_persistent_session_survives_default_expiry_and_is_revocable(self):
        with patch("auth.time.time", return_value=1_800_000_000) as clock:
            self.bootstrap()
            status, profile, headers = self.api("POST", "/api/auth/session", {"session_ttl": 0},
                                                authenticated=True)
            self.assertEqual(status, 200, profile)
            self.assertEqual(profile["session_ttl"], 0)
            cookie = self.session_cookie(headers)
            self.assertEqual(f"{cookie.key}={cookie.value}", self.cookie)
            max_age = cookie["max-age"]
            self.assertGreater(int(max_age), 7776000)

            clock.return_value += 43201
            for path in ("/", "/account"):
                with self.subTest(path=path):
                    status, _, headers = self.api("GET", path, authenticated=True)
                    self.assertEqual(status, 200)
                    renewed = self.session_cookie(headers)
                    self.assertEqual(renewed.value, cookie.value)
                    self.assertEqual(renewed["max-age"], max_age)

            status, _, headers = self.api("POST", "/api/auth/logout", {}, authenticated=True)
            self.assertEqual(status, 200)
            self.assertEqual(self.session_cookie(headers)["max-age"], "0")
            self.assertFalse(self.api("GET", "/api/auth/status", authenticated=True)[1]["authenticated"])

            status, profile, headers = self.api("POST", "/api/auth/login", {
                "username": "operator", "password": self.password,
            })
            self.assertEqual(status, 200, profile)
            self.assertEqual(profile["session_ttl"], 0)
            self.assertEqual(self.session_cookie(headers)["max-age"], max_age)

    def test_first_admin_can_use_the_wizard_without_a_key_from_the_trusted_peer(self):
        self.server.settings.setup_trusted_network = IPv4Network("127.0.0.1/32")
        status, view, _ = self.api("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertEqual(view, {"authenticated": False, "setup_required": True, "setup_key_required": False})

        def submit(username):
            return self.api("POST", "/api/auth/setup", {"username": username, "password": self.password})

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(submit, ("operator", "other")))
        self.assertEqual(sorted(status for status, _, _ in results), [201, 409])
        _, view, headers = next(result for result in results if result[0] == 201)
        self.assertEqual(view["role"], "admin")
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertEqual(self.api("GET", "/api/auth/status")[1], {"authenticated": False, "setup_required": False})

    def test_forwarding_headers_do_not_enable_keyless_setup_outside_the_trusted_network(self):
        self.server.settings.setup_trusted_network = IPv4Network("10.42.0.10/32")
        spoofed = {"X-Forwarded-For": "10.42.0.10", "Forwarded": "for=10.42.0.10"}
        self.assertNotIn("setup_key_required", self.api("GET", "/api/auth/status", headers=spoofed)[1])
        credentials = {"username": "operator", "password": self.password, "trusted_peer": True}
        self.assertEqual(self.api("POST", "/api/auth/setup", credentials, headers=spoofed)[0], 403)
        self.bootstrap()

    def test_keyless_setup_rejects_a_rebound_host_and_cross_origin_writes(self):
        self.server.settings.setup_trusted_network = IPv4Network("127.0.0.1/32")
        credentials = {"username": "operator", "password": self.password}
        for headers in ({"Host": "other.invalid", "Origin": "http://other.invalid"},
                        {"Origin": "http://other.invalid"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.api("POST", "/api/auth/setup", credentials, headers=headers)[0], 403)
        self.assertTrue(self.api("GET", "/api/auth/status")[1]["setup_required"])

    def test_remember_control_is_verified_and_scoped_to_session(self):
        self.bootstrap()
        with patch("suite_control.SuiteControl") as control:
            control.return_value.read.return_value = {"settings": {}, "revision": "initial"}
            control.return_value.apply.return_value = {"settings": {}, "revision": "changed"}
            initial = self.api("GET", "/api/suite/control", authenticated=True)[1]
            self.assertFalse(initial["remembered"])
            self.assertEqual(self.api("POST", "/api/suite/control", {}, authenticated=True)[0], 403)
            self.assertEqual(self.api("POST", "/api/auth/control", {"key": "no"}, authenticated=True)[0], 403)
            status, view, _ = self.api("POST", "/api/auth/control", {"key": self.control_key}, authenticated=True)
            self.assertEqual(status, 200)
            self.assertEqual(view, {"remembered": True})
            self.assertTrue(self.api("GET", "/api/suite/control", authenticated=True)[1]["remembered"])
            self.assertEqual(self.api("POST", "/api/suite/control", {}, authenticated=True)[0], 200)
            self.assertEqual(self.api("POST", "/api/auth/control", {"forget": True}, authenticated=True)[0], 200)
            self.assertEqual(self.api("POST", "/api/suite/control", {}, authenticated=True)[0], 403)
            self.assertEqual(control.return_value.apply.call_count, 1)

    def test_first_admin_can_issue_control_access_without_the_legacy_key(self):
        self.bootstrap()
        status, profile, _ = self.api("GET", "/api/auth/status", authenticated=True)
        self.assertEqual(status, 200)
        self.assertEqual(profile["role"], "admin")
        self.assertTrue(profile["control_available"])
        self.assertFalse(profile["control_remembered"])
        issue = "/api/auth/control/issue"
        self.assertEqual(self.api("POST", issue, {"password": self.password},
                                  authenticated=True, csrf=False)[0], 403)
        self.assertEqual(self.api("POST", issue, {"password": "another password"},
                                  authenticated=True)[0], 401)
        status, access, _ = self.api("POST", issue, {"password": self.password}, authenticated=True)
        self.assertEqual(status, 200, access)
        self.assertTrue(access["control_remembered"])
        self.assertNotIn("control_fingerprint", access)
        self.assertNotIn("key", access)
        with patch("suite_control.SuiteControl") as control:
            control.return_value.apply.return_value = {"settings": {}, "revision": "owned"}
            self.assertEqual(self.api("POST", "/api/suite/control", {}, authenticated=True)[0], 200)
            self.assertEqual(self.api("POST", "/api/auth/control", {"forget": True}, authenticated=True)[0], 200)
            self.assertEqual(self.api("POST", "/api/suite/control", {}, authenticated=True)[0], 403)
            self.assertEqual(self.api("POST", "/api/suite/control", {}, authenticated=True,
                                      headers={"Authorization": "Bearer " + self.control_key})[0], 200)
            self.assertEqual(control.return_value.apply.call_count, 2)

    def test_totp_enrollment_login_challenge_and_recovery_code_replay(self):
        from auth import TOTP_PERIOD, totp_code
        import time

        self.bootstrap()
        status, setup, _ = self.api("POST", "/api/auth/totp/start", {
            "password": self.password,
        }, authenticated=True)
        self.assertEqual(status, 200)
        code = totp_code(setup["secret"], int(time.time()) // TOTP_PERIOD)
        status, enabled, _ = self.api("POST", "/api/auth/totp/confirm", {"code": code}, authenticated=True)
        self.assertEqual(status, 200, enabled)
        self.assertTrue(enabled["totp_enabled"])
        self.assertEqual(len(enabled["recovery_codes"]), 10)
        self.assertEqual(self.api("POST", "/api/auth/logout", {}, authenticated=True)[0], 200)
        credentials = {"username": "operator", "password": self.password}
        status, challenge, headers = self.api("POST", "/api/auth/login", credentials)
        self.assertEqual((status, challenge["code"]), (401, "totp_required"))
        self.assertIsNone(headers.get("Set-Cookie"))
        recovery_login = {**credentials, "code": enabled["recovery_codes"][0]}
        self.assertEqual(self.api("POST", "/api/auth/login", recovery_login)[0], 200)
        self.assertEqual(self.api("POST", "/api/auth/login", recovery_login)[0], 401)
