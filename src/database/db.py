"""
SQLite storage for FieldOps Intelligence.

The database at ``data/database/fieldops.db`` is the trusted store that the
analytics and the dashboard read from. Its schema enforces data integrity
itself, so a bad row cannot get in by accident:

* primary keys: one row per job, GPS point, device and log;
* foreign keys (``PRAGMA foreign_keys = ON`` on every connection): every
  job's device, every GPS point's job and every log's device must exist;
* NOT NULL and named CHECK constraints for value rules: canonical timestamps,
  end >= start, latitude/longitude ranges, battery 0-100, known statuses;
* STRICT tables, so text in a numeric column is an error, not silently stored.

Importing never overwrites. Rows go in with plain ``INSERT``; there is no
``INSERT OR REPLACE`` or ``UPSERT`` anywhere. By default an import also
refuses to touch a table that already has data. Any row SQLite rejects is
reported with its ID and a plain-language reason:

* strict (default): if any row is rejected, the whole import is rolled back
  and ``ImportValidationError`` carries the full list of rejected rows;
* ``skip_invalid=True``: valid rows are committed and the rejected rows are
  returned in the ``ImportResult`` (the CLI writes them to a CSV).

Command line, from the project root::

    python -m src.database.db init                    # create the database (keeps existing data)
    python -m src.database.db init --reset            # delete it and start again
    python -m src.database.db import --skip-invalid   # load data/raw/*.csv
    python -m src.database.db status                  # row counts
"""

from __future__ import annotations

import argparse
import math
import sqlite3
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Configuration and schema
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "database" / "fieldops.db"
DEFAULT_CSV_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_REJECTS_PATH = PROJECT_ROOT / "data" / "database" / "import_rejects.csv"

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

# Stored in PRAGMA user_version so a future schema change can be detected.
SCHEMA_VERSION = 1

# Notes on the schema:
# * `datetime(x) IS x` accepts only canonical 'YYYY-MM-DD HH:MM:SS' text.
#   Unparseable text gives NULL, and impossible dates such as Feb 30 are
#   normalised to a different string, so both fail the check.
# * end_time >= start_time can be compared as text because the format is fixed.
# * Foreign keys use RESTRICT: a parent cannot be deleted or renamed while
#   child rows point at it, so nothing disappears through a cascade.
# * operator_id and customer_id are plain attributes (there is no source data
#   for operator or customer tables). operator_id may be NULL: a job with an
#   unknown operator is still a real job, with real GPS data.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS devices (
    device_id          TEXT NOT NULL PRIMARY KEY,
    device_type        TEXT NOT NULL,
    assigned_operator  TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS jobs (
    job_id         TEXT NOT NULL PRIMARY KEY,
    operator_id    TEXT,
    customer_id    TEXT NOT NULL,
    device_id      TEXT NOT NULL
                   REFERENCES devices (device_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    start_time     TEXT NOT NULL
                   CONSTRAINT ck_jobs_start_time_format CHECK (datetime(start_time) IS start_time),
    end_time       TEXT NOT NULL
                   CONSTRAINT ck_jobs_end_time_format CHECK (datetime(end_time) IS end_time),
    status         TEXT NOT NULL
                   CONSTRAINT ck_jobs_status CHECK (status IN ('completed', 'partial', 'cancelled', 'failed')),
    area_hectares  REAL NOT NULL
                   CONSTRAINT ck_jobs_area_positive CHECK (area_hectares > 0),
    CONSTRAINT ck_jobs_time_order CHECK (end_time >= start_time)
) STRICT;

CREATE TABLE IF NOT EXISTS gps_records (
    gps_id     TEXT NOT NULL PRIMARY KEY,
    job_id     TEXT NOT NULL
               REFERENCES jobs (job_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    latitude   REAL NOT NULL
               CONSTRAINT ck_gps_latitude_range CHECK (latitude BETWEEN -90 AND 90),
    longitude  REAL NOT NULL
               CONSTRAINT ck_gps_longitude_range CHECK (longitude BETWEEN -180 AND 180),
    timestamp  TEXT NOT NULL
               CONSTRAINT ck_gps_timestamp_format CHECK (datetime(timestamp) IS timestamp)
) STRICT;

CREATE TABLE IF NOT EXISTS device_logs (
    log_id      TEXT NOT NULL PRIMARY KEY,
    device_id   TEXT NOT NULL
                REFERENCES devices (device_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    timestamp   TEXT NOT NULL
                CONSTRAINT ck_logs_timestamp_format CHECK (datetime(timestamp) IS timestamp),
    battery     INTEGER NOT NULL
                CONSTRAINT ck_logs_battery_range CHECK (battery BETWEEN 0 AND 100),
    status      TEXT NOT NULL
                CONSTRAINT ck_logs_status CHECK (status IN ('OK', 'WARNING', 'ERROR')),
    error_code  TEXT,
    -- A healthy log has no code; a WARNING or ERROR must say what went wrong.
    CONSTRAINT ck_logs_error_code CHECK ((status = 'OK') = (error_code IS NULL))
) STRICT;

-- Indexes on foreign keys and common filters (the dashboard joins and filters on these).
CREATE INDEX IF NOT EXISTS ix_jobs_device_id        ON jobs (device_id);
CREATE INDEX IF NOT EXISTS ix_jobs_operator_id      ON jobs (operator_id);
CREATE INDEX IF NOT EXISTS ix_jobs_start_time       ON jobs (start_time);
CREATE INDEX IF NOT EXISTS ix_gps_job_id_timestamp  ON gps_records (job_id, timestamp);
CREATE INDEX IF NOT EXISTS ix_logs_device_timestamp ON device_logs (device_id, timestamp);
CREATE INDEX IF NOT EXISTS ix_logs_status           ON device_logs (status);
"""

# Table -> {column: SQL type}, in CSV column order. Tables are listed parents
# first, which is also the import order. These names are the only identifiers
# ever put into SQL text; all values are bound as parameters.
TABLE_COLUMNS: dict[str, dict[str, str]] = {
    "devices": {"device_id": "TEXT", "device_type": "TEXT", "assigned_operator": "TEXT"},
    "jobs": {
        "job_id": "TEXT",
        "operator_id": "TEXT",
        "customer_id": "TEXT",
        "device_id": "TEXT",
        "start_time": "TEXT",
        "end_time": "TEXT",
        "status": "TEXT",
        "area_hectares": "REAL",
    },
    "gps_records": {"gps_id": "TEXT", "job_id": "TEXT", "latitude": "REAL", "longitude": "REAL", "timestamp": "TEXT"},
    "device_logs": {
        "log_id": "TEXT",
        "device_id": "TEXT",
        "timestamp": "TEXT",
        "battery": "INTEGER",
        "status": "TEXT",
        "error_code": "TEXT",
    },
}
IMPORT_ORDER = list(TABLE_COLUMNS)
PRIMARY_KEYS = {"devices": "device_id", "jobs": "job_id", "gps_records": "gps_id", "device_logs": "log_id"}
# Table -> (column, parent table, parent column). Each table has at most one foreign key.
FOREIGN_KEYS = {
    "jobs": ("device_id", "devices", "device_id"),
    "gps_records": ("job_id", "jobs", "job_id"),
    "device_logs": ("device_id", "devices", "device_id"),
}

# Plain-language explanations for the named CHECK constraints.
CHECK_EXPLANATIONS = {
    "ck_jobs_start_time_format": "start_time is not a valid 'YYYY-MM-DD HH:MM:SS' timestamp",
    "ck_jobs_end_time_format": "end_time is not a valid 'YYYY-MM-DD HH:MM:SS' timestamp",
    "ck_jobs_status": "status must be one of completed, partial, cancelled, failed",
    "ck_jobs_area_positive": "area_hectares must be greater than 0",
    "ck_jobs_time_order": "end_time is earlier than start_time",
    "ck_gps_latitude_range": "latitude must be between -90 and 90",
    "ck_gps_longitude_range": "longitude must be between -180 and 180",
    "ck_gps_timestamp_format": "timestamp is not a valid 'YYYY-MM-DD HH:MM:SS' timestamp",
    "ck_logs_timestamp_format": "timestamp is not a valid 'YYYY-MM-DD HH:MM:SS' timestamp",
    "ck_logs_battery_range": "battery must be between 0 and 100",
    "ck_logs_status": "status must be one of OK, WARNING, ERROR",
    "ck_logs_error_code": "error_code must be blank when status is OK, and filled in otherwise",
}

ImportMode = Literal["fail", "append"]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DatabaseError(Exception):
    """Base class for every error raised by this module."""


class SchemaError(DatabaseError):
    """The database file or an input dataset does not have the expected structure."""


class DataAlreadyExistsError(DatabaseError):
    """An import in ``mode="fail"`` was asked to load into a table that already has rows."""


class ImportValidationError(DatabaseError):
    """A strict import found invalid rows. Nothing was written.

    The full ``ImportResult``, including every rejected row and its reason,
    is in ``.result``.
    """

    def __init__(self, result: ImportResult):
        self.result = result
        per_table = ", ".join(f"{t.table} {t.rows_rejected}" for t in result.tables.values() if t.rows_rejected)
        super().__init__(
            f"Import cancelled: {result.total_rejected:,} row(s) violate database constraints ({per_table}). "
            "Nothing was written. Clean the data first, or import with skip_invalid=True "
            "(--skip-invalid) to load the valid rows and get a report of the rejected ones."
        )


# ---------------------------------------------------------------------------
# Import results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RejectedRow:
    """One input row the database refused, and why.

    ``row_index`` is the row's index label in the input DataFrame. For a CSV
    loaded by ``read_csv_datasets`` that is the 0-based data row, so the
    line in the file is ``row_index + 2``.
    """

    table: str
    row_index: int
    record_id: str | None
    reason: str


@dataclass
class TableImportResult:
    """Outcome of importing one table."""

    table: str
    rows_read: int
    rows_inserted: int = 0
    rejected: list[RejectedRow] = field(default_factory=list)

    @property
    def rows_rejected(self) -> int:
        return len(self.rejected)


@dataclass
class ImportResult:
    """Outcome of one import call (all tables).

    ``committed`` is False when a strict import was rolled back. In that
    case ``rows_inserted`` shows what would have been inserted.
    """

    tables: dict[str, TableImportResult]
    committed: bool = False

    @property
    def total_inserted(self) -> int:
        return sum(t.rows_inserted for t in self.tables.values())

    @property
    def total_rejected(self) -> int:
        return sum(t.rows_rejected for t in self.tables.values())

    def rejected_frame(self) -> pd.DataFrame:
        """All rejected rows as one table: table, row_index, record_id, reason."""
        rows = [vars(r) for t in self.tables.values() for r in t.rejected]
        return pd.DataFrame(rows, columns=["table", "row_index", "record_id", "reason"])

    def summary(self) -> str:
        """A short human-readable summary, one line per table."""
        state = "committed" if self.committed else "rolled back (nothing written)"
        lines = [f"Import {state}: {self.total_inserted:,} inserted, {self.total_rejected:,} rejected"]
        for t in self.tables.values():
            lines.append(f"  {t.table:<12} read {t.rows_read:>6,}  inserted {t.rows_inserted:>6,}  rejected {t.rows_rejected:>4,}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Connections and initialisation
# ---------------------------------------------------------------------------


def connect(db_path: str | Path = DEFAULT_DB_PATH, must_exist: bool = True) -> sqlite3.Connection:
    """Open a connection with foreign-key enforcement turned on.

    SQLite does not enforce foreign keys unless asked, and the setting
    applies per connection. That is why every connection must come from
    here. The connection is in autocommit mode (``isolation_level=None``);
    the functions in this module open and close their own transactions.

    Raises:
        DatabaseError: The file does not exist (when ``must_exist``), cannot
            be opened, or foreign keys cannot be enabled.
    """
    db_path = Path(db_path)
    if must_exist and not db_path.exists():
        raise DatabaseError(f"Database not found at {db_path}. Create it first: python -m src.database.db init")
    try:
        conn = sqlite3.connect(db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        enabled = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    except sqlite3.Error as exc:
        raise DatabaseError(f"Could not open database {db_path}: {exc}") from exc
    if enabled != 1:
        conn.close()
        raise DatabaseError("This SQLite build cannot enforce foreign keys; refusing to continue.")
    return conn


@contextmanager
def open_database(db_path: str | Path = DEFAULT_DB_PATH, must_exist: bool = True) -> Iterator[sqlite3.Connection]:
    """Context manager around ``connect`` that always closes the connection."""
    conn = connect(db_path, must_exist=must_exist)
    try:
        yield conn
    finally:
        conn.close()


def _verify_existing_schema(conn: sqlite3.Connection) -> None:
    """Check that any FieldOps tables already in the file have the expected columns."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise SchemaError(f"Database schema version is {version}; this code expects {SCHEMA_VERSION}.")
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table, columns in TABLE_COLUMNS.items():
        if table not in existing:
            continue
        # Table names come from the fixed TABLE_COLUMNS list, never from user input.
        actual = [r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        if actual != list(columns):
            raise SchemaError(
                f"Existing table '{table}' has columns {actual}, expected {list(columns)}. "
                "Rebuild it with initialise_database(overwrite=True) or: python -m src.database.db init --reset"
            )


def initialise_database(db_path: str | Path = DEFAULT_DB_PATH, overwrite: bool = False) -> Path:
    """Create the database file, tables and indexes.

    Safe to run again. Without ``overwrite``, tables that already exist are
    kept with their data (``CREATE ... IF NOT EXISTS``), after checking
    their columns match. With ``overwrite=True`` the file is deleted and
    rebuilt empty. That is the only way this module ever removes data, and
    it has to be asked for explicitly.

    Returns:
        The path of the database file.

    Raises:
        SchemaError: An existing database has a different structure.
        DatabaseError: The file cannot be deleted, created or written.
    """
    db_path = Path(db_path)
    if overwrite:
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            except OSError as exc:
                raise DatabaseError(f"Could not delete {db_path}{suffix} (is it open in another program?): {exc}") from exc
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DatabaseError(f"Could not create folder {db_path.parent}: {exc}") from exc

    with open_database(db_path, must_exist=False) as conn:
        try:
            _verify_existing_schema(conn)
            conn.executescript(SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")  # an integer constant, not user input
        except sqlite3.Error as exc:
            raise DatabaseError(f"Could not initialise database {db_path}: {exc}") from exc
    return db_path


def table_row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Number of rows in each FieldOps table."""
    return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in TABLE_COLUMNS}


# ---------------------------------------------------------------------------
# Importing
# ---------------------------------------------------------------------------


def _to_sql_value(value: Any, sql_type: str) -> Any:
    """Turn one input value into the Python value to bind for a column.

    Blank values become None (NULL). Numeric text becomes int or float.
    Anything that does not convert is passed through unchanged, so the
    STRICT table rejects it with a clear type error instead of it being
    guessed or dropped.
    """
    if isinstance(value, np.generic):
        value = value.item()
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, datetime):
        return value.strftime(TIMESTAMP_FORMAT)
    try:
        if sql_type == "INTEGER":
            number = float(value)
            return int(number) if number.is_integer() else value
        if sql_type == "REAL":
            number = float(value)
            return number if math.isfinite(number) else value
    except (TypeError, ValueError):
        return value
    return value if isinstance(value, str) else str(value)


def _check_columns(table: str, df: pd.DataFrame) -> None:
    """Require the DataFrame to have exactly the table's columns (any order)."""
    expected, actual = set(TABLE_COLUMNS[table]), set(df.columns)
    if expected != actual:
        missing, extra = sorted(expected - actual), sorted(actual - expected)
        raise SchemaError(f"{table}: column mismatch. Missing: {missing or 'none'}. Unexpected: {extra or 'none'}.")


def _reject_in_file_duplicates(table: str, df: pd.DataFrame) -> tuple[pd.Series, list[RejectedRow]]:
    """Deal with primary keys that are repeated within the input itself.

    * An identical copy of an earlier row is redundant. The first copy is
      kept and later copies are rejected as duplicates.
    * Copies with the same key but different values conflict. All of them
      are rejected, because there is no way to know which one is correct.

    Returns a boolean mask of rows to insert, plus the rejected rows.
    """
    pk = PRIMARY_KEYS[table]
    keys = df[pk].astype("string").str.strip()
    exact_copy = df.astype("string").duplicated(keep="first")
    distinct = ~exact_copy & keys.notna()
    conflicting_keys = set(keys[distinct & keys[distinct].duplicated(keep=False).reindex(df.index, fill_value=False)])
    conflicting = keys.isin(conflicting_keys) & ~exact_copy

    rejected = [
        RejectedRow(table, idx, keys[idx], f"identical duplicate of an earlier row with {pk} '{keys[idx]}'")
        for idx in df.index[exact_copy]
    ] + [
        RejectedRow(table, idx, keys[idx], f"{pk} '{keys[idx]}' appears more than once with different values; "
                    "no copy imported because the correct one is unknown")
        for idx in df.index[conflicting]
    ]
    return ~(exact_copy | conflicting), rejected


def _explain(table: str, error: sqlite3.Error, row: dict[str, Any], rejected_keys: dict[str, set]) -> str:
    """Turn an SQLite constraint error into a plain-language reason."""
    message = str(error)
    if message.startswith("UNIQUE constraint failed"):
        pk = PRIMARY_KEYS[table]
        return f"{pk} '{row[pk]}' already exists in the database (existing rows are never overwritten)"
    if message.startswith("FOREIGN KEY constraint failed"):
        column, parent, parent_col = FOREIGN_KEYS[table]
        key = row[column]
        note = f" (that {parent} row was rejected in this import)" if key in rejected_keys.get(parent, set()) else ""
        return f"{column} '{key}' does not exist in {parent}.{parent_col}{note}"
    if message.startswith("NOT NULL constraint failed"):
        column = message.rsplit(".", 1)[-1]
        return f"{column} is blank but is required"
    if message.startswith("CHECK constraint failed"):
        name = message.split(":", 1)[-1].strip()
        return CHECK_EXPLANATIONS.get(name, message)
    if message.startswith("cannot store"):  # STRICT type error, e.g. text in a REAL column
        column = message.rsplit(".", 1)[-1]
        return f"{column} has a value of the wrong type: {message}"
    return message


def _insert_table(
    conn: sqlite3.Connection, table: str, df: pd.DataFrame, rejected_keys: dict[str, set]
) -> TableImportResult:
    """Insert one table's rows one at a time, collecting rejections.

    Inserting row by row means one bad row only fails its own statement
    (SQLite's default ABORT), not the whole batch. So every problem is
    found in a single pass. The caller holds the transaction.
    """
    columns = TABLE_COLUMNS[table]
    pk = PRIMARY_KEYS[table]
    result = TableImportResult(table=table, rows_read=len(df))

    keep, result.rejected = _reject_in_file_duplicates(table, df)

    # Identifiers come from the fixed TABLE_COLUMNS list; every value is a bound parameter.
    column_sql = ", ".join(f'"{c}"' for c in columns)
    placeholders = ", ".join("?" for _ in columns)
    sql = f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders})'

    subset = df.loc[keep, list(columns)]
    for idx, raw in zip(subset.index, subset.itertuples(index=False, name=None)):
        row = {c: _to_sql_value(v, t) for (c, t), v in zip(columns.items(), raw)}
        try:
            conn.execute(sql, tuple(row.values()))
            result.rows_inserted += 1
        except sqlite3.IntegrityError as exc:
            result.rejected.append(RejectedRow(table, idx, row[pk], _explain(table, exc, row, rejected_keys)))

    result.rejected.sort(key=lambda r: r.row_index)
    rejected_keys[table] = {r.record_id for r in result.rejected if r.record_id is not None}
    return result


def import_datasets(
    conn: sqlite3.Connection,
    datasets: Mapping[str, pd.DataFrame],
    mode: ImportMode = "fail",
    skip_invalid: bool = False,
) -> ImportResult:
    """Import DataFrames into their tables in one transaction.

    Args:
        conn: A connection from ``connect`` / ``open_database``.
        datasets: DataFrames keyed by table name. Any subset of tables is
            allowed; they are loaded parents first. The columns must match
            the table exactly.
        mode: ``"fail"`` (default) refuses to import into a table that
            already has rows. ``"append"`` adds rows; a key that already
            exists is rejected, never updated.
        skip_invalid: If False (default), any rejected row rolls back the
            whole import. If True, valid rows are committed and rejected rows
            are reported in the result.

    Returns:
        An ``ImportResult`` with per-table counts and every rejected row.

    Raises:
        SchemaError: Unknown table name or wrong columns.
        DataAlreadyExistsError: ``mode="fail"`` and a target table has rows.
        ImportValidationError: Strict import and some rows were rejected.
        DatabaseError: Any other SQLite failure (the transaction is rolled back).
    """
    if mode not in ("fail", "append"):
        raise ValueError(f"mode must be 'fail' or 'append', not {mode!r}")
    unknown = set(datasets) - set(TABLE_COLUMNS)
    if unknown:
        raise SchemaError(f"Unknown table(s) {sorted(unknown)}; expected some of {IMPORT_ORDER}")
    tables = [t for t in IMPORT_ORDER if t in datasets]
    for table in tables:
        _check_columns(table, datasets[table])

    try:
        if mode == "fail":
            counts = table_row_counts(conn)
            occupied = {t: counts[t] for t in tables if counts[t]}
            if occupied:
                raise DataAlreadyExistsError(
                    f"Tables already contain data {occupied}; refusing to import in mode='fail'. "
                    "Use mode='append' (--append) to add new rows, or reset the database to start over."
                )

        result = ImportResult(tables={})
        rejected_keys: dict[str, set] = {}
        conn.execute("BEGIN IMMEDIATE")  # take the write lock now; nothing is visible until COMMIT
        try:
            for table in tables:
                result.tables[table] = _insert_table(conn, table, datasets[table], rejected_keys)
            if result.total_rejected and not skip_invalid:
                conn.execute("ROLLBACK")
                raise ImportValidationError(result)
            conn.execute("COMMIT")
            result.committed = True
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise DatabaseError(f"Import failed and was rolled back: {exc}") from exc
    return result


def read_csv_datasets(csv_dir: str | Path = DEFAULT_CSV_DIR) -> dict[str, pd.DataFrame]:
    """Read ``<table>.csv`` for each table, with every column as text.

    Only empty cells count as missing. Text such as 'N/A' is kept as it is,
    so the database rejects it rather than pandas turning it into a blank.
    """
    csv_dir = Path(csv_dir)
    datasets = {}
    for table in IMPORT_ORDER:
        path = csv_dir / f"{table}.csv"
        if not path.exists():
            raise DatabaseError(
                f"Missing input file {path}. Generate the data first: python -m src.data_generation.generate_data"
            )
        try:
            datasets[table] = pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
        except (OSError, pd.errors.ParserError, UnicodeDecodeError) as exc:
            raise DatabaseError(f"Could not read {path}: {exc}") from exc
    return datasets


def import_csv_files(
    db_path: str | Path = DEFAULT_DB_PATH,
    csv_dir: str | Path = DEFAULT_CSV_DIR,
    mode: ImportMode = "fail",
    skip_invalid: bool = False,
) -> ImportResult:
    """Initialise the database if needed, then import every CSV in ``csv_dir``.

    See ``import_datasets`` for ``mode`` and ``skip_invalid``.
    """
    datasets = read_csv_datasets(csv_dir)
    initialise_database(db_path)
    with open_database(db_path) as conn:
        return import_datasets(conn, datasets, mode=mode, skip_invalid=skip_invalid)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _write_rejects(result: ImportResult, path: Path) -> None:
    """Save rejected rows to CSV (only if there are any) and say where."""
    if result.total_rejected:
        path.parent.mkdir(parents=True, exist_ok=True)
        result.rejected_frame().to_csv(path, index=False)
        print(f"Rejected rows written to {path}")


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point. Returns the process exit code."""
    parser = argparse.ArgumentParser(description="Manage the FieldOps SQLite database.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="database file (default data/database/fieldops.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create tables (existing data is kept)")
    p_init.add_argument("--reset", action="store_true", help="DELETE the existing database and start empty")

    p_import = sub.add_parser("import", help="import CSV files")
    p_import.add_argument("--csv-dir", type=Path, default=DEFAULT_CSV_DIR, help="folder with the CSVs (default data/raw)")
    p_import.add_argument("--append", action="store_true", help="add to tables that already have data")
    p_import.add_argument("--skip-invalid", action="store_true", help="commit valid rows, report rejected ones")
    p_import.add_argument("--rejects-file", type=Path, default=DEFAULT_REJECTS_PATH, help="where to save rejected rows")

    sub.add_parser("status", help="show row counts")
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            if args.reset and args.db.exists():
                with open_database(args.db) as conn:
                    try:
                        print(f"Deleting existing database with {table_row_counts(conn)} rows")
                    except sqlite3.Error:
                        print("Deleting existing database")
            initialise_database(args.db, overwrite=args.reset)
            print(f"Database ready at {args.db}")
        elif args.command == "import":
            try:
                result = import_csv_files(
                    args.db, args.csv_dir, mode="append" if args.append else "fail", skip_invalid=args.skip_invalid
                )
            except ImportValidationError as exc:
                print(exc.result.summary())
                _write_rejects(exc.result, args.rejects_file)
                raise
            print(result.summary())
            _write_rejects(result, args.rejects_file)
        elif args.command == "status":
            with open_database(args.db) as conn:
                for table, n in table_row_counts(conn).items():
                    print(f"  {table:<12} {n:>7,} rows")
    except DatabaseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
