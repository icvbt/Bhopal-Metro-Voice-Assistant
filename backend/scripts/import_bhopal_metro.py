"""Validate the canonical Bhopal Metro JSON and build the runtime SQLite DB.

The JSON file remains the editable source of truth. This script is the only
supported path for changing the SQLite database. It creates a timestamped
backup before any explicit update of an existing database, runs the import in
one transaction, validates the result, and never touches voice_agent.db.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MIN_SQLITE_VERSION = (3, 37, 0)
SCHEMA_VERSION = 1
APPLICATION_ID = 0x424D5452  # BMTR
DIRECTIONS = ("towards_aiims", "towards_subhash_nagar")
DAY_TYPES = ("weekday", "sunday_holiday")
STATION_STATUSES = ("operational", "under_construction", "approved", "planned")
_FILLER_TOKENS = {"metro", "station"}

BACKEND_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = BACKEND_ROOT / "data" / "bhopal_metro.json"
DEFAULT_DATABASE = BACKEND_ROOT / "data" / "bhopal_metro.db"
DEFAULT_BACKUP_DIR = BACKEND_ROOT / "data" / "backups"

SCHEMA_SQL = (
    """
    CREATE TABLE schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL,
        description TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE dataset_versions (
        dataset_version_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_name TEXT NOT NULL,
        json_version INTEGER NOT NULL CHECK (json_version > 0),
        currency TEXT NOT NULL,
        timezone TEXT NOT NULL,
        last_verified TEXT NOT NULL,
        operator TEXT NOT NULL,
        disclaimer TEXT NOT NULL,
        source_path TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        imported_at TEXT NOT NULL,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1))
    ) STRICT
    """,
    """
    CREATE UNIQUE INDEX ux_dataset_versions_current
    ON dataset_versions(dataset_name) WHERE is_current = 1
    """,
    """
    CREATE INDEX ix_dataset_versions_sha
    ON dataset_versions(source_sha256)
    """,
    """
    CREATE TABLE sources (
        source_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        url TEXT NOT NULL UNIQUE
    ) STRICT
    """,
    """
    CREATE TABLE dataset_version_sources (
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id) ON DELETE CASCADE,
        source_id INTEGER NOT NULL REFERENCES sources(source_id),
        source_order INTEGER NOT NULL CHECK (source_order > 0),
        retrieved_on TEXT NOT NULL,
        name_published TEXT NOT NULL,
        PRIMARY KEY (dataset_version_id, source_id),
        UNIQUE (dataset_version_id, source_order)
    ) STRICT
    """,
    """
    CREATE TABLE record_notes (
        note_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id) ON DELETE CASCADE,
        entity_type TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        note_order INTEGER NOT NULL CHECK (note_order > 0),
        note_text TEXT NOT NULL,
        UNIQUE (dataset_version_id, entity_type, entity_key, note_order)
    ) STRICT
    """,
    """
    CREATE TABLE record_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        changed_at TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        operation TEXT NOT NULL
            CHECK (operation IN ('INSERT', 'UPDATE', 'DELETE')),
        old_values_json TEXT,
        new_values_json TEXT
    ) STRICT
    """,
    """
    CREATE INDEX ix_record_history_lookup
    ON record_history(entity_type, entity_key, changed_at)
    """,
    """
    CREATE TABLE directions (
        direction_code TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        display_order INTEGER NOT NULL UNIQUE CHECK (display_order > 0)
    ) STRICT
    """,
    """
    CREATE TABLE day_types (
        day_type TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        display_order INTEGER NOT NULL UNIQUE CHECK (display_order > 0)
    ) STRICT
    """,
    """
    CREATE TABLE stations (
        station_id TEXT PRIMARY KEY,
        display_order INTEGER NOT NULL CHECK (display_order > 0),
        code TEXT UNIQUE,
        name_en TEXT NOT NULL,
        name_hi TEXT,
        status TEXT NOT NULL
            CHECK (status IN ('operational', 'under_construction', 'approved', 'planned')),
        interchange INTEGER NOT NULL CHECK (interchange IN (0, 1)),
        order_on_corridor INTEGER
            CHECK (order_on_corridor IS NULL OR order_on_corridor > 0),
        note TEXT,
        hindi_source TEXT,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1))
    ) STRICT
    """,
    """
    CREATE INDEX ix_stations_current
    ON stations(is_current, display_order)
    """,
    """
    CREATE TABLE station_aliases (
        station_id TEXT NOT NULL REFERENCES stations(station_id) ON DELETE CASCADE,
        alias_order INTEGER NOT NULL CHECK (alias_order > 0),
        alias_text TEXT NOT NULL,
        PRIMARY KEY (station_id, alias_order),
        UNIQUE (station_id, alias_text)
    ) STRICT
    """,
    """
    CREATE INDEX ix_station_aliases_text
    ON station_aliases(alias_text)
    """,
    """
    CREATE TABLE station_connections (
        station_id TEXT NOT NULL REFERENCES stations(station_id) ON DELETE CASCADE,
        connection_order INTEGER NOT NULL CHECK (connection_order > 0),
        connection_text TEXT NOT NULL,
        PRIMARY KEY (station_id, connection_order)
    ) STRICT
    """,
    """
    CREATE TABLE bus_connectivity (
        station_id TEXT PRIMARY KEY REFERENCES stations(station_id) ON DELETE CASCADE,
        stop_name TEXT NOT NULL,
        distance_meters INTEGER NOT NULL CHECK (distance_meters >= 0)
    ) STRICT
    """,
    """
    CREATE TABLE bus_connectivity_routes (
        station_id TEXT NOT NULL
            REFERENCES bus_connectivity(station_id) ON DELETE CASCADE,
        route_order INTEGER NOT NULL CHECK (route_order > 0),
        route_code TEXT NOT NULL,
        PRIMARY KEY (station_id, route_order),
        UNIQUE (station_id, route_code)
    ) STRICT
    """,
    """
    CREATE TABLE routes (
        route_id TEXT PRIMARY KEY,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        route_kind TEXT NOT NULL CHECK (route_kind IN ('line', 'corridor')),
        name_en TEXT NOT NULL,
        corridor_en TEXT,
        status TEXT NOT NULL,
        note TEXT,
        opened_date TEXT,
        length_km REAL CHECK (length_km IS NULL OR length_km > 0),
        parent_route_id TEXT REFERENCES routes(route_id),
        source_id INTEGER REFERENCES sources(source_id),
        source_text TEXT,
        imported_at TEXT NOT NULL,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1))
    ) STRICT
    """,
    """
    CREATE INDEX ix_routes_current
    ON routes(is_current, route_kind)
    """,
    """
    CREATE TABLE route_stops (
        route_id TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
        stop_order INTEGER NOT NULL CHECK (stop_order > 0),
        station_id TEXT NOT NULL REFERENCES stations(station_id),
        PRIMARY KEY (route_id, stop_order),
        UNIQUE (route_id, station_id)
    ) STRICT
    """,
    """
    CREATE INDEX ix_route_stops_station
    ON route_stops(station_id)
    """,
    """
    CREATE TABLE corridor_directions (
        route_id TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
        direction_code TEXT NOT NULL REFERENCES directions(direction_code),
        display_order INTEGER NOT NULL CHECK (display_order > 0),
        PRIMARY KEY (route_id, direction_code)
    ) STRICT
    """,
    """
    CREATE TABLE facilities (
        facility_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        facility_kind TEXT NOT NULL
            CHECK (facility_kind IN ('station', 'train', 'system')),
        facility_name TEXT NOT NULL,
        display_order INTEGER NOT NULL CHECK (display_order > 0),
        source_id INTEGER REFERENCES sources(source_id),
        source_text TEXT,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        UNIQUE (dataset_version_id, facility_kind, facility_name),
        UNIQUE (dataset_version_id, facility_kind, display_order)
    ) STRICT
    """,
    """
    CREATE INDEX ix_facilities_current
    ON facilities(is_current, facility_kind, display_order)
    """,
    """
    CREATE TABLE facility_stations (
        facility_id INTEGER NOT NULL
            REFERENCES facilities(facility_id) ON DELETE CASCADE,
        station_id TEXT NOT NULL REFERENCES stations(station_id),
        PRIMARY KEY (facility_id, station_id)
    ) STRICT
    """,
    """
    CREATE INDEX ix_facility_stations_station
    ON facility_stations(station_id)
    """,
    """
    CREATE TABLE fare_tables (
        fare_table_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        fare_type TEXT NOT NULL,
        unit TEXT NOT NULL,
        slab_summary TEXT,
        effective_from TEXT,
        effective_to TEXT,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        imported_at TEXT NOT NULL,
        source_id INTEGER REFERENCES sources(source_id)
    ) STRICT
    """,
    """
    CREATE UNIQUE INDEX ux_fare_tables_current
    ON fare_tables(fare_type, unit) WHERE is_current = 1
    """,
    """
    CREATE TABLE fares (
        fare_table_id INTEGER NOT NULL
            REFERENCES fare_tables(fare_table_id) ON DELETE CASCADE,
        origin_station_id TEXT NOT NULL REFERENCES stations(station_id),
        destination_station_id TEXT NOT NULL REFERENCES stations(station_id),
        amount_inr INTEGER CHECK (amount_inr IS NULL OR amount_inr > 0),
        PRIMARY KEY (fare_table_id, origin_station_id, destination_station_id),
        CHECK (
            (origin_station_id = destination_station_id AND amount_inr IS NULL)
            OR
            (
                origin_station_id <> destination_station_id
                AND amount_inr IS NOT NULL
            )
        )
    ) STRICT
    """,
    """
    CREATE TABLE timetables (
        timetable_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        day_type TEXT NOT NULL REFERENCES day_types(day_type),
        timezone TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        frequency_note TEXT NOT NULL,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        imported_at TEXT NOT NULL,
        source_id INTEGER REFERENCES sources(source_id)
    ) STRICT
    """,
    """
    CREATE UNIQUE INDEX ux_timetables_current
    ON timetables(day_type) WHERE is_current = 1
    """,
    """
    CREATE TABLE timetable_directions (
        timetable_direction_id INTEGER PRIMARY KEY AUTOINCREMENT,
        timetable_id INTEGER NOT NULL
            REFERENCES timetables(timetable_id) ON DELETE CASCADE,
        direction_code TEXT NOT NULL REFERENCES directions(direction_code),
        from_station_id TEXT NOT NULL REFERENCES stations(station_id),
        to_station_id TEXT NOT NULL REFERENCES stations(station_id),
        first_departure TEXT NOT NULL,
        last_departure TEXT NOT NULL,
        journey_minutes INTEGER NOT NULL CHECK (journey_minutes > 0),
        UNIQUE (timetable_id, direction_code)
    ) STRICT
    """,
    """
    CREATE TABLE timetable_station_offsets (
        timetable_direction_id INTEGER NOT NULL
            REFERENCES timetable_directions(timetable_direction_id)
            ON DELETE CASCADE,
        station_id TEXT NOT NULL REFERENCES stations(station_id),
        offset_minutes REAL NOT NULL CHECK (offset_minutes >= 0),
        PRIMARY KEY (timetable_direction_id, station_id)
    ) STRICT
    """,
    """
    CREATE TABLE departures (
        timetable_direction_id INTEGER NOT NULL
            REFERENCES timetable_directions(timetable_direction_id)
            ON DELETE CASCADE,
        departure_order INTEGER NOT NULL CHECK (departure_order > 0),
        departure_time TEXT NOT NULL,
        PRIMARY KEY (timetable_direction_id, departure_order),
        UNIQUE (timetable_direction_id, departure_time)
    ) STRICT
    """,
    """
    CREATE TABLE promotional_offers (
        offer_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        offer_key TEXT NOT NULL,
        status TEXT NOT NULL,
        valid_from TEXT NOT NULL,
        valid_through TEXT NOT NULL,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        imported_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE UNIQUE INDEX ux_promotional_offers_current
    ON promotional_offers(offer_key) WHERE is_current = 1
    """,
    """
    CREATE TABLE ticket_discounts (
        discount_id INTEGER PRIMARY KEY AUTOINCREMENT,
        offer_id INTEGER NOT NULL
            REFERENCES promotional_offers(offer_id) ON DELETE CASCADE,
        display_order INTEGER NOT NULL CHECK (display_order > 0),
        ticket_type TEXT NOT NULL,
        discount_percent INTEGER NOT NULL
            CHECK (discount_percent > 0 AND discount_percent <= 100),
        condition_text TEXT,
        minimum_passengers INTEGER
            CHECK (minimum_passengers IS NULL OR minimum_passengers > 0),
        UNIQUE (offer_id, display_order),
        UNIQUE (offer_id, ticket_type)
    ) STRICT
    """,
    """
    CREATE TABLE ewallet_recharge_bonuses (
        bonus_id INTEGER PRIMARY KEY AUTOINCREMENT,
        offer_id INTEGER NOT NULL
            REFERENCES promotional_offers(offer_id) ON DELETE CASCADE,
        display_order INTEGER NOT NULL CHECK (display_order > 0),
        recharge_min_inr INTEGER NOT NULL CHECK (recharge_min_inr >= 0),
        recharge_max_inr INTEGER NOT NULL,
        bonus_percent INTEGER NOT NULL
            CHECK (bonus_percent >= 0 AND bonus_percent <= 100),
        CHECK (recharge_min_inr <= recharge_max_inr),
        UNIQUE (offer_id, display_order),
        UNIQUE (offer_id, recharge_min_inr, recharge_max_inr)
    ) STRICT
    """,
    """
    CREATE TABLE ncmc_rules (
        ncmc_rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_version_id INTEGER NOT NULL
            REFERENCES dataset_versions(dataset_version_id),
        rule_key TEXT NOT NULL,
        name TEXT NOT NULL,
        status TEXT NOT NULL,
        available_since TEXT NOT NULL,
        available_until TEXT,
        card_type TEXT NOT NULL,
        single_journey_discount_percent INTEGER
            CHECK (
                single_journey_discount_percent IS NULL
                OR (
                    single_journey_discount_percent > 0
                    AND single_journey_discount_percent <= 100
                )
            ),
        discount_condition TEXT,
        issuance_fee_inr INTEGER NOT NULL CHECK (issuance_fee_inr >= 0),
        issuance_fee_refundable INTEGER NOT NULL
            CHECK (issuance_fee_refundable IN (0, 1)),
        issuance_verification_note TEXT,
        network_note TEXT,
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        imported_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE UNIQUE INDEX ux_ncmc_rules_current
    ON ncmc_rules(rule_key) WHERE is_current = 1
    """,
    """
    CREATE TABLE ncmc_recharge_channels (
        channel_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ncmc_rule_id INTEGER NOT NULL
            REFERENCES ncmc_rules(ncmc_rule_id) ON DELETE CASCADE,
        display_order INTEGER NOT NULL CHECK (display_order > 0),
        channel_name TEXT NOT NULL,
        UNIQUE (ncmc_rule_id, display_order),
        UNIQUE (ncmc_rule_id, channel_name)
    ) STRICT
    """,
)


class MetroImportError(Exception):
    """Base class for import failures."""


class DatasetValidationError(MetroImportError):
    """The JSON dataset failed validation."""


class DatabaseCompatibilityError(MetroImportError):
    """The database exists but is not compatible with this importer."""


class ImportValidationError(MetroImportError):
    """The imported database failed post-write validation."""


def _guard_database_path(database_path: Path) -> None:
    if database_path.name.lower() == "voice_agent.db":
        raise DatabaseCompatibilityError(
            "Refusing to use voice_agent.db as the metro database; "
            "it contains callers and escalations and must remain untouched"
        )


@dataclass(frozen=True)
class ImportSummary:
    database_path: Path
    dataset_version_id: int
    source_sha256: str
    backup_path: Path | None
    imported: bool
    counts: dict[str, int]
    history_rows: int


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_date(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise DatasetValidationError(f"{label} must be a YYYY-MM-DD string")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as error:
        raise DatasetValidationError(f"{label} must be a valid date") from error
    return value


def _parse_hhmm(value: Any, label: str) -> tuple[int, int]:
    if not isinstance(value, str):
        raise DatasetValidationError(f"{label} must be an HH:MM string")
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match:
        raise DatasetValidationError(f"{label} has invalid time {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise DatasetValidationError(f"{label} has out-of-range time {value!r}")
    return hour, minute


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    tokens = [token for token in text.split() if token not in _FILLER_TOKENS]
    return " ".join(tokens) if tokens else text.casefold().strip()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DatasetValidationError(message)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _string_list(value: Any, label: str, *, allow_empty: bool = False) -> list[str]:
    _require(isinstance(value, list), f"{label} must be a list")
    _require(allow_empty or bool(value), f"{label} must not be empty")
    _require(
        all(isinstance(item, str) and item.strip() for item in value),
        f"{label} must contain only non-empty strings",
    )
    return value


def _validate_json(data: Any) -> None:
    _require(isinstance(data, dict), "Dataset root must be an object")
    for key in (
        "meta",
        "operational_corridor",
        "lines",
        "stations",
        "fares",
        "schedule",
        "passenger_facilities",
        "ticketing",
    ):
        _require(key in data, f"Missing top-level key: {key}")

    meta = data["meta"]
    _require(isinstance(meta, dict), "meta must be an object")
    for key in (
        "dataset",
        "version",
        "currency",
        "timezone",
        "last_verified",
        "operator",
        "disclaimer",
        "sources",
    ):
        _require(key in meta, f"meta is missing {key}")
    _require(_is_int(meta["version"]) and meta["version"] > 0, "Invalid meta version")
    _parse_date(meta["last_verified"], "meta.last_verified")
    for key in ("dataset", "currency", "timezone", "operator", "disclaimer"):
        _require(
            isinstance(meta[key], str) and meta[key].strip(),
            f"meta.{key} must be a non-empty string",
        )

    sources = meta["sources"]
    _require(isinstance(sources, list) and sources, "meta.sources must be non-empty")
    source_urls: set[str] = set()
    for index, source in enumerate(sources, 1):
        _require(isinstance(source, dict), f"meta.sources[{index}] must be an object")
        for key in ("name", "url", "retrieved"):
            _require(
                isinstance(source.get(key), str) and source[key].strip(),
                f"meta.sources[{index}].{key} must be a non-empty string",
            )
        _parse_date(source["retrieved"], f"meta.sources[{index}].retrieved")
        _require(
            source["url"] not in source_urls, "Duplicate source URL in meta.sources"
        )
        source_urls.add(source["url"])

    stations = data["stations"]
    _require(isinstance(stations, list) and stations, "stations must be non-empty")
    stations_by_id: dict[str, dict] = {}
    for station in stations:
        _require(isinstance(station, dict), "Every station must be an object")
        for key in (
            "id",
            "code",
            "name_en",
            "status",
            "interchange",
            "aliases",
        ):
            _require(key in station, f"Station is missing {key}")
        station_id = station["id"]
        _require(isinstance(station_id, str) and station_id, "Invalid station id")
        _require(
            station_id not in stations_by_id, f"Duplicate station id: {station_id}"
        )
        _require("code" in station, f"Station {station_id!r} is missing code")
        _require(
            station["code"] is None
            or (isinstance(station["code"], str) and station["code"].strip()),
            f"Station {station_id!r} code must be a non-empty string or null",
        )
        _require(
            isinstance(station["name_en"], str) and station["name_en"].strip(),
            f"Station {station_id!r} needs name_en",
        )
        _require(
            station["status"] in STATION_STATUSES,
            f"Station {station_id!r} has invalid status",
        )
        _require(
            isinstance(station["interchange"], bool),
            f"Station {station_id!r} interchange must be boolean",
        )
        _string_list(
            station["aliases"],
            f"Station {station_id!r} aliases",
            allow_empty=True,
        )
        if station["status"] == "operational":
            _require(
                isinstance(station["code"], str) and station["code"],
                f"Operational station {station_id!r} needs a code",
            )
            _require(
                _is_int(station.get("order_on_corridor"))
                and station["order_on_corridor"] > 0,
                f"Operational station {station_id!r} needs order_on_corridor",
            )
        else:
            _require(
                station.get("order_on_corridor") is None,
                f"Non-operational station {station_id!r} cannot have corridor order",
            )
        if "name_hi" in station:
            _require(
                station["name_hi"] is None
                or (isinstance(station["name_hi"], str) and station["name_hi"].strip()),
                f"Station {station_id!r} name_hi must be a string or null",
            )
        if "note" in station:
            _require(
                station["note"] is None
                or (isinstance(station["note"], str) and station["note"].strip()),
                f"Station {station_id!r} note must be a string or null",
            )
        if "hindi_source" in station:
            _require(
                station["hindi_source"] is None
                or (
                    isinstance(station["hindi_source"], str)
                    and station["hindi_source"].strip()
                ),
                f"Station {station_id!r} hindi_source must be a string or null",
            )
        _string_list(
            station.get("connections", []),
            f"Station {station_id!r} connections",
            allow_empty=True,
        )
        stations_by_id[station_id] = station

    corridor = data["operational_corridor"]
    _require(isinstance(corridor, dict), "operational_corridor must be an object")
    for key in (
        "id",
        "line_id",
        "name_en",
        "status",
        "opened_date",
        "length_km",
        "station_ids_in_order",
        "directions",
        "source",
    ):
        _require(key in corridor, f"operational_corridor is missing {key}")
    corridor_ids = _string_list(
        corridor["station_ids_in_order"],
        "operational_corridor.station_ids_in_order",
    )
    _require(
        len(corridor_ids) == len(set(corridor_ids)),
        "Duplicate station ids in operational corridor",
    )
    _require(
        all(station_id in stations_by_id for station_id in corridor_ids),
        "Operational corridor references an unknown station",
    )
    operational_ids = {
        station_id
        for station_id, station in stations_by_id.items()
        if station["status"] == "operational"
    }
    _require(
        set(corridor_ids) == operational_ids,
        "Operational corridor must match operational-status stations",
    )
    orders = sorted(stations_by_id[sid]["order_on_corridor"] for sid in corridor_ids)
    _require(
        orders == list(range(1, len(corridor_ids) + 1)),
        "order_on_corridor must be a contiguous 1..N sequence",
    )
    _parse_date(corridor["opened_date"], "operational_corridor.opened_date")
    _require(
        _is_number(corridor["length_km"]) and corridor["length_km"] > 0,
        "operational_corridor.length_km must be positive",
    )
    _require(
        isinstance(corridor["directions"], list)
        and set(corridor["directions"]) == set(DIRECTIONS)
        and len(corridor["directions"]) == len(DIRECTIONS),
        "operational_corridor.directions must contain both directions",
    )
    _require(
        isinstance(corridor["source"], str) and corridor["source"].strip(),
        "operational_corridor.source must be a non-empty string",
    )

    lines = data["lines"]
    _require(isinstance(lines, list) and lines, "lines must be non-empty")
    line_ids: set[str] = set()
    for line in lines:
        _require(isinstance(line, dict), "Every line must be an object")
        for key in (
            "id",
            "name_en",
            "corridor_en",
            "status",
            "note",
            "station_ids",
            "source",
        ):
            _require(key in line, f"Line is missing {key}")
        _require(
            isinstance(line["id"], str) and line["id"] and line["id"] not in line_ids,
            "Line ids must be non-empty and unique",
        )
        line_ids.add(line["id"])
        _require(
            isinstance(line["name_en"], str) and line["name_en"].strip(),
            f"Line {line['id']!r} needs name_en",
        )
        _string_list(line["station_ids"], f"Line {line['id']!r} station_ids")
        _require(
            all(station_id in stations_by_id for station_id in line["station_ids"]),
            f"Line {line['id']!r} references an unknown station",
        )
    _require(
        corridor["line_id"] in line_ids,
        "operational_corridor.line_id does not match a line",
    )
    _require(
        corridor["id"] not in line_ids,
        "operational_corridor.id must not duplicate a line id",
    )

    for station_id in corridor_ids:
        station = stations_by_id[station_id]
        bus = station["bus_connectivity"]
        _require(
            isinstance(bus, dict), f"Station {station_id!r} needs bus_connectivity"
        )
        _require(
            isinstance(bus.get("stop_name"), str) and bus["stop_name"].strip(),
            f"Station {station_id!r} bus_connectivity needs stop_name",
        )
        _require(
            _is_number(bus.get("distance_meters")) and bus["distance_meters"] >= 0,
            f"Station {station_id!r} bus_connectivity has invalid distance_meters",
        )
        _string_list(
            bus.get("routes"),
            f"Station {station_id!r} bus_connectivity.routes",
        )

    matrix = data["fares"].get("matrix") if isinstance(data["fares"], dict) else None
    _require(isinstance(matrix, dict), "fares.matrix must be an object")
    _require(
        set(matrix) == set(corridor_ids),
        "Fare matrix rows must cover exactly the operational stations",
    )
    for origin in corridor_ids:
        row = matrix[origin]
        _require(isinstance(row, dict), f"Fare matrix row {origin!r} must be an object")
        _require(
            set(row) == set(corridor_ids),
            f"Fare matrix row {origin!r} has the wrong destination set",
        )
        _require(row[origin] is None, f"Diagonal fare for {origin!r} must be null")
        for destination in corridor_ids:
            fare = row[destination]
            if origin == destination:
                continue
            _require(
                _is_int(fare) and fare > 0,
                f"Invalid fare {fare!r} for {origin}->{destination}",
            )
            _require(
                matrix[destination][origin] == fare,
                f"Asymmetric fare: {origin}->{destination} vs reverse",
            )
    for key in ("type", "unit", "slab_summary"):
        _require(
            isinstance(data["fares"].get(key), str) and data["fares"][key].strip(),
            f"fares.{key} must be a non-empty string",
        )
    _string_list(data["fares"].get("notes", []), "fares.notes", allow_empty=True)

    schedule = data["schedule"]
    _require(isinstance(schedule, dict), "schedule must be an object")
    for key in (
        "timezone",
        "weekday",
        "sunday_holiday",
        "end_to_end_journey_minutes",
        "notes",
    ):
        _require(key in schedule, f"schedule is missing {key}")
    _require(
        isinstance(schedule["timezone"], str) and schedule["timezone"].strip(),
        "schedule.timezone must be a non-empty string",
    )
    end_to_end = schedule["end_to_end_journey_minutes"]
    _require(
        isinstance(end_to_end, dict),
        "schedule.end_to_end_journey_minutes must be an object",
    )
    _require(
        set(end_to_end) == set(DIRECTIONS),
        "schedule.end_to_end_journey_minutes must cover both directions",
    )
    for direction in DIRECTIONS:
        _require(
            _is_int(end_to_end[direction]) and end_to_end[direction] > 0,
            f"Invalid journey minutes for {direction}",
        )
    _string_list(schedule["notes"], "schedule.notes", allow_empty=True)

    corridor_order = {
        station_id: index for index, station_id in enumerate(corridor_ids)
    }
    for day_type in DAY_TYPES:
        day = schedule[day_type]
        _require(isinstance(day, dict), f"schedule.{day_type} must be an object")
        _parse_date(day.get("effective_from"), f"schedule.{day_type}.effective_from")
        _require(
            isinstance(day.get("frequency_note"), str)
            and day["frequency_note"].strip(),
            f"schedule.{day_type}.frequency_note must be a non-empty string",
        )
        for direction in DIRECTIONS:
            entry = day.get(direction)
            _require(
                isinstance(entry, dict),
                f"schedule.{day_type}.{direction} must be an object",
            )
            from_id = entry.get("from_station_id")
            to_id = entry.get("to_station_id")
            _require(
                from_id in operational_ids
                and to_id in operational_ids
                and from_id != to_id,
                f"Invalid terminals for {day_type}/{direction}",
            )
            start = _parse_hhmm(
                entry.get("first_departure"), f"{day_type}/{direction} first"
            )
            end = _parse_hhmm(
                entry.get("last_departure"), f"{day_type}/{direction} last"
            )
            _require(
                end >= start, f"Schedule window inverted for {day_type}/{direction}"
            )
            departures = [
                _parse_hhmm(value, f"{day_type}/{direction} departure")
                for value in _string_list(
                    entry.get("terminal_departures"),
                    f"{day_type}/{direction} terminal_departures",
                )
            ]
            _require(
                all(b > a for a, b in zip(departures, departures[1:])),
                f"Terminal departures not strictly increasing for {day_type}/{direction}",
            )
            _require(
                departures[0] == start and departures[-1] == end,
                f"First/last departure mismatch for {day_type}/{direction}",
            )
            offsets = entry.get("offsets_minutes_from_terminal_departure")
            _require(
                isinstance(offsets, dict), f"Missing offsets for {day_type}/{direction}"
            )
            _require(
                set(offsets) == set(corridor_ids),
                f"Offsets for {day_type}/{direction} do not cover corridor stations",
            )
            _require(
                all(_is_number(value) and value >= 0 for value in offsets.values()),
                f"Invalid offset for {day_type}/{direction}",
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
            _require(
                all(b > a for a, b in zip(values, values[1:])),
                f"Offsets not strictly increasing along travel order for {day_type}/{direction}",
            )

    facilities = data["passenger_facilities"]
    _require(isinstance(facilities, dict), "passenger_facilities must be an object")
    station_facilities = _string_list(
        facilities.get("station_facilities"),
        "passenger_facilities.station_facilities",
    )
    _require(
        len(station_facilities) == len(set(station_facilities)),
        "Duplicate station facility names",
    )
    _require(
        not station_facilities or operational_ids,
        "Station facilities require at least one operational station",
    )
    train_features = _string_list(
        facilities.get("train_features", []),
        "passenger_facilities.train_features",
        allow_empty=True,
    )
    _require(
        len(train_features) == len(set(train_features)),
        "Duplicate train feature names",
    )
    signalling = facilities.get("signalling")
    _require(
        signalling is None or (isinstance(signalling, str) and signalling.strip()),
        "passenger_facilities.signalling must be a string or null",
    )
    _string_list(
        facilities.get("notes", []),
        "passenger_facilities.notes",
        allow_empty=True,
    )
    if "source" in facilities:
        _require(
            isinstance(facilities["source"], str) and facilities["source"].strip(),
            "passenger_facilities.source must be a non-empty string",
        )

    ticketing = data["ticketing"]
    _require(isinstance(ticketing, dict), "ticketing must be an object")
    _require(
        ticketing.get("currency") == meta["currency"],
        "ticketing.currency must match meta.currency",
    )
    offer = ticketing.get("promotional_offer")
    _require(isinstance(offer, dict), "ticketing.promotional_offer must be an object")
    _require(
        isinstance(offer.get("status"), str) and offer["status"].strip(),
        "promotional_offer.status must be a non-empty string",
    )
    valid_from = _parse_date(offer.get("valid_from"), "promotional_offer.valid_from")
    valid_through = _parse_date(
        offer.get("valid_through"),
        "promotional_offer.valid_through",
    )
    _require(
        valid_from <= valid_through,
        "promotional_offer.valid_from must be on or before valid_through",
    )
    discounts = offer.get("ticket_discounts")
    _require(
        isinstance(discounts, list) and discounts, "promotional_offer needs discounts"
    )
    seen_ticket_types: set[str] = set()
    for discount in discounts:
        _require(isinstance(discount, dict), "Every ticket discount must be an object")
        ticket_type = discount.get("ticket_type")
        _require(
            isinstance(ticket_type, str)
            and ticket_type
            and ticket_type not in seen_ticket_types,
            "Ticket discount types must be non-empty and unique",
        )
        seen_ticket_types.add(ticket_type)
        percent = discount.get("discount_percent")
        _require(
            _is_int(percent) and 0 < percent <= 100,
            f"Invalid discount percent for {ticket_type!r}",
        )
        if "condition" in discount:
            _require(
                isinstance(discount["condition"], str)
                and discount["condition"].strip(),
                f"Invalid discount condition for {ticket_type!r}",
            )
        if "minimum_passengers" in discount:
            minimum = discount["minimum_passengers"]
            _require(
                _is_int(minimum) and minimum > 0,
                f"Invalid minimum passengers for {ticket_type!r}",
            )
    bonuses = offer.get("ewallet_recharge_bonuses")
    _require(isinstance(bonuses, list) and bonuses, "promotional_offer needs bonuses")
    previous_max: int | None = None
    for tier in bonuses:
        _require(isinstance(tier, dict), "Every e-wallet bonus must be an object")
        minimum = tier.get("recharge_min_inr")
        maximum = tier.get("recharge_max_inr")
        percent = tier.get("bonus_percent")
        _require(
            _is_int(minimum) and _is_int(maximum) and 0 <= minimum <= maximum,
            f"Invalid e-wallet recharge range: {tier!r}",
        )
        if previous_max is not None:
            _require(
                minimum == previous_max + 1,
                "E-wallet recharge tiers must be contiguous and ordered",
            )
        _require(
            _is_int(percent) and 0 <= percent <= 100,
            f"Invalid e-wallet bonus percent: {tier!r}",
        )
        previous_max = maximum
    _string_list(
        offer.get("notes", []),
        "promotional_offer.notes",
        allow_empty=True,
    )

    ncmc = ticketing.get("ncmc")
    _require(isinstance(ncmc, dict), "ticketing.ncmc must be an object")
    for key in (
        "name",
        "status",
        "card_type",
        "discount_condition",
        "network_note",
    ):
        _require(
            isinstance(ncmc.get(key), str) and ncmc[key].strip(),
            f"ncmc.{key} must be a non-empty string",
        )
    available_since = _parse_date(ncmc.get("available_since"), "ncmc.available_since")
    if ncmc.get("available_until") is not None:
        available_until = _parse_date(ncmc["available_until"], "ncmc.available_until")
        _require(
            available_since <= available_until,
            "ncmc.available_since must be on or before available_until",
        )
    discount = ncmc.get("single_journey_discount_percent")
    _require(
        _is_int(discount) and 0 < discount <= 100,
        "Invalid NCMC discount percentage",
    )
    fee = ncmc.get("issuance_fee")
    _require(isinstance(fee, dict), "ncmc.issuance_fee must be an object")
    _require(
        _is_int(fee.get("amount_inr")) and fee["amount_inr"] >= 0,
        "Invalid NCMC issuance fee",
    )
    _require(
        isinstance(fee.get("refundable"), bool),
        "ncmc.issuance_fee.refundable must be boolean",
    )
    _require(
        isinstance(fee.get("verification_note"), str)
        and fee["verification_note"].strip(),
        "ncmc.issuance_fee.verification_note must be a non-empty string",
    )
    channels = _string_list(ncmc.get("recharge_channels"), "ncmc.recharge_channels")
    _require(len(channels) == len(set(channels)), "Duplicate NCMC recharge channels")
    _string_list(ncmc.get("notes", []), "ncmc.notes", allow_empty=True)

    alias_owner: dict[str, str] = {}
    for station in stations:
        candidates = [
            station["id"].replace("_", " "),
            station["name_en"],
            station["code"] or "",
            station.get("name_hi") or "",
            *station["aliases"],
        ]
        for candidate in candidates:
            normalized = _normalize(candidate)
            if not normalized:
                continue
            owner = alias_owner.get(normalized)
            _require(
                owner is None or owner == station["id"],
                f"Normalized alias collision: {candidate!r} belongs to "
                f"{owner!r} and {station['id']!r}",
            )
            alias_owner[normalized] = station["id"]


@contextmanager
def _connect(database_path: Path, *, readonly: bool) -> Iterator[sqlite3.Connection]:
    if readonly:
        if not database_path.exists():
            raise DatabaseCompatibilityError(
                f"Database does not exist: {database_path}"
            )
        uri = f"{database_path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
    else:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            str(database_path),
            timeout=5,
            isolation_level=None,
        )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    if readonly:
        connection.execute("PRAGMA query_only = ON")
    else:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("PRAGMA synchronous = FULL")
    try:
        yield connection
    finally:
        connection.close()


def _inspect_database(connection: sqlite3.Connection) -> int | None:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not tables:
        return None
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    if application_id != APPLICATION_ID:
        raise DatabaseCompatibilityError(
            "Database is not a Bhopal Metro database "
            f"(application_id={application_id}, expected={APPLICATION_ID})"
        )
    if "schema_migrations" not in tables:
        raise DatabaseCompatibilityError(
            "Database is missing schema_migrations; refusing to modify it"
        )
    version = connection.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
    ).fetchone()[0]
    if version != SCHEMA_VERSION:
        raise DatabaseCompatibilityError(
            f"Unsupported database schema version {version}; expected {SCHEMA_VERSION}"
        )
    return version


def _current_dataset_version(
    connection: sqlite3.Connection,
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT dataset_version_id, source_sha256
        FROM dataset_versions
        WHERE is_current = 1
        ORDER BY dataset_version_id DESC
        LIMIT 1
        """
    ).fetchone()


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    for statement in SCHEMA_SQL:
        connection.execute(statement)
    connection.executemany(
        "INSERT INTO directions(direction_code, label, display_order) VALUES (?, ?, ?)",
        [
            ("towards_aiims", "Towards AIIMS", 1),
            ("towards_subhash_nagar", "Towards Subhash Nagar", 2),
        ],
    )
    connection.executemany(
        "INSERT INTO day_types(day_type, label, display_order) VALUES (?, ?, ?)",
        [
            ("weekday", "Weekday", 1),
            ("sunday_holiday", "Sunday and holiday", 2),
        ],
    )
    connection.execute(
        "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, ?, ?)",
        (SCHEMA_VERSION, _utc_now(), "Initial Bhopal Metro SQLite schema"),
    )


def _backup_database(
    database_path: Path,
    backup_dir: Path,
) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = backup_dir / f"bhopal_metro_{stamp}.db"
    with _connect(database_path, readonly=True) as source:
        destination = sqlite3.connect(str(backup_path))
        try:
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
    with _connect(backup_path, readonly=True) as check:
        result = check.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise ImportValidationError(f"Backup integrity check failed: {result}")
    return backup_path


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _record_history(
    connection: sqlite3.Connection,
    dataset_version_id: int,
    changed_at: str,
    entity_type: str,
    entity_key: str,
    old_values: Any,
    new_values: Any,
) -> None:
    if old_values == new_values:
        return
    if old_values is None:
        operation = "INSERT"
    elif new_values is None:
        operation = "DELETE"
    else:
        operation = "UPDATE"
    connection.execute(
        """
        INSERT INTO record_history(
            dataset_version_id, changed_at, entity_type, entity_key,
            operation, old_values_json, new_values_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            dataset_version_id,
            changed_at,
            entity_type,
            entity_key,
            operation,
            None if old_values is None else _canonical_json(old_values),
            None if new_values is None else _canonical_json(new_values),
        ),
    )


def _station_group(
    connection: sqlite3.Connection,
    station_id: str,
) -> dict[str, Any] | None:
    row = connection.execute(
        """
        SELECT station_id, display_order, code, name_en, name_hi, status,
               interchange, order_on_corridor, note, hindi_source, is_current
        FROM stations
        WHERE station_id = ?
        """,
        (station_id,),
    ).fetchone()
    if row is None:
        return None
    aliases = [
        alias["alias_text"]
        for alias in connection.execute(
            "SELECT alias_text FROM station_aliases WHERE station_id = ? ORDER BY alias_order",
            (station_id,),
        )
    ]
    connections = [
        item["connection_text"]
        for item in connection.execute(
            """
            SELECT connection_text FROM station_connections
            WHERE station_id = ? ORDER BY connection_order
            """,
            (station_id,),
        )
    ]
    bus_row = connection.execute(
        "SELECT stop_name, distance_meters FROM bus_connectivity WHERE station_id = ?",
        (station_id,),
    ).fetchone()
    bus = None
    if bus_row is not None:
        bus = {
            "stop_name": bus_row["stop_name"],
            "distance_meters": bus_row["distance_meters"],
            "routes": [
                item["route_code"]
                for item in connection.execute(
                    """
                    SELECT route_code FROM bus_connectivity_routes
                    WHERE station_id = ? ORDER BY route_order
                    """,
                    (station_id,),
                )
            ],
        }
    return {
        "station_id": row["station_id"],
        "display_order": row["display_order"],
        "code": row["code"],
        "name_en": row["name_en"],
        "name_hi": row["name_hi"],
        "status": row["status"],
        "interchange": bool(row["interchange"]),
        "order_on_corridor": row["order_on_corridor"],
        "note": row["note"],
        "hindi_source": row["hindi_source"],
        "aliases": aliases,
        "connections": connections,
        "bus_connectivity": bus,
        "is_current": bool(row["is_current"]),
    }


def _route_group(
    connection: sqlite3.Connection,
    route_id: str,
) -> dict[str, Any] | None:
    row = connection.execute(
        """
        SELECT route_id, route_kind, name_en, corridor_en, status, note,
               opened_date, length_km, parent_route_id, source_id, source_text,
               is_current
        FROM routes
        WHERE route_id = ?
        """,
        (route_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "route_id": row["route_id"],
        "route_kind": row["route_kind"],
        "name_en": row["name_en"],
        "corridor_en": row["corridor_en"],
        "status": row["status"],
        "note": row["note"],
        "opened_date": row["opened_date"],
        "length_km": row["length_km"],
        "parent_route_id": row["parent_route_id"],
        "source_id": row["source_id"],
        "source_text": row["source_text"],
        "station_ids": [
            item["station_id"]
            for item in connection.execute(
                "SELECT station_id FROM route_stops WHERE route_id = ? ORDER BY stop_order",
                (route_id,),
            )
        ],
        "directions": [
            item["direction_code"]
            for item in connection.execute(
                """
                SELECT direction_code FROM corridor_directions
                WHERE route_id = ? ORDER BY display_order
                """,
                (route_id,),
            )
        ],
        "is_current": bool(row["is_current"]),
    }


def _facility_group(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT facility_id, facility_kind, facility_name, display_order,
               source_id, source_text
        FROM facilities
        WHERE is_current = 1
        ORDER BY facility_kind, display_order, facility_id
        """
    ).fetchall()
    result = []
    for row in rows:
        result.append(
            {
                "facility_kind": row["facility_kind"],
                "facility_name": row["facility_name"],
                "display_order": row["display_order"],
                "source_id": row["source_id"],
                "source_text": row["source_text"],
                "station_ids": [
                    item["station_id"]
                    for item in connection.execute(
                        """
                        SELECT station_id FROM facility_stations
                        WHERE facility_id = ? ORDER BY station_id
                        """,
                        (row["facility_id"],),
                    )
                ],
            }
        )
    return result


def _insert_notes(
    connection: sqlite3.Connection,
    dataset_version_id: int,
    entity_type: str,
    entity_key: str,
    notes: list[str],
) -> None:
    connection.executemany(
        """
        INSERT INTO record_notes(
            dataset_version_id, entity_type, entity_key, note_order, note_text
        ) VALUES (?, ?, ?, ?, ?)
        """,
        [
            (dataset_version_id, entity_type, entity_key, order, note)
            for order, note in enumerate(notes, 1)
        ],
    )


def _source_id_for(
    source_id_by_url: dict[str, int],
    source: str | None,
) -> int | None:
    if source is None:
        return None
    return source_id_by_url.get(source)


def _apply_import(
    connection: sqlite3.Connection,
    data: dict[str, Any],
    *,
    source_path: Path,
    source_sha256: str,
    imported_at: str,
    previous_version: sqlite3.Row | None,
) -> int:
    previous_version_id = (
        previous_version["dataset_version_id"] if previous_version is not None else None
    )
    if previous_version_id is not None:
        connection.execute(
            "UPDATE dataset_versions SET is_current = 0 WHERE dataset_version_id = ?",
            (previous_version_id,),
        )
    meta = data["meta"]
    cursor = connection.execute(
        """
        INSERT INTO dataset_versions(
            dataset_name, json_version, currency, timezone, last_verified,
            operator, disclaimer, source_path, source_sha256, imported_at,
            is_current
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            meta["dataset"],
            meta["version"],
            meta["currency"],
            meta["timezone"],
            meta["last_verified"],
            meta["operator"],
            meta["disclaimer"],
            str(source_path),
            source_sha256,
            imported_at,
        ),
    )
    dataset_version_id = int(cursor.lastrowid)

    source_id_by_url: dict[str, int] = {}
    for source_order, source in enumerate(meta["sources"], 1):
        row = connection.execute(
            "SELECT source_id FROM sources WHERE url = ?",
            (source["url"],),
        ).fetchone()
        if row is None:
            cursor = connection.execute(
                "INSERT INTO sources(name, url) VALUES (?, ?)",
                (source["name"], source["url"]),
            )
            source_id = int(cursor.lastrowid)
        else:
            source_id = int(row["source_id"])
            connection.execute(
                "UPDATE sources SET name = ? WHERE source_id = ?",
                (source["name"], source_id),
            )
        source_id_by_url[source["url"]] = source_id
        connection.execute(
            """
            INSERT INTO dataset_version_sources(
                dataset_version_id, source_id, source_order, retrieved_on,
                name_published
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                dataset_version_id,
                source_id,
                source_order,
                source["retrieved"],
                source["name"],
            ),
        )

    _insert_notes(
        connection,
        dataset_version_id,
        "schedule",
        "schedule",
        data["schedule"]["notes"],
    )
    _insert_notes(
        connection, dataset_version_id, "fares", "fares", data["fares"]["notes"]
    )
    _insert_notes(
        connection,
        dataset_version_id,
        "passenger_facilities",
        "passenger_facilities",
        data["passenger_facilities"].get("notes", []),
    )
    _insert_notes(
        connection,
        dataset_version_id,
        "promotional_offer",
        "promotional_offer",
        data["ticketing"]["promotional_offer"].get("notes", []),
    )
    _insert_notes(
        connection,
        dataset_version_id,
        "ncmc",
        "ncmc",
        data["ticketing"]["ncmc"].get("notes", []),
    )

    old_station_groups = {
        row["station_id"]: _station_group(connection, row["station_id"])
        for row in connection.execute(
            "SELECT station_id FROM stations WHERE is_current = 1 ORDER BY display_order"
        )
    }
    old_route_groups = {
        row["route_id"]: _route_group(connection, row["route_id"])
        for row in connection.execute(
            "SELECT route_id FROM routes WHERE is_current = 1 ORDER BY route_id"
        )
    }
    old_facility_group = _facility_group(connection)

    operational_ids = list(data["operational_corridor"]["station_ids_in_order"])
    new_station_ids: set[str] = set()
    for display_order, station in enumerate(data["stations"], 1):
        station_id = station["id"]
        new_station_ids.add(station_id)
        connection.execute(
            """
            INSERT INTO stations(
                station_id, display_order, code, name_en, name_hi, status,
                interchange, order_on_corridor, note, hindi_source, is_current
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(station_id) DO UPDATE SET
                display_order = excluded.display_order,
                code = excluded.code,
                name_en = excluded.name_en,
                name_hi = excluded.name_hi,
                status = excluded.status,
                interchange = excluded.interchange,
                order_on_corridor = excluded.order_on_corridor,
                note = excluded.note,
                hindi_source = excluded.hindi_source,
                is_current = 1
            """,
            (
                station_id,
                display_order,
                station["code"],
                station["name_en"],
                station.get("name_hi"),
                station["status"],
                1 if station["interchange"] else 0,
                station.get("order_on_corridor"),
                station.get("note"),
                station.get("hindi_source"),
            ),
        )
        connection.execute(
            "DELETE FROM station_aliases WHERE station_id = ?", (station_id,)
        )
        connection.executemany(
            """
            INSERT INTO station_aliases(station_id, alias_order, alias_text)
            VALUES (?, ?, ?)
            """,
            [
                (station_id, order, alias)
                for order, alias in enumerate(station["aliases"], 1)
            ],
        )
        connection.execute(
            "DELETE FROM station_connections WHERE station_id = ?",
            (station_id,),
        )
        connection.executemany(
            """
            INSERT INTO station_connections(
                station_id, connection_order, connection_text
            ) VALUES (?, ?, ?)
            """,
            [
                (station_id, order, text)
                for order, text in enumerate(station.get("connections", []), 1)
            ],
        )
        connection.execute(
            "DELETE FROM bus_connectivity WHERE station_id = ?", (station_id,)
        )
        bus = station.get("bus_connectivity")
        if station["status"] == "operational":
            connection.execute(
                """
                INSERT INTO bus_connectivity(station_id, stop_name, distance_meters)
                VALUES (?, ?, ?)
                """,
                (station_id, bus["stop_name"], int(bus["distance_meters"])),
            )
            connection.executemany(
                """
                INSERT INTO bus_connectivity_routes(station_id, route_order, route_code)
                VALUES (?, ?, ?)
                """,
                [
                    (station_id, order, route)
                    for order, route in enumerate(bus["routes"], 1)
                ],
            )
        if previous_version_id is not None:
            _record_history(
                connection,
                dataset_version_id,
                imported_at,
                "station",
                station_id,
                old_station_groups.get(station_id),
                _station_group(connection, station_id),
            )

    for removed_station_id in sorted(set(old_station_groups) - new_station_ids):
        connection.execute(
            "UPDATE stations SET is_current = 0 WHERE station_id = ?",
            (removed_station_id,),
        )
        if previous_version_id is not None:
            _record_history(
                connection,
                dataset_version_id,
                imported_at,
                "station",
                removed_station_id,
                old_station_groups[removed_station_id],
                None,
            )

    line_source = data["lines"]
    corridor = data["operational_corridor"]
    route_payloads = [
        (
            line["id"],
            "line",
            line["name_en"],
            line.get("corridor_en"),
            line["status"],
            line.get("note"),
            None,
            None,
            None,
            line.get("source"),
        )
        for line in line_source
    ]
    route_payloads.append(
        (
            corridor["id"],
            "corridor",
            corridor["name_en"],
            None,
            corridor["status"],
            None,
            corridor["opened_date"],
            corridor["length_km"],
            corridor["line_id"],
            corridor.get("source"),
        )
    )
    new_route_ids: set[str] = set()
    for (
        route_id,
        route_kind,
        name_en,
        corridor_en,
        status,
        note,
        opened_date,
        length_km,
        parent_route_id,
        source_text,
    ) in route_payloads:
        new_route_ids.add(route_id)
        connection.execute(
            """
            INSERT INTO routes(
                route_id, dataset_version_id, route_kind, name_en, corridor_en,
                status, note, opened_date, length_km, parent_route_id,
                source_id, source_text, imported_at, is_current
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(route_id) DO UPDATE SET
                dataset_version_id = excluded.dataset_version_id,
                route_kind = excluded.route_kind,
                name_en = excluded.name_en,
                corridor_en = excluded.corridor_en,
                status = excluded.status,
                note = excluded.note,
                opened_date = excluded.opened_date,
                length_km = excluded.length_km,
                parent_route_id = excluded.parent_route_id,
                source_id = excluded.source_id,
                source_text = excluded.source_text,
                imported_at = excluded.imported_at,
                is_current = 1
            """,
            (
                route_id,
                dataset_version_id,
                route_kind,
                name_en,
                corridor_en,
                status,
                note,
                opened_date,
                length_km,
                parent_route_id,
                _source_id_for(source_id_by_url, source_text),
                source_text,
                imported_at,
            ),
        )
        connection.execute("DELETE FROM route_stops WHERE route_id = ?", (route_id,))
        connection.execute(
            "DELETE FROM corridor_directions WHERE route_id = ?",
            (route_id,),
        )
        if route_kind == "line":
            station_ids = next(
                line["station_ids"] for line in line_source if line["id"] == route_id
            )
        else:
            station_ids = corridor["station_ids_in_order"]
        connection.executemany(
            "INSERT INTO route_stops(route_id, stop_order, station_id) VALUES (?, ?, ?)",
            [
                (route_id, order, station_id)
                for order, station_id in enumerate(station_ids, 1)
            ],
        )
        if route_kind == "corridor":
            connection.executemany(
                """
                INSERT INTO corridor_directions(
                    route_id, direction_code, display_order
                ) VALUES (?, ?, ?)
                """,
                [
                    (route_id, direction, order)
                    for order, direction in enumerate(corridor["directions"], 1)
                ],
            )
        if previous_version_id is not None:
            _record_history(
                connection,
                dataset_version_id,
                imported_at,
                "route",
                route_id,
                old_route_groups.get(route_id),
                _route_group(connection, route_id),
            )
    for removed_route_id in sorted(set(old_route_groups) - new_route_ids):
        connection.execute(
            "UPDATE routes SET is_current = 0 WHERE route_id = ?",
            (removed_route_id,),
        )
        if previous_version_id is not None:
            _record_history(
                connection,
                dataset_version_id,
                imported_at,
                "route",
                removed_route_id,
                old_route_groups[removed_route_id],
                None,
            )

    connection.execute("UPDATE facilities SET is_current = 0 WHERE is_current = 1")
    facilities = data["passenger_facilities"]
    facility_source = facilities.get("source")
    facility_source_id = _source_id_for(source_id_by_url, facility_source)
    facility_ids: dict[tuple[str, str], int] = {}
    for kind, names in (
        ("station", facilities["station_facilities"]),
        ("train", facilities.get("train_features", [])),
        (
            "system",
            [] if facilities.get("signalling") is None else [facilities["signalling"]],
        ),
    ):
        for order, name in enumerate(names, 1):
            cursor = connection.execute(
                """
                INSERT INTO facilities(
                    dataset_version_id, facility_kind, facility_name,
                    display_order, source_id, source_text, is_current
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    dataset_version_id,
                    kind,
                    name,
                    order,
                    facility_source_id,
                    facility_source,
                ),
            )
            facility_ids[(kind, name)] = int(cursor.lastrowid)
    connection.executemany(
        "INSERT INTO facility_stations(facility_id, station_id) VALUES (?, ?)",
        [
            (facility_ids[("station", name)], station_id)
            for name in facilities["station_facilities"]
            for station_id in operational_ids
        ],
    )
    if previous_version_id is not None:
        _record_history(
            connection,
            dataset_version_id,
            imported_at,
            "facilities",
            "passenger_facilities",
            old_facility_group,
            _facility_group(connection),
        )

    connection.execute("UPDATE fare_tables SET is_current = 0 WHERE is_current = 1")
    fares = data["fares"]
    cursor = connection.execute(
        """
        INSERT INTO fare_tables(
            dataset_version_id, fare_type, unit, slab_summary,
            effective_from, effective_to, is_current, imported_at, source_id
        ) VALUES (?, ?, ?, ?, NULL, NULL, 1, ?, NULL)
        """,
        (
            dataset_version_id,
            fares["type"],
            fares["unit"],
            fares["slab_summary"],
            imported_at,
        ),
    )
    fare_table_id = int(cursor.lastrowid)
    connection.executemany(
        """
        INSERT INTO fares(
            fare_table_id, origin_station_id, destination_station_id, amount_inr
        ) VALUES (?, ?, ?, ?)
        """,
        [
            (fare_table_id, origin, destination, amount)
            for origin, row in fares["matrix"].items()
            for destination, amount in row.items()
        ],
    )

    connection.execute("UPDATE timetables SET is_current = 0 WHERE is_current = 1")
    schedule = data["schedule"]
    for day_type in DAY_TYPES:
        day = schedule[day_type]
        cursor = connection.execute(
            """
            INSERT INTO timetables(
                dataset_version_id, day_type, timezone, effective_from,
                effective_to, frequency_note, is_current, imported_at, source_id
            ) VALUES (?, ?, ?, ?, NULL, ?, 1, ?, NULL)
            """,
            (
                dataset_version_id,
                day_type,
                schedule["timezone"],
                day["effective_from"],
                day["frequency_note"],
                imported_at,
            ),
        )
        timetable_id = int(cursor.lastrowid)
        for direction in DIRECTIONS:
            entry = day[direction]
            cursor = connection.execute(
                """
                INSERT INTO timetable_directions(
                    timetable_id, direction_code, from_station_id,
                    to_station_id, first_departure, last_departure,
                    journey_minutes
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timetable_id,
                    direction,
                    entry["from_station_id"],
                    entry["to_station_id"],
                    entry["first_departure"],
                    entry["last_departure"],
                    schedule["end_to_end_journey_minutes"][direction],
                ),
            )
            timetable_direction_id = int(cursor.lastrowid)
            connection.executemany(
                """
                INSERT INTO timetable_station_offsets(
                    timetable_direction_id, station_id, offset_minutes
                ) VALUES (?, ?, ?)
                """,
                [
                    (timetable_direction_id, station_id, float(offset))
                    for station_id, offset in entry[
                        "offsets_minutes_from_terminal_departure"
                    ].items()
                ],
            )
            connection.executemany(
                """
                INSERT INTO departures(
                    timetable_direction_id, departure_order, departure_time
                ) VALUES (?, ?, ?)
                """,
                [
                    (timetable_direction_id, order, departure)
                    for order, departure in enumerate(entry["terminal_departures"], 1)
                ],
            )

    connection.execute(
        "UPDATE promotional_offers SET is_current = 0 WHERE is_current = 1"
    )
    offer = data["ticketing"]["promotional_offer"]
    cursor = connection.execute(
        """
        INSERT INTO promotional_offers(
            dataset_version_id, offer_key, status, valid_from,
            valid_through, is_current, imported_at
        ) VALUES (?, 'promotional_offer', ?, ?, ?, 1, ?)
        """,
        (
            dataset_version_id,
            offer["status"],
            offer["valid_from"],
            offer["valid_through"],
            imported_at,
        ),
    )
    offer_id = int(cursor.lastrowid)
    connection.executemany(
        """
        INSERT INTO ticket_discounts(
            offer_id, display_order, ticket_type, discount_percent,
            condition_text, minimum_passengers
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                offer_id,
                order,
                discount["ticket_type"],
                discount["discount_percent"],
                discount.get("condition"),
                discount.get("minimum_passengers"),
            )
            for order, discount in enumerate(offer["ticket_discounts"], 1)
        ],
    )
    connection.executemany(
        """
        INSERT INTO ewallet_recharge_bonuses(
            offer_id, display_order, recharge_min_inr,
            recharge_max_inr, bonus_percent
        ) VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                offer_id,
                order,
                tier["recharge_min_inr"],
                tier["recharge_max_inr"],
                tier["bonus_percent"],
            )
            for order, tier in enumerate(offer["ewallet_recharge_bonuses"], 1)
        ],
    )

    connection.execute("UPDATE ncmc_rules SET is_current = 0 WHERE is_current = 1")
    ncmc = data["ticketing"]["ncmc"]
    fee = ncmc["issuance_fee"]
    cursor = connection.execute(
        """
        INSERT INTO ncmc_rules(
            dataset_version_id, rule_key, name, status, available_since,
            available_until, card_type, single_journey_discount_percent,
            discount_condition, issuance_fee_inr, issuance_fee_refundable,
            issuance_verification_note, network_note, is_current, imported_at
        ) VALUES (?, 'ncmc', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (
            dataset_version_id,
            ncmc["name"],
            ncmc["status"],
            ncmc["available_since"],
            ncmc.get("available_until"),
            ncmc["card_type"],
            ncmc["single_journey_discount_percent"],
            ncmc["discount_condition"],
            fee["amount_inr"],
            1 if fee["refundable"] else 0,
            fee["verification_note"],
            ncmc["network_note"],
            imported_at,
        ),
    )
    ncmc_rule_id = int(cursor.lastrowid)
    connection.executemany(
        """
        INSERT INTO ncmc_recharge_channels(
            ncmc_rule_id, display_order, channel_name
        ) VALUES (?, ?, ?)
        """,
        [
            (ncmc_rule_id, order, channel)
            for order, channel in enumerate(ncmc["recharge_channels"], 1)
        ],
    )
    return dataset_version_id


def _scalar(connection: sqlite3.Connection, query: str, parameters: tuple = ()) -> int:
    return int(connection.execute(query, parameters).fetchone()[0])


def _validate_database(
    connection: sqlite3.Connection,
    data: dict[str, Any],
    dataset_version_id: int,
) -> None:
    foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
    if foreign_key_errors:
        raise ImportValidationError(
            f"Foreign key check failed: {[tuple(row) for row in foreign_key_errors]}"
        )
    quick_check = connection.execute("PRAGMA quick_check").fetchone()[0]
    if quick_check != "ok":
        raise ImportValidationError(f"SQLite quick_check failed: {quick_check}")

    _require(
        _scalar(
            connection,
            "SELECT COUNT(*) FROM dataset_versions WHERE is_current = 1",
        )
        == 1,
        "Expected exactly one current dataset version",
    )
    current = connection.execute(
        """
        SELECT dataset_version_id FROM dataset_versions
        WHERE is_current = 1
        """
    ).fetchone()
    if current["dataset_version_id"] != dataset_version_id:
        raise ImportValidationError("Current dataset version mismatch after import")

    stations = data["stations"]
    corridor_ids = data["operational_corridor"]["station_ids_in_order"]
    _require(
        _scalar(connection, "SELECT COUNT(*) FROM stations WHERE is_current = 1")
        == len(stations),
        "Station count mismatch",
    )
    _require(
        _scalar(
            connection,
            "SELECT COUNT(*) FROM stations WHERE is_current = 1 AND status = 'operational'",
        )
        == len(corridor_ids),
        "Operational station count mismatch",
    )
    corridor_stops = [
        row["station_id"]
        for row in connection.execute(
            """
            SELECT rs.station_id
            FROM route_stops rs
            JOIN routes r ON r.route_id = rs.route_id
            WHERE r.is_current = 1 AND r.route_kind = 'corridor'
            ORDER BY rs.stop_order
            """
        )
    ]
    _require(corridor_stops == corridor_ids, "Corridor stop order mismatch")

    expected_aliases = sum(len(station["aliases"]) for station in stations)
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM station_aliases a
            JOIN stations s ON s.station_id = a.station_id
            WHERE s.is_current = 1
            """,
        )
        == expected_aliases,
        "Station alias count mismatch",
    )

    fare_table = connection.execute(
        "SELECT fare_table_id FROM fare_tables WHERE is_current = 1"
    ).fetchone()
    if fare_table is None:
        raise ImportValidationError("Missing current fare table")
    fare_table_id = fare_table["fare_table_id"]
    expected_fares = len(corridor_ids) * len(corridor_ids)
    _require(
        _scalar(
            connection,
            "SELECT COUNT(*) FROM fares WHERE fare_table_id = ?",
            (fare_table_id,),
        )
        == expected_fares,
        "Fare matrix row count mismatch",
    )
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM fares
            WHERE fare_table_id = ? AND origin_station_id = destination_station_id
              AND amount_inr IS NOT NULL
            """,
            (fare_table_id,),
        )
        == 0,
        "Diagonal fares must be null",
    )
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM fares f
            JOIN fares g
              ON g.fare_table_id = f.fare_table_id
             AND g.origin_station_id = f.destination_station_id
             AND g.destination_station_id = f.origin_station_id
            WHERE f.fare_table_id = ?
              AND f.origin_station_id < f.destination_station_id
              AND f.amount_inr <> g.amount_inr
            """,
            (fare_table_id,),
        )
        == 0,
        "Fare symmetry check failed",
    )

    schedule = data["schedule"]
    for day_type in DAY_TYPES:
        timetable = connection.execute(
            """
            SELECT timetable_id, effective_from, frequency_note, timezone
            FROM timetables
            WHERE is_current = 1 AND day_type = ?
            """,
            (day_type,),
        ).fetchone()
        if timetable is None:
            raise ImportValidationError(f"Missing current {day_type} timetable")
        _require(
            timetable["effective_from"] == schedule[day_type]["effective_from"],
            f"Timetable effective_from mismatch for {day_type}",
        )
        _require(
            timetable["frequency_note"] == schedule[day_type]["frequency_note"],
            f"Timetable frequency_note mismatch for {day_type}",
        )
        _require(
            timetable["timezone"] == schedule["timezone"],
            f"Timetable timezone mismatch for {day_type}",
        )
        for direction in DIRECTIONS:
            entry = schedule[day_type][direction]
            row = connection.execute(
                """
                SELECT timetable_direction_id, from_station_id, to_station_id,
                       first_departure, last_departure, journey_minutes
                FROM timetable_directions
                WHERE timetable_id = ? AND direction_code = ?
                """,
                (timetable["timetable_id"], direction),
            ).fetchone()
            if row is None:
                raise ImportValidationError(
                    f"Missing timetable direction {day_type}/{direction}"
                )
            _require(
                row["from_station_id"] == entry["from_station_id"]
                and row["to_station_id"] == entry["to_station_id"]
                and row["first_departure"] == entry["first_departure"]
                and row["last_departure"] == entry["last_departure"]
                and row["journey_minutes"]
                == schedule["end_to_end_journey_minutes"][direction],
                f"Timetable direction mismatch for {day_type}/{direction}",
            )
            departures = [
                item["departure_time"]
                for item in connection.execute(
                    """
                    SELECT departure_time FROM departures
                    WHERE timetable_direction_id = ?
                    ORDER BY departure_order
                    """,
                    (row["timetable_direction_id"],),
                )
            ]
            _require(
                departures == entry["terminal_departures"],
                f"Departure list mismatch for {day_type}/{direction}",
            )
            offsets = {
                item["station_id"]: item["offset_minutes"]
                for item in connection.execute(
                    """
                    SELECT station_id, offset_minutes
                    FROM timetable_station_offsets
                    WHERE timetable_direction_id = ?
                    """,
                    (row["timetable_direction_id"],),
                )
            }
            _require(
                set(offsets) == set(entry["offsets_minutes_from_terminal_departure"]),
                f"Offset coverage mismatch for {day_type}/{direction}",
            )
            for station_id, expected in entry[
                "offsets_minutes_from_terminal_departure"
            ].items():
                _require(
                    float(offsets[station_id]) == float(expected),
                    f"Offset mismatch for {day_type}/{direction}/{station_id}",
                )

    facilities = data["passenger_facilities"]
    expected_station_facilities = len(facilities["station_facilities"])
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM facilities
            WHERE is_current = 1 AND facility_kind = 'station'
            """,
        )
        == expected_station_facilities,
        "Station facility count mismatch",
    )
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM facility_stations fs
            JOIN facilities f ON f.facility_id = fs.facility_id
            JOIN stations s ON s.station_id = fs.station_id
            WHERE f.is_current = 1 AND f.facility_kind = 'station'
              AND s.is_current = 1 AND s.status = 'operational'
            """,
        )
        == expected_station_facilities * len(corridor_ids),
        "Facility-to-station relationship count mismatch",
    )
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM facilities f
            WHERE f.is_current = 1 AND f.facility_kind = 'station'
              AND NOT EXISTS (
                  SELECT 1
                  FROM facility_stations fs
                  JOIN stations s ON s.station_id = fs.station_id
                  WHERE fs.facility_id = f.facility_id
                    AND s.is_current = 1 AND s.status = 'operational'
              )
            """,
        )
        == 0,
        "Every station-specific facility must belong to a station",
    )
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM facility_stations fs
            JOIN facilities f ON f.facility_id = fs.facility_id
            WHERE f.facility_kind IN ('train', 'system')
            """,
        )
        == 0,
        "Train and system facilities must not have station relationships",
    )

    offer = data["ticketing"]["promotional_offer"]
    offer_row = connection.execute(
        """
        SELECT status, valid_from, valid_through
        FROM promotional_offers WHERE is_current = 1
        """
    ).fetchone()
    if offer_row is None:
        raise ImportValidationError("Missing current promotional offer")
    _require(
        offer_row["status"] == offer["status"]
        and offer_row["valid_from"] == offer["valid_from"]
        and offer_row["valid_through"] == offer["valid_through"],
        "Promotional offer validity mismatch",
    )
    ncmc = data["ticketing"]["ncmc"]
    ncmc_row = connection.execute(
        """
        SELECT available_since, available_until, issuance_fee_inr,
               issuance_fee_refundable
        FROM ncmc_rules WHERE is_current = 1
        """
    ).fetchone()
    if ncmc_row is None:
        raise ImportValidationError("Missing current NCMC rule")
    _require(
        ncmc_row["available_since"] == ncmc["available_since"]
        and ncmc_row["available_until"] == ncmc.get("available_until")
        and ncmc_row["issuance_fee_inr"] == ncmc["issuance_fee"]["amount_inr"]
        and bool(ncmc_row["issuance_fee_refundable"])
        == ncmc["issuance_fee"]["refundable"],
        "NCMC rule mismatch",
    )
    _require(
        _scalar(
            connection,
            """
            SELECT COUNT(*) FROM dataset_version_sources
            WHERE dataset_version_id = ?
            """,
            (dataset_version_id,),
        )
        == len(data["meta"]["sources"]),
        "Dataset source count mismatch",
    )


def _counts(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        "dataset_versions": _scalar(
            connection, "SELECT COUNT(*) FROM dataset_versions"
        ),
        "sources": _scalar(connection, "SELECT COUNT(*) FROM sources"),
        "stations_current": _scalar(
            connection, "SELECT COUNT(*) FROM stations WHERE is_current = 1"
        ),
        "station_aliases_current": _scalar(
            connection,
            """
            SELECT COUNT(*) FROM station_aliases a
            JOIN stations s ON s.station_id = a.station_id
            WHERE s.is_current = 1
            """,
        ),
        "routes_current": _scalar(
            connection, "SELECT COUNT(*) FROM routes WHERE is_current = 1"
        ),
        "route_stops_current": _scalar(
            connection,
            """
            SELECT COUNT(*) FROM route_stops rs
            JOIN routes r ON r.route_id = rs.route_id
            WHERE r.is_current = 1
            """,
        ),
        "facilities_current": _scalar(
            connection, "SELECT COUNT(*) FROM facilities WHERE is_current = 1"
        ),
        "facility_stations_current": _scalar(
            connection,
            """
            SELECT COUNT(*) FROM facility_stations fs
            JOIN facilities f ON f.facility_id = fs.facility_id
            WHERE f.is_current = 1
            """,
        ),
        "fares_current": _scalar(
            connection,
            """
            SELECT COUNT(*) FROM fares f
            JOIN fare_tables t ON t.fare_table_id = f.fare_table_id
            WHERE t.is_current = 1
            """,
        ),
        "timetables_current": _scalar(
            connection, "SELECT COUNT(*) FROM timetables WHERE is_current = 1"
        ),
        "departures_current": _scalar(
            connection,
            """
            SELECT COUNT(*) FROM departures d
            JOIN timetable_directions td
              ON td.timetable_direction_id = d.timetable_direction_id
            JOIN timetables t ON t.timetable_id = td.timetable_id
            WHERE t.is_current = 1
            """,
        ),
        "offers_current": _scalar(
            connection,
            "SELECT COUNT(*) FROM promotional_offers WHERE is_current = 1",
        ),
        "ncmc_current": _scalar(
            connection, "SELECT COUNT(*) FROM ncmc_rules WHERE is_current = 1"
        ),
    }


def _run_import(
    *,
    source_path: Path,
    data: dict[str, Any],
    source_sha256: str,
    database_path: Path,
    backup_dir: Path,
    allow_backup: bool,
) -> ImportSummary:
    _guard_database_path(database_path)
    database_existed = database_path.exists()
    previous_version: sqlite3.Row | None = None
    backup_path: Path | None = None
    if database_existed:
        with _connect(database_path, readonly=True) as connection:
            schema_version = _inspect_database(connection)
            if schema_version is None:
                previous_version = None
            else:
                previous_version = _current_dataset_version(connection)
        if previous_version is not None and allow_backup:
            backup_path = _backup_database(database_path, backup_dir)

    imported_at = _utc_now()
    with _connect(database_path, readonly=False) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            schema_version = _inspect_database(connection)
            if schema_version is None:
                _ensure_schema(connection)
            current = _current_dataset_version(connection)
            if (
                current is not None
                and current["source_sha256"] == source_sha256
                and previous_version is not None
            ):
                # A concurrent import already produced this exact version.
                connection.execute("ROLLBACK")
                return ImportSummary(
                    database_path=database_path,
                    dataset_version_id=int(current["dataset_version_id"]),
                    source_sha256=source_sha256,
                    backup_path=backup_path,
                    imported=False,
                    counts=_counts(connection),
                    history_rows=0,
                )
            dataset_version_id = _apply_import(
                connection,
                data,
                source_path=source_path,
                source_sha256=source_sha256,
                imported_at=imported_at,
                previous_version=current,
            )
            _validate_database(connection, data, dataset_version_id)
            history_rows = _scalar(
                connection,
                "SELECT COUNT(*) FROM record_history WHERE dataset_version_id = ?",
                (dataset_version_id,),
            )
            counts = _counts(connection)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    return ImportSummary(
        database_path=database_path,
        dataset_version_id=dataset_version_id,
        source_sha256=source_sha256,
        backup_path=backup_path,
        imported=True,
        counts=counts,
        history_rows=history_rows,
    )


def _startup_check(
    *,
    source_path: Path,
    source_sha256: str,
    database_path: Path,
) -> ImportSummary | None:
    _guard_database_path(database_path)
    if not database_path.exists():
        return None
    with _connect(database_path, readonly=True) as connection:
        schema_version = _inspect_database(connection)
        if schema_version is None:
            raise DatabaseCompatibilityError(
                f"Database exists but has no schema: {database_path}. "
                "Run the explicit importer."
            )
        current = _current_dataset_version(connection)
    if current is None:
        raise DatabaseCompatibilityError(
            f"Database has no current dataset version: {database_path}. "
            "Run the explicit importer."
        )
    if current["source_sha256"] != source_sha256:
        raise DatabaseCompatibilityError(
            "Metro database is out of date: JSON SHA "
            f"{source_sha256} does not match imported SHA "
            f"{current['source_sha256']}.\n"
            "Run the explicit importer before starting the app:\n"
            "  Windows PowerShell: cd backend; "
            "uv run python scripts/import_bhopal_metro.py\n"
            "  Linux: cd backend && "
            "uv run python scripts/import_bhopal_metro.py"
        )
    return ImportSummary(
        database_path=database_path,
        dataset_version_id=int(current["dataset_version_id"]),
        source_sha256=source_sha256,
        backup_path=None,
        imported=False,
        counts={},
        history_rows=0,
    )


def _print_summary(summary: ImportSummary) -> None:
    if not summary.imported:
        print(
            f"Metro database is current at {summary.database_path} "
            f"(dataset_version_id={summary.dataset_version_id}); no changes made."
        )
        return
    print(f"Imported Bhopal Metro data into {summary.database_path}")
    print(f"  dataset_version_id: {summary.dataset_version_id}")
    print(f"  source_sha256: {summary.source_sha256}")
    print(f"  history_rows: {summary.history_rows}")
    print(f"  backup: {summary.backup_path or 'none (database did not exist)'}")
    for key, value in summary.counts.items():
        print(f"  {key}: {value}")


def _check_runtime() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise DatabaseCompatibilityError(
            "SQLite 3.37.0 or newer is required for STRICT tables; "
            f"found {sqlite3.sqlite_version}. Refusing to fall back to a "
            "non-STRICT schema."
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate bhopal_metro.json and build the read-only runtime "
            "bhopal_metro.db database."
        )
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument(
        "--startup",
        action="store_true",
        help=(
            "Safe startup mode: create the DB only when missing; never update "
            "an existing DB or create backups."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the source and report without writing the database.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-import even when the current database SHA matches the source.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.startup and args.force:
        parser.error("--force cannot be used with --startup")
    try:
        _check_runtime()
        source_path = args.source.resolve()
        database_path = args.database.resolve()
        backup_dir = args.backup_dir.resolve()
        _guard_database_path(database_path)
        raw = source_path.read_bytes()
        source_sha256 = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw.decode("utf-8"))
        _validate_json(data)

        if args.dry_run:
            print(f"Validated {source_path}")
            print(f"  source_sha256: {source_sha256}")
            print(f"  target: {database_path}")
            print(f"  existing database: {database_path.exists()}")
            print(f"  stations: {len(data['stations'])}")
            print(
                f"  corridor stops: {len(data['operational_corridor']['station_ids_in_order'])}"
            )
            print(
                f"  fare cells: {sum(len(row) for row in data['fares']['matrix'].values())}"
            )
            return 0

        if args.startup:
            current = _startup_check(
                source_path=source_path,
                source_sha256=source_sha256,
                database_path=database_path,
            )
            if current is not None:
                _print_summary(current)
                return 0
            summary = _run_import(
                source_path=source_path,
                data=data,
                source_sha256=source_sha256,
                database_path=database_path,
                backup_dir=backup_dir,
                allow_backup=False,
            )
            _print_summary(summary)
            return 0

        if database_path.exists():
            with _connect(database_path, readonly=True) as connection:
                schema_version = _inspect_database(connection)
                current = (
                    _current_dataset_version(connection)
                    if schema_version is not None
                    else None
                )
            if (
                current is not None
                and current["source_sha256"] == source_sha256
                and not args.force
            ):
                _print_summary(
                    ImportSummary(
                        database_path=database_path,
                        dataset_version_id=int(current["dataset_version_id"]),
                        source_sha256=source_sha256,
                        backup_path=None,
                        imported=False,
                        counts={},
                        history_rows=0,
                    )
                )
                return 0
        summary = _run_import(
            source_path=source_path,
            data=data,
            source_sha256=source_sha256,
            database_path=database_path,
            backup_dir=backup_dir,
            allow_backup=True,
        )
        _print_summary(summary)
        return 0
    except (
        DatasetValidationError,
        DatabaseCompatibilityError,
        ImportValidationError,
        OSError,
        json.JSONDecodeError,
        sqlite3.Error,
    ) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
