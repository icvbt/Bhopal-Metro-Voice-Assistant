"""
Metro data access layer for the Bhopal Metro voice agent.

Loads and validates the curated dataset in backend/data/bhopal_metro.json,
which is transcribed exclusively from official MPMRCL publications.
No external API calls are made anywhere in this module.
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "bhopal_metro.json"

DIRECTIONS = ("towards_aiims", "towards_subhash_nagar")
DAY_TYPES = ("weekday", "sunday_holiday")

_IST_FALLBACK = timezone(timedelta(hours=5, minutes=30))
try:
    _TZ = ZoneInfo("Asia/Kolkata")
except Exception:
    _TZ = _IST_FALLBACK


class MetroDataError(Exception):
    """Base class for metro data errors."""


class DatasetValidationError(MetroDataError):
    """The JSON dataset failed integrity validation."""


class UnknownStationError(MetroDataError):
    def __init__(self, query: str):
        self.query = query
        super().__init__(f"Unrecognized station: {query!r}")


class StationNotOperationalError(MetroDataError):
    def __init__(self, station_name: str, status: str):
        self.station_name = station_name
        self.status = status
        super().__init__(
            f"Station {station_name!r} is not operational (status: {status})"
        )


class InvalidDirectionError(MetroDataError):
    def __init__(self, direction: str):
        self.direction = direction
        super().__init__(
            f"Invalid direction {direction!r}. "
            f"Valid directions: {', '.join(DIRECTIONS)}"
        )


@dataclass(frozen=True)
class Station:
    id: str
    code: str | None
    name_en: str
    name_hi: str | None
    status: str
    interchange: bool
    order_on_corridor: int | None
    note: str | None


# ============================================================
# LOADING AND VALIDATION
# ============================================================


def _parse_hhmm(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match:
        raise DatasetValidationError(f"Invalid time value: {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise DatasetValidationError(f"Time out of range: {value!r}")
    return hour, minute


def _validate(data: dict) -> None:
    for key in ("meta", "operational_corridor", "stations", "fares", "schedule"):
        if key not in data:
            raise DatasetValidationError(f"Missing top-level key: {key}")

    stations = {s["id"]: s for s in data["stations"]}
    if len(stations) != len(data["stations"]):
        raise DatasetValidationError("Duplicate station ids in dataset")

    corridor_ids = data["operational_corridor"]["station_ids_in_order"]
    if len(corridor_ids) != len(set(corridor_ids)):
        raise DatasetValidationError("Duplicate ids in operational corridor")

    operational_ids = [
        sid for sid, s in stations.items() if s["status"] == "operational"
    ]
    if set(corridor_ids) != set(operational_ids):
        raise DatasetValidationError(
            "Operational corridor stations must match operational-status stations"
        )

    orders = sorted(stations[sid]["order_on_corridor"] for sid in corridor_ids)
    if orders != list(range(1, len(corridor_ids) + 1)):
        raise DatasetValidationError(
            "order_on_corridor must be a contiguous 1..N sequence"
        )

    matrix = data["fares"]["matrix"]
    if set(matrix) != set(corridor_ids):
        raise DatasetValidationError(
            "Fare matrix rows must cover exactly the operational stations"
        )
    for origin, row in matrix.items():
        if set(row) != set(corridor_ids):
            raise DatasetValidationError(
                f"Fare matrix row for {origin!r} has wrong destination set"
            )
        if row[origin] is not None:
            raise DatasetValidationError(f"Diagonal fare for {origin!r} must be null")
        for destination, fare in row.items():
            if fare is not None and (not isinstance(fare, int) or fare <= 0):
                raise DatasetValidationError(
                    f"Invalid fare {fare!r} for {origin}->{destination}"
                )
            if fare is not None and matrix[destination][origin] != fare:
                raise DatasetValidationError(
                    f"Asymmetric fare: {origin}->{destination} vs reverse"
                )

    headway = data["schedule"]["headway_minutes"]
    if headway < 1:
        raise DatasetValidationError("Headway must be >= 1 minute")

    corridor_order = {sid: idx for idx, sid in enumerate(corridor_ids)}
    for day_type in DAY_TYPES:
        day_schedule = data["schedule"][day_type]
        for direction in DIRECTIONS:
            entry = day_schedule.get(direction)
            if entry is None:
                raise DatasetValidationError(
                    f"Missing schedule for {day_type}/{direction}"
                )
            start = _parse_hhmm(entry["first_departure"])
            end = _parse_hhmm(entry["last_departure"])
            if end < start:
                raise DatasetValidationError(
                    f"Schedule window inverted for {day_type}/{direction}"
                )
            offsets = entry["offsets_minutes_from_terminal_departure"]
            if set(offsets) != set(corridor_ids):
                raise DatasetValidationError(
                    f"Offsets for {day_type}/{direction} do not cover "
                    "exactly the corridor stations"
                )
            ordered = sorted(
                offsets.items(),
                key=lambda item: (
                    corridor_order[item[0]]
                    if direction == "towards_aiims"
                    else -corridor_order[item[0]]
                ),
            )
            values = [value for _, value in ordered]
            if any(b <= a for a, b in zip(values, values[1:])):
                raise DatasetValidationError(
                    f"Offsets not strictly increasing along travel order "
                    f"for {day_type}/{direction}"
                )


@lru_cache(maxsize=1)
def _load_data() -> dict:
    with open(DATA_PATH, encoding="utf-8") as handle:
        data = json.load(handle)
    _validate(data)
    return data


def dataset_meta() -> dict:
    """Return dataset metadata including sources and last_verified date."""
    return _load_data()["meta"]


def _stations_by_id() -> dict[str, dict]:
    return {s["id"]: s for s in _load_data()["stations"]}


# ============================================================
# STATION RESOLUTION
# ============================================================

_FILLER_TOKENS = {"metro", "station"}


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    tokens = [token for token in text.split() if token not in _FILLER_TOKENS]
    return " ".join(tokens) if tokens else text.casefold().strip()


@lru_cache(maxsize=1)
def _alias_lookup() -> tuple[dict[str, str], tuple[str, ...]]:
    exact: dict[str, str] = {}
    for raw in _load_data()["stations"]:
        candidates = [raw["id"].replace("_", " "), raw["name_en"]]
        candidates.append(raw["code"] or "")
        candidates.append(raw["name_hi"] or "")
        candidates.extend(raw.get("aliases", []))
        for candidate in candidates:
            normalized = _normalize(candidate)
            if normalized:
                exact.setdefault(normalized, raw["id"])
    return exact, tuple(exact.keys())


def resolve_station(query: str) -> Station | None:
    """
    Resolve a free-text station reference ("AIIMS", "AIIMS Bhopal",
    "AMSB", "MP Nagar", "एमपी नगर", ...) to a Station, or None.
    """
    normalized = _normalize(query)
    exact_index, fuzzy_pool = _alias_lookup()
    station_id = exact_index.get(normalized)
    if station_id is None:
        matches = get_close_matches(normalized, fuzzy_pool, n=1, cutoff=0.8)
        station_id = exact_index.get(matches[0]) if matches else None
    if station_id is None:
        return None
    return _to_station(_stations_by_id()[station_id])


def _to_station(raw: dict) -> Station:
    return Station(
        id=raw["id"],
        code=raw["code"],
        name_en=raw["name_en"],
        name_hi=raw["name_hi"],
        status=raw["status"],
        interchange=raw["interchange"],
        order_on_corridor=raw.get("order_on_corridor"),
        note=raw.get("note"),
    )


def _resolve_or_raise(query: str) -> Station:
    station = resolve_station(query)
    if station is None:
        raise UnknownStationError(query)
    return station


def is_station_operational(station: str) -> bool:
    """True only if the reference resolves to an operational station."""
    resolved = resolve_station(station)
    return resolved is not None and resolved.status == "operational"


# ============================================================
# PUBLIC QUERIES
# ============================================================


def list_operational_stations() -> list[dict]:
    """Operational stations in corridor order."""
    corridor = _load_data()["operational_corridor"]
    by_id = _stations_by_id()
    return [
        {
            "id": sid,
            "code": by_id[sid]["code"],
            "name_en": by_id[sid]["name_en"],
            "name_hi": by_id[sid]["name_hi"],
            "order_on_corridor": by_id[sid]["order_on_corridor"],
        }
        for sid in corridor["station_ids_in_order"]
    ]


def get_station_info(station: str) -> dict:
    """Full info for one operational station; raises otherwise."""
    resolved = _resolve_or_raise(station)
    if resolved.status != "operational":
        raise StationNotOperationalError(resolved.name_en, resolved.status)
    return {
        "id": resolved.id,
        "code": resolved.code,
        "name_en": resolved.name_en,
        "name_hi": resolved.name_hi,
        "status": resolved.status,
        "interchange": resolved.interchange,
        "order_on_corridor": resolved.order_on_corridor,
    }


def get_fare(origin: str, destination: str) -> int:
    """Base fare in INR between two different operational stations."""
    origin_station = _resolve_or_raise(origin)
    destination_station = _resolve_or_raise(destination)
    for station in (origin_station, destination_station):
        if station.status != "operational":
            raise StationNotOperationalError(station.name_en, station.status)
    if origin_station.id == destination_station.id:
        raise MetroDataError(
            f"Origin and destination are the same station ({origin_station.name_en})"
        )
    fare = _load_data()["fares"]["matrix"][origin_station.id][destination_station.id]
    assert fare is not None
    return fare


def get_schedule() -> dict:
    """Structured summary of published timetables."""
    schedule = _load_data()["schedule"]
    summary: dict = {
        "timezone": schedule["timezone"],
        "headway_minutes": schedule["headway_minutes"],
        "end_to_end_journey_minutes": schedule["end_to_end_journey_minutes"],
        "notes": schedule["notes"],
    }
    for day_type in DAY_TYPES:
        summary[day_type] = {
            direction: {
                "from": entry["from_station_id"],
                "to": entry["to_station_id"],
                "first_departure": entry["first_departure"],
                "last_departure": entry["last_departure"],
            }
            for direction, entry in schedule[day_type].items()
        }
    return summary


def bhopal_now() -> datetime:
    """Current time in Bhopal (Asia/Kolkata)."""
    return datetime.now(_TZ)


_DIRECTION_ALIASES = {
    "aiims": "towards_aiims",
    "amsb": "towards_aiims",
    "subhash nagar": "towards_subhash_nagar",
    "sbng": "towards_subhash_nagar",
}


def _normalize_direction(direction: str) -> str:
    cleaned = _normalize(direction)
    for prefix in ("towards ", "to ", "for "):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    if cleaned.endswith((" bound", " side")):
        cleaned = cleaned.rsplit(" ", 1)[0]
    resolved = _DIRECTION_ALIASES.get(cleaned)
    if resolved is None:
        candidate = cleaned.replace(" ", "_")
        resolved = candidate if candidate in DIRECTIONS else None
    if resolved not in DIRECTIONS:
        raise InvalidDirectionError(direction)
    return str(resolved)


def _pick_day_type(day_type: str | None, now: datetime) -> tuple[str, str]:
    if day_type is None:
        auto = "sunday_holiday" if now.weekday() == 6 else "weekday"
        return auto, "auto"
    if day_type not in DAY_TYPES:
        raise ValueError(
            f"Invalid day_type {day_type!r}. Valid: {', '.join(DAY_TYPES)}"
        )
    return day_type, "provided"


def _departures_for_window(
    first: tuple[int, int],
    last: tuple[int, int],
    headway_minutes: int,
) -> list[timedelta]:
    start = timedelta(hours=first[0], minutes=first[1])
    end = timedelta(hours=last[0], minutes=last[1])
    step = timedelta(minutes=headway_minutes)
    times: list[timedelta] = []
    terminal_time = start
    while terminal_time <= end:
        times.append(terminal_time)
        terminal_time += step
    return times


def _format_clock(offset: timedelta) -> str:
    total_seconds = int(offset.total_seconds())
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def get_next_departure(
    station: str,
    direction: str,
    day_type: str | None = None,
    now: datetime | None = None,
) -> dict:
    """
    Next departures from a station towards a terminal for the given
    day type (auto-detected from the current date when omitted).
    """
    resolved = _resolve_or_raise(station)
    if resolved.status != "operational":
        raise StationNotOperationalError(resolved.name_en, resolved.status)

    direction_key = _normalize_direction(direction)
    current = now.astimezone(_TZ) if now else bhopal_now()
    effective_day_type, day_type_source = _pick_day_type(day_type, current)

    schedule = _load_data()["schedule"]
    entry = schedule[effective_day_type][direction_key]
    station_offset = timedelta(
        minutes=entry["offsets_minutes_from_terminal_departure"][resolved.id]
    )
    total_journey = timedelta(
        minutes=schedule["end_to_end_journey_minutes"][direction_key]
    )
    terminal_departures = _departures_for_window(
        _parse_hhmm(entry["first_departure"]),
        _parse_hhmm(entry["last_departure"]),
        schedule["headway_minutes"],
    )
    departures_at_station = [
        terminal_time + station_offset for terminal_time in terminal_departures
    ]

    midnight = timedelta(
        hours=current.hour, minutes=current.minute, seconds=current.second
    )
    upcoming = [
        departure_time
        for departure_time in departures_at_station
        if departure_time >= midnight - timedelta(seconds=30)
    ]

    result: dict = {
        "station": resolved.name_en,
        "station_code": resolved.code,
        "direction": direction_key,
        "day_type": effective_day_type,
        "day_type_source": day_type_source,
        "timezone": str(_TZ),
    }

    def _record(departure_time: timedelta) -> dict:
        return {
            "departs_at": _format_clock(departure_time),
            "arrives_terminal_at": _format_clock(
                departure_time - station_offset + total_journey
            ),
        }

    terminal_name = entry["to_station_id"].replace("_", " ").title()

    if not upcoming:
        next_day = current + timedelta(days=1)
        next_day_type = "sunday_holiday" if next_day.weekday() == 6 else "weekday"
        next_first = schedule[next_day_type][direction_key]["first_departure"]
        result.update(
            {
                "next_departure": None,
                "following_departure": None,
                "message": (
                    f"No more departures today from {resolved.name_en} "
                    f"{direction_key.replace('_', ' ')} (last one was at "
                    f"{_format_clock(departures_at_station[-1])}). The "
                    f"first departure on the next {next_day_type.replace('_', ' ')} "
                    f"service day is at {next_first}."
                ),
            }
        )
        return result

    result.update(
        {
            "service_window_from_this_station": {
                "first_departure": _format_clock(departures_at_station[0]),
                "last_departure": _format_clock(departures_at_station[-1]),
            },
            "destination_terminal": terminal_name,
            "next_departure": _record(upcoming[0]),
            "following_departure": (
                _record(upcoming[1]) if len(upcoming) > 1 else None
            ),
            "message": (
                f"Next train from {resolved.name_en} towards {terminal_name} "
                f"({effective_day_type.replace('_', ' ')} service): departs "
                f"{_record(upcoming[0])['departs_at']}, arrives "
                f"{terminal_name} at "
                f"{_record(upcoming[0])['arrives_terminal_at']}."
            ),
        }
    )
    return result
