"""Typed Modbus controls for Venus E 3.0.

Register addresses and firmware behaviour are documented in the Venus E v3
register map of sphings79/marstek-modbus-suite. Requests use the same Unit ID
and framing as the monitor's read-only collector.
"""

import hashlib
import json
import re
import socket
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from collector import ProtocolError
from modbus import ModbusConnection, REQUEST_SPACING, UNIT_ID, signed


class ControlUnavailable(RuntimeError):
    """A command could not be safely issued using the available device state."""


class ControlConflict(ValueError):
    """The current station settings differ from the client's revision."""


class ControlWriteUncertain(RuntimeError):
    """A write may have reached the station. Refresh before acting again."""


@dataclass(frozen=True)
class Setting:
    address: int
    minimum: int = 0
    maximum: int = 2500
    choices: dict | None = None
    read_range: tuple[int, int] | None = None

    def encode(self, value):
        if self.choices is not None:
            for option, word in self.choices.items():
                if type(option) is type(value) and value == option:
                    return word
        elif type(value) is int and self.minimum <= value <= self.maximum:
            return value
        raise ValueError("Значение выходит за допустимые пределы настройки.")

    def decode(self, word):
        if word is None:
            return None
        if self.choices is not None:
            if self.address == 42000:
                if word in (0, self.choices[False]):
                    return False
                return True if word == self.choices[True] else None
            return next((option for option, raw in self.choices.items() if raw == word), None)
        lo, hi = self.read_range or (self.minimum, self.maximum)
        return word if lo <= word <= hi else None


SETTINGS = {
    "set_charge_power": Setting(42020),
    "set_discharge_power": Setting(42021),
    "max_charge_power": Setting(44002, minimum=50, read_range=(0, 3000)),
    "max_discharge_power": Setting(44003, minimum=50, read_range=(0, 3000)),
    "charge_to_soc": Setting(42011, 13, 100, read_range=(0, 100)),
    "user_work_mode": Setting(43000, choices={"manual": 0, "anti_feed": 1, "ai": 2}),
    "force_mode": Setting(42010, choices={"standby": 0, "charge": 1, "discharge": 2}),
    "backup_function": Setting(41200, choices={True: 0, False: 1}),
    "rs485_control_mode": Setting(42000, choices={True: 21930, False: 21947}),
}
REGISTRY_GROUPS = ((41200, 1), (42000, 1), (42010, 2), (42020, 2), (43000, 1), (44002, 2))
DAYS = {day: 1 << i for i, day in enumerate(
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
)}
SLOTS = range(1, 7)
WRITE_SINGLE_REGISTER = 6


def _address(slot):
    return 43100 + 5 * (slot - 1)


def _read_time(word):
    hour, minute = divmod(word, 100)
    if 0 <= hour < 24 and 0 <= minute < 60:
        return f"{hour:02d}:{minute:02d}"
    return None


def _write_time(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Укажи время в формате ЧЧ:ММ.")
    return int(value.replace(":", ""))


def _schedule_payload(raw):
    names = {"slot", "enabled", "days", "start", "end", "power"}
    if not isinstance(raw, dict) or set(raw) != names:
        raise ValueError("Укажи все поля расписания.")
    slot, enabled, days, power = (raw[key] for key in ("slot", "enabled", "days", "power"))
    if type(slot) is not int or slot not in SLOTS or type(enabled) is not bool:
        raise ValueError("Неизвестный номер или статус расписания.")
    if (not isinstance(days, list) or len(days) > len(DAYS)
            or any(not isinstance(day, str) or day not in DAYS for day in days)
            or len(set(days)) != len(days)):
        raise ValueError("Выбери дни недели для расписания.")
    if type(power) is not int or not -2500 <= power <= 2500:
        raise ValueError("Мощность расписания должна быть от −2500 до 2500 Вт.")
    start, end = _write_time(raw["start"]), _write_time(raw["end"])
    if enabled and (not days or start >= end):
        raise ValueError("Выбери дни и интервал в пределах одних суток.")
    return slot, (sum(DAYS[day] for day in days), start, end, power, int(enabled))


def _schedule_view(slot, raw):
    if raw is None:
        return dict(slot=slot, supported=False, days=[], start=None, end=None, power=None, enabled=None)
    mask, start, end, power, enabled = raw
    return dict(slot=slot, supported=True, days=[day for day in DAYS if mask & DAYS[day]],
                start=_read_time(start), end=_read_time(end), power=power, enabled=bool(enabled))


class _ControlConnection(ModbusConnection):
    """One typed write, preserving a deadline and validating the device's echo."""

    def write_word(self, address, value, deadline):
        delay = self.last_request + REQUEST_SPACING - time.monotonic()
        if delay > 0:
            if delay >= self._time_left(deadline):
                raise TimeoutError
            time.sleep(delay)
        if self.socket is None:
            self.socket = socket.create_connection(self.address, self._time_left(deadline))
        self.transaction = self.transaction % 0xffff + 1
        body = struct.pack("!BHH", WRITE_SINGLE_REGISTER, address, value & 0xffff)
        frame = struct.pack("!HHHB", self.transaction, 0, 6, UNIT_ID) + body
        self.socket.settimeout(self._time_left(deadline))
        self.last_request = time.monotonic()
        try:
            self.socket.sendall(frame)
            transaction, protocol, length, unit = struct.unpack("!HHHB", self._receive(7, deadline))
            if transaction != self.transaction or protocol != 0 or unit != UNIT_ID:
                raise ProtocolError("некорректный заголовок подтверждения")
            if length in (3, 4):
                function, code = self._receive(2, deadline)
                if function == (WRITE_SINGLE_REGISTER | 0x80):
                    raise ControlUnavailable(f"Станция отклонила запись, код Modbus {code}.")
            if length != 6 or self._receive(5, deadline) != body:
                raise ProtocolError("станция вернула неверное подтверждение")
        except (OSError, ProtocolError) as error:
            raise ControlWriteUncertain("Итог команды неизвестен. Обнови показания станции перед повтором.") from error


class SuiteControl:
    def __init__(self, host, port, timeout, *, lock=None):
        self.host = host
        self.port = port
        self.timeout = float(timeout)
        self.lock = lock if lock is not None else threading.RLock()

    @contextmanager
    def _connection(self):
        budget = min(10, max(3, self.timeout * 4))
        deadline = time.monotonic() + budget
        if not self.lock.acquire(timeout=budget):
            raise ControlUnavailable("Дождись завершения текущего опроса станции.")
        try:
            with _ControlConnection(self.host, self.port) as connection:
                yield connection, deadline
        finally:
            self.lock.release()

    def _deadline(self, deadline):
        return min(deadline, time.monotonic() + self.timeout)

    def _registers(self, connection, address, count, deadline):
        try:
            return connection.read(address, count, self._deadline(deadline))
        except ProtocolError as error:
            if not re.fullmatch(r"Modbus FC03, регистр [0-9]+, код ошибки [123]", str(error)):
                raise
            # Some firmware returns an invalid length in exception frames. Closing
            # prevents an unused trailing byte from poisoning the next read.
            connection.close()
            return (None,) * count

    def _read_schedule(self, connection, slot, deadline):
        words = self._registers(connection, _address(slot), 5, deadline)
        if any(word is None for word in words) or words[0] > 127 or words[4] not in (0, 1):
            return None
        return (*words[:3], signed(words[3]), words[4])

    def _snapshot(self, connection, deadline):
        model = self._registers(connection, 31000, 10, deadline)
        if any(word is None for word in model):
            raise ControlUnavailable("Станция не подтвердила модель для управления.")
        identity = struct.pack("!10H", *model)
        if not identity.startswith((b"VNSE30", b"VNSE3-0")):
            raise ControlUnavailable("Управление доступно для подтверждённой Venus E 3.0.")
        words = {}
        for address, count in REGISTRY_GROUPS:
            words.update(enumerate(self._registers(connection, address, count, deadline), address))
        settings = {key: spec.decode(words[spec.address]) for key, spec in SETTINGS.items()}
        raw = {slot: self._read_schedule(connection, slot, deadline) for slot in SLOTS}
        raw_state = {"station": [self.host, self.port], "settings": settings, "schedules": raw}
        revision = hashlib.sha256(json.dumps(raw_state, sort_keys=True).encode()).hexdigest()
        state = {"model": "Venus E 3.0", "settings": settings,
                 "schedules": [_schedule_view(slot, raw[slot]) for slot in SLOTS],
                 "write_supported": {key: value is not None for key, value in settings.items()},
                 "revision": revision}
        return state, raw

    def read(self):
        with self._connection() as (connection, deadline):
            return self._snapshot(connection, deadline)[0]

    def apply(self, command):
        if not isinstance(command, dict):
            raise ValueError("Укажи команду управления станцией.")
        if not isinstance(command.get("revision"), str) or not re.fullmatch(r"[0-9a-f]{64}", command["revision"]):
            raise ValueError("Сначала получи актуальные настройки станции.")
        keys = set(command)
        if {"setting", "value", "revision"} <= keys <= {"setting", "value", "revision", "confirm"}:
            kind = "setting"
            name, value = command["setting"], command["value"]
            if not isinstance(name, str) or name not in SETTINGS:
                raise ValueError("Неизвестная настройка станции.")
            data = (name, value, SETTINGS[name].encode(value))
        elif keys == {"schedule", "revision"}:
            kind = "schedule"
            data = _schedule_payload(command["schedule"])
        elif keys == {"action", "revision", "confirm"} and command["action"] == "restart":
            if command["confirm"] != "RESTART":
                raise ValueError("Подтверди перезапуск станции.")
            kind = "restart"
        else:
            raise ValueError("Неизвестная команда или лишние параметры.")

        with self._connection() as (connection, deadline):
            state, schedules = self._snapshot(connection, deadline)
            if state["revision"] != command["revision"]:
                raise ControlConflict("Настройки станции изменились. Проверь актуальные значения.")
            if kind == "restart":
                connection.write_word(41000, 21930, self._deadline(deadline))
                return {"action": "restart", "acknowledged": True}
            if kind == "schedule":
                self._write_schedule(connection, deadline, schedules, *data)
            else:
                self._write_setting(connection, deadline, state["settings"], *data, command.get("confirm"))
            try:
                new_state, new_schedules = self._snapshot(connection, deadline)
            except (OSError, ProtocolError, ControlUnavailable) as error:
                raise ControlWriteUncertain("Станция приняла команду. Обнови текущее состояние перед следующей.") from error
            if kind == "schedule":
                slot, requested = data
                if new_schedules[slot] != requested:
                    raise ControlWriteUncertain("Станция возвращает другие параметры расписания. Проверь состояние слота.")
            else:
                name, requested, _ = data
                self._verify_setting(new_state, name, requested)
            return new_state

    @staticmethod
    def _verify_setting(state, name, requested):
        settings = state["settings"]
        current = settings[name]
        if name in ("charge_to_soc", "force_mode"):
            # These two registers are commands. The value or mode may change
            # while the first status read is in flight.
            if current != requested:
                state["notice"] = "Команда принята. Станция сообщила другое текущее состояние."
            return
        if name == "user_work_mode":
            if settings["rs485_control_mode"] is not False:
                raise ControlWriteUncertain("Станция не подтвердила переход из RS485 в рабочий режим.")
            if requested == "ai" and current == "anti_feed":
                state["notice"] = "Команда AI принята. В этой версии станция может показывать «Самопотребление»."
                return
        if current != requested:
            raise ControlWriteUncertain("Станция возвращает другое значение. Проверь настройку перед новой командой.")

    def _write_setting(self, connection, deadline, settings, name, value, word, confirm):
        if settings[name] is None:
            raise ControlUnavailable("Регистры этой настройки недоступны на станции.")
        if name == "backup_function" and value is False and confirm != "BACKUP":
            raise ValueError("Подтверди отключение резервного выхода.")
        if name == "charge_to_soc" and confirm != "SOC":
            raise ValueError("Подтверди запуск работы до выбранного уровня заряда.")
        if (name == "charge_to_soc" or name == "force_mode" and value != "standby") and not settings["rs485_control_mode"]:
            raise ValueError("Сначала явно включи управление RS485.")
        if name == "user_work_mode" and settings["rs485_control_mode"] is None:
            raise ControlUnavailable("Станция не сообщила состояние управления RS485.")
        if name == "user_work_mode" and settings["rs485_control_mode"] and confirm != "MODE":
            raise ValueError("Смена режима завершит управление RS485. Подтверди переключение.")
        limits = {"set_charge_power": "max_charge_power", "set_discharge_power": "max_discharge_power"}
        if name in limits:
            current_limit = settings[limits[name]]
            if current_limit is not None and value > current_limit:
                raise ValueError("Заданная мощность выше действующего ограничения.")
        mode_transition = name == "user_work_mode" and settings["rs485_control_mode"]
        if name != "charge_to_soc" and not mode_transition and settings[name] == value:
            return
        connection.write_word(SETTINGS[name].address, word, self._deadline(deadline))

    def _write_schedule(self, connection, deadline, schedules, slot, requested):
        current = schedules[slot]
        if current is None:
            raise ControlUnavailable("Этот слот расписания сейчас недоступен.")
        days, start, end, _, enabled = requested
        if (start == 2359 and start != current[1]) or (end == 0 and end != current[2]):
            raise ValueError("Начало должно быть до 23:59, окончание — после 00:00.")
        if enabled:
            for other_slot, other in schedules.items():
                if other_slot == slot:
                    continue
                if other is None:
                    raise ControlUnavailable("Невозможно проверить соседние слоты расписания.")
                if other[4] and (not _read_time(other[1]) or not _read_time(other[2]) or other[1] >= other[2]):
                    raise ControlUnavailable("В станции уже есть включённое расписание с неверным временем.")
                if other[4] and days & other[0] and start < other[2] and other[1] < end:
                    raise ValueError(f"Расписание пересекается со слотом №{other_slot}.")
        address = _address(slot)
        if current == requested:
            return
        try:
            if current[4]:
                connection.write_word(address + 4, 0, self._deadline(deadline))
            for i, (old, word) in enumerate(zip(current[:4], requested[:4])):
                if word != old:
                    connection.write_word(address + i, word, self._deadline(deadline))
            if self._read_schedule(connection, slot, deadline) != (*requested[:4], 0):
                raise ControlWriteUncertain("Станция не подтвердила параметры расписания перед включением.")
            if enabled:
                connection.write_word(address + 4, 1, self._deadline(deadline))
        except (OSError, ProtocolError, ControlUnavailable) as error:
            raise ControlWriteUncertain("Запись расписания прервана. Проверь поля и состояние слота.") from error
