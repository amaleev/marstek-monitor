"""Estimate available battery runtime within a planned outage window."""

import re
from datetime import datetime, timezone

from discharge import numeric
from outage_schedule import REGIONS
from suite import recent_value


DEFAULT_OUTAGE = {"mode": "off", "region": "kyiv", "queue": "", "start": None, "end": None, "load_w": None}
MIN_TIMESTAMP = datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp()
MAX_TIMESTAMP = datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp()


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


def _battery_reading(latest, now, interval):
    metrics, methods = latest["metrics"], latest["methods"]
    power_poll = methods.get("ES.GetStatus", {})
    if power_poll.get("state") != "ok":
        return None

    age = min(900, max(30, 3 * interval))
    charge = recent_value(metrics, "ES.GetStatus.bat_soc", now, age)
    capacity = recent_value(metrics, "ES.GetStatus.bat_cap", now, age)
    if charge is None or not 0 <= charge <= 100 or capacity is None or not 0 < capacity <= 10_000_000:
        return None

    reported_watts = recent_value(metrics, "ES.GetStatus.bat_power", now, age)
    if reported_watts is not None:
        return charge, capacity, reported_watts, "measured"

    computed_poll = methods.get("Computed", {})
    sample_time = power_poll.get("timestamp")
    if sample_time is not None and computed_poll.get("state") == "ok" and computed_poll.get("timestamp") == sample_time:
        watts = recent_value(metrics, "Computed.battery_power", now, age)
        return charge, capacity, watts, "estimated"
    return charge, capacity, None, None


def estimate_outage(latest, now, interval, reserve, target, window, load_w):
    """Compare the energy required by the window with the charge above the reserve."""
    start, end = window
    current = now >= start
    forecast = {"start": start, "end": end, "current": current, "reserve_percent": reserve}
    reading = _battery_reading(latest, now, interval)
    if reading is None:
        return {**forecast, "status": "telemetry"}

    charge, capacity, battery_watts, basis = reading
    load_source = "configured"
    if load_w is None and current and battery_watts is not None and -100_000 <= battery_watts < -10:
        load_w = -battery_watts
        load_source = basis
    if load_w is None:
        return {**forecast, "status": "load"}

    stored_wh = capacity * charge / 100
    energy_at_start = stored_wh
    counting_from = max(start, now)
    charging_before_outage = not current and battery_watts is not None and 10 < battery_watts <= 100_000 and charge < target
    if charging_before_outage:
        gain_wh = battery_watts * (start - now) / 3600
        energy_at_start = min(capacity * target / 100, energy_at_start + gain_wh)

    reserve_wh = capacity * reserve / 100
    required_wh = load_w * (end - counting_from) / 3600
    surplus_wh = max(0, energy_at_start - reserve_wh) - required_wh
    margin_seconds = surplus_wh * 3600 / load_w
    gained_charge = energy_at_start > stored_wh
    forecast.update(load_w=load_w, load_source=load_source, margin_seconds=margin_seconds,
                    start_percent=100 * energy_at_start / capacity if gained_charge else charge,
                    charging_assumed=gained_charge)
    if surplus_wh < 0:
        return {**forecast, "status": "short", "end_percent": None, "reserve_at": end + margin_seconds}
    return {**forecast, "status": "enough", "end_percent": 100 * (reserve_wh + surplus_wh) / capacity,
            "reserve_at": None}
