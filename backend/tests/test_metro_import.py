"""Migration, safe startup, history, backup and validation tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = BACKEND_ROOT / "data" / "bhopal_metro.json"


def _base_data() -> dict:
    return json.loads(SOURCE_PATH.read_text(encoding="utf-8"))


def _write_source(path: Path, data: dict) -> Path:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def _rows(database_path: Path, query: str, parameters: tuple = ()) -> list:
    connection = sqlite3.connect(str(database_path))
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute(query, parameters).fetchall()
    finally:
        connection.close()


def _scalar(database_path: Path, query: str, parameters: tuple = ()) -> int:
    return int(_rows(database_path, query, parameters)[0][0])


def _integrity_ok(database_path: Path) -> bool:
    connection = sqlite3.connect(str(database_path))
    try:
        result = connection.execute("PRAGMA integrity_check").fetchall()
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        return [tuple(row) for row in result] == [("ok",)] and not foreign_keys
    finally:
        connection.close()


def _run(
    importer,
    source: Path,
    database: Path,
    backup_dir: Path,
    *extra: str,
) -> int:
    return importer.main(
        [
            "--source",
            str(source),
            "--database",
            str(database),
            "--backup-dir",
            str(backup_dir),
            *extra,
        ]
    )


def _change_station_and_offer(data: dict) -> None:
    data["stations"][0]["aliases"].append("subhash nagar new alias")
    offer = data["ticketing"]["promotional_offer"]
    offer["status"] = "valid_through_2027-01-15"
    offer["valid_through"] = "2027-01-15"


def test_fresh_import_counts_relationships_and_repeat_noop(
    tmp_path,
    metro_importer,
    capsys,
):
    database = tmp_path / "bhopal_metro.db"
    backup_dir = tmp_path / "backups"
    assert _run(metro_importer, SOURCE_PATH, database, backup_dir) == 0
    assert database.exists()
    assert _integrity_ok(database)
    assert not backup_dir.exists() or not list(backup_dir.iterdir())
    output = capsys.readouterr().out
    assert "dataset_version_id: 1" in output
    assert "backup: none" in output

    assert _scalar(database, "SELECT COUNT(*) FROM dataset_versions") == 1
    assert _scalar(database, "SELECT COUNT(*) FROM stations WHERE is_current=1") == 11
    assert _scalar(database, "SELECT COUNT(*) FROM route_stops") == 19
    assert _scalar(database, "SELECT COUNT(*) FROM fares") == 64
    assert _scalar(database, "SELECT COUNT(*) FROM departures") == 94
    assert (
        _scalar(
            database,
            """
        SELECT COUNT(*) FROM facilities
        WHERE is_current = 1 AND facility_kind = 'station'
        """,
        )
        == 6
    )
    assert (
        _scalar(
            database,
            """
        SELECT COUNT(*) FROM facilities
        WHERE is_current = 1 AND facility_kind = 'train'
        """,
        )
        == 2
    )
    assert (
        _scalar(
            database,
            """
        SELECT COUNT(*) FROM facilities
        WHERE is_current = 1 AND facility_kind = 'system'
        """,
        )
        == 1
    )
    assert _scalar(database, "SELECT COUNT(*) FROM facility_stations") == 48
    assert (
        _scalar(
            database,
            """
        SELECT COUNT(*) FROM facility_stations fs
        JOIN facilities f ON f.facility_id = fs.facility_id
        WHERE f.facility_kind IN ('train', 'system')
        """,
        )
        == 0
    )
    assert (
        _scalar(
            database,
            """
        SELECT COUNT(*) FROM facilities f
        WHERE f.is_current = 1 AND f.facility_kind = 'station'
          AND NOT EXISTS (
              SELECT 1 FROM facility_stations fs
              JOIN stations s ON s.station_id = fs.station_id
              WHERE fs.facility_id = f.facility_id
                AND s.is_current = 1 AND s.status = 'operational'
          )
        """,
        )
        == 0
    )
    offer = _rows(
        database,
        """
        SELECT valid_from, valid_through FROM promotional_offers
        WHERE is_current = 1
        """,
    )[0]
    assert (offer["valid_from"], offer["valid_through"]) == (
        "2026-11-16",
        "2026-12-31",
    )

    assert _run(metro_importer, SOURCE_PATH, database, backup_dir) == 0
    assert "no changes made" in capsys.readouterr().out
    assert _scalar(database, "SELECT COUNT(*) FROM dataset_versions") == 1
    assert not backup_dir.exists() or not list(backup_dir.iterdir())


def test_facility_station_foreign_key_is_enforced(tmp_path, metro_importer):
    database = tmp_path / "bhopal_metro.db"
    assert _run(metro_importer, SOURCE_PATH, database, tmp_path / "backups") == 0
    facility_id = _rows(
        database,
        """
        SELECT facility_id FROM facilities
        WHERE is_current = 1 AND facility_kind = 'station'
        ORDER BY facility_id LIMIT 1
        """,
    )[0]["facility_id"]
    connection = sqlite3.connect(str(database))
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO facility_stations(facility_id, station_id)
                VALUES (?, ?)
                """,
                (facility_id, "no_such_station"),
            )
    finally:
        connection.close()


def test_startup_bootstraps_only_when_missing_and_never_updates(
    tmp_path,
    metro_importer,
    capsys,
):
    database = tmp_path / "bhopal_metro.db"
    backup_dir = tmp_path / "backups"
    assert _run(metro_importer, SOURCE_PATH, database, backup_dir, "--startup") == 0
    assert database.exists()
    assert not backup_dir.exists() or not list(backup_dir.iterdir())
    capsys.readouterr()

    assert _run(metro_importer, SOURCE_PATH, database, backup_dir, "--startup") == 0
    assert "no changes made" in capsys.readouterr().out
    assert not backup_dir.exists() or not list(backup_dir.iterdir())

    changed = _base_data()
    _change_station_and_offer(changed)
    changed_source = _write_source(tmp_path / "changed.json", changed)
    before_bytes = database.read_bytes()
    assert _run(metro_importer, changed_source, database, backup_dir, "--startup") == 1
    error_text = capsys.readouterr().err
    assert "out of date" in error_text
    assert "import_bhopal_metro.py" in error_text
    assert database.read_bytes() == before_bytes
    assert _scalar(database, "SELECT COUNT(*) FROM dataset_versions") == 1
    assert not backup_dir.exists() or not list(backup_dir.iterdir())


def test_explicit_update_creates_backup_history_and_preserves_old_versions(
    tmp_path,
    metro_importer,
):
    database = tmp_path / "bhopal_metro.db"
    backup_dir = tmp_path / "backups"
    assert _run(metro_importer, SOURCE_PATH, database, backup_dir) == 0

    changed = _base_data()
    _change_station_and_offer(changed)
    changed_source = _write_source(tmp_path / "changed.json", changed)
    assert _run(metro_importer, changed_source, database, backup_dir) == 0
    assert _integrity_ok(database)

    backups = sorted(backup_dir.glob("bhopal_metro_*.db"))
    assert len(backups) == 1
    assert _integrity_ok(backups[0])
    assert _scalar(backups[0], "SELECT COUNT(*) FROM dataset_versions") == 1
    assert (
        _rows(
            backups[0],
            "SELECT source_sha256 FROM dataset_versions WHERE is_current = 1",
        )[0][0]
        != _rows(
            database,
            "SELECT source_sha256 FROM dataset_versions WHERE is_current = 1",
        )[0][0]
    )

    assert _scalar(database, "SELECT COUNT(*) FROM dataset_versions") == 2
    assert (
        _scalar(
            database,
            "SELECT COUNT(*) FROM dataset_versions WHERE is_current = 1",
        )
        == 1
    )
    offers = _rows(
        database,
        """
        SELECT status, valid_through, is_current
        FROM promotional_offers ORDER BY offer_id
        """,
    )
    assert [(row["valid_through"], row["is_current"]) for row in offers] == [
        ("2026-12-31", 0),
        ("2027-01-15", 1),
    ]
    assert _scalar(database, "SELECT COUNT(*) FROM ticket_discounts") == 6
    assert _scalar(database, "SELECT COUNT(*) FROM fare_tables") == 2
    assert _scalar(database, "SELECT COUNT(*) FROM fares") == 128
    assert _scalar(database, "SELECT COUNT(*) FROM timetables") == 4
    assert _scalar(database, "SELECT COUNT(*) FROM departures") == 188
    assert _scalar(database, "SELECT COUNT(*) FROM sources") == 12

    history = _rows(
        database,
        """
        SELECT entity_type, entity_key, operation, old_values_json,
               new_values_json, dataset_version_id
        FROM record_history
        """,
    )
    station_history = [row for row in history if row["entity_key"] == "subhash_nagar"]
    assert len(station_history) == 1
    assert station_history[0]["entity_type"] == "station"
    assert station_history[0]["operation"] == "UPDATE"
    assert station_history[0]["dataset_version_id"] == 2
    assert "subhash nagar new alias" in station_history[0]["new_values_json"]
    assert "subhash nagar new alias" not in station_history[0]["old_values_json"]

    current_aliases = [
        row["alias_text"]
        for row in _rows(
            database,
            """
            SELECT alias_text FROM station_aliases
            WHERE station_id = 'subhash_nagar' ORDER BY alias_order
            """,
        )
    ]
    assert "subhash nagar new alias" in current_aliases

    restored = tmp_path / "restored-from-backup.db"
    source_connection = sqlite3.connect(str(backups[0]))
    destination_connection = sqlite3.connect(str(restored))
    try:
        source_connection.backup(destination_connection)
    finally:
        source_connection.close()
        destination_connection.close()
    assert _integrity_ok(restored)
    assert _scalar(restored, "SELECT COUNT(*) FROM dataset_versions") == 1
    assert (
        _rows(
            restored,
            "SELECT valid_through FROM promotional_offers WHERE is_current = 1",
        )[0][0]
        == "2026-12-31"
    )

    assert _run(metro_importer, changed_source, database, backup_dir, "--startup") == 0
    assert len(list(backup_dir.glob("bhopal_metro_*.db"))) == 1
    assert _scalar(database, "SELECT COUNT(*) FROM dataset_versions") == 2


def _invalid_alias_collision(data: dict) -> None:
    data["stations"][0]["aliases"].append("AIIMS Bhopal")


def _invalid_missing_valid_from(data: dict) -> None:
    del data["ticketing"]["promotional_offer"]["valid_from"]


def _invalid_offer_dates(data: dict) -> None:
    data["ticketing"]["promotional_offer"]["valid_from"] = "2027-01-01"


def _invalid_asymmetric_fare(data: dict) -> None:
    data["fares"]["matrix"]["subhash_nagar"]["aiims"] = 999


def _invalid_departure_order(data: dict) -> None:
    departures = data["schedule"]["weekday"]["towards_aiims"]["terminal_departures"]
    departures[1], departures[2] = departures[2], departures[1]


@pytest.mark.parametrize(
    ("mutator", "error_fragment"),
    [
        (_invalid_alias_collision, "Normalized alias collision"),
        (_invalid_missing_valid_from, "valid_from"),
        (_invalid_offer_dates, "valid_from"),
        (_invalid_asymmetric_fare, "Asymmetric fare"),
        (_invalid_departure_order, "strictly increasing"),
    ],
)
def test_invalid_source_is_rejected_without_creating_database(
    tmp_path,
    metro_importer,
    capsys,
    mutator,
    error_fragment,
):
    data = _base_data()
    mutator(data)
    source = _write_source(tmp_path / "invalid.json", data)
    database = tmp_path / "bhopal_metro.db"
    assert _run(metro_importer, source, database, tmp_path / "backups") == 1
    assert error_fragment in capsys.readouterr().err
    assert not database.exists()


def test_failed_import_rolls_back_transaction(
    tmp_path,
    metro_importer,
    monkeypatch,
):
    database = tmp_path / "bhopal_metro.db"
    backup_dir = tmp_path / "backups"
    assert _run(metro_importer, SOURCE_PATH, database, backup_dir) == 0

    def _fail_validation(*args, **kwargs):
        raise metro_importer.ImportValidationError("injected failure")

    monkeypatch.setattr(metro_importer, "_validate_database", _fail_validation)
    changed = _base_data()
    _change_station_and_offer(changed)
    with pytest.raises(metro_importer.ImportValidationError):
        metro_importer._run_import(
            source_path=SOURCE_PATH,
            data=changed,
            source_sha256="f" * 64,
            database_path=database,
            backup_dir=backup_dir,
            allow_backup=True,
        )
    assert _integrity_ok(database)
    assert _scalar(database, "SELECT COUNT(*) FROM dataset_versions") == 1
    assert _scalar(database, "SELECT COUNT(*) FROM promotional_offers") == 1
    assert _scalar(database, "SELECT COUNT(*) FROM record_history") == 0
    assert len(list(backup_dir.glob("bhopal_metro_*.db"))) == 1


def test_dry_run_does_not_create_database(tmp_path, metro_importer, capsys):
    database = tmp_path / "bhopal_metro.db"
    backup_dir = tmp_path / "backups"
    assert (
        _run(
            metro_importer,
            SOURCE_PATH,
            database,
            backup_dir,
            "--dry-run",
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "Validated" in output
    assert not database.exists()
    assert not backup_dir.exists()


def test_database_path_guard_refuses_voice_agent_db(
    tmp_path,
    metro_importer,
    capsys,
):
    voice_db = tmp_path / "voice_agent.db"
    voice_db.write_bytes(b"do-not-touch")
    before = voice_db.read_bytes()
    assert _run(metro_importer, SOURCE_PATH, voice_db, tmp_path / "backups") == 1
    assert "voice_agent.db" in capsys.readouterr().err
    assert voice_db.read_bytes() == before
    assert not (tmp_path / "backups").exists()


def test_runtime_requires_sqlite_37_for_strict_tables(
    tmp_path,
    metro_importer,
    monkeypatch,
):
    monkeypatch.setattr(metro_importer.sqlite3, "sqlite_version_info", (3, 36, 0))
    monkeypatch.setattr(metro_importer.sqlite3, "sqlite_version", "3.36.0")
    with pytest.raises(metro_importer.DatabaseCompatibilityError) as error:
        metro_importer._check_runtime()
    message = str(error.value)
    assert "3.37.0" in message
    assert "3.36.0" in message
    assert "Refusing to fall back" in message
    assert not any(tmp_path.iterdir())
