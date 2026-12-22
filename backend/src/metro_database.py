"""
Metro data access layer for the Bhopal Metro voice agent.

Reads the generated runtime database backend/data/bhopal_metro.db through a
read-only SQLite connection. The canonical editable data lives in
backend/data/bhopal_metro.json and must be imported with
scripts/import_bhopal_metro.py; this module never writes the database.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import get_close_matches
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "bhopal_metro.json"
DB_PATH = Path(__file__).resolve().parent.parent / "data" / "bhopal_metro.db"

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
    connections: tuple[str, ...]
    bus_connectivity: dict | None


# ============================================================
# DATABASE ACCESS
# ============================================================


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    if not DB_PATH.exists():
        raise MetroDataError(
            f"Metro SQLite database not found at {DB_PATH}. "
            "Create it with: uv run python scripts/import_bhopal_metro.py"
        )
    uri = f"{DB_PATH.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA query_only = ON")
        yield connection
    finally:
        connection.close()


def _current_dataset_version(
    connection: sqlite3.Connection,
) -> sqlite3.Row:
    row = connection.execute(
        """
        SELECT dataset_version_id, dataset_name, json_version, currency,
               timezone, last_verified, operator, disclaimer
        FROM dataset_versions
        WHERE is_current = 1
        ORDER BY dataset_version_id DESC
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        raise MetroDataError("Metro database has no current dataset version")
    return row


def _note_list(
    connection: sqlite3.Connection,
    dataset_version_id: int,
    entity_type: str,
    entity_key: str,
) -> list[str]:
    return [
        row["note_text"]
        for row in connection.execute(
            """
            SELECT note_text FROM record_notes
            WHERE dataset_version_id = ?
              AND entity_type = ? AND entity_key = ?
            ORDER BY note_order
            """,
            (dataset_version_id, entity_type, entity_key),
        )
    ]


# ============================================================
# PUBLIC METADATA
# ============================================================


def dataset_meta() -> dict:
    """Return dataset metadata including sources and last_verified date."""
    with _connect() as connection:
        version = _current_dataset_version(connection)
        sources = connection.execute(
            """
            SELECT s.url, dvs.name_published, dvs.retrieved_on
            FROM dataset_version_sources dvs
            JOIN sources s ON s.source_id = dvs.source_id
            WHERE dvs.dataset_version_id = ?
            ORDER BY dvs.source_order
            """,
            (version["dataset_version_id"],),
        ).fetchall()
        return {
            "dataset": version["dataset_name"],
            "version": version["json_version"],
            "currency": version["currency"],
            "timezone": version["timezone"],
            "last_verified": version["last_verified"],
            "operator": version["operator"],
            "disclaimer": version["disclaimer"],
            "sources": [
                {
                    "name": source["name_published"],
                    "url": source["url"],
                    "retrieved": source["retrieved_on"],
                }
                for source in sources
            ],
        }


# ============================================================
# STATION RESOLUTION
# ============================================================

_FILLER_TOKENS = {"metro", "station"}


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    tokens = [token for token in text.split() if token not in _FILLER_TOKENS]
    return " ".join(tokens) if tokens else text.casefold().strip()


def _alias_lookup(
    connection: sqlite3.Connection,
) -> tuple[dict[str, str], tuple[str, ...]]:
    exact: dict[str, str] = {}
    stations = connection.execute(
        """
        SELECT station_id, code, name_en, name_hi
        FROM stations
        WHERE is_current = 1
        ORDER BY display_order, station_id
        """
    ).fetchall()
    for raw in stations:
        station_id = raw["station_id"]
        aliases = [
            row["alias_text"]
            for row in connection.execute(
                """
                SELECT alias_text FROM station_aliases
                WHERE station_id = ? ORDER BY alias_order
                """,
                (station_id,),
            )
        ]
        candidates = [
            station_id.replace("_", " "),
            raw["name_en"],
            raw["code"] or "",
            raw["name_hi"] or "",
            *aliases,
        ]
        for candidate in candidates:
            normalized = _normalize(candidate)
            if normalized:
                exact.setdefault(normalized, station_id)
    return exact, tuple(exact.keys())


def _build_station(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
) -> Station:
    station_id = row["station_id"]
    connections = tuple(
        item["connection_text"]
        for item in connection.execute(
            """
            SELECT connection_text FROM station_connections
            WHERE station_id = ? ORDER BY connection_order
            """,
            (station_id,),
        )
    )
    bus_row = connection.execute(
        "SELECT stop_name, distance_meters FROM bus_connectivity WHERE station_id = ?",
        (station_id,),
    ).fetchone()
    bus_connectivity = None
    if bus_row is not None:
        bus_connectivity = {
            "stop_name": bus_row["stop_name"],
            "distance_meters": int(bus_row["distance_meters"]),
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
    return Station(
        id=station_id,
        code=row["code"],
        name_en=row["name_en"],
        name_hi=row["name_hi"],
        status=row["status"],
        interchange=bool(row["interchange"]),
        order_on_corridor=row["order_on_corridor"],
        note=row["note"],
        connections=connections,
        bus_connectivity=bus_connectivity,
    )


def resolve_station(query: str) -> Station | None:
    """
    Resolve a free-text station reference ("AIIMS", "AIIMS Bhopal",
    "AMSB", "MP Nagar", "एमपी नगर", ...) to a Station, or None.
    """
    normalized = _normalize(query)
    with _connect() as connection:
        exact_index, fuzzy_pool = _alias_lookup(connection)
        station_id = exact_index.get(normalized)
        if station_id is None:
            matches = get_close_matches(normalized, fuzzy_pool, n=1, cutoff=0.8)
            station_id = exact_index.get(matches[0]) if matches else None
        if station_id is None:
            return None
        row = connection.execute(
            """
            SELECT station_id, code, name_en, name_hi, status, interchange,
                   order_on_corridor, note
            FROM stations
            WHERE station_id = ? AND is_current = 1
            """,
            (station_id,),
        ).fetchone()
        if row is None:
            return None
        return _build_station(connection, row)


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
    with _connect() as connection:
        rows = connection.execute(
            """
            SELECT s.station_id, s.code, s.name_en, s.name_hi,
                   s.order_on_corridor
            FROM routes r
            JOIN route_stops rs ON rs.route_id = r.route_id
            JOIN stations s ON s.station_id = rs.station_id
            WHERE r.is_current = 1 AND r.route_kind = 'corridor'
              AND s.is_current = 1
            ORDER BY rs.stop_order
            """
        ).fetchall()
        return [
            {
                "id": row["station_id"],
                "code": row["code"],
                "name_en": row["name_en"],
                "name_hi": row["name_hi"],
                "order_on_corridor": row["order_on_corridor"],
            }
            for row in rows
        ]


def get_station_info(station: str) -> dict:
    """Full info for one operational station; raises otherwise."""
    resolved = _resolve_or_raise(station)
    if resolved.status != "operational":
        raise StationNotOperationalError(resolved.name_en, resolved.status)
    with _connect() as connection:
        version = _current_dataset_version(connection)
        station_facilities = [
            row["facility_name"]
            for row in connection.execute(
                """
                SELECT f.facility_name
                FROM facilities f
                JOIN facility_stations fs
                  ON fs.facility_id = f.facility_id
                WHERE f.is_current = 1 AND f.facility_kind = 'station'
                  AND fs.station_id = ?
                ORDER BY f.display_order, f.facility_id
                """,
                (resolved.id,),
            )
        ]
        train_features = [
            row["facility_name"]
            for row in connection.execute(
                """
                SELECT facility_name FROM facilities
                WHERE is_current = 1 AND facility_kind = 'train'
                ORDER BY display_order, facility_id
                """
            )
        ]
        signalling_row = connection.execute(
            """
            SELECT facility_name FROM facilities
            WHERE is_current = 1 AND facility_kind = 'system'
            ORDER BY display_order, facility_id
            LIMIT 1
            """
        ).fetchone()
        notes = _note_list(
            connection,
            version["dataset_version_id"],
            "passenger_facilities",
            "passenger_facilities",
        )
    return {
        "id": resolved.id,
        "code": resolved.code,
        "name_en": resolved.name_en,
        "name_hi": resolved.name_hi,
        "status": resolved.status,
        "interchange": resolved.interchange,
        "order_on_corridor": resolved.order_on_corridor,
        "connections": list(resolved.connections),
        "bus_connectivity": deepcopy(resolved.bus_connectivity),
        "corridor_facilities": {
            "station_facilities": station_facilities,
            "train_features": train_features,
            "signalling": (
                signalling_row["facility_name"] if signalling_row is not None else None
            ),
            "notes": notes,
        },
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
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT f.amount_inr
            FROM fares f
            JOIN fare_tables t ON t.fare_table_id = f.fare_table_id
            WHERE t.is_current = 1
              AND f.origin_station_id = ?
              AND f.destination_station_id = ?
            ORDER BY t.fare_table_id DESC
            LIMIT 1
            """,
            (origin_station.id, destination_station.id),
        ).fetchone()
    if row is None or row["amount_inr"] is None:
        raise MetroDataError(
            f"No fare found from {origin_station.name_en} to "
            f"{destination_station.name_en}"
        )
    return int(row["amount_inr"])


def _effective_offer_status(
    status: str,
    valid_from: str,
    valid_through: str,
    today: date,
) -> str:
    if today < date.fromisoformat(valid_from):
        return "not_yet_effective"
    if today > date.fromisoformat(valid_through):
        return "expired"
    return status


def _effective_ncmc_status(
    status: str,
    available_since: str,
    available_until: str | None,
    today: date,
) -> str:
    if today < date.fromisoformat(available_since):
        return "not_yet_available"
    if available_until is not None and today > date.fromisoformat(available_until):
        return "expired"
    return status


def get_ticketing_info() -> dict:
    """Verified promotional discounts and NCMC card information."""
    today = bhopal_now().astimezone(_TZ).date()
    with _connect() as connection:
        version = _current_dataset_version(connection)
        offer_row = connection.execute(
            """
            SELECT offer_id, status, valid_from, valid_through
            FROM promotional_offers
            WHERE is_current = 1
            ORDER BY offer_id DESC
            LIMIT 1
            """
        ).fetchone()
        if offer_row is None:
            raise MetroDataError("Metro database has no current promotional offer")
        discounts = [
            {
                "ticket_type": row["ticket_type"],
                "discount_percent": row["discount_percent"],
                **(
                    {"condition": row["condition_text"]}
                    if row["condition_text"] is not None
                    else {}
                ),
                **(
                    {"minimum_passengers": row["minimum_passengers"]}
                    if row["minimum_passengers"] is not None
                    else {}
                ),
            }
            for row in connection.execute(
                """
                SELECT ticket_type, discount_percent, condition_text,
                       minimum_passengers
                FROM ticket_discounts
                WHERE offer_id = ?
                ORDER BY display_order
                """,
                (offer_row["offer_id"],),
            )
        ]
        bonuses = [
            {
                "recharge_min_inr": row["recharge_min_inr"],
                "recharge_max_inr": row["recharge_max_inr"],
                "bonus_percent": row["bonus_percent"],
            }
            for row in connection.execute(
                """
                SELECT recharge_min_inr, recharge_max_inr, bonus_percent
                FROM ewallet_recharge_bonuses
                WHERE offer_id = ?
                ORDER BY display_order
                """,
                (offer_row["offer_id"],),
            )
        ]
        offer_notes = _note_list(
            connection,
            version["dataset_version_id"],
            "promotional_offer",
            "promotional_offer",
        )
        offer = {
            "status": _effective_offer_status(
                offer_row["status"],
                offer_row["valid_from"],
                offer_row["valid_through"],
                today,
            ),
            "valid_from": offer_row["valid_from"],
            "valid_through": offer_row["valid_through"],
            "ticket_discounts": discounts,
            "ewallet_recharge_bonuses": bonuses,
            "notes": offer_notes,
        }

        ncmc_row = connection.execute(
            """
            SELECT ncmc_rule_id, name, status, available_since,
                   available_until, card_type,
                   single_journey_discount_percent, discount_condition,
                   issuance_fee_inr, issuance_fee_refundable,
                   issuance_verification_note, network_note
            FROM ncmc_rules
            WHERE is_current = 1
            ORDER BY ncmc_rule_id DESC
            LIMIT 1
            """
        ).fetchone()
        if ncmc_row is None:
            raise MetroDataError("Metro database has no current NCMC rule")
        channels = [
            row["channel_name"]
            for row in connection.execute(
                """
                SELECT channel_name FROM ncmc_recharge_channels
                WHERE ncmc_rule_id = ?
                ORDER BY display_order
                """,
                (ncmc_row["ncmc_rule_id"],),
            )
        ]
        ncmc_notes = _note_list(
            connection,
            version["dataset_version_id"],
            "ncmc",
            "ncmc",
        )
        ncmc = {
            "name": ncmc_row["name"],
            "status": _effective_ncmc_status(
                ncmc_row["status"],
                ncmc_row["available_since"],
                ncmc_row["available_until"],
                today,
            ),
            "available_since": ncmc_row["available_since"],
            **(
                {"available_until": ncmc_row["available_until"]}
                if ncmc_row["available_until"] is not None
                else {}
            ),
            "card_type": ncmc_row["card_type"],
            "single_journey_discount_percent": ncmc_row[
                "single_journey_discount_percent"
            ],
            "discount_condition": ncmc_row["discount_condition"],
            "issuance_fee": {
                "amount_inr": ncmc_row["issuance_fee_inr"],
                "refundable": bool(ncmc_row["issuance_fee_refundable"]),
                "verification_note": ncmc_row["issuance_verification_note"],
            },
            "recharge_channels": channels,
            "network_note": ncmc_row["network_note"],
            "notes": ncmc_notes,
        }
    return deepcopy(
        {
            "currency": version["currency"],
            "promotional_offer": offer,
            "ncmc": ncmc,
        }
    )


def get_schedule() -> dict:
    """Structured summary of published timetables."""
    with _connect() as connection:
        version = _current_dataset_version(connection)
        notes = _note_list(
            connection,
            version["dataset_version_id"],
            "schedule",
            "schedule",
        )
        end_to_end: dict[str, int] = {}
        day_blocks: dict[str, dict] = {}
        timezone_name: str | None = None
        for day_type in DAY_TYPES:
            timetable = connection.execute(
                """
                SELECT timetable_id, timezone, effective_from, frequency_note
                FROM timetables
                WHERE is_current = 1 AND day_type = ?
                ORDER BY timetable_id DESC
                LIMIT 1
                """,
                (day_type,),
            ).fetchone()
            if timetable is None:
                raise MetroDataError(f"No current {day_type} timetable in database")
            timezone_name = timetable["timezone"]
            day_summary: dict = {
                "effective_from": timetable["effective_from"],
                "frequency_note": timetable["frequency_note"],
            }
            for direction in DIRECTIONS:
                entry = connection.execute(
                    """
                    SELECT timetable_direction_id, from_station_id,
                           to_station_id, first_departure, last_departure,
                           journey_minutes
                    FROM timetable_directions
                    WHERE timetable_id = ? AND direction_code = ?
                    """,
                    (timetable["timetable_id"], direction),
                ).fetchone()
                if entry is None:
                    raise MetroDataError(
                        f"Missing {direction} timetable for {day_type}"
                    )
                departures = [
                    row["departure_time"]
                    for row in connection.execute(
                        """
                        SELECT departure_time FROM departures
                        WHERE timetable_direction_id = ?
                        ORDER BY departure_order
                        """,
                        (entry["timetable_direction_id"],),
                    )
                ]
                end_to_end[direction] = entry["journey_minutes"]
                day_summary[direction] = {
                    "from": entry["from_station_id"],
                    "to": entry["to_station_id"],
                    "first_departure": entry["first_departure"],
                    "last_departure": entry["last_departure"],
                    "terminal_departures": departures,
                }
            day_blocks[day_type] = day_summary
        return {
            "timezone": timezone_name,
            "end_to_end_journey_minutes": end_to_end,
            "notes": notes,
            **day_blocks,
        }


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


def _parse_hhmm(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match:
        raise DatasetValidationError(f"Invalid time value: {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise DatasetValidationError(f"Time out of range: {value!r}")
    return hour, minute


def _parse_departures(values: list[str]) -> list[timedelta]:
    return [
        timedelta(hours=hour, minutes=minute)
        for hour, minute in (_parse_hhmm(value) for value in values)
    ]


def _format_clock(offset: timedelta) -> str:
    total_seconds = int(offset.total_seconds())
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _schedule_direction(
    connection: sqlite3.Connection,
    day_type: str,
    direction: str,
) -> sqlite3.Row:
    entry = connection.execute(
        """
        SELECT td.timetable_direction_id, td.from_station_id,
               td.to_station_id, td.first_departure, td.last_departure,
               td.journey_minutes
        FROM timetable_directions td
        JOIN timetables t ON t.timetable_id = td.timetable_id
        WHERE t.is_current = 1 AND t.day_type = ?
          AND td.direction_code = ?
        ORDER BY t.timetable_id DESC
        LIMIT 1
        """,
        (day_type, direction),
    ).fetchone()
    if entry is None:
        raise MetroDataError(f"No current {day_type}/{direction} timetable")
    return entry


def _departures_for(
    connection: sqlite3.Connection,
    timetable_direction_id: int,
) -> list[str]:
    return [
        row["departure_time"]
        for row in connection.execute(
            """
            SELECT departure_time FROM departures
            WHERE timetable_direction_id = ?
            ORDER BY departure_order
            """,
            (timetable_direction_id,),
        )
    ]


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

    with _connect() as connection:
        entry = _schedule_direction(connection, effective_day_type, direction_key)
        offset_row = connection.execute(
            """
            SELECT offset_minutes FROM timetable_station_offsets
            WHERE timetable_direction_id = ? AND station_id = ?
            """,
            (entry["timetable_direction_id"], resolved.id),
        ).fetchone()
        if offset_row is None:
            raise MetroDataError(
                f"No timetable offset for {resolved.name_en} "
                f"on {effective_day_type}/{direction_key}"
            )
        station_offset = timedelta(minutes=float(offset_row["offset_minutes"]))
        total_journey = timedelta(minutes=int(entry["journey_minutes"]))
        terminal_departures = _parse_departures(
            _departures_for(connection, entry["timetable_direction_id"])
        )
        next_day = current + timedelta(days=1)
        next_day_type = "sunday_holiday" if next_day.weekday() == 6 else "weekday"
        next_entry = _schedule_direction(connection, next_day_type, direction_key)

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
        next_first = next_entry["first_departure"]
        result.update(
            {
                "next_departure": None,
                "following_departure": None,
                "message": (
                    f"No more departures today from {resolved.name_en} "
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
                f"Next train from {resolved.name_en} towards {terminal_name} "
                f"({effective_day_type.replace('_', ' ')} service): departs "
                f"{_record(upcoming[0])['departs_at']}, arrives "
                f"{terminal_name} at "
                f"{_record(upcoming[0])['arrives_terminal_at']}."
            ),
        }
    )
    return result
