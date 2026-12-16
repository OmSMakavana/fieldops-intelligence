"""
FieldOps Intelligence - analytics SQL queries.

Two layers live here:

* Five named SQL constants (the original Part 8 queries). They answer one
  business question each over the whole database.
* Query functions used by the dashboard. They answer the same kinds of
  question, but they also accept a ``Filters`` object (date range, operators,
  devices) and return pandas DataFrames.

The dashboard only displays what these functions return. All calculations
live here, so every number can be tested in tests/test_analytics.py.

Every value is passed to SQLite as a bound parameter, never pasted into the
SQL text.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

import pandas as pd

# ---------------------------------------------------------------------------
# 1. Total Completed Jobs
#    How many jobs have been completed overall.
# ---------------------------------------------------------------------------
TOTAL_COMPLETED_JOBS = """
SELECT COUNT(*) AS completed_jobs
FROM jobs
WHERE status = 'completed';
"""

# ---------------------------------------------------------------------------
# 2. Completed Jobs per Operator
#    Number of completed jobs for each operator, busiest first.
# ---------------------------------------------------------------------------
COMPLETED_JOBS_PER_OPERATOR = """
SELECT
    operator_id,
    COUNT(*) AS total_jobs
FROM jobs
WHERE status = 'completed'
GROUP BY operator_id
ORDER BY total_jobs DESC;
"""

# ---------------------------------------------------------------------------
# 3. Average Job Duration (minutes)
#    Mean duration of completed jobs that have both start and end times.
# ---------------------------------------------------------------------------
AVERAGE_JOB_DURATION_MINUTES = """
SELECT
    AVG(
        (julianday(end_time) - julianday(start_time))
        * 1440
    ) AS average_duration_minutes
FROM jobs
WHERE end_time IS NOT NULL
AND start_time IS NOT NULL
AND status = 'completed';
"""

# ---------------------------------------------------------------------------
# 4. Device Error Count
#    Number of error log entries per device, most errors first.
# ---------------------------------------------------------------------------
DEVICE_ERROR_COUNT = """
SELECT
    device_id,
    COUNT(*) AS error_count
FROM device_logs
WHERE status = 'ERROR'
GROUP BY device_id
ORDER BY error_count DESC;
"""

# ---------------------------------------------------------------------------
# 5. Jobs Without GPS Records
#    Jobs that have no matching GPS data (possible tracking gaps).
# ---------------------------------------------------------------------------
JOBS_WITHOUT_GPS = """
SELECT
    j.job_id,
    j.operator_id,
    j.status
FROM jobs j
LEFT JOIN gps_records g
    ON j.job_id = g.job_id
WHERE g.gps_id IS NULL;
"""


# ===========================================================================
# Filtered query functions (used by the dashboard)
# ===========================================================================

# Label used for jobs whose operator_id is NULL. The database allows these:
# a job with an unknown operator is still a real job.
UNASSIGNED_OPERATOR = "(unassigned)"

# A reading at or below this battery level counts as "low"
# (same threshold the device firmware uses for warning W201).
LOW_BATTERY_THRESHOLD = 20

# A device "needs investigation" when its share of ERROR logs is at least this
# many times the fleet-wide share (and it has at least MIN_ERRORS_TO_FLAG errors).
ERROR_RATE_FLAG_MULTIPLIER = 2.0
MIN_ERRORS_TO_FLAG = 5

# A completed job is "longer than expected" when it took more than this many
# times the median duration of completed jobs.
LONG_JOB_MULTIPLIER = 2.0

# Job duration in minutes. The schema guarantees end_time >= start_time and
# both in 'YYYY-MM-DD HH:MM:SS' format, so this is never negative or NULL.
DURATION_MINUTES_SQL = "((julianday(j.end_time) - julianday(j.start_time)) * 1440.0)"

Period = Literal["day", "week", "month"]
_PERIOD_SQL: dict[str, str] = {
    "day": "date({col})",
    "week": "date({col}, 'weekday 0', '-6 days')",  # Monday of the week
    "month": "strftime('%Y-%m-01', {col})",
}


@dataclass(frozen=True)
class Filters:
    """What the dashboard user has selected. Empty means "no filter".

    Attributes:
        start_date: First day to include (inclusive), or None.
        end_date: Last day to include (inclusive), or None.
        operators: Operator IDs to include. ``UNASSIGNED_OPERATOR`` selects
            jobs with no operator.
        devices: Device IDs to include.

    Jobs and GPS points are filtered by the job's start_time. Device logs are
    filtered by their own timestamp. For device logs, the operator filter
    means "devices assigned to these operators".
    """

    start_date: date | None = None
    end_date: date | None = None
    operators: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()


NO_FILTERS = Filters()


# ---------------------------------------------------------------------------
# SQL building helpers
# ---------------------------------------------------------------------------


def _placeholders(values: tuple[Any, ...]) -> str:
    return ", ".join("?" for _ in values)


def _date_bounds(column: str, f: Filters) -> tuple[list[str], list[Any]]:
    """Conditions for an inclusive date range on a 'YYYY-MM-DD HH:MM:SS' text column."""
    clauses: list[str] = []
    params: list[Any] = []
    if f.start_date is not None:
        clauses.append(f"{column} >= ?")
        params.append(f"{f.start_date.isoformat()} 00:00:00")
    if f.end_date is not None:
        clauses.append(f"{column} < ?")  # before the start of the next day
        params.append(f"{(f.end_date + timedelta(days=1)).isoformat()} 00:00:00")
    return clauses, params


def _job_where(f: Filters, alias: str = "j") -> tuple[str, list[Any]]:
    """WHERE clause selecting the jobs that match the filters."""
    clauses, params = _date_bounds(f"{alias}.start_time", f)

    if f.operators:
        named = tuple(o for o in f.operators if o != UNASSIGNED_OPERATOR)
        parts = []
        if named:
            parts.append(f"{alias}.operator_id IN ({_placeholders(named)})")
            params.extend(named)
        if UNASSIGNED_OPERATOR in f.operators:
            parts.append(f"{alias}.operator_id IS NULL")
        clauses.append("(" + " OR ".join(parts) + ")")

    if f.devices:
        clauses.append(f"{alias}.device_id IN ({_placeholders(f.devices)})")
        params.extend(f.devices)

    return ("WHERE " + " AND ".join(clauses)) if clauses else "", params


def _log_where(f: Filters, alias: str = "l") -> tuple[str, list[Any]]:
    """WHERE clause selecting the device logs that match the filters."""
    clauses, params = _date_bounds(f"{alias}.timestamp", f)

    if f.devices:
        clauses.append(f"{alias}.device_id IN ({_placeholders(f.devices)})")
        params.extend(f.devices)

    named = tuple(o for o in f.operators if o != UNASSIGNED_OPERATOR)
    if f.operators:
        # Every device has an assigned operator, so "(unassigned)" alone matches no device.
        clauses.append(
            f"{alias}.device_id IN (SELECT device_id FROM devices WHERE assigned_operator IN ({_placeholders(named)}))"
            if named
            else "0"
        )
        params.extend(named)

    return ("WHERE " + " AND ".join(clauses)) if clauses else "", params


def _read(conn: sqlite3.Connection, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> pd.DataFrame:
    """Run a query and return a DataFrame (with the right columns even when empty)."""
    cursor = conn.execute(sql, params)
    columns = [d[0] for d in cursor.description]
    return pd.DataFrame([tuple(row) for row in cursor.fetchall()], columns=columns)


# ---------------------------------------------------------------------------
# Filter options
# ---------------------------------------------------------------------------


def filter_options(conn: sqlite3.Connection) -> dict[str, Any]:
    """Values the dashboard offers in its filters.

    Returns ``min_date`` and ``max_date`` (``datetime.date`` or None when there
    are no jobs or logs), ``operators`` (with ``UNASSIGNED_OPERATOR`` added if
    any job lacks an operator) and ``devices``.
    """
    lo, hi = conn.execute(
        "SELECT MIN(d), MAX(d) FROM ("
        " SELECT date(start_time) AS d FROM jobs UNION ALL SELECT date(timestamp) FROM device_logs)"
    ).fetchone()
    operators = [r[0] for r in conn.execute("SELECT DISTINCT operator_id FROM jobs WHERE operator_id IS NOT NULL ORDER BY 1")]
    if conn.execute("SELECT EXISTS (SELECT 1 FROM jobs WHERE operator_id IS NULL)").fetchone()[0]:
        operators.append(UNASSIGNED_OPERATOR)
    devices = [r[0] for r in conn.execute("SELECT device_id FROM devices ORDER BY 1")]
    return {
        "min_date": date.fromisoformat(lo) if lo else None,
        "max_date": date.fromisoformat(hi) if hi else None,
        "operators": operators,
        "devices": devices,
    }


# ---------------------------------------------------------------------------
# Operational overview
# ---------------------------------------------------------------------------


def overview_kpis(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> dict[str, float | int | None]:
    """Headline numbers for the selected jobs.

    * ``total_jobs``, and ``completed_jobs`` / ``failed_jobs`` by status.
    * ``completion_rate``: completed / total (None when there are no jobs).
    * ``operational_hours``: summed duration of all selected jobs, in hours.
    * ``total_area_hectares``: summed area of all selected jobs.
    * ``avg_duration_minutes``: mean duration of completed jobs (None if none).
    """
    where, params = _job_where(f)
    row = conn.execute(
        f"""
        SELECT
            COUNT(*),
            SUM(j.status = 'completed'),
            SUM(j.status = 'failed'),
            SUM({DURATION_MINUTES_SQL}) / 60.0,
            SUM(j.area_hectares),
            AVG(CASE WHEN j.status = 'completed' THEN {DURATION_MINUTES_SQL} END)
        FROM jobs j
        {where}
        """,
        params,
    ).fetchone()
    total = row[0]
    completed = row[1] or 0
    return {
        "total_jobs": total,
        "completed_jobs": completed,
        "failed_jobs": row[2] or 0,
        "completion_rate": completed / total if total else None,
        "operational_hours": row[3] or 0.0,
        "total_area_hectares": row[4] or 0.0,
        "avg_duration_minutes": row[5],
    }


def jobs_by_status(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Columns: status, jobs. Most common status first."""
    where, params = _job_where(f)
    return _read(
        conn,
        f"SELECT j.status, COUNT(*) AS jobs FROM jobs j {where} GROUP BY j.status ORDER BY jobs DESC, j.status",
        params,
    )


def jobs_over_time(conn: sqlite3.Connection, f: Filters = NO_FILTERS, period: Period = "month") -> pd.DataFrame:
    """Jobs started per period. Columns: period_start (text date), jobs, completed."""
    bucket = _PERIOD_SQL[period].format(col="j.start_time")
    where, params = _job_where(f)
    return _read(
        conn,
        f"""
        SELECT {bucket} AS period_start, COUNT(*) AS jobs, SUM(j.status = 'completed') AS completed
        FROM jobs j {where}
        GROUP BY period_start ORDER BY period_start
        """,
        params,
    )


# ---------------------------------------------------------------------------
# Job analytics
# ---------------------------------------------------------------------------


def jobs_by_operator(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Per-operator workload, busiest first.

    Columns: operator_id, jobs, completed, completion_rate (0-1),
    area_hectares, avg_duration_minutes (completed jobs only).
    Jobs with no operator are grouped under ``UNASSIGNED_OPERATOR``.
    """
    where, params = _job_where(f)
    df = _read(
        conn,
        f"""
        SELECT
            COALESCE(j.operator_id, ?) AS operator_id,
            COUNT(*) AS jobs,
            SUM(j.status = 'completed') AS completed,
            SUM(j.area_hectares) AS area_hectares,
            AVG(CASE WHEN j.status = 'completed' THEN {DURATION_MINUTES_SQL} END) AS avg_duration_minutes
        FROM jobs j {where}
        GROUP BY 1
        ORDER BY jobs DESC, operator_id
        """,
        [UNASSIGNED_OPERATOR, *params],
    )
    df.insert(3, "completion_rate", df["completed"] / df["jobs"] if len(df) else pd.Series(dtype=float))
    return df


def jobs_by_customer(conn: sqlite3.Connection, f: Filters = NO_FILTERS, limit: int = 15) -> pd.DataFrame:
    """The ``limit`` customers with the most jobs. Columns: customer_id, jobs, area_hectares."""
    where, params = _job_where(f)
    return _read(
        conn,
        f"""
        SELECT j.customer_id, COUNT(*) AS jobs, SUM(j.area_hectares) AS area_hectares
        FROM jobs j {where}
        GROUP BY j.customer_id
        ORDER BY jobs DESC, j.customer_id
        LIMIT ?
        """,
        [*params, limit],
    )


def job_durations(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """One row per job. Columns: job_id, operator_id, device_id, status,
    start_time, duration_minutes, area_hectares."""
    where, params = _job_where(f)
    return _read(
        conn,
        f"""
        SELECT j.job_id, j.operator_id, j.device_id, j.status, j.start_time,
               {DURATION_MINUTES_SQL} AS duration_minutes, j.area_hectares
        FROM jobs j {where}
        ORDER BY j.start_time, j.job_id
        """,
        params,
    )


def long_running_jobs(
    conn: sqlite3.Connection, f: Filters = NO_FILTERS, multiplier: float = LONG_JOB_MULTIPLIER
) -> pd.DataFrame:
    """Completed jobs that took more than ``multiplier`` x the median completed duration.

    The median is taken over the selected completed jobs. Columns are those
    of ``job_durations`` plus ``times_median``. Longest first.
    """
    df = job_durations(conn, f)
    done = df[df["status"] == "completed"]
    if done.empty:
        return df.iloc[0:0].assign(times_median=pd.Series(dtype=float))
    median = done["duration_minutes"].median()
    long = done[done["duration_minutes"] > multiplier * median].copy()
    long["times_median"] = long["duration_minutes"] / median
    return long.sort_values("duration_minutes", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# GPS monitoring
# ---------------------------------------------------------------------------


def gps_points_per_job(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Every selected job with its GPS evidence (0 when it has none).

    Columns: job_id, operator_id, device_id, status, start_time, gps_points,
    first_fix, last_fix.
    """
    where, params = _job_where(f)
    return _read(
        conn,
        f"""
        SELECT j.job_id, j.operator_id, j.device_id, j.status, j.start_time,
               COUNT(g.gps_id) AS gps_points, MIN(g.timestamp) AS first_fix, MAX(g.timestamp) AS last_fix
        FROM jobs j
        LEFT JOIN gps_records g ON g.job_id = j.job_id
        {where}
        GROUP BY j.job_id
        ORDER BY j.start_time, j.job_id
        """,
        params,
    )


def jobs_without_gps(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Selected jobs with no GPS points at all: no evidence the work happened where recorded.

    The filtered form of ``JOBS_WITHOUT_GPS``. Columns: job_id, operator_id,
    device_id, status, start_time.
    """
    df = gps_points_per_job(conn, f)
    return df.loc[df["gps_points"] == 0, ["job_id", "operator_id", "device_id", "status", "start_time"]].reset_index(
        drop=True
    )


def gps_records(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """GPS points belonging to the selected jobs.

    Columns: gps_id, job_id, latitude, longitude, timestamp. Pass the result
    to ``quality_checks.check_gps_coordinates`` to find anomalies.
    """
    where, params = _job_where(f)
    return _read(
        conn,
        f"""
        SELECT g.gps_id, g.job_id, g.latitude, g.longitude, g.timestamp
        FROM gps_records g JOIN jobs j ON j.job_id = g.job_id
        {where}
        ORDER BY g.job_id, g.timestamp, g.gps_id
        """,
        params,
    )


def gps_route(conn: sqlite3.Connection, job_id: str) -> pd.DataFrame:
    """The GPS track of one job in time order. Columns: gps_id, latitude, longitude, timestamp."""
    return _read(
        conn,
        "SELECT gps_id, latitude, longitude, timestamp FROM gps_records WHERE job_id = ? ORDER BY timestamp, gps_id",
        [job_id],
    )


# ---------------------------------------------------------------------------
# Device monitoring
# ---------------------------------------------------------------------------


def device_health(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Per-device health over the selected logs, worst error rate first.

    Columns: device_id, device_type, assigned_operator, logs, errors,
    warnings, error_rate (0-1), avg_battery, min_battery,
    low_battery_readings, last_seen, needs_investigation.

    ``needs_investigation`` is True when the device's error rate is at least
    ``ERROR_RATE_FLAG_MULTIPLIER`` times the fleet rate over the same logs and
    it logged at least ``MIN_ERRORS_TO_FLAG`` errors. Devices with no logs in
    the selection are left out.
    """
    where, params = _log_where(f)
    df = _read(
        conn,
        f"""
        SELECT
            d.device_id, d.device_type, d.assigned_operator,
            COUNT(*) AS logs,
            SUM(l.status = 'ERROR') AS errors,
            SUM(l.status = 'WARNING') AS warnings,
            AVG(l.battery) AS avg_battery,
            MIN(l.battery) AS min_battery,
            SUM(l.battery <= ?) AS low_battery_readings,
            MAX(l.timestamp) AS last_seen
        FROM device_logs l JOIN devices d ON d.device_id = l.device_id
        {where}
        GROUP BY d.device_id
        """,
        [LOW_BATTERY_THRESHOLD, *params],
    )
    columns = ["device_id", "device_type", "assigned_operator", "logs", "errors", "warnings", "error_rate",
               "avg_battery", "min_battery", "low_battery_readings", "last_seen", "needs_investigation"]
    if df.empty:
        return df.assign(error_rate=pd.Series(dtype=float), needs_investigation=pd.Series(dtype=bool))[columns]

    df["error_rate"] = df["errors"] / df["logs"]
    fleet_rate = df["errors"].sum() / df["logs"].sum()
    df["needs_investigation"] = (df["errors"] >= MIN_ERRORS_TO_FLAG) & (
        df["error_rate"] >= ERROR_RATE_FLAG_MULTIPLIER * fleet_rate
    )
    return df[columns].sort_values(["error_rate", "device_id"], ascending=[False, True]).reset_index(drop=True)


def device_status_counts(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Columns: status (OK / WARNING / ERROR), logs."""
    where, params = _log_where(f)
    return _read(
        conn,
        f"SELECT l.status, COUNT(*) AS logs FROM device_logs l {where} GROUP BY l.status ORDER BY logs DESC",
        params,
    )


def error_code_counts(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """WARNING and ERROR codes in the selected logs. Columns: error_code, status, logs."""
    where, params = _log_where(f)
    extra = ("AND" if where else "WHERE") + " l.error_code IS NOT NULL"
    return _read(
        conn,
        f"""
        SELECT l.error_code, l.status, COUNT(*) AS logs
        FROM device_logs l {where} {extra}
        GROUP BY l.error_code, l.status
        ORDER BY logs DESC, l.error_code
        """,
        params,
    )


def device_errors_over_time(conn: sqlite3.Connection, f: Filters = NO_FILTERS, period: Period = "month") -> pd.DataFrame:
    """ERROR logs per period. Columns: period_start (text date), errors, logs."""
    bucket = _PERIOD_SQL[period].format(col="l.timestamp")
    where, params = _log_where(f)
    return _read(
        conn,
        f"""
        SELECT {bucket} AS period_start, SUM(l.status = 'ERROR') AS errors, COUNT(*) AS logs
        FROM device_logs l {where}
        GROUP BY period_start ORDER BY period_start
        """,
        params,
    )


def battery_readings(conn: sqlite3.Connection, f: Filters = NO_FILTERS) -> pd.DataFrame:
    """Every selected battery reading. Columns: log_id, device_id, timestamp, battery."""
    where, params = _log_where(f)
    return _read(
        conn,
        f"SELECT l.log_id, l.device_id, l.timestamp, l.battery FROM device_logs l {where} ORDER BY l.timestamp",
        params,
    )
