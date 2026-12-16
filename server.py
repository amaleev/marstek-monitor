"""Serve the monitoring UI and collect telemetry until shutdown."""

import hmac
import ipaddress
import json
import logging
import math
import os
import re
import signal
import sqlite3
import statistics
import threading
import time
from dataclasses import dataclass
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from auth import AuthError, AuthStore
from discharge import discharge_report, normal_poll_gap, numeric, retry_allowance, sample_values
from localization import language_catalog
from outage import DEFAULT_OUTAGE, estimate_outage, outage_settings
from outage_schedule import KYIV, REGIONS, ScheduleClient
from sessions import Sessions
from storage import Storage
from suite import EnergyHistory, battery_forecast, battery_summary
from web_auth import AuthHTTPMixin, AuthRateLimit, csrf_token


STATIC_ROOT = Path(__file__).with_name("static")
LANGUAGE_ROOT = STATIC_ROOT / "locales"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/dashboard-ux.css": ("dashboard-ux.css", "text/css; charset=utf-8"),
    "/overview-release.css": ("overview-release.css", "text/css; charset=utf-8"),
    "/outage.js": ("outage.js", "text/javascript; charset=utf-8"),
    "/discharge-release.css": ("discharge-release.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/auth.js": ("auth.js", "text/javascript; charset=utf-8"),
    "/auth.css": ("auth.css", "text/css; charset=utf-8"),
    "/theme.js": ("theme.js", "text/javascript; charset=utf-8"),
    "/i18n.js": ("i18n.js", "text/javascript; charset=utf-8"),
    "/language-picker.js": ("language-picker.js", "text/javascript; charset=utf-8"),
    "/language-picker.css": ("language-picker.css", "text/css; charset=utf-8"),
    "/discharge.js": ("discharge.js", "text/javascript; charset=utf-8"),
    "/discharge-coverage.js": ("discharge-coverage.js", "text/javascript; charset=utf-8"),
    "/discharge-coverage.css": ("discharge-coverage.css", "text/css; charset=utf-8"),
    "/poll-quality.js": ("poll-quality.js", "text/javascript; charset=utf-8"),
    "/icons.svg": ("icons.svg", "image/svg+xml"),
    "/device-setup.js": ("device-setup.js", "text/javascript; charset=utf-8"),
    "/device-setup.css": ("device-setup.css", "text/css; charset=utf-8"),
    "/suite.js": ("suite.js", "text/javascript; charset=utf-8"),
    "/suite.css": ("suite.css", "text/css; charset=utf-8"),
    "/favicon.png": ("favicon.png", "image/png"),
}
LOGGER = logging.getLogger("marstek")
PRIVATE_IPV4_NETWORKS = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def bounded_env(name, default, minimum, maximum, converter=float):
    value = converter(os.environ.get(name) or default)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name}: expected a value between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class Settings:
    host: str | None
    port: int
    interval: float
    timeout: float
    broadcast: str
    ble_mac: str | None
    database: Path
    web_host: str
    web_port: int
    protocol: str = "udp"
    control_token: str = ""
    auth_required: bool = False
    secure_cookie: bool = False
    setup_trusted_network: ipaddress.IPv4Network | None = None

    @classmethod
    def from_env(cls):
        host = os.environ.get("MARSTEK_HOST", "").strip()
        protocol = os.environ.get("MARSTEK_PROTOCOL", "udp").strip().lower()
        if protocol not in ("udp", "modbus"):
            raise ValueError("MARSTEK_PROTOCOL: укажи udp или modbus")
        token_file = os.environ.get("MARSTEK_CONTROL_TOKEN_FILE")
        try:
            token = Path(token_file).read_text().strip() if token_file else os.environ.get("MARSTEK_CONTROL_TOKEN", "").strip()
        except OSError as error:
            raise ValueError("Не удалось прочитать ключ управления Marstek.") from error
        if token and (not 24 <= len(token) <= 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", token)):
            raise ValueError("Ключ управления должен содержать от 24 до 128 символов.")
        broadcast = os.environ.get("MARSTEK_BROADCAST", "255.255.255.255").strip()
        ble_mac = os.environ.get("MARSTEK_BLE_MAC", "").strip()
        compact_mac = re.sub(r"[:-]", "", ble_mac)
        if compact_mac and not re.fullmatch(r"[0-9a-fA-F]{12}", compact_mac):
            raise ValueError("MARSTEK_BLE_MAC: expected a 12-digit hexadecimal MAC address")
        web_host = os.environ.get("MARSTEK_WEB_HOST", "127.0.0.1")
        trusted_sources = os.environ.get("MARSTEK_SETUP_TRUSTED_NETWORK", "").strip()
        setup_trusted_network = None
        if trusted_sources:
            try:
                setup_trusted_network = ipaddress.IPv4Network(trusted_sources)
                bind_address = ipaddress.IPv4Address(web_host)
            except ValueError as error:
                raise ValueError("MARSTEK_SETUP_TRUSTED_NETWORK требует IPv4-сеть и конкретный адрес панели.") from error
            if not any(setup_trusted_network.subnet_of(network) for network in PRIVATE_IPV4_NETWORKS) or not any(
                bind_address in network for network in PRIVATE_IPV4_NETWORKS
            ):
                raise ValueError("MARSTEK_SETUP_TRUSTED_NETWORK требует приватные адреса источника и панели.")
        return cls(
            host=str(ipaddress.IPv4Address(host)) if host else None,
            port=bounded_env("MARSTEK_PORT", 502 if protocol == "modbus" else 30000, 1, 65535, int),
            interval=bounded_env("MARSTEK_POLL_INTERVAL", 300, 1, 86400),
            timeout=bounded_env("MARSTEK_TIMEOUT", 1, 0.1, 15),
            broadcast=str(ipaddress.IPv4Address(broadcast)) if broadcast else "",
            ble_mac=compact_mac.lower() or None,
            database=Path(os.environ.get("MARSTEK_DB", "data/telemetry.sqlite3")),
            web_host=web_host,
            web_port=bounded_env("MARSTEK_WEB_PORT", 8080, 1, 65535, int),
            protocol=protocol,
            control_token=token,
            auth_required=True,
            secure_cookie=bool(bounded_env("MARSTEK_SECURE_COOKIE", 0, 0, 1, int)),
            setup_trusted_network=setup_trusted_network,
        )


def _history_options(params):
    try:
        hours = float(params.get("hours", ["24"])[0])
        points = int(params.get("points", ["600"])[0])
    except ValueError as error:
        raise ValueError("Неверный период или число точек") from error
    if not math.isfinite(hours) or not 0.25 <= hours <= 8760 or not 2 <= points <= 1200:
        raise ValueError("Допустимо от 0.25 до 8760 часов и от 2 до 1200 точек")
    keys = list(dict.fromkeys(params.get("metric", [])))
    if not keys:
        raise ValueError("Выбери хотя бы один показатель.")
    if any(not key or len(key) > 300 for key in keys):
        raise ValueError("Укажи корректные имена показателей.")
    return hours, points, keys


def history_options(query):
    return _history_options(parse_qs(query, keep_blank_values=True))


def history_range(query, now):
    return _history_range(parse_qs(query, keep_blank_values=True), now)


def _history_range(params, now, store=None):
    hours, points, keys = _history_options(params)
    end, = params.get("end", [now])
    end = float(end)
    if not 0 < end <= now + 10:
        raise ValueError("Укажи корректную границу истории.")
    if sum(key in params for key in ("hours", "scope", "start")) > 1:
        raise ValueError("Выбери один способ задания периода.")
    if "scope" in params:
        if params["scope"] != ["all"]:
            raise ValueError("Неизвестный период истории.")
        first = store.history_bounds()["first"]
        start = first if first is not None and first < end else end - 1
    elif "start" in params:
        start, = params["start"]
        start = float(start)
        if not 0 <= start < end:
            raise ValueError("Укажи корректное начало периода.")
    else:
        start = end - hours * 3600
    return start, end, points, keys


def discharge_options(query, now):
    params = parse_qs(query, keep_blank_values=True, max_num_fields=2)
    try:
        start, = params.get("start", [])
        end, = params.get("end", [now])
        start, end = float(start), float(end)
    except ValueError as error:
        raise ValueError("Укажи начало и конец периода замера.") from error
    if not (0 <= start < end <= now + 10 and end - start <= 31 * 86400):
        raise ValueError("Выбери период до 31 дня с корректными датами начала и окончания.")
    return start, end


def forecast_limits(params):
    try:
        reserve = float(params.get("reserve", ["12"])[0])
        target = float(params.get("target", ["100"])[0])
    except ValueError as error:
        raise ValueError("Укажи порог разряда и цель заряда в процентах.") from error
    if not 0 <= reserve < target <= 100:
        raise ValueError("Цель заряда должна быть выше порога разряда в диапазоне 0–100 %.")
    return reserve, target


def polling_interval(data):
    value = data.get("interval") if isinstance(data, dict) else None
    if type(value) not in (int, float) or not 1 <= value <= 86400:
        raise ValueError("Укажи интервал от 1 до 86 400 секунд.")
    return value


def station_address(data, protocol="udp"):
    host = data.get("host") if isinstance(data, dict) else None
    try:
        address = ipaddress.IPv4Address(host.strip()) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or address.is_unspecified or address.is_multicast or int(address) == 2**32 - 1:
        raise ValueError("Укажи IPv4-адрес станции или её адрес в VPN.")
    port = data.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        transport = "TCP" if protocol == "modbus" else "UDP"
        raise ValueError(f"Укажи {transport}-порт от 1 до 65 535.")
    return str(address), port


class DeviceCheckError(Exception):
    pass


class ControlRequestError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def power_quality(store, now, interval):
    readings = list(store.readings("ES.GetStatus", now - 900, now))
    good = [row for row in readings if sample_values(row[1]) is not None]
    gaps = [right[0] - left[0] for left, right in zip(good, good[1:])]
    lost = len(readings) - len(good)
    incomplete = sum(row[1] is not None for row in readings) - len(good)
    downtime = 0
    for left, right in zip(readings, readings[1:]):
        old_trace, trace = left[3], right[3]
        if old_trace is not None and trace is not None and old_trace[0] == trace[0]:
            lost += max(0, trace[1] - old_trace[1] - 1)
        scheduled = left[2] or interval
        elapsed = right[0] - left[0]
        retry = retry_allowance(old_trace, trace) or 0
        if elapsed > normal_poll_gap(scheduled) + retry:
            downtime += elapsed - scheduled - retry
    if readings:
        elapsed = now - readings[-1][0]
        if elapsed > normal_poll_gap(interval):
            downtime += elapsed - interval
    quality = {
        "interval": interval, "window_seconds": 900, "received": len(good), "missed": lost,
        "incomplete": incomplete, "downtime_seconds": downtime if readings else None,
        "recovered": sum(bool(trace[3]) for _, _, _, trace in good if trace is not None and len(trace) > 3),
        "median_seconds": statistics.median(gaps) if gaps else None,
        "max_seconds": max(gaps) if gaps else None,
    }
    details = [trace for _, _, _, trace in readings if trace is not None and len(trace) > 6]
    if details:
        quality["attempts_detail"] = {
            "cycles": len(details),
            "timeouts": sum(trace[6].count("timeout") for trace in details),
            "transport_errors": sum(trace[6].count("transport") for trace in details),
            "protocol_errors": sum(trace[6].count("protocol") for trace in details),
            "retries": sum(max(0, trace[5] - 1) for trace in details),
        }
    return quality


class PollingSchedule:
    def __init__(self, store, default, initial_station=None, *, protocol="udp"):
        self.store = store
        self.protocol = protocol
        self.interval = store.get_poll_interval(default)
        self.device = store.get_station(protocol) or initial_station
        self.condition = threading.Condition()
        self.device_io = threading.RLock()
        self.revision = 0
        self.stopped = False

    def snapshot(self):
        with self.condition:
            return self.interval, self.revision, self.stopped

    def collection_snapshot(self):
        with self.condition:
            return self.interval, self.revision, self.stopped, self.device

    def station(self):
        with self.condition:
            return self.device

    def update_station(self, address, reset_health):
        with self.device_io, self.condition:
            self.store.set_station(*address, protocol=self.protocol)
            if self.device != address:
                self.device = address
                reset_health()
                self.revision += 1
                self.condition.notify_all()

    def update(self, interval):
        with self.condition:
            self.store.set_poll_interval(interval)
            if interval != self.interval:
                self.interval = interval
                self.revision += 1
                self.condition.notify_all()

    def wait(self, revision, duration):
        with self.condition:
            self.condition.wait_for(lambda: self.stopped or self.revision != revision, duration)

    def stop(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()


class TelemetryHealth:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.started_at = time.monotonic()
            self.power_attempted = False
            self.last_power_at = self.last_power_monotonic = None
            self.failure = None

    def power_recorded(self, timestamp):
        with self.lock:
            self.power_attempted = True
            if timestamp is not None:
                self.last_power_at = timestamp
                self.last_power_monotonic = time.monotonic()
                self.failure = None

    def failed(self, status):
        with self.lock:
            self.failure = status

    def readiness(self, interval, timeout):
        stale_after = max(15, 3 * interval + 2 * timeout + 2)
        with self.lock:
            anchor = self.last_power_monotonic if self.last_power_monotonic is not None else self.started_at
            if self.failure:
                status = self.failure
            elif time.monotonic() - anchor > stale_after:
                status = "stale"
            elif self.last_power_at is not None:
                status = "ready"
            else:
                status = "waiting_for_power" if self.power_attempted else "starting"
            return {"ok": status == "ready", "status": status,
                    "last_power_at": self.last_power_at, "stale_after_seconds": stale_after}


def has_power(result):
    if result is None:
        return False
    fields = (result.get(name) for name in ("offgrid_power", "ongrid_power", "bat_power"))
    return any(type(value) is int or (type(value) is float and math.isfinite(value)) for value in fields)


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, settings, store, polling):
        self.settings = settings
        self.store = store
        self.polling = polling
        self.auth = AuthStore(settings.database) if getattr(settings, "auth_required", False) else None
        if self.auth is not None:
            self.auth.setup_key()
        self.auth_rate = AuthRateLimit()
        self.telemetry_health = TelemetryHealth()
        self.sessions = Sessions(store, settings.interval)
        self.outage_client = ScheduleClient()
        self.control_cache = None
        self.energy_lock = threading.Lock()
        self.energy_cache = {}
        super().__init__((settings.web_host, settings.web_port), MonitorHandler)

    def energy_history(self, zone, now, interval, rated):
        with self.energy_lock:
            if zone.key not in self.energy_cache:
                if len(self.energy_cache) == 2:
                    del self.energy_cache[next(iter(self.energy_cache))]
                self.energy_cache[zone.key] = EnergyHistory(zone)
            history = self.energy_cache[zone.key]
            for row_id, timestamp, values, cadence, trace in self.store.power_readings_after(history.last_id):
                history.add(row_id, timestamp, values, cadence or interval, trace)
            return history.result(now, rated)


class MonitorHandler(AuthHTTPMixin, BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        expected_unready = code == 503 and self.path.partition("?")[0] == "/api/ready"
        if str(code).startswith("5") and not expected_unready:
            super().log_request(code, size)

    def auth_static_page(self):
        return (STATIC_ROOT / "auth.html").read_bytes()

    def send_body(self, status, body, content_type, *, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if getattr(self, "response_cookie", None):
            self.send_header("Set-Cookie", self.response_cookie)
            self.response_cookie = None
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_body(status, body, "application/json; charset=utf-8")

    def same_origin(self):
        origin = self.headers.get("Origin")
        host = self.headers.get("Host")
        return (self.headers.get("Sec-Fetch-Site") not in ("cross-site", "same-site")
                and (not origin or origin in (f"http://{host}", f"https://{host}")))

    def handle_json_write(self, handler, status, limit):
        if not self.same_origin():
            self.send_json(403, {"error": "Настройки доступны на странице монитора."})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "Ожидается JSON."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= limit:
                raise ValueError("Недопустимый размер запроса.")
            self.connection.settimeout(5)
            self.send_json(status, handler(json.loads(self.rfile.read(length))))
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            self.send_json(400, {"error": "Неверный JSON."})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        except AuthError as error:
            self.send_json(error.status, {"error": str(error), "code": error.code})
        except DeviceCheckError as error:
            self.send_json(502, {"error": str(error)})
        except ControlRequestError as error:
            self.send_json(error.code, {"error": str(error)})
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            LOGGER.exception("Ошибка сохранения данных")
            self.send_json(500, {"error": "Не удалось сохранить данные."})

    def update_interval(self, data):
        interval = polling_interval(data)
        self.server.polling.update(interval)
        return {"interval": interval}

    def update_outage(self, data):
        config = outage_settings(data)
        self.server.store.set_outage_settings(config)
        return {"settings": config}

    def outage_status(self, query):
        config = self.server.store.get_outage_settings() or DEFAULT_OUTAGE
        response = {"settings": config, "regions": REGIONS, "status": config["mode"],
                    "sources": [], "forecast": None, "forecast_stale": False, "days": [], "schedule_timezone": None}
        now = time.time()
        if config["mode"] == "off":
            return {**response, "server_time": now}

        reserve, target = forecast_limits(parse_qs(query, keep_blank_values=True, max_num_fields=2))
        if config["mode"] == "auto":
            location = config["region"], config["queue"]
            schedule = self.server.outage_client.schedule(*location, now)
            day = datetime.fromtimestamp(now, KYIV).date()
            now = time.time()
            crossed_midnight = datetime.fromtimestamp(now, KYIV).date() != day
            window_expired = schedule["windows"] and schedule["windows"][0][1] <= now
            if crossed_midnight or window_expired:
                schedule = self.server.outage_client.schedule(*location, now)
            response.update(days=schedule["days"], schedule_timezone=KYIV.key,
                            forecast_stale=schedule.get("forecast_stale", False))
        else:
            window = (config["start"], config["end"])
            schedule = {"status": "ready" if window[1] > now else "ended", "sources": [],
                        "windows": [window] if window[1] > now else []}
        uncertain_end = schedule.get("uncertain_end", False)
        response.update(status=schedule["status"], sources=schedule["sources"],
                        uncertain_end=uncertain_end, server_time=now)
        if schedule["windows"]:
            interval, _, _ = self.server.polling.snapshot()
            response["forecast"] = estimate_outage(
                self.server.store.latest(), now, interval, reserve, target,
                schedule["windows"][0], config["load_w"], uncertain_end=uncertain_end,
                power_readings=lambda start, end: self.server.store.readings("ES.GetStatus", start, end),
            )
        return response

    def device_info(self):
        settings = self.server.settings
        host, port = self.server.polling.station() or (settings.host, settings.port)
        return {"host": host, "port": port, "configured": host is not None, "managed": False,
                "protocol": settings.protocol}

    def update_device(self, data):
        address = station_address(data, self.server.settings.protocol)
        self.server.polling.update_station(address, self.server.telemetry_health.reset)
        return self.device_info()

    def check_device(self, data):
        from collector import ProtocolError

        settings = self.server.settings
        address = station_address(data, settings.protocol)
        collector = make_collector(address, settings, settings.interval, check=True)
        protocol = "Modbus TCP" if settings.protocol == "modbus" else "Local API"
        try:
            with self.server.polling.device_io:
                result = collector.check_connection()
        except (OSError, ProtocolError) as error:
            raise DeviceCheckError(f"Нет ответа {protocol}. Проверь IP, порт и доступ из сети монитора.") from error
        soc = numeric(result.get("bat_soc"))
        if not has_power(result) and soc is None:
            raise DeviceCheckError(f"{protocol} не вернул показания мощности или заряда.")
        return {"ok": True, **({"soc": soc} if soc is not None and 0 <= soc <= 100 else {})}

    def suite_summary(self, query):
        params = parse_qs(query, keep_blank_values=True)
        reserve, target = forecast_limits(params)
        zone = None
        if params.get("energy") == ["1"]:
            try:
                zone = ZoneInfo(params.get("timezone", ["UTC"])[0])
            except (ValueError, ZoneInfoNotFoundError) as error:
                raise ValueError("Неизвестный часовой пояс.") from error
        interval, _, _ = self.server.polling.snapshot()
        latest = self.server.store.latest()
        metrics = latest["metrics"]
        now = time.time()
        power_available = latest["methods"].get("ES.GetStatus", {}).get("state") == "ok"
        summary = battery_summary(metrics, now, interval=interval, reserve=reserve, target=target,
                                  power_available=power_available)
        if zone is not None:
            rated = numeric(metrics.get("ES.GetStatus.bat_cap", {}).get("value"))
            summary["energy_history"] = self.server.energy_history(zone, now, interval, rated)
        return summary

    def suite_control(self, data=None, *, writing=False):
        from collector import ProtocolError
        from suite_control import ControlConflict, ControlUnavailable, ControlWriteUncertain, SuiteControl

        settings, polling = self.server.settings, self.server.polling
        token = settings.control_token
        if writing:
            if not token:
                raise ControlRequestError(403, "Управление станцией отключено на сервере.")
            expected = ("Bearer " + token).encode()
            if not self.remembered_control() and not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
                raise ControlRequestError(403, "Введите ключ управления станцией.")
        if settings.protocol != "modbus":
            raise ControlRequestError(404, "Управление доступно через Modbus TCP.")
        # Prevent a connection setting change between checking the station and
        # a write. The same lock also serializes ordinary telemetry reads.
        if not polling.device_io.acquire(timeout=min(settings.timeout, 3)):
            raise ControlRequestError(503, "Станция занята опросом. Попробуй ещё раз.")
        try:
            address = polling.station()
            if not address or not address[0]:
                raise ControlRequestError(503, "Сначала настрой подключение к станции.")
            cache = self.server.control_cache
            if not writing and cache and cache[0] == address and time.monotonic() - cache[1] < 15:
                return cache[2] if self.server.auth is None else {**cache[2], "remembered": self.remembered_control()}
            control = SuiteControl(*address, settings.timeout, lock=polling.device_io)
            if writing:
                self.server.control_cache = None
                updated = control.apply(data)
            else:
                updated = control.read()
            updated["enabled"] = bool(token)
            if "settings" in updated:
                self.server.control_cache = (address, time.monotonic(), updated)
            return updated if self.server.auth is None else {**updated, "remembered": self.remembered_control()}
        except ControlConflict as error:
            raise ControlRequestError(409, str(error)) from error
        except ControlWriteUncertain as error:
            raise ControlRequestError(502, str(error)) from error
        except (OSError, ProtocolError, ControlUnavailable) as error:
            raise ControlRequestError(503, str(error) or "Устройство не ответило на запрос управления.") from error
        finally:
            polling.device_io.release()

    def do_PUT(self):
        if not self.authorize_write():
            return
        if self.path == "/api/settings":
            self.handle_json_write(self.update_interval, 200, 1024)
        elif self.path == "/api/device":
            self.handle_json_write(self.update_device, 200, 1024)
        elif self.path == "/api/outage":
            self.handle_json_write(self.update_outage, 200, 1024)
        else:
            self.send_json(404, {"error": "Страница не найдена"})

    def do_POST(self):
        if self.auth_post(self.path) or not self.authorize_write():
            return
        if self.path == "/api/discharge/sessions":
            self.handle_json_write(lambda data: {"session": self.server.sessions.save(data)}, 201, 8192)
        elif self.path == "/api/device/check":
            self.handle_json_write(self.check_device, 200, 1024)
        elif self.path == "/api/suite/control":
            self.handle_json_write(lambda data: self.suite_control(data, writing=True), 200, 4096)
        else:
            self.send_json(404, {"error": "Страница не найдена"})

    def do_DELETE(self):
        if not self.authorize_write():
            return
        prefix = "/api/discharge/sessions/"
        if not self.path.startswith(prefix):
            self.send_json(404, {"error": "Страница не найдена"})
            return
        if not self.same_origin():
            self.send_json(403, {"error": "Удаление доступно на странице монитора."})
            return
        try:
            identifier = self.path.removeprefix(prefix)
            if not re.fullmatch(r"[1-9][0-9]{0,18}", identifier):
                raise ValueError("Неверный идентификатор теста.")
            if self.server.sessions.delete(int(identifier)):
                self.send_json(200, {"deleted": True})
            else:
                self.send_json(404, {"error": "Сохранённый тест не найден."})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            LOGGER.exception("Ошибка удаления теста")
            self.send_json(500, {"error": "Не удалось удалить тест."})

    def send_csv(self, header, rows):
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="marstek-history-raw.csv"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(header)
            for row in rows:
                self.wfile.write(row)

    def do_GET(self):
        try:
            url = urlsplit(self.path)
            if self.auth_read(url.path):
                return
            if url.path == "/api/health":
                self.send_json(200, {"ok": True})
            elif url.path == "/language-catalog.js":
                catalog = language_catalog(LANGUAGE_ROOT, self.headers.get("Cookie", ""), self.headers.get("Accept-Language", ""))
                source = "window.MarstekLanguage = " + json.dumps(catalog, ensure_ascii=False, separators=(",", ":")) + ";\n"
                self.send_body(200, source.encode(), "text/javascript; charset=utf-8",
                               headers={"Vary": "Cookie, Accept-Language"})
            elif url.path == "/api/device":
                self.send_json(200, self.device_info())
            elif url.path == "/api/outage":
                self.send_json(200, self.outage_status(url.query))
            elif url.path == "/api/ready":
                interval, _, _, station = self.server.polling.collection_snapshot()
                readiness = self.server.telemetry_health.readiness(interval, self.server.settings.timeout)
                if station is not None and station[0] is None:
                    readiness.update(ok=False, status="setup_required")
                if self.server.auth is not None and self.browser_account is None:
                    readiness = {"ok": readiness["ok"], "status": readiness["status"]}
                self.send_json(200 if readiness["ok"] else 503, readiness)
            elif url.path == "/api/latest":
                settings = self.server.settings
                latest = self.server.store.latest()
                interval, _, _, station = self.server.polling.collection_snapshot()
                host, port = station or (settings.host, settings.port)
                now = time.time()
                latest.update(server_time=now, host=host, port=port, interval=interval, protocol=settings.protocol)
                params = parse_qs(url.query, keep_blank_values=True)
                if params.get("forecast") == ["1"]:
                    reserve, target = forecast_limits(params)
                    power_available = latest["methods"].get("ES.GetStatus", {}).get("state") == "ok"
                    latest["battery_forecast"] = battery_forecast(latest["metrics"], now, interval=interval,
                                                                 reserve=reserve, target=target,
                                                                 power_available=power_available)
                self.send_json(200, latest)
            elif url.path == "/api/history/bounds":
                self.send_json(200, self.server.store.history_bounds())
            elif url.path in ("/api/history", "/api/history.csv"):
                params = parse_qs(url.query, keep_blank_values=True)
                store = self.server.store
                start, end, points, keys = _history_range(params, time.time(), store)
                calendar = "start" in params or "scope" in params
                if url.path.endswith(".csv"):
                    stop = math.nextafter(end, -math.inf) if calendar else end
                    self.send_csv(*store.history_csv(keys, start, stop))
                else:
                    history = store.history_chart(keys, start, end, points, calendar=calendar)
                    self.send_json(200, {"start": start, "end": end, **history})
            elif url.path == "/api/poll/quality":
                interval, _, _ = self.server.polling.snapshot()
                self.send_json(200, power_quality(self.server.store, time.time(), interval))
            elif url.path == "/api/suite/summary":
                self.send_json(200, self.suite_summary(url.query))
            elif url.path == "/api/suite/control":
                self.send_json(200, self.suite_control())
            elif url.path == "/api/discharge/sessions":
                self.send_json(200, {"sessions": self.server.sessions.list()})
            elif url.path == "/api/discharge":
                start, end = discharge_options(url.query, time.time())
                samples = self.server.store.readings("ES.GetStatus", start, end)
                report = discharge_report(samples, start, end, self.server.settings.interval)
                self.send_json(200, report)
            elif url.path in STATIC_FILES:
                filename, content_type = STATIC_FILES[url.path]
                body = (STATIC_ROOT / filename).read_bytes()
                if url.path == "/" and self.server.auth is not None:
                    token = csrf_token(self.browser_token).encode()
                    body = body.replace(b'name="marstek-csrf" content=""',
                                        b'name="marstek-csrf" content="' + token + b'"', 1)
                self.send_body(200, body, content_type)
            else:
                self.send_json(404, {"error": "Страница не найдена"})
        except KeyError:
            self.send_json(400, {"error": "Неизвестный параметр"})
        except ControlRequestError as error:
            self.send_json(error.code, {"error": str(error)})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            LOGGER.exception("Ошибка HTTP")
            self.send_json(500, {"error": "Ошибка приложения"})

    do_HEAD = do_GET


def make_collector(station, settings, interval, *, check=False):
    timeout = min(settings.timeout, 3) if check else settings.timeout
    if settings.protocol == "modbus":
        from modbus import ModbusCollector

        return ModbusCollector(*station, timeout, poll_interval=interval)
    from collector import Collector

    return Collector(*station, timeout, broadcast="" if check else settings.broadcast,
                     ble_mac=None if check else settings.ble_mac, poll_interval=interval)


def serialized_readings(collector, cycle, deadline, lock):
    if lock is None:
        yield from collector.readings(cycle, deadline=deadline)
        return
    if not lock.acquire(timeout=max(0, deadline - time.monotonic() - 0.15)):
        collector.last_read_attempts = 0
        collector.last_read_retried = False
        collector.last_read_failures = []
        error = "Опрос мощности пропущен, пока станция обрабатывала запрос управления."
        yield "ES.GetStatus", None, error
        yield "Computed", None, error
        return
    try:
        yield from collector.readings(cycle, deadline=deadline)
    finally:
        lock.release()


def collect(collector, storage, polling, telemetry_health, *, settings=None):
    lock = polling.device_io if settings is not None and settings.protocol == "modbus" else None
    cycle = 0
    run_id = uuid4().hex
    active_station = None
    while True:
        interval, revision, stopped, station = polling.collection_snapshot()
        if stopped:
            return
        if settings is not None and not station[0]:
            polling.wait(revision, None)
            continue
        if settings is not None and station != active_station:
            collector = make_collector(station, settings, interval)
            active_station = station
            cycle, run_id = 0, uuid4().hex
        collector.poll_interval = interval
        started = time.monotonic()
        started_at = time.time()
        deadline = started + interval
        power_timestamp, power_trace = None, None
        try:
            with closing(serialized_readings(collector, cycle, deadline, lock)) as readings:
                for method, result, error in readings:
                    timestamp, trace = time.time(), None
                    if method == "ES.GetStatus":
                        trace = (run_id, cycle, collector.retry_seconds, collector.last_read_retried,
                                 started_at, collector.last_read_attempts)
                        failures = getattr(collector, "last_read_failures", None)
                        if failures is not None:
                            trace += (failures,)
                        power_timestamp, power_trace = timestamp, trace
                    elif method == "Computed" and power_timestamp is not None:
                        timestamp, trace = power_timestamp, power_trace
                    with polling.condition:
                        _, current_revision, stopped, current_station = polling.collection_snapshot()
                        if station != current_station:
                            break
                        storage.record(method, timestamp, result, error, interval=interval, poll_trace=trace)
                        if method == "ES.GetStatus":
                            telemetry_health.power_recorded(timestamp if error is None and has_power(result) else None)
                    if stopped or current_revision != revision:
                        break
        except sqlite3.Error:
            telemetry_health.failed("write_error")
            LOGGER.exception("Ошибка записи телеметрии")
        except Exception:
            telemetry_health.failed("collector_error")
            LOGGER.exception("Ошибка сбора телеметрии")
        cycle += 1
        polling.wait(revision, max(0.1, deadline - time.monotonic()))


def main():
    from collector import METRICS
    from modbus import MODBUS_METRICS

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = Settings.from_env()
    except ValueError as error:
        raise SystemExit(str(error)) from error
    catalog = {**METRICS, **MODBUS_METRICS}
    methods = {".".join(key.split(".")[:2]) if not key.startswith("Computed.") else "Computed"
               for key in catalog}
    os.umask(0o077)
    storage = Storage(settings.database, catalog, methods)
    settings.database.chmod(0o600)
    polling = PollingSchedule(storage, settings.interval, (settings.host, settings.port), protocol=settings.protocol)

    def request_stop(_signal, _frame):
        polling.stop()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    with MonitorHTTPServer(settings, storage, polling) as server:
        server.timeout = 0.5
        worker = threading.Thread(target=collect, args=(None, storage, polling, server.telemetry_health),
                                  kwargs={"settings": settings}, daemon=True, name="telemetry")
        worker.start()
        host, port = polling.station()
        protocol = "Modbus TCP" if settings.protocol == "modbus" else "UDP"
        LOGGER.info("HTTP %s:%d · %s · период %g с", settings.web_host, settings.web_port,
                    f"Marstek {host}:{port} ({protocol})" if host else "ожидается настройка подключения", polling.interval)
        while not polling.snapshot()[2]:
            server.handle_request()
        worker.join(timeout=2 * settings.timeout + 2)


if __name__ == "__main__":
    main()
