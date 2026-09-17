"""Tests for the Bhopal Metro data layer (metro_database module)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import metro_database as mdb
from agent import Assistant
from metro_database import (
    InvalidDirectionError,
    MetroDataError,
    StationNotOperationalError,
    UnknownStationError,
)

IST = timezone(timedelta(hours=5, minutes=30))

EXPECTED_OPERATIONAL_CODES = [
    "SBNG",
    "KVDY",
    "BOC",
    "MPNR",
    "RKPS",
    "DRMO",
    "ALKR",
    "AMSB",
]


# ============================================================
# STATION LOOKUP
# ============================================================


@pytest.mark.parametrize(
    "query",
    ["AIIMS", "aiims", "AIIMS Metro", "AIIMS Bhopal", "AMSB", "एम्स"],
)
def test_lookup_aiims_variants(query):
    assert mdb.resolve_station(query).id == "aiims"


@pytest.mark.parametrize(
    "query",
    ["Subhash Nagar", "subhash nagar metro", "SUBHASH NAGAR", "SBNG"],
)
def test_lookup_subhash_nagar(query):
    assert mdb.resolve_station(query).id == "subhash_nagar"


@pytest.mark.parametrize("query", ["MP Nagar", "MPNR", "m p nagar", "एमपी नगर"])
def test_lookup_mp_nagar(query):
    assert mdb.resolve_station(query).id == "mp_nagar"


# ============================================================
# OPERATIONAL STATIONS
# ============================================================


def test_list_operational_stations_exact_corridor():
    stations = mdb.list_operational_stations()
    assert [s["code"] for s in stations] == EXPECTED_OPERATIONAL_CODES
    assert [s["order_on_corridor"] for s in stations] == list(range(1, 9))
    assert stations[0]["name_en"] == "Subhash Nagar"
    assert stations[-1]["name_en"] == "AIIMS"


def test_all_operational_stations_reported_operational():
    for entry in mdb.list_operational_stations():
        assert mdb.is_station_operational(entry["code"]) is True


def test_non_operational_stations_rejected():
    assert mdb.is_station_operational("Karond Circle") is False
    assert mdb.is_station_operational("Bhadbhada Square") is False
    assert mdb.is_station_operational("Ratnagiri Tiraha") is False

    karond = mdb.resolve_station("Karond Circle")
    assert karond is not None
    assert karond.status == "under_construction"

    with pytest.raises(StationNotOperationalError):
        mdb.get_fare("Karond Circle", "AIIMS")
    with pytest.raises(StationNotOperationalError):
        mdb.get_station_info("Karond Circle")
    with pytest.raises(StationNotOperationalError):
        mdb.get_next_departure("Ratnagiri Tiraha", "towards_aiims", day_type="weekday")


def test_invalid_station_handled_gracefully():
    assert mdb.resolve_station("Vidisha Railway Station") is None
    assert mdb.is_station_operational("Atlantis") is False
    with pytest.raises(UnknownStationError):
        mdb.get_fare("Atlantis", "AIIMS")
    with pytest.raises(UnknownStationError):
        mdb.get_station_info("Wonderland Metro")


# ============================================================
# FARES
# ============================================================


def test_fare_mp_nagar_to_aiims_official_value():
    assert mdb.get_fare("MP Nagar", "AIIMS") == 30


def test_fare_symmetry_and_known_slabs():
    assert mdb.get_fare("AIIMS", "MP Nagar") == 30
    assert mdb.get_fare("Subhash Nagar", "AIIMS") == 40
    assert mdb.get_fare("AIIMS", "Subhash Nagar") == 40
    assert mdb.get_fare("Board Office Chauraha", "Rani Kamalapati") == 20
    data_path = Path(mdb.DATA_PATH)
    matrix = json.loads(data_path.read_text(encoding="utf-8"))["fares"]["matrix"]
    ids = list(matrix)
    for origin in ids:
        for destination in ids:
            if origin != destination:
                assert matrix[origin][destination] == matrix[destination][origin]


def test_fare_same_station_rejected():
    with pytest.raises(MetroDataError):
        mdb.get_fare("AIIMS", "AIIMS Metro")


# ============================================================
# SCHEDULES
# ============================================================


def test_schedule_weekday():
    schedule = mdb.get_schedule()
    assert schedule["headway_minutes"] == 15
    weekday = schedule["weekday"]
    assert weekday["towards_aiims"]["first_departure"] == "11:30"
    assert weekday["towards_aiims"]["last_departure"] == "19:00"
    assert weekday["towards_aiims"]["from"] == "subhash_nagar"
    assert weekday["towards_subhash_nagar"]["first_departure"] == "12:00"
    assert weekday["towards_subhash_nagar"]["last_departure"] == "19:30"
    assert weekday["towards_subhash_nagar"]["to"] == "subhash_nagar"


def test_schedule_sunday_holiday():
    schedule = mdb.get_schedule()
    sunday = schedule["sunday_holiday"]
    assert sunday["towards_aiims"]["first_departure"] == "11:30"
    assert sunday["towards_aiims"]["last_departure"] == "20:00"
    assert sunday["towards_subhash_nagar"]["first_departure"] == "12:00"
    assert sunday["towards_subhash_nagar"]["last_departure"] == "20:30"
    assert schedule["end_to_end_journey_minutes"]["towards_aiims"] == 23
    assert schedule["end_to_end_journey_minutes"]["towards_subhash_nagar"] == 22


# ============================================================
# NEXT DEPARTURE
# ============================================================


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 8, 19, hour, minute, tzinfo=IST)


def test_next_departure_from_terminal_weekday():
    result = mdb.get_next_departure(
        "AIIMS",
        "towards_subhash_nagar",
        day_type="weekday",
        now=_at(12, 5),
    )
    assert result["next_departure"]["departs_at"] == "12:15:00"
    assert result["following_departure"]["departs_at"] == "12:30:00"
    assert result["next_departure"]["arrives_terminal_at"] == "12:37:00"
    assert result["destination_terminal"] == "Subhash Nagar"


def test_next_departure_mid_corridor_offset_applied():
    result = mdb.get_next_departure(
        "MP Nagar",
        "towards_aiims",
        day_type="weekday",
        now=_at(11, 31),
    )
    assert result["next_departure"]["departs_at"] == "11:40:00"
    assert result["next_departure"]["arrives_terminal_at"] == "11:53:00"


def test_next_departure_auto_day_type():
    sunday_noon = datetime(2026, 8, 23, 12, 0, tzinfo=IST)
    result = mdb.get_next_departure("AIIMS", "towards_subhash_nagar", now=sunday_noon)
    assert result["day_type"] == "sunday_holiday"
    assert result["day_type_source"] == "auto"

    monday_noon = datetime(2026, 8, 24, 12, 0, tzinfo=IST)
    result = mdb.get_next_departure("AIIMS", "towards_subhash_nagar", now=monday_noon)
    assert result["day_type"] == "weekday"


def test_next_departure_after_last_train():
    result = mdb.get_next_departure(
        "AIIMS",
        "towards_subhash_nagar",
        day_type="weekday",
        now=_at(20, 0),
    )
    assert result["next_departure"] is None
    assert "No more departures today" in result["message"]
    assert "12:00" in result["message"]


def test_next_departure_direction_aliases():
    by_alias = mdb.get_next_departure(
        "AIIMS", "to subhash nagar", day_type="weekday", now=_at(12, 5)
    )
    by_canonical = mdb.get_next_departure(
        "AIIMS", "towards_subhash_nagar", day_type="weekday", now=_at(12, 5)
    )
    assert (
        by_alias["next_departure"]["departs_at"]
        == by_canonical["next_departure"]["departs_at"]
    )
    with pytest.raises(InvalidDirectionError):
        mdb.get_next_departure("AIIMS", "towards_delhi", day_type="weekday")


# ============================================================
# DATASET INTEGRITY AND PROVENANCE
# ============================================================


def test_dataset_provenance_metadata():
    meta = mdb.dataset_meta()
    assert meta["last_verified"] == "2026-08-23"
    source_urls = " ".join(s["url"] for s in meta["sources"])
    assert "mpmetrorail.com" in source_urls
    assert len(meta["sources"]) >= 5


def test_only_operational_stations_have_fares():
    raw = json.loads(Path(mdb.DATA_PATH).read_text(encoding="utf-8"))
    operational_ids = {s["id"] for s in raw["stations"] if s["status"] == "operational"}
    assert set(raw["fares"]["matrix"]) == operational_ids


# ============================================================
# AGENT TOOL WIRING
# ============================================================


def test_assistant_registers_metro_tools():
    assistant = Assistant(user_id="test-user")

    def _tool_name(tool) -> str:
        return getattr(tool, "name", None) or getattr(tool, "__name__", str(tool))

    names = {_tool_name(t) for t in assistant.tools}
    expected = {
        "list_stations",
        "get_station_info",
        "lookup_fare",
        "get_metro_schedule",
        "get_next_departure",
    }
    assert expected.issubset(names), f"missing tools: {expected - names}"
