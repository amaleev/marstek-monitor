"""Estimate available battery runtime within a planned outage window."""

import re
from datetime import datetime, timezone
from math import ceil
from statistics import fmean

from collector import battery_power
from discharge import normal_poll_gap, numeric
from outage_schedule import REGIONS
from suite import recent_value


DEFAULT_OUTAGE = {"mode": "off", "region": "kyiv", "queue": "", "start": None, "end": None, "load_w": None}
MIN_TIMESTAMP = datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp()
MAX_TIMESTAMP = datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp()
NO_EXCHANGE_WATTS = 10
MAX_DISCHARGE_WATTS = 100_000
MAX_TELEMETRY_AGE = 900
LIVE_LOAD_LOOKBACK = 60
MAX_RESIDUAL_GRID_VOLTS = 15
MAX_RESIDUAL_GRID_HZ = 2
MIN_BACKUP_OUTPUT_VOLTS = 90
BACKUP_MODE = "Режим BACKUP"
BACKUP_PASSTHROUGH = "Сквозное питание BACKUP"


def outage_settings(data):
    error = "Проверь настройки отключения."
    if not isinstance(data, dict):
        raise ValueError(error)
    mode = data.get("mode")
    if mode not in ("off", "manual", "auto"):
        raise ValueError(error)
    load = numeric(data.get("load_w"))
    if data.get("load_w") is not None and (load is None or not 1 <= load <= 100_000):
        raise ValueError("Укажи нагрузку от 1 до 100 000 Вт.")
    config = {**DEFAULT_OUTAGE, "mode": mode, "load_w": load}
    if mode == "manual":
        start, end = numeric(data.get("start")), numeric(data.get("end"))
        if (start is None or end is None or not MIN_TIMESTAMP <= start < end < MAX_TIMESTAMP
                or end - start > 7 * 86400):
            raise ValueError("Укажи начало и конец отключения продолжительностью до семи дней.")
        config.update(start=start, end=end)
    elif mode == "auto":
        region, queue = data.get("region"), data.get("queue")
        if not isinstance(region, str) or region not in REGIONS or not isinstance(queue, str):
            raise ValueError(error)
        queue = queue.strip()
        if not re.fullmatch(r"[1-9][0-9]?\.[12]", queue):
            raise ValueError("Укажи группу из расписания, например 1.1.")
        config.update(region=region, queue=queue)
    return config


def _sample_value(metrics, key, sample_at, now, age):
    if sample_at is not None and metrics.get(key, {}).get("timestamp") == sample_at:
        return recent_value(metrics, key, now, age)
    return None


def _battery_reading(latest, now, age):
    metrics, methods = latest["metrics"], latest["methods"]
    power_poll = methods.get("ES.GetStatus", {})
    if power_poll.get("state") != "ok":
        return None

    charge = recent_value(metrics, "ES.GetStatus.bat_soc", now, age)
    capacity = recent_value(metrics, "ES.GetStatus.bat_cap", now, age)
    if charge is None or not 0 <= charge <= 100 or capacity is None or not 0 < capacity <= 10_000_000:
        return None

    sample_at = power_poll.get("timestamp")
    reported_watts = _sample_value(metrics, "ES.GetStatus.bat_power", sample_at, now, age)
    if reported_watts is not None:
        return charge, capacity, reported_watts, "measured"

    computed_poll = methods.get("Computed", {})
    if sample_at is not None and computed_poll.get("state") == "ok" and computed_poll.get("timestamp") == sample_at:
        watts = _sample_value(metrics, "Computed.battery_power", sample_at, now, age)
        return charge, capacity, watts, "estimated"
    return charge, capacity, None, None


def _grid_absent(latest, now, interval, inverter_state):
    """Return None when a fresh, valid Modbus grid voltage is unavailable."""
    method = latest["methods"].get("Modbus.GetElectrical", {})
    if method.get("state") != "ok":
        return None
    # The electrical block is due after 60 seconds and is only read during a power poll.
    expected_interval = ceil(60 / interval) * interval
    age = min(MAX_TELEMETRY_AGE, expected_interval + 15)
    metrics, timestamp = latest["metrics"], method.get("timestamp")
    voltage = _sample_value(metrics, "Modbus.GetElectrical.grid_voltage", timestamp, now, age)
    if voltage is None or not 0 <= voltage <= 1000:
        return None
    if voltage == 0:
        return True
    if voltage > MAX_RESIDUAL_GRID_VOLTS or inverter_state != BACKUP_MODE:
        return False
    # The meter can report residual voltage when the inverter is powering BACKUP.
    frequency = _sample_value(metrics, "Modbus.GetElectrical.grid_frequency", timestamp, now, age)
    backup_voltage = _sample_value(metrics, "Modbus.GetElectrical.backup_voltage", timestamp, now, age)
    return (frequency is not None and 0 <= frequency <= MAX_RESIDUAL_GRID_HZ
            and backup_voltage is not None and MIN_BACKUP_OUTPUT_VOLTS <= backup_voltage <= 1000)


def _supplies_backup(backup, grid, inverter_state):
    return (
        backup is not None and backup > NO_EXCHANGE_WATTS
        and grid is not None and abs(grid) <= NO_EXCHANGE_WATTS
        and inverter_state != BACKUP_PASSTHROUGH
    )


def _discharge_watts(watts):
    if watts is not None and -MAX_DISCHARGE_WATTS <= watts < -NO_EXCHANGE_WATTS:
        return -watts
    return None


def _average_live_load(power_readings, sample_at, start, interval, latest_load, source):
    loads = []
    previous = None
    for timestamp, values, _, _ in power_readings(max(start, sample_at - LIVE_LOAD_LOOKBACK), sample_at):
        if timestamp >= sample_at:
            break
        if previous is not None and timestamp - previous > normal_poll_gap(interval):
            loads.clear()
        previous = timestamp
        if not values or not _supplies_backup(numeric(values.get("offgrid_power")),
                                             numeric(values.get("ongrid_power")), values.get("inverter_state")):
            loads.clear()
            continue
        watts = numeric(values.get("bat_power"))
        sample_source = "measured" if watts is not None else "estimated"
        load = _discharge_watts(watts if watts is not None else battery_power(values))
        if load is None or sample_source != source:
            loads.clear()
            continue
        loads.append(load)

    if previous is not None and sample_at - previous > normal_poll_gap(interval):
        loads.clear()
    loads.append(latest_load)
    return fmean(loads), len(loads) > 1


def estimate_outage(latest, now, interval, reserve, target, window, load_w, *, uncertain_end=False,
                    power_readings=None):
    """Compare the energy required by the window with the charge above the reserve."""
    start, end = window
    current = now >= start
    counting_from = max(start, now)
    forecast = {"start": start, "end": end, "current": current, "reserve_percent": reserve,
                "grid_outage_confirmed": False}
    if not uncertain_end:
        forecast["remaining_seconds"] = max(0, end - counting_from)

    age = min(MAX_TELEMETRY_AGE, max(30, 3 * interval))
    reading = _battery_reading(latest, now, age)
    if reading is None:
        return {**forecast, "status": "telemetry"}

    charge, capacity, battery_watts, basis = reading
    load_source = "configured"
    load_averaged = False
    if current:
        metrics = latest["metrics"]
        sample_at = latest["methods"]["ES.GetStatus"].get("timestamp")
        grid = _sample_value(metrics, "ES.GetStatus.ongrid_power", sample_at, now, age)
        backup = _sample_value(metrics, "ES.GetStatus.offgrid_power", sample_at, now, age)
        inverter = metrics.get("ES.GetStatus.inverter_state", {})
        inverter_state = inverter.get("value") if inverter.get("timestamp") == sample_at else None
        grid_absent = _grid_absent(latest, now, interval, inverter_state)
        confirmed = (grid_absent is True and grid is not None and abs(grid) <= NO_EXCHANGE_WATTS
                     and inverter_state != BACKUP_PASSTHROUGH)
        forecast["grid_outage_confirmed"] = confirmed
        live_load = _discharge_watts(battery_watts)
        if ((confirmed or (grid_absent is None and load_w is None))
                and sample_at is not None and sample_at >= start
                and live_load is not None and _supplies_backup(backup, grid, inverter_state)):
            if power_readings is not None:
                live_load, load_averaged = _average_live_load(power_readings, sample_at, start, interval, live_load, basis)
            load_w = live_load
            load_source = basis
    if load_w is None:
        return {**forecast, "status": "load"}

    stored_wh = capacity * charge / 100
    energy_at_start = stored_wh
    charging_before_outage = (not current and battery_watts is not None
                              and NO_EXCHANGE_WATTS < battery_watts <= MAX_DISCHARGE_WATTS and charge < target)
    if charging_before_outage:
        gain_wh = battery_watts * (start - now) / 3600
        energy_at_start = min(capacity * target / 100, energy_at_start + gain_wh)

    reserve_wh = capacity * reserve / 100
    usable_wh = max(0, energy_at_start - reserve_wh)
    runtime_seconds = usable_wh * 3600 / load_w
    gained_charge = energy_at_start > stored_wh
    forecast.update(load_w=load_w, load_source=load_source, load_averaged=load_averaged, runtime_seconds=runtime_seconds,
                    start_percent=100 * energy_at_start / capacity if gained_charge else charge,
                    charging_assumed=gained_charge)
    if uncertain_end:
        return {**forecast, "status": "unknown_end"}

    required_wh = load_w * forecast["remaining_seconds"] / 3600
    surplus_wh = usable_wh - required_wh
    margin_seconds = surplus_wh * 3600 / load_w
    forecast["margin_seconds"] = margin_seconds
    if surplus_wh < 0:
        return {**forecast, "status": "short", "end_percent": None, "reserve_at": end + margin_seconds}
    return {**forecast, "status": "enough", "end_percent": 100 * (reserve_wh + surplus_wh) / capacity,
            "reserve_at": None}
