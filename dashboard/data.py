"""
Data access for the dashboard, with caching.

Every function here calls an existing project module (analytics queries,
validation checks, the database module) and caches the result. Nothing is
calculated here.

The cache key includes the database file's modification time, so a rebuilt
database is picked up automatically.

Paths can be overridden with environment variables (used by the tests):
    FIELDOPS_DB_PATH   SQLite database (default data/database/fieldops.db)
    FIELDOPS_RAW_DIR   folder with the raw CSVs (default data/raw)
    FIELDOPS_PROCESSED_DIR  cleaning output folder (default data/processed)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from src.analytics import queries
from src.database import db
from src.processing import clean_data as cd
from src.validation import quality_checks as qc


def db_path() -> Path:
    return Path(os.environ.get("FIELDOPS_DB_PATH", db.DEFAULT_DB_PATH))


def raw_dir() -> Path:
    return Path(os.environ.get("FIELDOPS_RAW_DIR", qc.DEFAULT_RAW_DIR))


def processed_dir() -> Path:
    return Path(os.environ.get("FIELDOPS_PROCESSED_DIR", cd.DEFAULT_OUTPUT_DIR))


def _version(*paths: Path) -> tuple[int, ...]:
    """Modification times, used as part of the cache key (0 for a missing file)."""
    return tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in paths)


def database_exists() -> bool:
    return db_path().exists()


@st.cache_data(show_spinner=False)
def _run_query(name: str, path: str, version: tuple[int, ...], args: tuple[Any, ...]) -> Any:
    with db.open_database(path) as conn:
        return getattr(queries, name)(conn, *args)


def query(name: str, *args: Any) -> Any:
    """Call ``queries.<name>(conn, *args)`` against the dashboard database, cached."""
    path = db_path()
    return _run_query(name, str(path), _version(path), args)


@st.cache_data(show_spinner=False)
def _gps_anomalies(path: str, version: tuple[int, ...], filters: queries.Filters) -> pd.DataFrame:
    with db.open_database(path) as conn:
        points = queries.gps_records(conn, filters)
    return qc.check_gps_coordinates(points).issues


def gps_anomalies(filters: queries.Filters) -> pd.DataFrame:
    """GPS points in the database that fail the validation engine's coordinate check."""
    path = db_path()
    return _gps_anomalies(str(path), _version(path), filters)


@st.cache_data(show_spinner=False)
def _validation(folder: str, version: tuple[int, ...]) -> dict[str, Any] | None:
    try:
        report = qc.run_all_checks(qc.load_raw_data(Path(folder)))
    except FileNotFoundError:
        return None
    return {"summary": report.summary(), "issues": report.issues(), "totals": report.totals()}


def validation_report() -> dict[str, Any] | None:
    """Validation engine results for the raw CSVs, or None if the CSVs are missing.

    Returns a dict with ``summary``, ``issues`` and ``totals`` (see ``ValidationReport``).
    """
    folder = raw_dir()
    files = [folder / f"{name}.csv" for name in qc.PRIMARY_KEYS]
    return _validation(str(folder), _version(*files))


@st.cache_data(show_spinner=False)
def _cleaning_log(changes: str, excluded: str, version: tuple[int, ...]) -> dict[str, pd.DataFrame] | None:
    if not (Path(changes).exists() and Path(excluded).exists()):
        return None
    read = lambda path: pd.read_csv(path, dtype=str, keep_default_na=False)  # noqa: E731
    return {"changes": read(changes), "excluded": read(excluded)}


def cleaning_log() -> dict[str, pd.DataFrame] | None:
    """What the cleaning step changed and excluded (written by ``clean_data.py``).

    Returns ``{"changes": ..., "excluded": ...}``, or None if cleaning has not been run.
    """
    folder = processed_dir()
    changes, excluded = folder / "cleaning_changes.csv", folder / "cleaning_excluded.csv"
    return _cleaning_log(str(changes), str(excluded), _version(changes, excluded))
