"""Full JSON-versus-SQLite parity tests for metro_database public lookups."""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
from pathlib import Path

import pytest

import metro_database as mdb
from metro_database import (
    InvalidDirectionError,
    MetroDataError,
    StationNotOperationalError,
    UnknownStationError,
)

IST = mdb._TZ
RAW = json.loads(Path(mdb.DATA_PATH).read_text(encoding="utf-8"))
DIRECTIONS = ("towards_aiims", "towards_subhash_nagar")
DAY_TYPES = ("weekday", "sunday_holiday")
FILLER_TOKENS = {"metro", "station"}
DIRECTION_ALIASES = {
    "aiims": "towards_aiims",
    "amsb": "towards_aiims",
    "subhash nagar": "towards_subhash_nagar",
    "sbng": "towards_subhash_nagar",
}


@pytest.fixture(scope="module", autouse=True)
def _use_sqlite_database(imported_metro_database):
    original_path = mdb.DB_PATH
    mdb.DB_PATH = imported_metro_database
    yield
    mdb.DB_PATH = original_path


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    tokens = [token for token in text.split() if token not in FILLER_TOKENS]
    return " ".join(tokens) if tokens else text.casefold().strip()


def _raw_stations() -> dict[str, dict]:
    return {station["id"]: station for station in RAW["stations"]}


def _ref_alias_lookup() -> tuple[dict[str, str], tuple[str, ...]]:
    exact: dict[str, str] = {}
    for raw in RAW["stations"]:
        candidates = [raw["id"].replace("_", " "), raw["name_en"]]
        candidates.append(raw["code"] or "")
        candidates.append(raw["name_hi"] or "")
        candidates.extend(raw.get("aliases", []))
        for candidate in candidates:
            normalized = _normalize(candidate)
            if normalized:
                exact.setdefault(normalized, raw["id"])
    return exact, tuple(exact.keys())


def _ref_resolve(query: str) -> dict | None:
    normalized = _normalize(query)
    exact, pool = _ref_alias_lookup()
    station_id = exact.get(normalized)
    if station_id is None:
        matches = get_close_matches(normalized, pool, n=1, cutoff=0.8)
        station_id = exact.get(matches[0]) if matches else None
    if station_id is None:
        return None
    return _raw_stations()[station_id]


def _station_tuple(station: mdb.Station | None):
    if station is None:
        return None
    return (
        station.id,
        station.code,
        station.name_en,
        station.name_hi,
        station.status,
        bool(station.interchange),
        station.order_on_corridor,
        station.note,
        tuple(station.connections),
        station.bus_connectivity,
    )


def _ref_station_tuple(raw: dict | None):
    if raw is None:
        return None
    return (
        raw["id"],
        raw["code"],
        raw["name_en"],
        raw.get("name_hi"),
        raw["status"],
        bool(raw["interchange"]),
        raw.get("order_on_corridor"),
        raw.get("note"),
        tuple(raw.get("connections", [])),
        raw.get("bus_connectivity"),
    )


def _all_station_queries() -> list[str]:
    queries = {
        "AIIMS",
        "aiims",
        "AIIMS Metro",
        "AIIMS Bhopal",
        "Bhopal AIIMS",
        "AMSB",
        "MP Nagar",
        "MPNR",
        "m p nagar",
        "Subhash Nagar",
        "subhash nagar metro",
        "SBNG",
        "Rani Kamlapati",
        "RKPS",
        "Vidisha Railway Station",
        "Atlantis",
        "",
        "Subhash Nager",
    }
    for raw in RAW["stations"]:
        queries.update(
            {
                raw["id"],
                raw["id"].replace("_", " "),
                raw["name_en"],
                raw["name_en"].upper(),
                f"{raw['name_en']} Metro",
                raw["code"] or "",
                raw.get("name_hi") or "",
                *raw.get("aliases", []),
            }
        )
    return sorted(query for query in queries if query is not None)


def _ref_schedule() -> dict:
    schedule = RAW["schedule"]
    result: dict = {
        "timezone": schedule["timezone"],
        "end_to_end_journey_minutes": dict(schedule["end_to_end_journey_minutes"]),
        "notes": list(schedule["notes"]),
    }
    for day_type in DAY_TYPES:
        day = schedule[day_type]
        day_result: dict = {
            "effective_from": day["effective_from"],
            "frequency_note": day["frequency_note"],
        }
        for direction in DIRECTIONS:
            entry = day[direction]
            day_result[direction] = {
                "from": entry["from_station_id"],
                "to": entry["to_station_id"],
                "first_departure": entry["first_departure"],
                "last_departure": entry["last_departure"],
                "terminal_departures": list(entry["terminal_departures"]),
            }
        result[day_type] = day_result
    return result


def _ref_normalize_direction(direction: str) -> str:
    cleaned = _normalize(direction)
    for prefix in ("towards ", "to ", "for "):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    if cleaned.endswith((" bound", " side")):
        cleaned = cleaned.rsplit(" ", 1)[0]
    resolved = DIRECTION_ALIASES.get(cleaned)
    if resolved is None:
        candidate = cleaned.replace(" ", "_")
        resolved = candidate if candidate in DIRECTIONS else None
    if resolved not in DIRECTIONS:
        raise InvalidDirectionError(direction)
    return str(resolved)


def _ref_pick_day_type(
    day_type: str | None,
    now: datetime,
) -> tuple[str, str]:
    if day_type is None:
        auto = "sunday_holiday" if now.weekday() == 6 else "weekday"
        return auto, "auto"
    if day_type not in DAY_TYPES:
        raise ValueError(
            f"Invalid day_type {day_type!r}. Valid: {', '.join(DAY_TYPES)}"
        )
    return day_type, "provided"


def _parse_hhmm(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    assert match is not None
    return int(match.group(1)), int(match.group(2))


def _format_clock(offset: timedelta) -> str:
    total_seconds = int(offset.total_seconds())
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _ref_next_departure(
    station_id: str,
    direction: str,
    day_type: str | None,
    now: datetime,
) -> dict:
    raw = _ref_resolve(station_id)
    assert raw is not None
    if raw["status"] != "operational":
        raise StationNotOperationalError(raw["name_en"], raw["status"])
    direction_key = _ref_normalize_direction(direction)
    current = now.astimezone(IST)
    effective_day_type, day_type_source = _ref_pick_day_type(day_type, current)
    schedule = RAW["schedule"]
    entry = schedule[effective_day_type][direction_key]
    station_offset = timedelta(
        minutes=entry["offsets_minutes_from_terminal_departure"][raw["id"]]
    )
    total_journey = timedelta(
        minutes=schedule["end_to_end_journey_minutes"][direction_key]
    )
    terminal_departures = [
        timedelta(hours=hour, minutes=minute)
        for hour, minute in (
            _parse_hhmm(value) for value in entry["terminal_departures"]
        )
    ]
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
        "station": raw["name_en"],
        "station_code": raw["code"],
        "direction": direction_key,
        "day_type": effective_day_type,
        "day_type_source": day_type_source,
        "timezone": str(IST),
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
                    f"No more departures today from {raw['name_en']} "
                    f"{direction_key.replace('_', ' ')} (last one was at "
                    f"{_format_clock(departures_at_station[-1])}). The "
                    f"first departure on the next "
                    f"{next_day_type.replace('_', ' ')} service day is at "
                    f"{next_first}."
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
                f"Next train from {raw['name_en']} towards {terminal_name} "
                f"({effective_day_type.replace('_', ' ')} service): departs "
                f"{_record(upcoming[0])['departs_at']}, arrives "
                f"{terminal_name} at "
                f"{_record(upcoming[0])['arrives_terminal_at']}."
            ),
        }
    )
    return result


def test_dataset_meta_exact_json_parity():
    assert mdb.dataset_meta() == RAW["meta"]


def test_station_resolution_exact_json_parity():
    for query in _all_station_queries():
        assert _station_tuple(mdb.resolve_station(query)) == _ref_station_tuple(
            _ref_resolve(query)
        ), query


def test_station_operational_flag_exact_json_parity():
    for query in _all_station_queries():
        expected_raw = _ref_resolve(query)
        expected = expected_raw is not None and expected_raw["status"] == "operational"
        assert mdb.is_station_operational(query) is expected, query


def test_operational_station_list_exact_json_parity():
    by_id = _raw_stations()
    expected = [
        {
            "id": station_id,
            "code": by_id[station_id]["code"],
            "name_en": by_id[station_id]["name_en"],
            "name_hi": by_id[station_id].get("name_hi"),
            "order_on_corridor": by_id[station_id].get("order_on_corridor"),
        }
        for station_id in RAW["operational_corridor"]["station_ids_in_order"]
    ]
    assert mdb.list_operational_stations() == expected


def test_station_info_exact_json_parity():
    facilities = RAW["passenger_facilities"]
    for station_id in RAW["operational_corridor"]["station_ids_in_order"]:
        raw = _raw_stations()[station_id]
        expected = {
            "id": raw["id"],
            "code": raw["code"],
            "name_en": raw["name_en"],
            "name_hi": raw.get("name_hi"),
            "status": raw["status"],
            "interchange": raw["interchange"],
            "order_on_corridor": raw.get("order_on_corridor"),
            "connections": list(raw.get("connections", [])),
            "bus_connectivity": copy.deepcopy(raw.get("bus_connectivity")),
            "corridor_facilities": {
                "station_facilities": copy.deepcopy(facilities["station_facilities"]),
                "train_features": copy.deepcopy(facilities.get("train_features", [])),
                "signalling": facilities.get("signalling"),
                "notes": copy.deepcopy(facilities.get("notes", [])),
            },
        }
        assert mdb.get_station_info(station_id) == expected


def test_get_station_info_errors_exact_json_parity():
    for station in RAW["stations"]:
        if station["status"] == "operational":
            continue
        with pytest.raises(StationNotOperationalError) as runtime_error:
            mdb.get_station_info(station["id"])
        expected_error = StationNotOperationalError(
            station["name_en"], station["status"]
        )
        assert runtime_error.value.station_name == expected_error.station_name
        assert runtime_error.value.status == expected_error.status
        assert str(runtime_error.value) == str(expected_error)
    with pytest.raises(UnknownStationError):
        mdb.get_station_info("Unknown station")


def test_fare_matrix_exact_json_parity():
    matrix = RAW["fares"]["matrix"]
    station_ids = list(matrix)
    for origin in station_ids:
        for destination in station_ids:
            if origin == destination:
                with pytest.raises(MetroDataError):
                    mdb.get_fare(origin, destination)
            else:
                assert mdb.get_fare(origin, destination) == matrix[origin][destination]
    for station in RAW["stations"]:
        if station["status"] == "operational":
            continue
        with pytest.raises(StationNotOperationalError):
            mdb.get_fare("AIIMS", station["id"])
        with pytest.raises(StationNotOperationalError):
            mdb.get_fare(station["id"], "AIIMS")
    with pytest.raises(UnknownStationError):
        mdb.get_fare("Atlantis", "AIIMS")


def test_schedule_exact_json_parity():
    assert mdb.get_schedule() == _ref_schedule()


def test_ticketing_exact_json_parity_on_active_date(monkeypatch):
    monkeypatch.setattr(
        mdb,
        "bhopal_now",
        lambda: datetime(2026, 12, 19, 12, 0, tzinfo=IST),
    )
    assert mdb.get_ticketing_info() == RAW["ticketing"]


@pytest.mark.parametrize(
    ("now", "expected_status"),
    [
        (
            datetime(2026, 11, 15, 18, 29, tzinfo=timezone.utc),
            "not_yet_effective",
        ),
        (
            datetime(2026, 11, 15, 18, 30, tzinfo=timezone.utc),
            "valid_through_2026-12-31",
        ),
        (
            datetime(2026, 12, 31, 18, 29, tzinfo=timezone.utc),
            "valid_through_2026-12-31",
        ),
        (
            datetime(2026, 12, 31, 18, 30, tzinfo=timezone.utc),
            "expired",
        ),
    ],
)
def test_offer_validity_uses_inclusive_kolkata_local_dates(
    monkeypatch,
    now,
    expected_status,
):
    monkeypatch.setattr(mdb, "bhopal_now", lambda: now)
    offer = mdb.get_ticketing_info()["promotional_offer"]
    assert offer["status"] == expected_status
    assert offer["valid_from"] == "2026-11-16"
    assert offer["valid_through"] == "2026-12-31"


def test_next_departure_boundary_matrix_exact_json_parity():
    schedule = RAW["schedule"]
    weekday_base = datetime(2026, 12, 21, 0, 0, tzinfo=IST)
    sunday_base = datetime(2026, 12, 20, 0, 0, tzinfo=IST)
    bases = {"weekday": weekday_base, "sunday_holiday": sunday_base}
    checked = 0
    for day_type in DAY_TYPES:
        for direction in DIRECTIONS:
            entry = schedule[day_type][direction]
            for station_id in RAW["operational_corridor"]["station_ids_in_order"]:
                offset = timedelta(
                    minutes=entry["offsets_minutes_from_terminal_departure"][station_id]
                )
                times = [
                    bases[day_type] + timedelta(hours=hour, minutes=minute) + offset
                    for hour, minute in (
                        _parse_hhmm(value) for value in entry["terminal_departures"]
                    )
                ]
                probes = [
                    times[0] - timedelta(seconds=31),
                    times[0] - timedelta(seconds=30),
                    times[-1] + timedelta(seconds=1),
                    times[-1] + timedelta(hours=1),
                ]
                for departure in times:
                    probes.extend(
                        [
                            departure - timedelta(seconds=31),
                            departure - timedelta(seconds=30),
                            departure + timedelta(seconds=1),
                        ]
                    )
                for now in probes:
                    expected = _ref_next_departure(
                        station_id,
                        direction,
                        day_type,
                        now,
                    )
                    actual = mdb.get_next_departure(
                        station_id,
                        direction,
                        day_type=day_type,
                        now=now,
                    )
                    assert actual == expected, (station_id, direction, day_type, now)
                    checked += 1
    assert checked > 1000


@pytest.mark.parametrize(
    ("now", "expected_day_type"),
    [
        (datetime(2026, 12, 20, 12, 0, tzinfo=IST), "sunday_holiday"),
        (datetime(2026, 12, 21, 12, 0, tzinfo=IST), "weekday"),
    ],
)
def test_next_departure_auto_day_type_exact_json_parity(
    now,
    expected_day_type,
):
    for station_id in RAW["operational_corridor"]["station_ids_in_order"]:
        for direction in DIRECTIONS:
            expected = _ref_next_departure(
                station_id,
                direction,
                None,
                now,
            )
            actual = mdb.get_next_departure(station_id, direction, now=now)
            assert actual == expected
            assert actual["day_type"] == expected_day_type
            assert actual["day_type_source"] == "auto"


def test_next_departure_errors_exact_json_parity():
    with pytest.raises(InvalidDirectionError):
        mdb.get_next_departure("AIIMS", "towards_delhi", day_type="weekday")
    with pytest.raises(ValueError):
        mdb.get_next_departure("AIIMS", "towards_aiims", day_type="holiday")
    with pytest.raises(StationNotOperationalError):
        mdb.get_next_departure(
            "Karond Circle",
            "towards_aiims",
            day_type="weekday",
        )
    with pytest.raises(UnknownStationError):
        mdb.get_next_departure("Atlantis", "towards_aiims", day_type="weekday")
