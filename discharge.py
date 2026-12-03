"""Estimate AC energy delivered during a discharge from raw ES.GetStatus samples."""

import math


class CoverageTimeline:
    """Keep exact merged spans until a bounded overview is more useful."""

    max_segments = 240
    bucket_count = 120

    def __init__(self, start, end):
        self.start = start
        self.end = end
        self.width = (end - start) / self.bucket_count
        self.seconds = {}
        self.segments = []
        self.buckets = None

    def add(self, start, end, reason):
        if end <= start:
            return
        self.seconds[reason] = self.seconds.get(reason, 0) + (end - start)
        if self.buckets is not None:
            self._add_to_buckets(start, end, reason)
        elif self.segments and self.segments[-1][1:] == [start, reason]:
            self.segments[-1][1] = end
        elif len(self.segments) < self.max_segments:
            self.segments.append([start, end, reason])
        else:
            self.buckets = [{} for _ in range(self.bucket_count)]
            for segment in self.segments:
                self._add_to_buckets(*segment)
            self.segments.clear()
            self._add_to_buckets(start, end, reason)

    def _add_to_buckets(self, start, end, reason):
        index = min(self.bucket_count - 1, max(0, int((start - self.start) / self.width)))
        while index < self.bucket_count:
            bucket_start = self.start + index * self.width
            bucket_end = self.end if index + 1 == self.bucket_count else self.start + (index + 1) * self.width
            seconds = min(end, bucket_end) - max(start, bucket_start)
            if seconds > 0:
                bucket = self.buckets[index]
                bucket[reason] = bucket.get(reason, 0) + seconds
            if bucket_end >= end:
                break
            index += 1

    def result(self):
        if self.buckets is None:
            timeline = {"resolution": "exact", "segments": self.segments}
        else:
            timeline = {
                "resolution": "bucket",
                "buckets": [
                    [self.start + index * self.width,
                     self.end if index + 1 == self.bucket_count else self.start + (index + 1) * self.width,
                     bucket]
                    for index, bucket in enumerate(self.buckets)
                ],
            }
        return {"seconds": self.seconds, "timeline": timeline}


def numeric(value):
    if type(value) not in (int, float):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def sample_values(values):
    if not values:
        return None
    backup, grid, pv = (numeric(values.get(key)) for key in (
        "offgrid_power", "ongrid_power", "pv_power",
    ))
    if backup is None or grid is None or pv is None or backup < 0 or pv < 0:
        return None
    soc = numeric(values.get("bat_soc"))
    if soc is not None and not 0 <= soc <= 100:
        soc = None
    rated = numeric(values.get("bat_cap"))
    if rated is not None and rated <= 0:
        rated = None
    return backup, grid, pv, soc, rated


def retry_allowance(earlier, later):
    """Return recorded retry time, or None if the readings are not consecutive."""
    if earlier is None and later is None:
        return 0
    if earlier is None or later is None:
        return None
    earlier_run, earlier_cycle, earlier_retry_time = earlier[:3]
    later_run, later_cycle, later_retry_time = later[:3]
    if earlier_run != later_run or later_cycle != earlier_cycle + 1:
        return None
    # Older traces without a retry flag stored delay without a method distinction.
    if len(later) > 3 and not later[3]:
        return 0
    return max(0, later_retry_time - earlier_retry_time)


def normal_poll_gap(interval):
    return 1.5 * interval + 2


class OutputEnergy:
    """Choose one source per contiguous covered span for this output."""

    def __init__(self):
        self.wh = 0.0
        self.sources = set()
        self.fragmented = False
        self.conflict_power_wh = 0.0
        self.conflict_counter_wh = 0.0
        self.conflict_spans = 0
        self.reset_span()

    def reset_span(self):
        self.power_ws = 0.0
        self.counter_wh = 0.0
        self.rated_wh = 0.0
        self.lower_ws = 0.0
        self.unreported_wh = 0.0
        self.deficit_seconds = 0.0
        self.has_counter = False
        self.whole_wh_meter = True

    def add(self, old_power, power, seconds, previous_counter, counter, rated_wh):
        measured_ws = (old_power + power) * seconds / 2
        lower_ws = min(old_power, power) * seconds
        self.power_ws += measured_ws
        self.rated_wh = max(self.rated_wh, rated_wh)
        self.lower_ws += lower_ws
        if self.counter_wh is None:
            return
        if previous_counter is None or counter is None or not 0 <= previous_counter <= counter:
            self.counter_wh = None
        else:
            delta = counter - previous_counter
            self.counter_wh += delta
            # Detect a meter that stalls late. A delayed batch can pay off the
            # deficit, but past surplus cannot mask a subsequent stall.
            conservative_wh = max(0.95 * lower_ws, 0.5 * measured_ws) / 3600
            self.unreported_wh = max(0.0, self.unreported_wh + conservative_wh - delta)
            self.deficit_seconds = self.deficit_seconds + seconds if self.unreported_wh > 1 else 0
            # Some stations always send zero for an unsupported energy meter.
            self.has_counter |= counter > 0
            self.whole_wh_meter &= previous_counter % 1 == 0 and counter % 1 == 0

    def finish_span(self, *, interrupted=False):
        self.fragmented |= interrupted
        power_wh = self.power_ws / 3600
        counter = self.counter_wh
        energy, source = power_wh, "power"
        if self.has_counter and counter is not None:
            # Compare on the same covered span. The lower endpoint of each
            # pair allows for switching loads; allow 1 Wh and 5% for
            # quantization and timing differences. Flag a continuing deficit
            # on a changing load after two minutes beyond the meter resolution.
            low = counter + 1 < 0.95 * self.lower_ws / 3600
            above_capacity = self.rated_wh > 0 and counter > self.rated_wh + 1
            if low or self.deficit_seconds >= 120 or above_capacity:
                self.conflict_spans += 1
                self.conflict_power_wh += power_wh
                self.conflict_counter_wh += counter
            else:
                # Every cut introduces another pair of rounded meter readings.
                # Use the same fractional estimate for either rounding direction.
                rounding = (self.fragmented and self.whole_wh_meter and power_wh > 0
                            and 0 < abs(counter - power_wh) < 1)
                if counter > 0 and not rounding:
                    energy, source = counter, "counter"
        if energy > 0:
            self.wh += energy
            self.sources.add(source)
        self.reset_span()


def counter_increased(previous, current):
    return previous is not None and current is not None and 0 <= previous < current


def short_discharge_gap(seconds, old_interval, interval, old_trace, trace, failures):
    """Only estimate a brief, bracketed interruption of the same polling run."""
    if failures > 1 or old_interval != interval or not 0 < seconds <= min(30, 2.5 * interval):
        return False
    if old_trace is None or trace is None:
        return old_trace is None and trace is None and failures == 1
    return old_trace[0] == trace[0] and 1 <= trace[1] - old_trace[1] <= 2


def discharge_report(readings, start, end, interval):
    """Measure covered energy and separately estimate brief interruptions."""
    coverage = CoverageTimeline(start, end)
    max_gap = 0
    retry_bridged_intervals = 0
    backup_energy, grid_energy = OutputEnergy(), OutputEnergy()
    gap_backup_ws = gap_grid_ws = estimated_gap_seconds = 0.0
    samples = 0
    previous = None
    observed_start = observed_end = None
    soc_start = soc_end = lowest_soc = None
    rated_values = set()
    soc_rose = False
    charging_detected = False
    failed_samples = 0
    failures_between = 0
    input_during_gap = False
    first_failure = last_failure = None

    for timestamp, values, sample_interval, trace in readings:
        grid_seen = numeric((values or {}).get("ongrid_power")) or 0
        pv_seen = numeric((values or {}).get("pv_power")) or 0
        input_seen = grid_seen < 0 or pv_seen > 0
        charging_detected = charging_detected or input_seen
        sample = sample_values(values)
        if sample is None:
            failed_samples += 1
            failures_between += 1
            input_during_gap = input_during_gap or input_seen
            if first_failure is None:
                first_failure = timestamp
            last_failure = timestamp
            continue
        backup, grid, pv, soc, rated = sample
        counters = tuple(numeric(values.get(key)) for key in (
            "total_load_energy", "total_grid_output_energy", "total_grid_input_energy", "total_pv_energy",
        ))
        load_counter, grid_counter, grid_input_counter, pv_counter = counters
        cadence = sample_interval or interval
        if samples == 0:
            observed_start, soc_start = timestamp, soc
            if first_failure is None:
                coverage.add(start, timestamp, "edges")
            else:
                coverage.add(start, first_failure, "edges")
                coverage.add(first_failure, timestamp, "gap")
        samples += 1
        observed_end, soc_end = timestamp, soc
        if rated is not None:
            rated_values.add(rated)
        if soc is not None:
            lowest_soc = soc if lowest_soc is None else min(lowest_soc, soc)
            soc_rose = soc_rose or soc > lowest_soc + 1

        if previous is not None:
            earlier, (old_backup, old_grid, old_pv, _, old_rated), old_interval, old_trace, old_counters = previous
            old_load_counter, old_grid_counter, old_grid_input_counter, old_pv_counter = old_counters
            seconds = timestamp - earlier
            max_gap = max(max_gap, seconds)
            normal_limit = normal_poll_gap(old_interval)
            allowance = retry_allowance(old_trace, trace)
            grid_input = min(grid, old_grid) < 0 or counter_increased(old_grid_input_counter, grid_input_counter)
            pv_input = max(pv, old_pv) > 0 or counter_increased(old_pv_counter, pv_counter)
            charging_detected = charging_detected or grid_input or pv_input
            gap = last_failure is not None or allowance is None or seconds > normal_limit + allowance
            if gap or grid_input or pv_input:
                backup_energy.finish_span(interrupted=True)
                grid_energy.finish_span(interrupted=True)
            if gap:
                coverage.add(earlier, timestamp, "gap")
                if not (grid_input or pv_input or input_during_gap) and short_discharge_gap(
                    seconds, old_interval, cadence, old_trace, trace, failures_between,
                ):
                    estimated_gap_seconds += seconds
                    gap_backup_ws += (backup + old_backup) * seconds / 2
                    gap_grid_ws += (grid + old_grid) * seconds / 2
            elif grid_input and pv_input:
                coverage.add(earlier, timestamp, "grid_pv")
            elif grid_input:
                coverage.add(earlier, timestamp, "grid")
            elif pv_input:
                coverage.add(earlier, timestamp, "pv")
            elif seconds > 0:
                if seconds > normal_limit:
                    retry_bridged_intervals += 1
                coverage.add(earlier, timestamp, "retry" if allowance > 0 else "covered")
                capacity = max(rated or 0, old_rated or 0)
                backup_energy.add(old_backup, backup, seconds, old_load_counter, load_counter, capacity)
                grid_energy.add(old_grid, grid, seconds, old_grid_counter, grid_counter, capacity)
        previous = timestamp, sample, cadence, trace, counters
        first_failure = last_failure = None
        failures_between = 0
        input_during_gap = False

    backup_energy.finish_span()
    grid_energy.finish_span()
    duration = end - start
    if observed_end is None:
        coverage.add(start, end, "no_data")
    elif last_failure is not None:
        coverage.add(observed_end, last_failure, "gap")
        coverage.add(last_failure, end, "edges")
    else:
        coverage.add(observed_end, end, "edges")
    covered = coverage.seconds.get("covered", 0) + coverage.seconds.get("retry", 0)
    gap_seconds = coverage.seconds.get("gap", 0)
    charging_seconds = sum(coverage.seconds.get(key, 0) for key in ("grid", "pv", "grid_pv"))
    backup_wh = backup_energy.wh if covered else None
    grid_wh = grid_energy.wh if covered else None
    delivered_wh = backup_wh + grid_wh if covered else None
    sources = backup_energy.sources | grid_energy.sources
    energy_source = ("mixed" if len(sources) > 1 else next(iter(sources), "power")) if covered else None
    short_gap_estimate = None
    if covered and estimated_gap_seconds:
        short_gap_estimate = {
            "seconds": estimated_gap_seconds,
            "backup_wh": gap_backup_ws / 3600,
            "grid_wh": gap_grid_ws / 3600,
            "delivered_wh": delivered_wh + (gap_backup_ws + gap_grid_ws) / 3600,
        }
    counter_conflicts = [
        {"output": output, "spans": energy.conflict_spans,
         "counter_wh": energy.conflict_counter_wh, "power_wh": energy.conflict_power_wh}
        for output, energy in (("backup", backup_energy), ("grid", grid_energy))
        if energy.conflict_spans
    ]
    issues = []
    if counter_conflicts:
        issues.append("Счётчик расходится с замерами мощности. Сравнение с эталоном по данным станции недоступно.")
    if samples < 2:
        issues.append("Для расчёта нужны хотя бы два замера мощности в выбранном интервале.")
    elif gap_seconds or failed_samples:
        issues.append("Участки без показаний мощности исключены из расчёта. Сравнение с эталоном недоступно.")
    if charging_seconds:
        issues.append("Участки с импортом из сети или входом от PV исключены из разряда.")
    if samples >= 2 and duration > 0 and covered / duration < 0.95:
        issues.append("Замерами покрыто меньше 95% выбранного периода.")
    if soc_rose:
        issues.append("За период SOC поднимался больше чем на 1 процентный пункт.")
    if samples >= 2 and (soc_start is None or soc_end is None):
        issues.append("Нет показаний SOC на обеих границах замера.")
    elif samples >= 2 and soc_start - soc_end < 20:
        issues.append("Для сравнения с эталоном нужен спад SOC хотя бы на 20 процентных пунктов.")
    if delivered_wh == 0:
        issues.append("На выходах не зарегистрирована отданная энергия.")
    if len(rated_values) > 1:
        issues.append("Устройство сообщало разные значения номинальной ёмкости.")

    return {
        "start": start, "end": end,
        "observed_start": observed_start, "observed_end": observed_end,
        "backup_wh": backup_wh, "grid_wh": grid_wh, "delivered_wh": delivered_wh,
        "energy_source": energy_source, "short_gap_estimate": short_gap_estimate,
        "counter_conflicts": counter_conflicts,
        "soc_start": soc_start, "soc_end": soc_end,
        "rated_wh": next(iter(rated_values)) if len(rated_values) == 1 else None,
        "covered_seconds": covered, "excluded_seconds": max(0, duration - covered),
        "max_gap_seconds": max_gap, "samples": samples,
        "failed_samples": failed_samples,
        "gap_seconds": gap_seconds, "retry_bridged_intervals": retry_bridged_intervals,
        "charging_seconds": charging_seconds, "charging_detected": charging_detected,
        "coverage": coverage.result(),
        "valid_for_comparison": delivered_wh is not None and not issues,
        "issues": issues,
    }
