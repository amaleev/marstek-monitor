"""Local SQLite storage for telemetry samples and failed polls."""

import csv
import io
import json
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from heapq import heappush, heapreplace, merge
from pathlib import Path

from discharge import retry_allowance


def flatten(value, parent=""):
    """Return object leaves with dotted paths. Preserve arrays as JSON values."""
    for field, item in value.items():
        key = f"{parent}.{field}" if parent else field
        if isinstance(item, dict) and item:
            yield from flatten(item, key)
        else:
            yield key, item


def metric_kind(value):
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return "text"


class ChartBucket:
    """Bounded rendering candidates plus counts for one metric and time bucket."""

    max_completed_runs = 8

    def __init__(self):
        self.valid = 0
        self.missed = 0
        self.first = self.last = self.minimum = self.maximum = self.first_missing = None
        self.run_start = None
        self.completed_runs = []

    def _end_run(self):
        if self.run_start is None:
            return
        # Keep the longest valid runs when many outages share a rendering bucket.
        start, stop = self.run_start, self.last
        candidate = (stop[0] - start[0], start[1], start, stop)
        if len(self.completed_runs) < self.max_completed_runs:
            heappush(self.completed_runs, candidate)
        elif candidate > self.completed_runs[0]:
            heapreplace(self.completed_runs, candidate)
        self.run_start = None

    def add(self, row_id, timestamp, value, is_numeric, split):
        point = (timestamp, row_id, value)
        missing = value is None or (is_numeric and type(value) not in (int, float))
        if split or missing:
            self._end_run()
        if missing:
            self.missed += 1
            if self.first_missing is None:
                self.first_missing = (timestamp, row_id, None)
            return False
        self.valid += 1
        if self.run_start is None:
            self.run_start = point
        if self.first is None:
            self.first = point
        self.last = point
        if is_numeric:
            if self.minimum is None or value < self.minimum[2]:
                self.minimum = point
            if self.maximum is None or value > self.maximum[2]:
                self.maximum = point
        return True

    def series(self):
        unique = {point[1]: point for point in (
            self.first, self.last, self.minimum, self.maximum, self.first_missing, self.run_start,
        ) if point is not None}
        for _, _, start, stop in self.completed_runs:
            unique[start[1]] = start
            unique[stop[1]] = stop
        return [[timestamp, value] for timestamp, _, value in sorted(unique.values())]

    def summary(self, start, end):
        return {
            "start": start, "end": end, "valid": self.valid, "missed": self.missed,
            "min": None if self.minimum is None else self.minimum[2],
            "max": None if self.maximum is None else self.maximum[2],
        }


def gap_between(previous, timestamp, trace):
    if previous is None:
        return False, 0
    previous_time, interval, old_trace = previous
    retry_time = retry_allowance(old_trace, trace)
    if retry_time is None:
        same_run = trace is not None and old_trace is not None and trace[0] == old_trace[0]
        return True, max(0, trace[1] - old_trace[1] - 1) if same_run else 0
    return bool(interval and timestamp - previous_time > 1.5 * interval + 2 + retry_time), 0


class ChartGaps:
    def __init__(self):
        self.ranges = []
        self.last_missing = -2

    def add(self, start, end, index, missing):
        consecutive = missing and self.last_missing == index - 1
        if self.ranges and (consecutive or start <= self.ranges[-1][1]):
            self.ranges[-1][1] = end
        else:
            self.ranges.append([start, end])
        if missing:
            self.last_missing = index


def safe_csv_cell(value):
    if isinstance(value, (bool, list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, str) and re.match(r"^[\x00-\x20]*[=+@\-]|^[\t\r\n]", value):
        return "'" + value
    return value


class Storage:
    def __init__(self, path, catalog, methods):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.catalog = catalog
        self.methods = tuple(sorted(methods, key=len, reverse=True))
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY,
                    method TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    payload TEXT,
                    error TEXT,
                    poll_interval REAL,
                    poll_trace TEXT
                );
                CREATE INDEX IF NOT EXISTS samples_method_time ON samples(method, timestamp, id);
                CREATE INDEX IF NOT EXISTS samples_success ON samples(method, timestamp, id)
                    WHERE payload IS NOT NULL;
                CREATE TABLE IF NOT EXISTS extra_metrics (
                    key TEXT PRIMARY KEY,
                    method TEXT NOT NULL,
                    kind TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS monitor_settings (
                    name TEXT PRIMARY KEY,
                    value REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS station_connection (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS station_modbus_connection (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outage_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    config TEXT NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(samples)")}
            if "poll_interval" not in columns:
                db.execute("ALTER TABLE samples ADD COLUMN poll_interval REAL")
            if "poll_trace" not in columns:
                db.execute("ALTER TABLE samples ADD COLUMN poll_trace TEXT")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def get_poll_interval(self, default):
        with self.connection() as db:
            row = db.execute("SELECT value FROM monitor_settings WHERE name = 'poll_interval'").fetchone()
        return row["value"] if row else default

    def set_poll_interval(self, interval):
        with self.connection() as db:
            db.execute("""
                INSERT INTO monitor_settings (name, value) VALUES ('poll_interval', ?)
                ON CONFLICT(name) DO UPDATE SET value=excluded.value
            """, (interval,))

    def get_station(self, protocol="udp"):
        table = "station_modbus_connection" if protocol == "modbus" else "station_connection"
        with self.connection() as db:
            row = db.execute(f"SELECT host, port FROM {table} WHERE id = 1").fetchone()
        return tuple(row) if row is not None else None

    def set_station(self, host, port, *, protocol="udp"):
        table = "station_modbus_connection" if protocol == "modbus" else "station_connection"
        with self.connection() as db:
            db.execute(f"""
                INSERT INTO {table} (id, host, port) VALUES (1, ?, ?)
                ON CONFLICT (id) DO UPDATE SET host = excluded.host, port = excluded.port
            """, (host, port))

    def get_outage_settings(self):
        with self.connection() as db:
            row = db.execute("SELECT config FROM outage_settings WHERE id = 1").fetchone()
        return json.loads(row["config"]) if row else None

    def set_outage_settings(self, config):
        with self.connection() as db:
            db.execute("""
                INSERT INTO outage_settings (id, config) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET config = excluded.config
            """, (json.dumps(config, allow_nan=False),))

    def record(self, method, timestamp, result, error, *, interval=None, poll_trace=None):
        values = None
        if result is not None:
            values = {}
            for field, value in flatten(result):
                key = f"{method}.{field}"
                meta = self.catalog.get(key)
                if meta and meta["kind"] == "number" and isinstance(value, str):
                    try:
                        number = float(value)
                        if math.isfinite(number):
                            value = number
                    except ValueError:
                        pass
                values[key] = value

        with self.connection() as db:
            if values:
                db.executemany("""
                    INSERT INTO extra_metrics (key, method, kind)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET kind=excluded.kind
                    WHERE extra_metrics.kind != excluded.kind
                """, ((key, method, metric_kind(value)) for key, value in values.items()
                      if key not in self.catalog and value is not None))
                db.executemany("""
                    INSERT OR IGNORE INTO extra_metrics (key, method, kind) VALUES (?, ?, 'text')
                """, ((key, method) for key, value in values.items()
                      if key not in self.catalog and value is None))

            db.execute("""
                INSERT INTO samples (method, timestamp, payload, error, poll_interval, poll_trace)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (method, timestamp, None if values is None else json.dumps(values), error, interval,
                  None if poll_trace is None else json.dumps(poll_trace)))

    def method_for(self, key):
        return next((method for method in self.methods if key.startswith(f"{method}.")), None)

    def _metadata(self, db):
        columns = {}
        for key, meta in self.catalog.items():
            columns[key] = (self.method_for(key), meta)
        for row in db.execute("SELECT key, method, kind FROM extra_metrics ORDER BY key"):
            key = row["key"]
            method = row["method"]
            field = key.removeprefix(f"{method}.")
            columns.setdefault(key, (method, {
                "label": field, "unit": "", "group": "Дополнительно", "kind": row["kind"],
            }))
        return columns

    def latest(self):
        methods = {}
        success = {}
        metrics = {}
        with self.connection() as db:
            db.execute("BEGIN")
            for method in self.methods:
                attempt = db.execute("""
                    SELECT timestamp, payload, error FROM samples WHERE method = ?
                    ORDER BY timestamp DESC, id DESC LIMIT 1
                """, (method,)).fetchone()
                if not attempt:
                    methods[method] = {"state": "waiting", "timestamp": None, "error": None}
                    continue
                failed = attempt["payload"] is None
                methods[method] = {
                    "state": "error" if failed else "ok",
                    "timestamp": attempt["timestamp"],
                    "error": attempt["error"],
                }
                recent = attempt
                if failed:
                    recent = db.execute("""
                        SELECT timestamp, payload FROM samples
                        WHERE method = ? AND payload IS NOT NULL
                        ORDER BY timestamp DESC, id DESC LIMIT 1
                    """, (method,)).fetchone()
                if recent:
                    success[method] = (recent["timestamp"], json.loads(recent["payload"]))

            for key, (method, meta) in self._metadata(db).items():
                timestamp, values = success.get(method, (None, {}))
                metrics[key] = dict(meta, value=values.get(key), timestamp=timestamp if key in values else None)
        return {"methods": methods, "metrics": metrics}

    def history(self, keys, start, end, points):
        with self.connection() as db:
            db.execute("BEGIN")
            columns = self._metadata(db)
            by_method = {}
            series = {}
            for key in keys:
                method, _ = columns[key]
                by_method.setdefault(method, []).append(key)
                series[key] = []

            width = (end - start) / points
            for method, fields in by_method.items():
                rows = db.execute("""
                    WITH buckets AS (
                        SELECT id, timestamp,
                               MIN(:last, CAST((timestamp - :start) / :width AS INTEGER)) AS bucket
                        FROM samples
                        WHERE method = :method AND timestamp BETWEEN :start AND :end
                    ), representatives AS (
                        SELECT id,
                               ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY timestamp DESC, id DESC) AS rank
                        FROM buckets
                    )
                    SELECT timestamp, payload FROM representatives
                    JOIN samples USING (id) WHERE rank = 1 ORDER BY timestamp, id
                """, {"method": method, "start": start, "end": end, "width": width, "last": points - 1})
                for row in rows:
                    values = json.loads(row["payload"]) if row["payload"] is not None else {}
                    for key in fields:
                        series[key].append([row["timestamp"], values.get(key)])
        return series

    def history_bounds(self):
        # Seek the edges of each method in the existing (method, timestamp) index,
        # including methods from older firmware. No global timestamp index is needed.
        with self.connection() as db:
            row = db.execute("""
                WITH RECURSIVE methods(method) AS (
                    SELECT MIN(method) FROM samples
                    UNION ALL
                    SELECT (SELECT MIN(method) FROM samples WHERE method > methods.method)
                    FROM methods WHERE method IS NOT NULL
                )
                SELECT MIN((SELECT timestamp FROM samples WHERE method = methods.method
                            ORDER BY timestamp ASC LIMIT 1)) AS first,
                       MAX((SELECT timestamp FROM samples WHERE method = methods.method
                            ORDER BY timestamp DESC LIMIT 1)) AS last
                FROM methods WHERE method IS NOT NULL
            """).fetchone()
            return dict(row)

    # Beyond this many polls exact traces are expensive to regenerate on every refresh.
    # Only wide calendar views opt in to representative sampling. CSV always uses raw rows.
    max_calendar_rows_per_method = 24000

    def _dense_calendar_method(self, db, method, start, end):
        return db.execute("""
            SELECT 1 FROM samples WHERE method = ? AND timestamp >= ? AND timestamp < ?
            LIMIT 1 OFFSET ?
        """, (method, start, end, self.max_calendar_rows_per_method)).fetchone() is not None

    @staticmethod
    def _calendar_representatives(db, method, start, end, points, width):
        # Two index seeks per display bucket, independent of the age of the database.
        return db.execute("""
            WITH RECURSIVE slots(i) AS (
                VALUES (0) UNION ALL SELECT i + 1 FROM slots WHERE i + 1 < :points
            ), spans(lo, hi) AS (
                SELECT :start + i * :width,
                       CASE WHEN i + 1 = :points THEN :end ELSE :start + (i + 1) * :width END
                FROM slots
            ), ids(id) AS (
                SELECT (SELECT id FROM samples WHERE method = :method AND timestamp >= lo AND timestamp < hi
                        ORDER BY timestamp, id LIMIT 1) FROM spans
                UNION
                SELECT (SELECT id FROM samples WHERE method = :method AND timestamp >= lo AND timestamp < hi
                        ORDER BY timestamp DESC, id DESC LIMIT 1) FROM spans
            )
            SELECT s.id, s.timestamp, s.payload, s.poll_interval, s.poll_trace
            FROM ids JOIN samples AS s USING (id) ORDER BY s.timestamp, s.id
        """, {"method": method, "start": start, "end": end, "width": width, "points": points})

    def history_chart(self, keys, start, end, points, *, calendar=False):
        """Keep extrema and missed readings even when many polls share one bucket."""
        series = {key: [] for key in keys}
        buckets = {key: [] for key in keys}
        gaps = {key: [] for key in keys}
        sampled = []
        stop = math.nextafter(end, -math.inf) if calendar else end
        width = (end - start) / points
        with self.connection() as db:
            db.execute("BEGIN")
            groups = self._history_groups(db, keys)
            for method, fields in groups.items():
                columns = {key: [] for key in fields}
                field_types = [(key, meta["kind"] == "number", ChartGaps()) for key, meta in fields.items()]
                overview = (calendar and end - start > 2 * 86400
                            and self._dense_calendar_method(db, method, start, end))
                if overview:
                    sampled.extend(fields)
                    rows = self._calendar_representatives(db, method, start, end, points, width)
                else:
                    rows = db.execute("""
                        SELECT id, timestamp, payload, poll_interval, poll_trace FROM samples
                        WHERE method = ? AND timestamp BETWEEN ? AND ? ORDER BY timestamp, id
                    """, (method, start, stop))
                previous = None
                active_index = -1
                for row_index, (row_id, timestamp, payload, interval, raw_trace) in enumerate(rows):
                    index = min(points - 1, int((timestamp - start) / width))
                    new_bucket = index != active_index
                    if new_bucket:
                        active_index = index
                        active_buckets = []
                        for key, is_numeric, outages in field_types:
                            bucket = ChartBucket()
                            columns[key].append((index, bucket))
                            active_buckets.append((key, is_numeric, outages, bucket))
                    trace = json.loads(raw_trace) if raw_trace is not None else None
                    # Between adjacent buckets the last and first polls are consecutive.
                    # Within a sampled bucket, intervening polls were deliberately omitted.
                    split, skipped = gap_between(previous, timestamp, trace) if new_bucket or not overview else (False, 0)
                    if trace is None and method not in ("ES.GetStatus", "Computed"):
                        interval = None
                    values = json.loads(payload) if payload is not None else {}
                    for key, is_numeric, outages, bucket in active_buckets:
                        present = bucket.add(row_id, timestamp, values.get(key), is_numeric, split)
                        if split or not present:
                            outages.add(previous[0] if split else timestamp, timestamp, row_index, not present)
                            bucket.missed += skipped
                    previous = timestamp, interval, trace
                for key, _, outages in field_types:
                    for index, bucket in columns[key]:
                        series[key].extend(bucket.series())
                        buckets[key].append(bucket.summary(start + index * width, min(end, start + (index + 1) * width)))
                    gaps[key] = outages.ranges
        return {"series": series, "buckets": buckets, "gaps": gaps, "sampled": sampled}

    def _history_groups(self, db, keys):
        columns = self._metadata(db)
        groups = {}
        for key in keys:
            method, meta = columns[key]
            groups.setdefault(method, {})[key] = meta
        return groups

    def _csv_samples(self, method, start, end, last_id):
        cursor_timestamp, cursor_id = start, 0
        while True:
            # Release each read snapshot before sending a chunk to the client.
            with self.connection() as db:
                rows = db.execute("""
                    SELECT timestamp, id, payload, error FROM samples
                    WHERE method = ? AND (timestamp, id) > (?, ?) AND timestamp <= ? AND id <= ?
                    ORDER BY timestamp, id LIMIT 512
                """, (method, cursor_timestamp, cursor_id, end, last_id)).fetchall()
            if not rows:
                break
            for row in rows:
                yield (row["timestamp"], row["id"], method, row["payload"], row["error"])
            cursor_timestamp, cursor_id = rows[-1]["timestamp"], rows[-1]["id"]

    def history_csv(self, keys, start, end):
        """Return a validated CSV header and an iterator over all selected raw samples."""
        with self.connection() as db:
            db.execute("BEGIN")
            groups = self._history_groups(db, keys)
            last_id = db.execute("SELECT COALESCE(MAX(id), 0) FROM samples").fetchone()[0]
        header = b"\xef\xbb\xbftimestamp,metric,value,unit,status,error\r\n"
        return header, self._csv_chunks(groups, start, end, last_id)

    def _csv_chunks(self, groups, start, end, last_id):
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        streams = (self._csv_samples(method, start, end, last_id) for method in groups)
        for timestamp, _, method, payload, error in merge(*streams):
            date = datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="microseconds")
            values = json.loads(payload) if payload is not None else {}
            for key, meta in groups[method].items():
                value = values.get(key)
                status = "failed" if payload is None else "missing" if value is None else "ok"
                writer.writerow(map(safe_csv_cell, (date, key, value, meta["unit"], status, error)))
            if output.tell() >= 65536:
                yield output.getvalue().encode()
                output.seek(0)
                output.truncate(0)
        if output.tell():
            yield output.getvalue().encode()

    def readings(self, method, start, end):
        """Stream raw method readings without the aggregation used for graphs."""
        prefix = f"{method}."
        with self.connection() as db:
            rows = db.execute("""
                SELECT timestamp, payload, poll_interval, poll_trace FROM samples
                WHERE method = ? AND timestamp BETWEEN ? AND ?
                ORDER BY timestamp, id
            """, (method, start, end))
            for row in rows:
                yield self._reading(row, prefix)

    @staticmethod
    def _reading(row, prefix):
        payload = row["payload"]
        trace = tuple(json.loads(row["poll_trace"])) if row["poll_trace"] is not None else None
        values = None if payload is None else {
            key.removeprefix(prefix): value for key, value in json.loads(payload).items()
        }
        return row["timestamp"], values, row["poll_interval"], trace

    def power_readings_after(self, last_id):
        """Stream new power readings in polling order for the diagnostic totals."""
        with self.connection() as db:
            rows = db.execute("""
                SELECT id, timestamp, payload, poll_interval, poll_trace FROM samples NOT INDEXED
                WHERE id > ? AND method = 'ES.GetStatus'
                ORDER BY id
            """, (last_id,))
            for row in rows:
                yield row["id"], *self._reading(row, "ES.GetStatus.")
