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


@pytest.fixture(scope="module", autouse=True)
def _use_imported_metro_database(imported_metro_database):
    original_path = mdb.DB_PATH
    mdb.DB_PATH = imported_metro_database
    yield
    mdb.DB_PATH = original_path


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
    [
        "AIIMS",
        "aiims",
        "AIIMS Metro",
        "AIIMS Bhopal",
        "Bhopal AIIMS",
        "AMSB",
        "एम्स",
    ],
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
    assert "headway_minutes" not in schedule
    weekday = schedule["weekday"]
    assert weekday["effective_from"] == "2026-11-16"
    assert "20 minutes" in weekday["frequency_note"]
    up = weekday["towards_aiims"]
    down = weekday["towards_subhash_nagar"]
    assert up["first_departure"] == "12:00"
    assert up["last_departure"] == "19:00"
    assert up["from"] == "subhash_nagar"
    assert up["terminal_departures"] == [
        "12:00",
        "12:20",
        "12:40",
        "13:20",
        "14:00",
        "14:40",
        "15:20",
        "16:00",
        "16:40",
        "17:20",
        "18:00",
        "18:20",
        "18:40",
        "19:00",
    ]
    assert down["first_departure"] == "12:40"
    assert down["last_departure"] == "19:30"
    assert down["to"] == "subhash_nagar"
    assert down["terminal_departures"] == [
        "12:40",
        "13:20",
        "14:00",
        "14:40",
        "15:20",
        "16:00",
        "16:40",
        "17:20",
        "17:40",
        "18:00",
        "18:30",
        "18:50",
        "19:10",
        "19:30",
    ]


def test_schedule_sunday_holiday():
    schedule = mdb.get_schedule()
    sunday = schedule["sunday_holiday"]
    assert sunday["effective_from"] == "2026-09-15"
    assert "30 minutes" in sunday["frequency_note"]
    up = sunday["towards_aiims"]
    down = sunday["towards_subhash_nagar"]
    assert up["first_departure"] == "11:30"
    assert up["last_departure"] == "20:00"
    assert down["first_departure"] == "12:00"
    assert down["last_departure"] == "20:30"
    assert len(up["terminal_departures"]) == 33
    assert len(down["terminal_departures"]) == 33
    assert up["terminal_departures"][3] == "12:45"
    assert down["terminal_departures"][3] == "13:15"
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
    assert result["next_departure"]["departs_at"] == "12:40:00"
    assert result["following_departure"]["departs_at"] == "13:20:00"
    assert result["next_departure"]["arrives_terminal_at"] == "13:02:00"
    assert result["destination_terminal"] == "Subhash Nagar"


def test_next_departure_mid_corridor_offset_applied():
    result = mdb.get_next_departure(
        "MP Nagar",
        "towards_aiims",
        day_type="weekday",
        now=_at(11, 31),
    )
    assert result["next_departure"]["departs_at"] == "12:10:00"
    assert result["next_departure"]["arrives_terminal_at"] == "12:23:00"


def test_next_departure_respects_explicit_weekday_gaps():
    result = mdb.get_next_departure(
        "AIIMS",
        "towards_subhash_nagar",
        day_type="weekday",
        now=_at(18, 5),
    )
    assert result["next_departure"]["departs_at"] == "18:30:00"
    assert result["following_departure"]["departs_at"] == "18:50:00"


def test_next_departure_sunday_transition():
    sunday = datetime(2026, 8, 23, 12, 31, tzinfo=IST)
    result = mdb.get_next_departure("Subhash Nagar", "towards_aiims", now=sunday)
    assert result["day_type"] == "sunday_holiday"
    assert result["next_departure"]["departs_at"] == "12:45:00"
    assert result["next_departure"]["arrives_terminal_at"] == "13:08:00"
    assert result["following_departure"]["departs_at"] == "13:00:00"


def test_next_departure_auto_day_type():
    sunday_noon = datetime(2026, 8, 23, 12, 0, tzinfo=IST)
    result = mdb.get_next_departure("AIIMS", "towards_subhash_nagar", now=sunday_noon)
    assert result["day_type"] == "sunday_holiday"
    assert result["day_type_source"] == "auto"
    assert result["next_departure"]["departs_at"] == "12:00:00"

    monday_noon = datetime(2026, 8, 24, 12, 0, tzinfo=IST)
    result = mdb.get_next_departure("AIIMS", "towards_subhash_nagar", now=monday_noon)
    assert result["day_type"] == "weekday"
    assert result["next_departure"]["departs_at"] == "12:40:00"


def test_next_departure_after_last_train():
    result = mdb.get_next_departure(
        "AIIMS",
        "towards_subhash_nagar",
        day_type="weekday",
        now=_at(20, 0),
    )
    assert result["next_departure"] is None
    assert "No more departures today" in result["message"]
    assert "19:30:00" in result["message"]
    assert "12:40" in result["message"]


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
    assert meta["last_verified"] == "2026-12-19"
    source_urls = " ".join(s["url"] for s in meta["sources"])
    assert "mpmetrorail.com" in source_urls
    assert "1d7d04eac784ab2362968ca60186c8d8.pdf" in source_urls
    assert "Timetable_wef_150926_SundayH.pdf" in source_urls
    assert "E-Wallet_Fare_Discount.pdf" in source_urls
    assert "Metro_Bus_Connectivity_map.pdf" in source_urls
    assert "pib.gov.in" in source_urls
    assert len(meta["sources"]) >= 10


def test_only_operational_stations_have_fares():
    raw = json.loads(Path(mdb.DATA_PATH).read_text(encoding="utf-8"))
    operational_ids = {s["id"] for s in raw["stations"] if s["status"] == "operational"}
    assert set(raw["fares"]["matrix"]) == operational_ids


# ============================================================
# STATION DETAILS, FACILITIES, AND TICKETING
# ============================================================


def test_station_info_connectivity_and_facilities():
    rani = mdb.get_station_info("Rani Kamlapati")
    assert rani["id"] == "rani_kamalapati"
    assert rani["connections"] == [
        "Skywalk connection to Rani Kamalapati (RKMP) railway station"
    ]
    assert rani["bus_connectivity"] == {
        "stop_name": "Rani Kamlapati Bus Stop",
        "distance_meters": 300,
        "routes": ["SR-2", "B-35", "B-36"],
    }

    aiims = mdb.get_station_info("AIIMS")
    assert aiims["connections"] == ["Direct foot overbridge to AIIMS campus"]
    assert aiims["bus_connectivity"] == {
        "stop_name": "AIIMS",
        "distance_meters": 100,
        "routes": ["SR-2"],
    }
    facilities = aiims["corridor_facilities"]
    assert "Wheelchair spaces and Divyangjan access" in facilities["station_facilities"]
    assert "Mobile charging facilities" in facilities["train_features"]
    assert any(
        "Parking availability is not included" in note for note in facilities["notes"]
    )


def test_all_operational_stations_have_bus_connectivity():
    for station in mdb.list_operational_stations():
        info = mdb.get_station_info(station["id"])
        bus = info["bus_connectivity"]
        assert bus["stop_name"]
        assert bus["distance_meters"] >= 0
        assert bus["routes"]


def test_ticketing_info_discounts_and_ncmc():
    info = mdb.get_ticketing_info()
    offer = info["promotional_offer"]
    assert offer["valid_from"] == "2026-11-16"
    assert offer["valid_through"] == "2026-12-31"
    discounts = {item["ticket_type"]: item for item in offer["ticket_discounts"]}
    assert discounts["single_journey"]["discount_percent"] == 25
    assert "Rs 20" in discounts["single_journey"]["condition"]
    assert discounts["return_ticket"]["discount_percent"] == 30
    assert discounts["group_ticket"]["discount_percent"] == 35
    assert discounts["group_ticket"]["minimum_passengers"] == 2
    bonuses = {
        (tier["recharge_min_inr"], tier["recharge_max_inr"]): tier["bonus_percent"]
        for tier in offer["ewallet_recharge_bonuses"]
    }
    assert bonuses == {
        (1, 199): 0,
        (200, 499): 8,
        (500, 999): 10,
        (1000, 1499): 12,
        (1500, 2000): 15,
    }

    ncmc = info["ncmc"]
    assert ncmc["available_since"] == "2026-11-12"
    assert ncmc["single_journey_discount_percent"] == 25
    assert "above Rs 20" in ncmc["discount_condition"]
    assert ncmc["issuance_fee"]["amount_inr"] == 50
    assert ncmc["issuance_fee"]["refundable"] is False
    assert "Ticket vending machines (TVMs)" in ncmc["recharge_channels"]
    assert any("not confirmed" in note for note in ncmc["notes"])


def test_ticketing_info_returns_copy():
    info = mdb.get_ticketing_info()
    info["promotional_offer"]["valid_through"] = "mutated"
    assert (
        mdb.get_ticketing_info()["promotional_offer"]["valid_through"] == "2026-12-31"
    )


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
        "get_ticketing_info",
        "get_metro_schedule",
        "get_next_departure",
    }
    assert expected.issubset(names), f"missing tools: {expected - names}"
