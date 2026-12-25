"""Read-only Modbus TCP metrics for the Marstek Venus E 3.0."""

import math
import socket
import struct
import time

from collector import (
    BATTERY, DEVICE, POWER, POWER_METHOD, TIME_BEFORE_NEXT_POLL, ProtocolError, battery_power, group_metrics, metric,
)


UNIT_ID = 1
READ_HOLDING_REGISTERS = 3
REQUEST_SPACING = 0.08
CELL_COUNT = 16
BMS_TEMPERATURES = ("ambient_temperature", "mos_temperature",
                    *(f"sensor_{index}_temperature" for index in range(1, 5)))
ENERGY_COUNTERS = ("total_charge_energy", "total_discharge_energy",
                   "daily_charge_energy", "daily_discharge_energy",
                   "monthly_charge_energy", "monthly_discharge_energy")

# Venus E v3, firmware/BMS meanings from the Marstek Modbus Suite map.
BMS_PROTECTIONS = {
    "protection_1": {
        0: "Низкое напряжение ячейки", 1: "Высокое напряжение ячейки",
        2: "Сверхток заряда", 3: "Сверхток разряда",
        4: "Низкая температура при заряде", 5: "Высокая температура при заряде",
        6: "Низкая температура при разряде", 7: "Высокая температура при разряде",
        8: "Перегрев MOSFET", 9: "Короткое замыкание",
        10: "Пробой MOSFET заряда", 11: "Пробой MOSFET разряда",
    },
    "protection_2": {
        9: "Неисправность термодатчика", 12: "Перегрев блока",
        14: "Обрыв ячейки", 15: "Разброс напряжений ячеек свыше 1 В",
    },
    "warnings": {
        1: "Низкое напряжение ячейки", 2: "Высокое напряжение ячейки",
        3: "Сверхток заряда", 4: "Сверхток разряда",
        5: "Низкая температура при заряде", 6: "Высокая температура при заряде",
        7: "Низкая температура при разряде", 8: "Высокая температура при разряде",
        9: "Перегрев MOSFET", 11: "Разброс напряжений ячеек свыше 1 В",
        12: "Низкая температура блока",
    },
}
INVERTER_FAULTS = {
    "alarm_status": {0: "Ожидание разрешения от сети"},
    "fault_status": {4: "Нет связи с BMS", 5: "Сработала защита BMS"},
    "fault_low": {
        0: "Высокое напряжение сети", 1: "Низкое напряжение сети",
        2: "Частота сети выше нормы", 3: "Частота сети ниже нормы",
        4: "Пик напряжения сети", 7: "Отклонение формы напряжения AC",
    },
    "fault_secondary": {
        0: "Аппаратная защита B", 1: "Аппаратная защита A", 3: "Аппаратная защита C",
        4: "Сработала аппаратная защита", 5: "Превышение тока",
        6: "Высокое напряжение DC-шины", 7: "Остановка по сигналу супервизора",
        8: "Длительная перегрузка", 9: "Сигнал супервизора",
        11: "Длительное превышение предела",
    },
}


def diagnostic_fields(labels):
    fields = {}
    for name, label in labels.items():
        fields[name] = metric(label)
        fields[name + "_details"] = metric(label + " · расшифровка", kind="text")
    return fields


MODBUS_METRICS = {
    **group_metrics(POWER_METHOD, POWER, {
        "modbus_ac_power": metric("Мощность AC по регистру 30006", "Вт"),
        "inverter_state": metric("Состояние инвертора", kind="text"),
    }),
    **group_metrics("Bat.GetStatus", BATTERY, {
        "bat_temp": metric("Макс. температура батареи", "°C"),
        "min_cell_temperature": metric("Мин. температура батареи", "°C"),
        "cycle_count": metric("Циклы батареи"),
        "mos_status": metric("Состояние MOSFET батареи"),
    }),
    **group_metrics("Modbus.GetElectrical", POWER, {
        "battery_voltage": metric("Напряжение батареи", "В"),
        "battery_current": metric("Ток батареи", "А"),
        "grid_voltage": metric("Напряжение сети", "В"),
        "grid_frequency": metric("Частота сети", "Гц"),
        "backup_voltage": metric("Напряжение BACKUP", "В"),
        "inverter_temperature_ch12": metric("Температура инвертора CH12", "°C"),
        "inverter_temperature_ch5": metric("Температура инвертора CH5", "°C"),
    }),
    **group_metrics("Modbus.GetCells", BATTERY, {
        f"cell_{cell}_voltage": metric(f"Напряжение ячейки {cell}", "В")
        for cell in range(1, CELL_COUNT + 1)
    }),
    **group_metrics("Modbus.GetEnergy", POWER, {
        "total_charge_energy": metric("Общая энергия заряда станции", "Вт·ч"),
        "total_discharge_energy": metric("Общая энергия разряда станции", "Вт·ч"),
        "daily_charge_energy": metric("Энергия заряда за день", "Вт·ч"),
        "daily_discharge_energy": metric("Энергия разряда за день", "Вт·ч"),
        "monthly_charge_energy": metric("Энергия заряда за месяц", "Вт·ч"),
        "monthly_discharge_energy": metric("Энергия разряда за месяц", "Вт·ч"),
    }),
    **group_metrics("Modbus.GetBMS", BATTERY, {
        **diagnostic_fields({
            "protection_1": "Защита BMS 1",
            "protection_2": "Защита BMS 2",
            "warnings": "Предупреждения BMS",
        }),
        "ambient_temperature": metric("Температура внутри блока", "°C"),
        "mos_temperature": metric("Температура MOSFET", "°C"),
        **{name: metric(f"Термодатчик ячеек №{index}", "°C")
           for index, name in enumerate(BMS_TEMPERATURES[2:], start=1)},
        "battery_profile": metric("Профиль батареи"),
        "charge_current_limit": metric("Предел тока заряда BMS", "А"),
        "discharge_current_limit": metric("Предел тока разряда BMS", "А"),
        "charge_voltage_limit": metric("Предел напряжения заряда BMS", "В"),
    }),
    **group_metrics("Modbus.GetFaults", DEVICE, {
        **diagnostic_fields({
            "alarm_status": "Состояние предупреждений инвертора",
            "fault_status": "Состояние неисправностей инвертора",
            "fault_low": "Состояние сети",
            "fault_secondary": "Аппаратные неисправности инвертора",
        }),
        "grid_waiting": metric("Ожидание разрешения от сети", kind="boolean"),
    }),
    **group_metrics("Modbus.GetSystem", DEVICE, {
        "wifi_connected": metric("Соединение Wi-Fi", kind="boolean"),
        "bluetooth_status": metric("Состояние Bluetooth", kind="text"),
        "cloud_connected": metric("Соединение с облаком", kind="boolean"),
        "wifi_rssi": metric("Сигнал Wi-Fi", "дБм"),
        "device_ip": metric("Проводной IPv4 станции", kind="text"),
        "gateway_ip": metric("IPv4 шлюза станции", kind="text"),
        "communication_firmware": metric("Прошивка модуля связи", kind="text"),
        "modbus_unit": metric("Адрес Modbus станции"),
        "selftest_status": metric("Результат самопроверки", kind="text"),
    }),
    **group_metrics("Modbus.GetWorkMode", DEVICE, {
        "user_work_mode": metric("Рабочий режим станции", kind="text"),
        "rs485_control": metric("Управление RS485 активно", kind="boolean"),
    }),
    **group_metrics("Marstek.GetDevice", DEVICE, {
        "inverter_version": metric("Версия инвертора"),
        "bms_version": metric("Версия BMS"),
    }),
}

INVERTER_STATES = {
    0: "Остановлен",
    1: "Ожидает",
    2: "Заряжается",
    3: "Разряжается",
    4: "Режим BACKUP",
    5: "Обновляет прошивку",
    6: "Сквозное питание BACKUP",
}
WORK_MODES = {0: "manual", 1: "anti_feed", 2: "ai"}
BLUETOOTH_STATES = {
    0: "Выключен", 1: "Обнаружение включено", 2: "Подключён",
    3: "Отключён", 4: "Обнаружение выключено",
}
SELFTEST_STATES = {
    0: "Не запускалась", 1: "Пройден", 2: "Ошибка EEPROM",
    3: "Ошибка флеш-памяти", 5: "Версия Ethernet-чипа отличается от ожидаемой",
}


def signed(word):
    return word - 0x10000 if word & 0x8000 else word


def temperature_fields(names, words):
    values = (signed(word) / 10 for word in words)
    return {name: value for name, value in zip(names, values) if -40 <= value <= 100}


def decoded_words(names, words):
    data = {}
    for (name, descriptors), word in zip(names.items(), words):
        data[name] = word
        data[name + "_details"] = "; ".join(descriptors.get(bit, f"Неизвестный бит {bit}")
                                            for bit in range(word.bit_length()) if word & 1 << bit)
    return data


def register_text(words):
    data = struct.pack(f"!{len(words)}H", *words).split(b"\x00", 1)[0]
    return "".join(char for char in data.decode("ascii", errors="ignore") if char.isprintable()).strip()


class ModbusConnection:
    """Open a TCP connection only while a batch of FC03 reads is in progress."""

    def __init__(self, host, port):
        self.address = host, port
        self.socket = None
        self.transaction = 0
        self.last_request = -math.inf

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None

    @staticmethod
    def _time_left(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _receive(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            self.socket.settimeout(self._time_left(deadline))
            fragment = self.socket.recv(size - len(data))
            if not fragment:
                raise ConnectionError("Станция закрыла соединение Modbus TCP")
            data.extend(fragment)
        return data

    def read(self, address, count, deadline):
        delay = self.last_request + REQUEST_SPACING - time.monotonic()
        if delay > 0:
            if delay >= self._time_left(deadline):
                raise TimeoutError
            time.sleep(delay)
        if self.socket is None:
            self.socket = socket.create_connection(self.address, self._time_left(deadline))
        self.transaction = self.transaction % 0xffff + 1
        packet = struct.pack(
            "!HHHBBHH", self.transaction, 0, 6, UNIT_ID, READ_HOLDING_REGISTERS, address, count,
        )
        self.socket.settimeout(self._time_left(deadline))
        self.last_request = time.monotonic()
        self.socket.sendall(packet)
        transaction, protocol, length, unit = struct.unpack("!HHHB", self._receive(7, deadline))
        if (transaction != self.transaction or protocol != 0 or unit != UNIT_ID
                or not 3 <= length <= 253):
            raise ProtocolError("Некорректный заголовок Modbus TCP")
        function = self._receive(1, deadline)[0]
        if function == (READ_HOLDING_REGISTERS | 0x80) and length in (3, 4):
            # Older Venus firmware advertises an extra byte in this exception.
            code = self._receive(1, deadline)[0]
            raise ProtocolError(f"Modbus FC03, регистр {address}, код ошибки {code}")
        if function != READ_HOLDING_REGISTERS or length != 3 + count * 2:
            raise ProtocolError("Некорректная функция или длина ответа Modbus TCP")
        body = self._receive(length - 2, deadline)
        if body[0] != count * 2:
            raise ProtocolError("Некорректное число регистров Modbus TCP")
        return struct.unpack(f"!{count}H", body[1:])


class ModbusCollector:
    def __init__(self, host, port, timeout, *, poll_interval=30):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Таймаут Modbus должен быть положительным")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Интервал опроса должен быть положительным")
        self.host = host
        self.port = port
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.retry_seconds = 0.0
        self.last_read_retried = False
        self.last_read_attempts = 0
        self.last_read_failures = []
        self.last_method_attempt = {}
        self.rated_capacity = None

    def check_connection(self):
        with ModbusConnection(self.host, self.port) as connection:
            power, _ = self._power_with_retry(connection, time.monotonic() + 3 * self.timeout)
            return power

    def _power_with_retry(self, connection, deadline):
        self.last_read_retried = False
        self.last_read_attempts = 0
        self.last_read_failures = []
        first_failure_start = None
        try:
            for attempt in range(3):
                started = time.monotonic()
                self.last_read_attempts += 1
                self.last_read_retried = attempt > 0
                try:
                    return self._power(connection, min(deadline, started + self.timeout))
                except OSError as error:
                    self.last_read_failures.append("timeout" if isinstance(error, TimeoutError) else "transport")
                    connection.close()
                    if attempt == 2 or deadline - time.monotonic() < REQUEST_SPACING + 0.1:
                        raise
                    if first_failure_start is None:
                        first_failure_start = started
                except ProtocolError:
                    self.last_read_failures.append("protocol")
                    raise
        finally:
            if first_failure_start is not None:
                self.retry_seconds += time.monotonic() - first_failure_start

    def _power(self, connection, deadline):
        # Confirmed on Venus E 3.0, including control firmware 401.
        inverter = connection.read(30000, 8, deadline)
        soc, cycles, mos = connection.read(34002, 3, deadline)
        inverter_state, = connection.read(35100, 1, deadline)
        if soc > 1000:
            raise ProtocolError("Modbus вернул заряд вне диапазона 0–100 %")
        backup = signed(inverter[7])
        if backup < 0:
            raise ProtocolError("Modbus вернул отрицательную мощность BACKUP")
        if self.rated_capacity is None and deadline - time.monotonic() > REQUEST_SPACING + 0.1:
            try:
                capacity, = connection.read(32105, 1, deadline)
            except (OSError, ProtocolError):
                connection.close()
            else:
                if 0 < capacity < 0xffff:
                    self.rated_capacity = capacity
        ac_power = signed(inverter[6])
        # In passthrough the mains supplies at least the BACKUP load.
        # Register 30006 alone can read zero in that state.
        grid = min(ac_power, -backup) if inverter_state == 6 and backup > 0 else ac_power
        power = {
            "bat_soc": soc / 10,
            "bat_power": signed(inverter[1]),
            "ongrid_power": grid,
            "offgrid_power": backup,
            "modbus_ac_power": ac_power,
            "inverter_state": INVERTER_STATES.get(inverter_state, str(inverter_state)),
            # The Venus E 3.0 has no PV input.
            "pv_power": 0,
        }
        battery = {"soc": power["bat_soc"], "cycle_count": cycles, "mos_status": mos}
        if self.rated_capacity is not None:
            power["bat_cap"] = battery["rated_capacity"] = self.rated_capacity
        return power, battery

    def readings(self, _cycle, *, deadline=math.inf):
        cycle_end = min(deadline, time.monotonic() + self.poll_interval) - TIME_BEFORE_NEXT_POLL
        with ModbusConnection(self.host, self.port) as connection:
            try:
                power, battery = self._power_with_retry(connection, cycle_end)
            except TimeoutError:
                error = f"Нет ответа от {self.host}:{self.port}/Modbus TCP"
                yield POWER_METHOD, None, error
                yield "Computed", None, error
                return
            except (OSError, ProtocolError) as error:
                yield POWER_METHOD, None, str(error)
                yield "Computed", None, str(error)
                return

            yield POWER_METHOD, power, None
            yield "Computed", {"battery_power": battery_power(power)}, None
            if self._can_read(1, cycle_end):
                try:
                    words = connection.read(35010, 2, self._aux_deadline(cycle_end))
                    battery.update(temperature_fields(("bat_temp", "min_cell_temperature"), words))
                except (OSError, ProtocolError):
                    connection.close()
            yield "Bat.GetStatus", battery, None

            groups = (
                ("Modbus.GetElectrical", 60, 4, self._electrical),
                ("Modbus.GetCells", 60, 1, self._cells),
                ("Modbus.GetEnergy", 60, 1, self._energy),
                ("Marstek.GetDevice", 600, 2, self._device),
            )
            yield from self._auxiliary(connection, cycle_end, groups)
            if self.poll_interval >= 5:
                diagnostics = (
                    ("Modbus.GetBMS", 60, 4, self._bms),
                    ("Modbus.GetFaults", 60, 2, self._faults),
                    ("Modbus.GetSystem", 300, 5, self._system),
                    ("Modbus.GetWorkMode", 30, 2, self._work_mode),
                )
                # Long cycles have room for every group. Short ones read the most overdue.
                yield from self._auxiliary(connection, cycle_end, diagnostics, one=self.poll_interval < 60)

    def _auxiliary(self, connection, cycle_end, groups, *, one=False):
        if one:
            groups = sorted(groups, key=lambda group: self.last_method_attempt.get(group[0], -math.inf) + group[1])
        for method, period, requests, reader in groups:
            now = time.monotonic()
            if now < self.last_method_attempt.get(method, -math.inf) + period or not self._can_read(requests, cycle_end):
                continue
            self.last_method_attempt[method] = now
            try:
                data = reader(connection, self._aux_deadline(cycle_end))
            except (OSError, ProtocolError) as error:
                connection.close()
                yield method, None, str(error) or "Таймаут чтения Modbus TCP"
            else:
                yield method, data, None
            if one:
                return

    @staticmethod
    def _can_read(requests, deadline):
        return deadline - time.monotonic() >= requests * 0.25 + 0.1

    def _aux_deadline(self, deadline):
        return min(deadline, time.monotonic() + self.timeout)

    @staticmethod
    def _electrical(connection, deadline):
        voltage, current = connection.read(30100, 2, deadline)
        grid_voltage, _, _, _, frequency = connection.read(32200, 5, deadline)
        backup_voltage, = connection.read(32300, 1, deadline)
        temperatures = connection.read(35000, 2, deadline)
        return {
            "battery_voltage": voltage / 100,
            "battery_current": signed(current) / 10,
            "grid_voltage": grid_voltage / 10,
            "grid_frequency": frequency / 10,
            "backup_voltage": backup_voltage / 10,
            **temperature_fields(("inverter_temperature_ch12", "inverter_temperature_ch5"), temperatures),
        }

    @staticmethod
    def _cells(connection, deadline):
        cells = connection.read(34018, CELL_COUNT, deadline)
        return {f"cell_{cell}_voltage": raw / 1000 for cell, raw in enumerate(cells, start=1)
                if 0 < raw < 4000}

    @staticmethod
    def _energy(connection, deadline):
        try:
            words = connection.read(33000, 12, deadline)
        except ProtocolError:
            connection.close()
            words = connection.read(33000, 4, deadline)
        return {
            name: ((high << 16) | low) * 10
            for name, high, low in zip(ENERGY_COUNTERS, words[::2], words[1::2])
        }

    @staticmethod
    def _bms(connection, deadline):
        protections = connection.read(34007, 3, deadline)
        *temperatures, profile = connection.read(34011, 7, deadline)
        charge_current, discharge_current = connection.read(32106, 2, deadline)
        charge_voltage, = connection.read(35110, 1, deadline)
        return {
            **decoded_words(BMS_PROTECTIONS, protections),
            **temperature_fields(BMS_TEMPERATURES, temperatures),
            "battery_profile": profile & 0xff,
            "charge_current_limit": charge_current / 10,
            "discharge_current_limit": discharge_current / 10,
            "charge_voltage_limit": charge_voltage / 10,
        }

    @staticmethod
    def _faults(connection, deadline):
        alarm_high, alarm_low = connection.read(36000, 2, deadline)
        fault_status, fault_low, _, fault_secondary = connection.read(36100, 4, deadline)
        alarm = alarm_high << 16 | alarm_low
        return {
            **decoded_words(INVERTER_FAULTS, (alarm, fault_status, fault_low, fault_secondary)),
            "grid_waiting": bool(alarm & 1),
        }

    @staticmethod
    def _system(connection, deadline):
        wifi, bluetooth, cloud, rssi = connection.read(30300, 4, deadline)
        ip_high, ip_low, gateway_high, gateway_low = connection.read(30400, 4, deadline)
        communication_firmware = register_text(connection.read(30350, 6, deadline))
        selftest, = connection.read(30212, 1, deadline)
        modbus_unit, = connection.read(41100, 1, deadline)
        data = {
            "wifi_connected": bool(wifi),
            "bluetooth_status": BLUETOOTH_STATES.get(bluetooth, str(bluetooth)),
            "cloud_connected": bool(cloud),
            "device_ip": socket.inet_ntoa(struct.pack("!HH", ip_high, ip_low)),
            "gateway_ip": socket.inet_ntoa(struct.pack("!HH", gateway_high, gateway_low)),
            "communication_firmware": communication_firmware,
            "selftest_status": SELFTEST_STATES.get(selftest, str(selftest)),
            "modbus_unit": modbus_unit,
        }
        if 0 < rssi <= 120 and wifi:
            data["wifi_rssi"] = -rssi
        return data

    @staticmethod
    def _work_mode(connection, deadline):
        mode, = connection.read(43000, 1, deadline)
        control, = connection.read(42000, 1, deadline)
        data = {}
        if mode in WORK_MODES:
            data["user_work_mode"] = WORK_MODES[mode]
        if control in (0, 21930, 21947):
            data["rs485_control"] = control == 21930
        return data

    @staticmethod
    def _device(connection, deadline):
        ems, _, inverter, _, bms = connection.read(30200, 5, deadline)
        model_text = register_text(connection.read(31000, 10, deadline))
        if model_text.startswith(("VNSE30", "VNSE3-0")):
            model_text = "Venus E 3.0"
        return {"device": model_text or "Venus E 3.0", "ver": ems, "inverter_version": inverter, "bms_version": bms}
