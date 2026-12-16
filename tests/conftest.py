"""
Shared pytest fixtures for the FieldOps Intelligence test suite.

Every fixture builds fresh, small, in-memory data (or a database in pytest's
temporary folder), so tests never depend on each other and never touch the
real files in data/raw or data/database.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from src.database import db

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_DIRS = [PROJECT_ROOT / "data" / name for name in ("raw", "processed", "database")]


# ---------------------------------------------------------------------------
# Guard: production data must be identical before and after the test run
# ---------------------------------------------------------------------------


def _fingerprint(dirs: list[Path]) -> dict[str, str]:
    """SHA-256 of every file in the given folders (missing folders are skipped)."""
    hashes = {}
    for folder in dirs:
        if folder.exists():
            for path in sorted(p for p in folder.rglob("*") if p.is_file()):
                hashes[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


@pytest.fixture(scope="session", autouse=True)
def production_data_is_untouched():
    """Fail the run if any test created, changed or deleted a production data file."""
    before = _fingerprint(PRODUCTION_DIRS)
    yield
    after = _fingerprint(PRODUCTION_DIRS)
    assert after == before, "A test modified files in data/raw, data/processed or data/database"


# ---------------------------------------------------------------------------
# Small valid datasets (all values as text, the way load_raw_data reads CSVs)
# ---------------------------------------------------------------------------


@pytest.fixture
def devices_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "device_id": ["DEV-001", "DEV-002"],
            "device_type": ["Sprayer drone", "Handheld GPS"],
            "assigned_operator": ["OP-001", "OP-002"],
        }
    )


@pytest.fixture
def jobs_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "job_id": ["JOB-00001", "JOB-00002", "JOB-00003"],
            "operator_id": ["OP-001", "OP-002", "OP-001"],
            "customer_id": ["CUST-0001", "CUST-0002", "CUST-0003"],
            "device_id": ["DEV-001", "DEV-002", "DEV-001"],
            "start_time": ["2025-03-01 08:00:00", "2025-03-02 09:00:00", "2025-03-03 10:00:00"],
            "end_time": ["2025-03-01 09:30:00", "2025-03-02 11:00:00", "2025-03-03 10:45:00"],
            "status": ["completed", "completed", "partial"],
            "area_hectares": ["12.5", "8.0", "3.25"],
        }
    )


@pytest.fixture
def gps_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "gps_id": ["GPS-000001", "GPS-000002", "GPS-000003", "GPS-000004"],
            "job_id": ["JOB-00001", "JOB-00001", "JOB-00002", "JOB-00003"],
            "latitude": ["-36.8485", "-36.8490", "-43.5321", "-41.2865"],
            "longitude": ["174.7633", "174.7640", "172.6362", "174.7762"],
            "timestamp": ["2025-03-01 08:05:00", "2025-03-01 08:10:00", "2025-03-02 09:15:00", "2025-03-03 10:20:00"],
        }
    )


@pytest.fixture
def logs_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "log_id": ["LOG-00001", "LOG-00002", "LOG-00003"],
            "device_id": ["DEV-001", "DEV-002", "DEV-001"],
            "timestamp": ["2025-03-01 07:00:00", "2025-03-02 07:00:00", "2025-03-03 07:00:00"],
            "battery": ["85", "15", "60"],
            "status": ["OK", "WARNING", "ERROR"],
            "error_code": [None, "W201", "E101"],
        }
    )


@pytest.fixture
def datasets(devices_df, jobs_df, gps_df, logs_df) -> dict[str, pd.DataFrame]:
    """All four valid datasets, keyed the way the application expects."""
    return {"devices": devices_df, "jobs": jobs_df, "gps_records": gps_df, "device_logs": logs_df}


# ---------------------------------------------------------------------------
# Temporary SQLite database
# ---------------------------------------------------------------------------


@pytest.fixture
def temp_db(tmp_path) -> sqlite3.Connection:
    """An empty FieldOps database in pytest's temp folder, never the real one."""
    path = db.initialise_database(tmp_path / "test_fieldops.db")
    conn = db.connect(path)
    yield conn
    conn.close()
