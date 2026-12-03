"""Named, immutable records of completed capacity tests."""

import json
import math
import re
import time
from sys import float_info

from discharge import discharge_report, numeric


CREATE_SESSIONS = """
    CREATE TABLE IF NOT EXISTS capacity_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot TEXT NOT NULL
    )
"""


class Sessions:
    def __init__(self, store, default_interval):
        self.store = store
        self.default_interval = default_interval
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            schema = db.execute("SELECT sql FROM sqlite_master WHERE name = 'capacity_sessions'").fetchone()
            if schema is None:
                db.execute(CREATE_SESSIONS)
            elif "AUTOINCREMENT" not in schema["sql"].upper():
                # Existing links must keep pointing at the same test after deletion or recreation.
                db.execute("ALTER TABLE capacity_sessions RENAME TO previous_capacity_sessions")
                db.execute(CREATE_SESSIONS)
                db.execute("INSERT INTO capacity_sessions SELECT id, snapshot FROM previous_capacity_sessions")
                db.execute("DROP TABLE previous_capacity_sessions")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(capacity_sessions)")}
            if "submission_id" not in columns:
                db.execute("ALTER TABLE capacity_sessions ADD COLUMN submission_id TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS capacity_submission ON capacity_sessions(submission_id)")

    def list(self):
        with self.store.connection() as db:
            rows = db.execute("SELECT id, snapshot FROM capacity_sessions ORDER BY id DESC").fetchall()
        return [{"id": row["id"], **json.loads(row["snapshot"])} for row in rows]

    def delete(self, session_id):
        if type(session_id) is not int or not 1 <= session_id <= 2**63 - 1:
            raise ValueError("Неверный идентификатор теста.")
        with self.store.connection() as db:
            result = db.execute("DELETE FROM capacity_sessions WHERE id = ?", (session_id,))
            return result.rowcount > 0

    @staticmethod
    def _previous_submission(db, submission_id, inputs):
        entry = db.execute("SELECT id, snapshot FROM capacity_sessions WHERE submission_id = ?", (submission_id,)).fetchone()
        if entry is None:
            return None
        previous = json.loads(entry["snapshot"])
        if any(previous[key] != value for key, value in inputs.items()):
            raise ValueError("Данные замера изменились. Сохрани изменённый тест отдельно.")
        return {"id": entry["id"], **previous}

    def save(self, data):
        now = time.time()
        inputs = validated_session(data, now)
        submission_id = data.get("submission_id")
        if submission_id is not None:
            if not isinstance(submission_id, str) or not re.fullmatch(r"[0-9a-f]{32}", submission_id):
                raise ValueError("Неверный идентификатор сохранения теста.")
            with self.store.connection() as db:
                existing = self._previous_submission(db, submission_id, inputs)
            if existing:
                return existing
        session = inputs.copy()
        start, end = session["start"], session["end"]
        rows = self.store.readings("ES.GetStatus", start, end)
        report = discharge_report(rows, start, end, self.default_interval)
        if report["delivered_wh"] is None and not session["meter_wh"]:
            raise ValueError("Выбери период с данными о разряде или введи показание ваттметра больше нуля.")

        temperature_sum = temperature_samples = 0
        for _, values, _, _ in self.store.readings("Bat.GetStatus", start, end):
            value = numeric((values or {}).get("bat_temp"))
            if value is not None:
                temperature_sum += value
                temperature_samples += 1

        session.update(
            saved_at=now,
            report=report,
            observed_temperature_c=temperature_sum / temperature_samples if temperature_samples else None,
            observed_mean_w=3600 * report["delivered_wh"] / report["covered_seconds"]
            if report["covered_seconds"] else None,
        )
        session["comparison"] = compare(session)
        snapshot = json.dumps(session, ensure_ascii=False, allow_nan=False)
        with self.store.connection() as db:
            entry = db.execute("""
                INSERT INTO capacity_sessions (snapshot, submission_id) VALUES (?, ?)
                ON CONFLICT(submission_id) DO NOTHING
            """, (snapshot, submission_id))
            if entry.rowcount == 0:
                return self._previous_submission(db, submission_id, inputs)
            return {"id": entry.lastrowid, **session}


def validated_session(data, now):
    if not isinstance(data, dict):
        raise ValueError("Нужны параметры завершённого теста.")

    def text(key, default, length):
        value = data.get(key, default)
        if not isinstance(value, str) or len(value.strip()) > length:
            raise ValueError(f"Поле «{key}» содержит неверный текст.")
        return value.strip()

    def number(key, minimum, maximum):
        value = data.get(key)
        if value is None:
            return None
        if (type(value) not in (int, float) or not minimum <= value <= maximum
                or abs(value) > float_info.max):
            raise ValueError(f"Поле «{key}» содержит неверное число.")
        return value

    name = text("name", "", 100)
    if not name:
        raise ValueError("Дай тесту название.")
    start = number("start", 0, now + 10)
    end = number("end", 0, now + 10)
    if start is None or end is None or not start < end or end - start > 31 * 86400:
        raise ValueError("Укажи завершённый период до 31 дня.")
    confirmed = data.get("comparison_confirmed", False)
    if type(confirmed) is not bool:
        raise ValueError("Подтверждение условий должно быть логическим значением.")
    reference = number("reference_wh", 0, math.inf)
    if reference == 0:
        raise ValueError("Эталонное значение должно быть больше нуля.")
    return {
        "name": name, "start": start, "end": end,
        "notes": text("notes", "", 1000),
        "meter_wh": number("meter_wh", 0, math.inf), "reference_wh": reference,
        "comparison_confirmed": confirmed,
        "temperature_c": number("temperature_c", -273.15, math.inf),
        "load_w": number("load_w", 0, math.inf),
        "manual_soc_start": number("manual_soc_start", 0, 100),
        "manual_soc_end": number("manual_soc_end", 0, 100),
    }


def compare(session):
    report = session["report"]
    meter = session["meter_wh"]
    manual = meter is not None
    delivered = meter if manual else report["delivered_wh"]
    reference = session["reference_wh"]
    soc_start = session["manual_soc_start"] if manual and session["manual_soc_start"] is not None else report["soc_start"]
    soc_end = session["manual_soc_end"] if manual and session["manual_soc_end"] is not None else report["soc_end"]
    reason = None
    pct = None
    if report.get("charging_detected") or report.get("charging_seconds", 0) > 0:
        reason = "charging_detected"
    elif reference is None:
        reason = "missing_reference"
    elif manual and not session["comparison_confirmed"]:
        reason = "conditions_unconfirmed"
    elif manual and (soc_start is None or soc_end is None or soc_start - soc_end < 20):
        reason = "soc_span"
    elif not manual and not report["valid_for_comparison"]:
        reason = "api_incomplete"
    elif not delivered:
        reason = "missing_energy"
    else:
        ratio = 100 * (delivered / reference)
        if math.isfinite(ratio):
            pct = ratio
        else:
            reason = "invalid_ratio"
    return {
        "source": "meter" if manual else "api",
        "energy_wh": delivered, "reference_wh": reference, "ratio_percent": pct, "reason": reason,
        "soc_start": soc_start, "soc_end": soc_end,
    }
