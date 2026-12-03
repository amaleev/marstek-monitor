"""Derived estimates for the Venus E 3.0 diagnostic panel."""

from datetime import datetime, time, timedelta

from discharge import normal_poll_gap, numeric, retry_allowance, sample_values


# Design assumption used by Modbus Suite. It is independent of measured SOH.
DESIGN_CYCLES = 6000


def recent_value(metrics, key, now, age):
    entry = metrics.get(key, {})
    timestamp = numeric(entry.get("timestamp"))
    if timestamp is not None and now - age <= timestamp <= now + 2:
        return numeric(entry.get("value"))
    return None


def battery_forecast(metrics, now, *, interval, reserve, target, power_available=True):
    fast = max(30, 3 * interval)
    soc = recent_value(metrics, "ES.GetStatus.bat_soc", now, fast)
    capacity = recent_value(metrics, "ES.GetStatus.bat_cap", now, fast)
    power = recent_value(metrics, "ES.GetStatus.bat_power", now, fast) if power_available else None

    stored = usable = needed = None
    if soc is not None and 0 <= soc <= 100 and capacity is not None and capacity > 0:
        stored = capacity * soc / 100
        usable = capacity * max(0, soc - reserve) / 100
        needed = capacity * max(0, target - soc) / 100

    hours_to_floor = usable / -power if usable is not None and power is not None and power < -10 else None
    hours_to_target = needed / power if needed is not None and power is not None and power > 10 else None
    state = "unavailable"
    if usable is not None and power is not None:
        if power > 10:
            state = "target_reached" if needed == 0 else "charging"
        elif usable == 0:
            state = "reserve_reached"
        else:
            state = "discharging" if power < -10 else "idle"
    return {
        "stored_wh": stored, "usable_wh": usable, "energy_to_target_wh": needed,
        "hours_to_floor": hours_to_floor, "hours_to_target": hours_to_target,
        "reserve_percent": reserve, "target_percent": target, "state": state,
    }


def battery_summary(metrics, now, *, interval, reserve=12, target=100, power_available=True):
    forecast = battery_forecast(metrics, now, interval=interval, reserve=reserve, target=target,
                                power_available=power_available)
    fast = max(30, 3 * interval)
    auxiliary = max(150, 3 * interval)
    capacity = recent_value(metrics, "ES.GetStatus.bat_cap", now, fast)
    power = recent_value(metrics, "ES.GetStatus.bat_power", now, fast) if power_available else None
    grid = recent_value(metrics, "ES.GetStatus.ongrid_power", now, fast)
    backup = recent_value(metrics, "ES.GetStatus.offgrid_power", now, fast)
    cycles = recent_value(metrics, "Bat.GetStatus.cycle_count", now, auxiliary)
    total = recent_value(metrics, "Modbus.GetEnergy.total_discharge_energy", now, auxiliary)
    month_in = recent_value(metrics, "Modbus.GetEnergy.monthly_charge_energy", now, auxiliary)
    month_out = recent_value(metrics, "Modbus.GetEnergy.monthly_discharge_energy", now, auxiliary)

    equivalent = total / capacity if total and total > 0 and capacity and capacity > 0 else None
    used = cycles if cycles is not None and 0 <= cycles < 65535 else equivalent
    remaining = max(0, DESIGN_CYCLES - used) if used is not None else None
    round_trip = None if not month_in or month_in <= 0 or not month_out or month_out <= 0 else 100 * month_out / month_in
    # Counters can cross a month boundary at different times. A ratio above
    # unity does not describe the efficiency of an isolated charge/discharge.
    if round_trip is not None and round_trip > 100:
        round_trip = None
    conversion = None
    if grid is not None and backup is not None and power is not None:
        if grid >= 0 and power <= -20 and grid + backup > 0:
            conversion = 100 * (grid + backup) / -power
        elif grid < 0 and backup == 0 and power >= 20:
            conversion = 100 * power / -grid
    if conversion is not None and conversion > 100:
        conversion = None
    return {
        **forecast,
        "round_trip_percent": round_trip, "conversion_efficiency_percent": conversion,
        "equivalent_cycles": equivalent, "remaining_cycles": remaining,
        "modeled_health_percent": 100 * remaining / DESIGN_CYCLES if remaining is not None else None,
        "design_cycles": DESIGN_CYCLES,
    }


class EnergyHistory:
    """Integrate measured power by local day and retain a cursor into SQLite history."""

    fields = ("backup_wh", "grid_wh", "charge_wh", "battery_discharge_wh")

    def __init__(self, zone):
        self.zone = zone
        self.last_id = 0
        self.previous = None
        self.first_at = None
        self.total = [0.0] * len(self.fields)
        self.days = {}
        self.day = None
        self.day_start = None
        self.midnight = None

    @staticmethod
    def powers(values):
        sample = sample_values(values)
        battery = numeric((values or {}).get("bat_power"))
        if sample is None or battery is None:
            return None
        backup, grid, solar, _, _ = sample
        bypass = values.get("inverter_state") == "Сквозное питание BACKUP"
        battery_supplies_ac = battery < -10 and grid >= 0 and solar == 0 and not bypass
        charging_from_grid = battery > 10 and grid < 0 and backup == 0 and solar == 0
        return (backup if battery_supplies_ac else 0,
                grid if battery_supplies_ac else 0,
                -grid if charging_from_grid else 0,
                -battery if battery < -10 else 0)

    def add(self, row_id, timestamp, values, cadence, trace):
        self.last_id = row_id
        powers = self.powers(values)
        previous = self.previous
        self.previous = None if powers is None else (timestamp, powers, cadence, trace)
        if powers is None or previous is None:
            return
        start, old_powers, old_cadence, old_trace = previous
        seconds = timestamp - start
        allowance = retry_allowance(old_trace, trace)
        if allowance is None or not 0 < seconds <= normal_poll_gap(old_cadence) + allowance:
            return
        if self.first_at is None:
            self.first_at = start

        segment_start = start
        while segment_start < timestamp:
            if self.midnight is None or segment_start >= self.midnight or segment_start < self.day_start:
                self.day = datetime.fromtimestamp(segment_start, self.zone).date()
                self.day_start = datetime.combine(self.day, time.min, self.zone).timestamp()
                self.midnight = datetime.combine(self.day + timedelta(days=1), time.min, self.zone).timestamp()
            segment_end = min(self.midnight, timestamp)
            fraction = ((segment_start - start) + (segment_end - start)) / (2 * seconds)
            hours = (segment_end - segment_start) / 3600
            daily = self.days.setdefault(self.day, [0.0] * len(self.fields))
            for index, (old, new) in enumerate(zip(old_powers, powers)):
                energy = (old + (new - old) * fraction) * hours
                daily[index] += energy
                self.total[index] += energy
            segment_start = segment_end

    def result(self, now, rated_wh):
        today = datetime.fromtimestamp(now, self.zone).date()
        month_start = today.replace(day=1)
        monthly = [energy for day, energy in self.days.items() if month_start <= day <= today]

        def period(totals):
            return dict(zip(self.fields, totals if totals is not None else [None] * len(self.fields)))

        month = period([sum(column) for column in zip(*monthly)] if monthly else None)
        charged = month["charge_wh"]
        ratio = 100 * (month["backup_wh"] + month["grid_wh"]) / charged if charged else None
        return {
            "first_at": self.first_at,
            "daily": period(self.days.get(today)),
            "monthly": month,
            "total": period(self.total if self.first_at is not None else None),
            "monthly_ratio_percent": ratio,
            "equivalent_cycles": self.total[3] / rated_wh if self.first_at is not None and rated_wh and rated_wh > 0 else None,
        }
