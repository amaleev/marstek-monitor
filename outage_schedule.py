"""Read published Ukrainian power outage schedules in Kyiv local time."""

import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as wall_time, timedelta
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


KYIV = ZoneInfo("Europe/Kyiv")
REGIONS = {
    "kyiv": "Киев",
    "kyiv-region": "Киевская область",
    "dnipro": "Днепропетровская область (ДТЭК)",
    "dnipro-cek": "Днепропетровская область (ЦЭК)",
    "odesa": "Одесская область",
    "lviv": "Львовская область",
}

YASNO_URL = "https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/{}/dsos/{}/planned-outages"
DTEK_URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/{}.json"
LVIV_URL = "https://api.loe.lviv.ua/api/menu_items/238"
_LVIV_TOMORROW_URL = "https://api.loe.lviv.ua/api/menu_items/256"

_YASNO_IDS = {"kyiv": (25, 902), "dnipro": (3, 301), "dnipro-cek": (3, 303)}
_HOUR_OFFSETS = {"no": (0, 60), "first": (0, 30), "second": (30, 60)}
_HOUR_STATES = {*_HOUR_OFFSETS, "yes", "maybe", "mfirst", "msecond"}
_REQUEST_TIMEOUT = 3
_MAX_BODY = 1024 * 1024
_REFRESH_AFTER = 300
_RETRY_AFTER = 60
_EXPIRE_AFTER = 1800

Window = tuple[float, float]


@dataclass
class _Publication:
    windows: list[Window] = field(default_factory=list)
    emergency: bool = False
    reported_stale: bool = False


@dataclass
class _CacheEntry:
    payload: dict | None = None
    fetched_at: float | None = None
    refresh_at: float = float("-inf")
    lock: threading.Lock = field(default_factory=threading.Lock)


def _fetch_json(url):
    request = Request(url, headers={
        "User-Agent": "marstek-monitor",
        "Accept": "application/json, application/ld+json",
    })
    with urlopen(request, timeout=_REQUEST_TIMEOUT) as response:
        body = response.read(_MAX_BODY + 1)
    if len(body) > _MAX_BODY:
        raise ValueError("Schedule response exceeded the size limit")
    return json.loads(body)


def _object(value):
    return value if isinstance(value, dict) else {}


def _timestamp(day: date, minute: int) -> float:
    midnight = datetime.combine(day, wall_time.min, KYIV)
    return (midnight + timedelta(minutes=minute)).timestamp()


def _windows(day: date, offsets: list[tuple[int, int]]) -> list[Window]:
    try:
        times = [(_timestamp(day, start), _timestamp(day, end)) for start, end in offsets]
    except (ValueError, OverflowError, OSError):
        return []
    return [(start, end) for start, end in times if start < end]


def _yasno_date(value):
    if not isinstance(value, str):
        return None
    try:
        published = datetime.fromisoformat(value)
        if published.tzinfo is not None:
            published = published.astimezone(KYIV)
        return published.date()
    except (ValueError, OverflowError):
        return None


def _yasno_days(payload, queue):
    group = _object(_object(payload).get(queue))
    days = {}
    for key in ("today", "tomorrow"):
        record = _object(group.get(key))
        day = _yasno_date(record.get("date"))
        status = record.get("status")
        if day is None:
            continue
        if status == "EmergencyShutdowns":
            days[day] = _Publication(emergency=True)
        elif status == "NoOutages":
            days.setdefault(day, _Publication())
        elif status == "ScheduleApplies" and isinstance(record.get("slots"), list):
            intervals = []
            for slot in record["slots"]:
                slot = _object(slot)
                start, end = slot.get("start"), slot.get("end")
                if type(start) is not int or type(end) is not int or not 0 <= start < end <= 1440:
                    break
                if slot.get("type") == "Definite":
                    intervals.append((start, end))
            else:
                days.setdefault(day, _Publication(_windows(day, intervals)))
    return days


def _mirror_days(payload, group):
    data = _object(payload)
    status = _object(data.get("lastUpdateStatus"))
    stale = status.get("ok") is not True
    dates = _object(_object(data.get("fact")).get("data"))
    days = {}
    for epoch, queues in dates.items():
        try:
            day = datetime.fromtimestamp(int(epoch), KYIV).date()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        hours = _object(_object(queues).get(group))
        intervals = []
        for hour in range(1, 25):
            state = hours.get(str(hour))
            if not isinstance(state, str) or state not in _HOUR_STATES:
                break
            if state in _HOUR_OFFSETS:
                start, end = _HOUR_OFFSETS[state]
                hour_start = (hour - 1) * 60
                intervals.append((hour_start + start, hour_start + end))
        else:
            days[day] = _Publication(_windows(day, intervals), reported_stale=stale)
    return days


class _LvivText(HTMLParser):
    _block_tags = {"p", "br", "div", "li", "tr", "td", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = True
        if tag in self._block_tags:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = False
        if tag in self._block_tags:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


_LVIV_DATE = re.compile(r"графік\w*\s+погодинних\s+відключень[^\d]{0,80}(\d{1,2}\.\d{1,2}\.\d{4})", re.I)
_LVIV_GROUP = re.compile(r"\bгрупа\s+(\d+\.\d+)\b", re.I)
_LVIV_STATUS = re.compile(
    r"(?P<outage>електроенергії\s+немає)|електроенергія\s+є|відключень\s+(?:немає|не заплановано)", re.I
)
_LVIV_RANGE = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})\s*(?:до|[-–—])\s*(\d{1,2}):(\d{2})(?!\d)", re.I)


def _lviv_day(html, queue):
    if not isinstance(html, str) or not html.strip():
        return None
    parser = _LvivText()
    try:
        parser.feed(html)
        parser.close()
    except AssertionError:
        return None
    text = " ".join("".join(parser.parts).split())
    heading = _LVIV_DATE.search(text)
    if heading is None:
        return None
    try:
        day = datetime.strptime(heading[1], "%d.%m.%Y").date()
    except ValueError:
        return None

    groups = list(_LVIV_GROUP.finditer(text, heading.end()))
    for index, group in enumerate(groups):
        if group[1] != queue:
            continue
        group_end = groups[index + 1].start() if index + 1 < len(groups) else len(text)
        description = text[group.end():group_end]
        states = list(_LVIV_STATUS.finditer(description))
        if states and not any(state["outage"] for state in states):
            ranges = list(_LVIV_RANGE.finditer(description, states[0].end()))
            all_day = any(tuple(map(int, match.groups())) == (0, 0, 24, 0) for match in ranges)
            return (day, _Publication()) if not ranges or all_day else None

        intervals = []
        for state, following in zip(states, states[1:] + [None]):
            if not state["outage"]:
                continue
            section_end = following.start() if following else len(description)
            for match in _LVIV_RANGE.finditer(description, state.end(), section_end):
                start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
                start = start_hour * 60 + start_minute
                end = end_hour * 60 + end_minute
                if end == 0 and start > 0:
                    end = 1440
                if start_minute < 60 and end_minute < 60 and 0 <= start < end <= 1440:
                    intervals.append((start, end))
        if intervals:
            return day, _Publication(_windows(day, intervals))
    return None


def _lviv_days(payload, queue):
    data = _object(payload)
    for field_name in ("rawHtml", "rawMobileHtml"):
        publication = _lviv_day(data.get(field_name), queue)
        if publication is not None:
            day, schedule = publication
            return {day: schedule}
    return {}


def parse_lviv(payload, queue):
    """Return the dated intervals from one Lviv menu item."""
    days = _lviv_days(payload, queue)
    return {day: schedule.windows for day, schedule in days.items()}, set(), False


def _merge(windows):
    merged = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _published_days(selected, today, tomorrow):
    days = []
    for day in (today, tomorrow):
        entry = selected.get(day)
        if entry is None:
            continue
        publication, _, stale = entry
        next_day = day + timedelta(days=1)
        midnight = _timestamp(next_day, 0)
        following = selected.get(next_day)
        following_published = following is not None and not following[0].emergency
        continues_at_midnight = following_published and any(start == midnight for start, _ in following[0].windows)
        windows = [{
            "start": start,
            "end": end,
            "uncertain_end": end == midnight and not following_published,
            "continues": end == midnight and continues_at_midnight,
        } for start, end in _merge(publication.windows)]
        status = "emergency" if publication.emergency else "stale" if stale else "ready"
        days.append({"date": day.isoformat(), "status": status, "windows": windows})
    return days


class ScheduleClient:
    def __init__(self, fetch=_fetch_json, clock=time.monotonic):
        self._fetch = fetch
        self._clock = clock
        self._cache = {}
        self._cache_lock = threading.Lock()

    def get(self, url):
        with self._cache_lock:
            entry = self._cache.get(url)
            if entry is None:
                entry = self._cache[url] = _CacheEntry()
        with entry.lock:
            now = self._clock()
            if now >= entry.refresh_at:
                try:
                    payload = self._fetch(url)
                    if not isinstance(payload, dict):
                        raise ValueError("Expected a schedule response object")
                except (OSError, HTTPException, ValueError, KeyError, RecursionError):
                    now = self._clock()
                    entry.refresh_at = now + _RETRY_AFTER
                else:
                    now = self._clock()
                    entry.payload = payload
                    entry.fetched_at = now
                    entry.refresh_at = now + _REFRESH_AFTER
            if entry.fetched_at is None:
                return None, True
            age = now - entry.fetched_at
            if age >= _EXPIRE_AFTER:
                entry.payload = None
            return entry.payload, age >= _REFRESH_AFTER

    def schedule(self, region, queue, now_epoch):
        today = datetime.fromtimestamp(now_epoch, KYIV).date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        selected = {}

        def include(label, url, parser, group):
            payload, stale = self.get(url)
            for day, publication in parser(payload, group).items():
                if not yesterday <= day <= tomorrow:
                    continue
                is_stale = stale or publication.reported_stale
                if is_stale and publication.emergency:
                    continue
                previous = selected.get(day)
                if previous is None or (previous[2] and not is_stale):
                    selected[day] = (publication, label, is_stale)

        if region in _YASNO_IDS:
            url = YASNO_URL.format(*_YASNO_IDS[region])
            include("YASNO", url, _yasno_days, queue)
            current = selected.get(today)
            if current is not None and current[0].emergency:
                return {"status": "emergency", "sources": [current[1]], "windows": [],
                        "days": _published_days(selected, today, tomorrow)}

        if region == "lviv":
            include("Львовоблэнерго", LVIV_URL, _lviv_days, queue)
            include("Львовоблэнерго", _LVIV_TOMORROW_URL, _lviv_days, queue)
        elif region in REGIONS:
            covered = all(day in selected and not selected[day][2] for day in (today, tomorrow))
            if not covered:
                mirror_region = region
                mirror_group = f"GPV{queue}"
                if region == "dnipro-cek":
                    mirror_region = "dnipro"
                    number, _, subgroup = queue.partition(".")
                    if number.isascii() and number.isdecimal() and len(number) <= 3:
                        mirror_group = f"GPV{int(number) + 1000}.{subgroup}"
                    else:
                        mirror_group = None
                if mirror_group is not None:
                    include("ДТЭК (зеркало)", DTEK_URL.format(mirror_region), _mirror_days, mirror_group)

        upcoming = [entry for day, entry in selected.items() if day >= today]
        if not upcoming:
            return {"status": "unavailable", "sources": [], "windows": [], "days": []}

        windows = _merge(window for publication, _, _ in selected.values() for window in publication.windows)
        windows = [(start, end) for start, end in windows if end > now_epoch]
        uncertain = False
        forecast_stale = False
        if windows:
            start, end = windows[0]
            start_day = datetime.fromtimestamp(max(start, now_epoch), KYIV).date()
            end_day = datetime.fromtimestamp(end, KYIV).date()
            following = selected.get(end_day)
            uncertain = end == _timestamp(end_day, 0) and (following is None or following[0].emergency)
            forecast_stale = any(stale for day, (_, _, stale) in selected.items() if start_day <= day <= end_day)
        return {
            "status": "stale" if any(stale for _, _, stale in upcoming) else "ready",
            "sources": list(dict.fromkeys(label for _, label, _ in upcoming)),
            "windows": windows,
            "uncertain_end": uncertain,
            "forecast_stale": forecast_stale,
            "days": _published_days(selected, today, tomorrow),
        }
