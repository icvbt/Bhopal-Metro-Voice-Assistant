"""Shared fixtures for Bhopal Metro database and migration tests."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
IMPORTER_PATH = BACKEND_ROOT / "scripts" / "import_bhopal_metro.py"


@pytest.fixture(scope="session")
def metro_importer():
    module_name = "bhopal_metro_importer_for_tests"
    spec = importlib.util.spec_from_file_location(module_name, IMPORTER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(module_name, None)


@pytest.fixture(scope="module")
def imported_metro_database(tmp_path_factory, metro_importer):
    root = tmp_path_factory.mktemp("metro_database")
    database_path = root / "bhopal_metro.db"
    backup_dir = root / "backups"
    result = metro_importer.main(
        [
            "--database",
            str(database_path),
            "--backup-dir",
            str(backup_dir),
        ]
    )
    assert result == 0
    return database_path
