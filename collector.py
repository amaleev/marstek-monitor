"""Read-only UDP client for Marstek Local API (revision 3.1.2)."""

import json
import logging
import math
import re
import socket
import time


POWER = "Мощность и энергия"
BATTERY = "Батарея"
DEVICE = "Устройство"
NETWORK = "Сеть"
SOLAR = "Солнечные входы"
METER = "Счётчик и режим"
LOGGER = logging.getLogger(__name__)


def metric(label, unit="", kind="number"):
    return {"label": label, "unit": unit, "kind": kind}


def group_metrics(method, group, fields):
    return {f"{method}.{name}": {**meta, "group": group} for name, meta in fields.items()}


PHASE_METRICS = {
    "ct_state": metric("Состояние подключения счётчика"),
    "a_power": metric("Мощность фазы A", "Вт"),
    "b_power": metric("Мощность фазы B", "Вт"),
    "c_power": metric("Мощность фазы C", "Вт"),
    "total_power": metric("Суммарная мощность счётчика", "Вт"),
    "input_energy": metric("Энергия импорта по счётчику", "× 0,1 Вт·ч"),
    "output_energy": metric("Энергия экспорта по счётчику", "× 0,1 Вт·ч"),
}
PV_FIELDS = {
    "pv_power": metric("Мощность солнечных входов", "Вт"),
    "pv_voltage": metric("Напряжение солнечных входов", "В"),
    "pv_current": metric("Ток солнечных входов", "А"),
    "PV_state": metric("Состояние солнечных входов"),
}
for channel in range(1, 5):
    PV_FIELDS.update({
        f"pv{channel}_power": metric(f"Мощность PV{channel}", "Вт"),
        f"pv{channel}_voltage": metric(f"Напряжение PV{channel}", "В"),
        f"pv{channel}_current": metric(f"Ток PV{channel}", "А"),
        f"pv{channel}_state": metric(f"Состояние PV{channel}"),
    })

METRICS = {
    **group_metrics("Bat.GetStatus", BATTERY, {
        "soc": metric("Заряд батареи", "%"),
        "bat_capacity": metric("Остаток энергии", "Вт·ч"),
        "rated_capacity": metric("Номинальная ёмкость", "Вт·ч"),
        "bat_temp": metric("Температура батареи", "°C"),
        "charg_flag": metric("Заряд разрешён", kind="boolean"),
        "dischrg_flag": metric("Разряд разрешён", kind="boolean"),
    }),
    **group_metrics("ES.GetStatus", POWER, {
        "bat_soc": metric("Заряд батареи (ES)", "%"),
        "bat_cap": metric("Полная ёмкость (ES)", "Вт·ч"),
        "pv_power": metric("Солнечная мощность", "Вт"),
        "ongrid_power": metric("Мощность сети", "Вт"),
        "offgrid_power": metric("Мощность BACKUP", "Вт"),
        "bat_power": metric("Мощность батареи (API)", "Вт"),
        "total_pv_energy": metric("Суммарная солнечная энергия", "× 0,01 кВт·ч"),
        "total_grid_output_energy": metric("Энергия, отданная в сеть", "Вт·ч"),
        "total_grid_input_energy": metric("Энергия, полученная из сети", "Вт·ч"),
        "total_load_energy": metric("Суммарная энергия нагрузки", "Вт·ч"),
    }),
    **group_metrics("Computed", POWER, {
        "battery_power": metric("Мощность батареи по балансу", "Вт"),
    }),
    **group_metrics("ES.GetMode", METER, {
        "mode": metric("Режим работы", kind="text"),
        "ongrid_power": metric("Мощность сети (режим)", "Вт"),
        "offgrid_power": metric("Мощность BACKUP (режим)", "Вт"),
        "bat_soc": metric("Заряд батареи (режим)", "%"),
        **PHASE_METRICS,
    }),
    **group_metrics("EM.GetStatus", METER, PHASE_METRICS),
    **group_metrics("PV.GetStatus", SOLAR, PV_FIELDS),
    **group_metrics("Marstek.GetDevice", DEVICE, {
        "device": metric("Модель", kind="text"),
        "ver": metric("Версия прошивки"),
        "ble_mac": metric("MAC Bluetooth устройства", kind="text"),
        "wifi_mac": metric("MAC Wi-Fi устройства", kind="text"),
        "wifi_name": metric("Сеть Wi-Fi устройства", kind="text"),
        "ip": metric("IP-адрес устройства", kind="text"),
    }),
    **group_metrics("Wifi.GetStatus", NETWORK, {
        "wifi_mac": metric("MAC Wi-Fi", kind="text"),
        "ssid": metric("Имя сети (SSID)", kind="text"),
        "rssi": metric("Сигнал Wi-Fi", "дБм"),
        "sta_ip": metric("IP-адрес Wi-Fi", kind="text"),
        "sta_gate": metric("Шлюз Wi-Fi", kind="text"),
        "sta_mask": metric("Маска подсети", kind="text"),
        "sta_dns": metric("DNS Wi-Fi", kind="text"),
    }),
    **group_metrics("BLE.GetStatus", NETWORK, {
        "state": metric("Состояние Bluetooth", kind="text"),
        "ble_mac": metric("MAC Bluetooth", kind="text"),
    }),
}

SLOW_METHODS = (
    ("ES.GetMode", 30),
    ("EM.GetStatus", 60),
    ("Wifi.GetStatus", 300),
    ("BLE.GetStatus", 300),
    ("Marstek.GetDevice", 600),
)
NO_SOLAR_MODELS = {"venusc", "venuse", "venuse2.0", "venuse3.0", "venusemini"}
POWER_METHOD = "ES.GetStatus"
TIME_BEFORE_NEXT_POLL = 0.1


class ProtocolError(Exception):
    """The device returned an RPC error or a malformed response."""


class RetryDeadline(TimeoutError):
    """A retry had insufficient time to send a datagram."""


def normalize_mac(value):
    if isinstance(value, str):
        mac = value.replace(":", "").replace("-", "").lower()
        if re.fullmatch(r"[a-f0-9]{12}", mac):
            return mac
    return None


def reject_json_constant(value):
    raise ValueError(f"Недопустимое число JSON: {value}")


def parse_finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        return reject_json_constant(value)
    return number


def battery_power(status):
    values = [status.get(field) for field in ("pv_power", "ongrid_power", "offgrid_power")]
    if any(type(value) not in (int, float) for value in values):
        return None
    pv, grid, backup = values
    try:
        power = pv - grid - backup
        return power if math.isfinite(power) else None
    except OverflowError:
        return None


class Collector:
    def __init__(
        self, host, port, timeout, broadcast="255.255.255.255", ble_mac=None,
        *, poll_interval=30, request_spacing=1.0,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.broadcast = broadcast
        self.ble_mac = normalize_mac(ble_mac)
        if ble_mac and self.ble_mac is None:
            raise ValueError("MAC Bluetooth должен содержать 12 шестнадцатеричных цифр")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Интервал опроса должен быть положительным")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Таймаут UDP должен быть положительным")
        self.poll_interval = poll_interval
        self.request_spacing = request_spacing
        self.last_request = -math.inf
        self.retry_seconds = 0.0
        self.last_read_retried = False
        self.last_read_attempts = 0
        self.last_method_attempt = {}
        self.request_id = 0
        self.model = ""
        self.solar_supported = False

    def check_connection(self):
        self._reset_read_trace()
        return self._request_with_retry(POWER_METHOD, {"id": 0}, self.host)

    def _reset_read_trace(self):
        self.last_read_retried = False
        self.last_read_attempts = 0

    def readings(self, cycle, *, deadline=math.inf):
        """Read power first and fit secondary methods before the next power deadline."""
        # Reserve enough time for both attempts and the spacing before the next power query.
        exchange_budget = 2 * max(self.timeout, self.request_spacing)
        protect_deadline = self.poll_interval >= exchange_budget + self.request_spacing + 0.1
        auxiliary = self._due_auxiliary()
        if self.poll_interval < 5 or not protect_deadline:
            # At very short cadences there is no full spare slot. Keep other metrics
            # available with at most one secondary read per cycle.
            auxiliary = auxiliary[:1]
        methods = (POWER_METHOD, *auxiliary)
        power_deadline = deadline if math.isfinite(deadline) else time.monotonic() + self.poll_interval
        try:
            ip = socket.gethostbyname(self.host)
        except OSError as exc:
            for method in methods:
                self._reset_read_trace()
                self.last_method_attempt[method] = time.monotonic()
                yield method, None, str(exc)
                if method == POWER_METHOD:
                    yield "Computed", None, str(exc)
            return

        power_failed = False
        for method in methods:
            if method != POWER_METHOD and protect_deadline:
                ready = max(time.monotonic(), self.last_request + self.request_spacing)
                # An initial discovery can wake firmware that ignored the first power read.
                needs_wakeup = cycle == 0 and power_failed and method == "Marstek.GetDevice" and self.ble_mac
                if ready + exchange_budget > deadline and not needs_wakeup:
                    break
            self._reset_read_trace()
            try:
                result = self._read(method, ip, deadline=power_deadline if method == POWER_METHOD else None)
            except TimeoutError:
                result, error = None, f"Нет ответа от {ip}:{self.port}/UDP"
            except (OSError, ProtocolError) as exc:
                result, error = None, str(exc)
            else:
                error = None
            self.last_method_attempt[method] = time.monotonic()
            yield method, result, error
            if method == POWER_METHOD:
                power_failed = result is None
                computed = {"battery_power": battery_power(result)} if result is not None else None
                yield "Computed", computed, error

    def _due_auxiliary(self):
        """Run the most overdue secondary methods first."""
        intervals = {"Bat.GetStatus": max(15, self.poll_interval)}
        if self.ble_mac and "Marstek.GetDevice" not in self.last_method_attempt:
            intervals = {"Marstek.GetDevice": 600, **intervals}
        intervals.update(SLOW_METHODS)
        intervals["PV.GetStatus"] = 30 if self.solar_supported else 300
        due = ((self.last_method_attempt.get(method, -math.inf) + delay, method)
               for method, delay in intervals.items())
        now = time.monotonic()
        return [method for deadline, method in sorted(due, key=lambda item: item[0]) if deadline <= now]

    def _read(self, method, ip, *, deadline=None):
        if method == "Marstek.GetDevice":
            result = self._discover(ip)
            self.ble_mac = normalize_mac(result.get("ble_mac")) or self.ble_mac
            model = result.get("device")
            if isinstance(model, str):
                self.model = "".join(model.lower().split())
                if self.model in NO_SOLAR_MODELS:
                    self.solar_supported = False
            return result
        if method == "PV.GetStatus" and self.model in NO_SOLAR_MODELS:
            raise ProtocolError("Солнечные входы не предусмотрены для этой модели")

        result = self._request_with_retry(method, {"id": 0}, ip, deadline=deadline)
        if method == "BLE.GetStatus":
            self.ble_mac = normalize_mac(result.get("ble_mac")) or self.ble_mac
        if method == "PV.GetStatus":
            self.solar_supported = True
        return result

    def _discover(self, ip):
        method = "Marstek.GetDevice"
        if self.ble_mac:
            known_mac = {"ble_mac": self.ble_mac}
            if not self.broadcast:
                return self._request_with_retry(method, known_mac, ip)
            try:
                return self._request(method, known_mac, ip)
            except TimeoutError:
                return self._retry_request(method, {"ble_mac": "0"}, ip, destination=self.broadcast)
            except OSError:
                pass
        return self._request_with_retry(method, {"ble_mac": "0"}, ip, destination=self.broadcast or None)

    def _request_with_retry(self, method, params, ip, *, destination=None, deadline=None):
        try:
            return self._request(method, params, ip, destination=destination)
        except TimeoutError:
            started = self.last_request
            try:
                return self._retry_request(method, params, ip, destination=destination)
            except TimeoutError:
                if method != POWER_METHOD or deadline is None:
                    raise
                return self._retry_request(method, params, ip, destination=destination, deadline=deadline)
            finally:
                if method == POWER_METHOD:
                    self.retry_seconds += time.monotonic() - started

    def _retry_request(self, method, params, ip, *, destination, deadline=None):
        self.last_read_retried = True
        label = method if deadline is None else f"{method} #3"
        try:
            result = self._request(method, params, ip, destination=destination, deadline=deadline)
        except RetryDeadline:
            raise
        except TimeoutError:
            LOGGER.info("UDP retry %s: timeout", label)
            raise
        except (OSError, ProtocolError):
            LOGGER.info("UDP retry %s: error", label)
            raise
        LOGGER.info("UDP retry %s: recovered", label)
        return result

    def _request(self, method, params, ip, *, destination=None, deadline=None):
        if deadline is not None:
            reply_budget_end = deadline - TIME_BEFORE_NEXT_POLL
            latest_send = min(
                deadline - self.request_spacing,
                reply_budget_end - min(self.timeout, TIME_BEFORE_NEXT_POLL),
            )
            earliest_send = max(time.monotonic(), self.last_request + self.request_spacing)
            if earliest_send > latest_send:
                raise RetryDeadline
        self.request_id = self.request_id % 65535 + 1
        payload = json.dumps(
            {"id": self.request_id, "method": method, "params": params},
            separators=(",", ":"),
        ).encode()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            if destination:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            delay = self.last_request + self.request_spacing - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            sent_at = time.monotonic()
            if deadline is not None:
                # Recheck after waiting and leave room for the next send even if sendto blocks.
                if sent_at > latest_send:
                    raise RetryDeadline
                sock.settimeout(latest_send - sent_at)
            self.last_request = sent_at
            sock.sendto(payload, (destination or ip, self.port))
            self.last_read_attempts += 1
            sent = time.monotonic()
            reply_deadline = sent + self.timeout
            if deadline is not None:
                self.last_request = sent
                reply_deadline = min(reply_deadline, reply_budget_end)

            while (remaining := reply_deadline - time.monotonic()) > 0:
                sock.settimeout(remaining)
                data, peer = sock.recvfrom(65535)
                if peer[0] != ip:
                    continue
                try:
                    reply = json.loads(
                        data,
                        parse_constant=reject_json_constant,
                        parse_float=parse_finite_float,
                    )
                except (ValueError, RecursionError):
                    continue
                if not isinstance(reply, dict) or type(reply.get("id")) not in (int, float):
                    continue
                if reply["id"] != self.request_id:
                    continue
                if isinstance(error := reply.get("error"), dict):
                    raise ProtocolError(f"Ошибка API {error.get('code', '')}: {error.get('message', '')}")
                if isinstance(result := reply.get("result"), dict):
                    return result
                raise ProtocolError("Некорректный ответ устройства")
            raise TimeoutError
