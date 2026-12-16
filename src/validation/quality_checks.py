"""
Data validation engine for FieldOps Intelligence.

Every check is a plain function that takes DataFrames and returns a
``ValidationResult``. A result holds:

* what was checked and why it matters (``rule``),
* how serious a failure is (``severity``),
* how many records were checked,
* one row per problem in ``issues``: the record ID, its row index, the field,
  the offending value and a plain-language reason.

Checks never modify, drop or reorder their input. Cleaning is a separate step
that can use these results to decide what to fix, flag or exclude.

To avoid counting the same problem twice, a blank value is reported only by
``check_missing_required_fields``. The value checks (timestamps, coordinates,
ranges, references) skip blank values and judge only values that are present.

Generic checks (``check_duplicate_ids``, ``check_value_range``,
``check_unknown_references``, ...) work on any dataset. Wrappers such as
``check_duplicate_job_ids`` or ``check_battery_range`` fill in the FieldOps
column names. ``run_all_checks`` runs the full suite and returns a
``ValidationReport`` with summary tables.

Run it from the project root against the raw CSVs::

    python -m src.validation.quality_checks
    python -m src.validation.quality_checks --raw-dir data/raw --show-issues 20
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

# Timestamps earlier than this are treated as placeholders or clock faults
# (for example 1970-01-01, the Unix epoch). The upper limit is "now", which
# run_all_checks passes in as `as_of`.
EARLIEST_VALID_TIMESTAMP = pd.Timestamp("2020-01-01")

# Coordinates outside this box are valid on Earth but not in New Zealand, where
# the business operates.
NZ_BOUNDS: dict[str, float] = {"lat_min": -47.5, "lat_max": -34.0, "lon_min": 166.0, "lon_max": 178.8}

BATTERY_MIN, BATTERY_MAX = 0, 100

# Columns that must have a value in each dataset. ``error_code`` is optional:
# it is legitimately blank when a device is healthy.
REQUIRED_FIELDS: dict[str, list[str]] = {
    "jobs": ["job_id", "operator_id", "customer_id", "device_id", "start_time", "end_time", "status", "area_hectares"],
    "gps_records": ["gps_id", "job_id", "latitude", "longitude", "timestamp"],
    "devices": ["device_id", "device_type", "assigned_operator"],
    "device_logs": ["log_id", "device_id", "timestamp", "battery", "status"],
}

# Primary-key column of each dataset.
PRIMARY_KEYS: dict[str, str] = {
    "jobs": "job_id",
    "gps_records": "gps_id",
    "devices": "device_id",
    "device_logs": "log_id",
}

ISSUE_COLUMNS = ["record_id", "row_index", "field", "value", "reason"]


class Severity(StrEnum):
    """How serious a failed check is, from most to least severe.

    CRITICAL  Breaks keys or relationships between tables; joins and counts will be wrong.
    HIGH      The record cannot be used for its main purpose (timing, location, attribution).
    MEDIUM    A single measurement is implausible; the rest of the record is still usable.
    LOW       Cosmetic or informational.
    """

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def rank(self) -> int:
        """0 for CRITICAL up to 3 for LOW. Use it to sort by severity."""
        return list(Severity).index(self)


# ---------------------------------------------------------------------------
# Result containers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class ValidationResult:
    """The outcome of one check on one dataset.

    Attributes:
        check: Short machine-friendly name, e.g. ``"duplicate_ids"``.
        dataset: Dataset checked, e.g. ``"jobs"``.
        severity: How serious a failure of this check is.
        rule: Plain-language description of the rule and why it matters.
        records_checked: Number of rows examined.
        issues: One row per problem, with columns ``ISSUE_COLUMNS``.
            ``row_index`` is the row's index label in the input DataFrame
            (its 0-based data row when loaded from CSV).
    """

    check: str
    dataset: str
    severity: Severity
    rule: str
    records_checked: int
    issues: pd.DataFrame = field(repr=False)

    @property
    def passed(self) -> bool:
        """True when the check found no problems."""
        return self.issues.empty

    @property
    def issue_count(self) -> int:
        """Number of problems found. A row with two bad fields counts twice."""
        return len(self.issues)

    @property
    def affected_ids(self) -> list[str]:
        """Unique IDs of affected records, in order of first appearance."""
        return list(dict.fromkeys(self.issues["record_id"]))

    @property
    def affected_rows(self) -> int:
        """Number of distinct rows with at least one problem."""
        return int(self.issues["row_index"].nunique())

    def to_dict(self, include_issues: bool = True) -> dict[str, Any]:
        """Convert to a JSON-serialisable dict."""
        out: dict[str, Any] = {
            "check": self.check,
            "dataset": self.dataset,
            "severity": self.severity.value,
            "rule": self.rule,
            "records_checked": self.records_checked,
            "issue_count": self.issue_count,
            "affected_rows": self.affected_rows,
            "passed": self.passed,
            "affected_ids": self.affected_ids,
        }
        if include_issues:
            out["issues"] = json.loads(self.issues.to_json(orient="records"))
        return out


@dataclass(eq=False)
class ValidationReport:
    """Results of a full validation run, with summary helpers.

    Attributes:
        results: One ``ValidationResult`` per check that was run.
        record_counts: Number of rows in each dataset that was validated.
    """

    results: list[ValidationResult]
    record_counts: dict[str, int]

    def summary(self) -> pd.DataFrame:
        """One row per check, most severe first.

        Columns: dataset, check, severity, records_checked, issues,
        affected_rows, pct_rows_affected, passed.
        """
        rows = [
            {
                "dataset": r.dataset,
                "check": r.check,
                "severity": r.severity.value,
                "records_checked": r.records_checked,
                "issues": r.issue_count,
                "affected_rows": r.affected_rows,
                "pct_rows_affected": round(100 * r.affected_rows / r.records_checked, 2) if r.records_checked else 0.0,
                "passed": r.passed,
                "_rank": r.severity.rank,
            }
            for r in self.results
        ]
        df = pd.DataFrame(rows)
        if df.empty:
            return df
        return df.sort_values(["_rank", "dataset", "check"], kind="stable").drop(columns="_rank").reset_index(drop=True)

    def issues(self) -> pd.DataFrame:
        """Every issue from every check in one long table.

        Each row also carries its dataset, check name and severity, so the table
        can be filtered, exported or joined back to the source data.
        """
        frames = [
            r.issues.assign(dataset=r.dataset, check=r.check, severity=r.severity.value)
            for r in self.results
            if not r.passed
        ]
        columns = ["dataset", "check", "severity", *ISSUE_COLUMNS]
        if not frames:
            return pd.DataFrame(columns=columns)
        return pd.concat(frames, ignore_index=True)[columns]

    def totals(self) -> dict[str, Any]:
        """Headline numbers for the whole run.

        ``affected_rows_by_dataset`` counts each row once, even if several
        checks flagged it. ``clean_rows_by_dataset`` is the rest.
        """
        all_issues = self.issues()
        affected = all_issues.groupby("dataset")["row_index"].nunique().to_dict() if len(all_issues) else {}
        affected_rows = {name: int(affected.get(name, 0)) for name in self.record_counts}
        by_severity = {s.value: 0 for s in Severity}
        for r in self.results:
            by_severity[r.severity.value] += r.issue_count
        return {
            "total_records": int(sum(self.record_counts.values())),
            "records_by_dataset": dict(self.record_counts),
            "checks_run": len(self.results),
            "checks_failed": sum(not r.passed for r in self.results),
            "total_issues": sum(r.issue_count for r in self.results),
            "issues_by_severity": by_severity,
            "affected_rows_by_dataset": affected_rows,
            "clean_rows_by_dataset": {n: self.record_counts[n] - affected_rows[n] for n in self.record_counts},
        }

    def to_dict(self, include_issues: bool = False) -> dict[str, Any]:
        """Convert to a JSON-serialisable dict: totals plus each check's result."""
        return {"totals": self.totals(), "checks": [r.to_dict(include_issues) for r in self.results]}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _require_columns(df: pd.DataFrame, columns: Iterable[str], dataset: str) -> None:
    """Raise ``ValueError`` if expected columns are absent. A missing column is
    a schema problem, so it is not reported as row-level issues."""
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ValueError(f"{dataset}: expected column(s) {missing} not found; got {list(df.columns)}")


def _is_blank(series: pd.Series) -> pd.Series:
    """True where a value is missing (NaN/None/NaT) or an empty or whitespace-only string."""
    stripped = series.astype("string").str.strip()
    return (series.isna() | stripped.eq("").fillna(True)).astype(bool)


def _as_aligned(values: Any, df: pd.DataFrame, mask: pd.Series) -> np.ndarray:
    """Return the masked part of ``values`` (a Series aligned with ``df``, or a scalar repeated)."""
    n = int(mask.sum())
    if isinstance(values, pd.Series):
        return values.loc[mask].to_numpy(dtype=object)
    return np.full(n, values, dtype=object)


def _to_text(values: np.ndarray) -> list[str | None]:
    """Turn values into strings for the issue table (None stays None)."""
    return [None if (v is None or (not isinstance(v, str) and pd.isna(v))) else str(v) for v in values]


def _issue_frame(
    df: pd.DataFrame,
    mask: pd.Series,
    id_column: str,
    field: str,
    reason: str | pd.Series,
    value: pd.Series | None = None,
) -> pd.DataFrame:
    """Build the issue table for the rows of ``df`` where ``mask`` is True.

    ``reason`` and ``value`` may be Series aligned with ``df`` (a different
    reason per row) or a single string. If ``value`` is omitted, the row's
    value in ``field`` is used.
    """
    mask = pd.Series(mask, index=df.index).fillna(False).astype(bool)
    if not mask.any():
        return pd.DataFrame({c: pd.Series(dtype="int64" if c == "row_index" else object) for c in ISSUE_COLUMNS})

    rows = df.index[mask]
    # A row with no ID of its own is identified by its row index.
    raw_ids = df.loc[mask, id_column]
    blank_ids = _is_blank(raw_ids).to_numpy()
    ids = [f"row:{idx}" if blank else str(rid).strip() for idx, rid, blank in zip(rows, raw_ids, blank_ids)]

    if value is None:
        value = df[field] if field in df.columns else pd.Series(None, index=df.index, dtype=object)

    return pd.DataFrame(
        {
            "record_id": ids,
            "row_index": np.asarray(rows, dtype="int64") if pd.api.types.is_integer_dtype(rows) else list(rows),
            "field": field,
            "value": _to_text(_as_aligned(value, df, mask)),
            "reason": _as_aligned(reason, df, mask),
        }
    )


def _concat_issues(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Combine issue tables and sort them by row."""
    frames = [f for f in frames if not f.empty]
    if not frames:
        return _issue_frame(pd.DataFrame({"_": []}), pd.Series(dtype=bool), "_", "_", "")
    return pd.concat(frames, ignore_index=True).sort_values(["row_index", "field"], kind="stable").reset_index(drop=True)


def _parse_timestamps(series: pd.Series, fmt: str) -> pd.Series:
    """Parse with an exact format. Anything that does not match becomes NaT."""
    if pd.api.types.is_datetime64_any_dtype(series):
        return series
    return pd.to_datetime(series.astype("string").str.strip(), format=fmt, errors="coerce")


# ---------------------------------------------------------------------------
# 1. Duplicate IDs
# ---------------------------------------------------------------------------


def check_duplicate_ids(
    df: pd.DataFrame, dataset: str, id_column: str, severity: Severity = Severity.CRITICAL
) -> ValidationResult:
    """Flag every row whose ID appears more than once.

    Rule: a primary key must identify exactly one record. Duplicates inflate
    counts and totals, and they make joins fan out (one GPS point matches two
    jobs). Every copy is flagged, not only the 2nd and later ones: we cannot
    know which copy is correct, so the decision is left to cleaning.

    Each reason says whether the copies are identical (safe to drop) or
    conflicting, and which columns differ (needs a rule or manual review).
    Blank IDs are left to the missing-fields check.
    """
    _require_columns(df, [id_column], dataset)
    ids = df[id_column].astype("string").str.strip()
    duplicated = ids.duplicated(keep=False) & ~_is_blank(df[id_column])

    reason = pd.Series("", index=df.index, dtype=object)
    if duplicated.any():
        dup_rows = df.loc[duplicated].astype("string").fillna("<blank>")
        dup_ids = ids[duplicated]
        copies = dup_ids.map(dup_ids.value_counts())
        # Columns whose values differ between copies of the same ID.
        varying = dup_rows.groupby(dup_ids).nunique()
        differing = {key: [c for c in varying.columns if varying.at[key, c] > 1] for key in varying.index}
        for idx in dup_rows.index:
            cols = differing[dup_ids[idx]]
            detail = "all copies are identical" if not cols else f"copies disagree on {', '.join(cols)}"
            reason[idx] = f"{id_column} '{dup_ids[idx]}' appears {copies[idx]} times; {detail}"

    return ValidationResult(
        check="duplicate_ids",
        dataset=dataset,
        severity=severity,
        rule=f"Each {id_column} must be unique; duplicates double-count records and break joins.",
        records_checked=len(df),
        issues=_issue_frame(df, duplicated, id_column, id_column, reason),
    )


def check_duplicate_job_ids(jobs: pd.DataFrame) -> ValidationResult:
    """Flag rows in jobs that share a ``job_id``."""
    return check_duplicate_ids(jobs, "jobs", "job_id")


# ---------------------------------------------------------------------------
# 2. Missing required fields
# ---------------------------------------------------------------------------


def check_missing_required_fields(
    df: pd.DataFrame,
    dataset: str,
    id_column: str,
    required_columns: Iterable[str] | None = None,
    severity: Severity = Severity.HIGH,
) -> ValidationResult:
    """Flag blank values in columns that must always be filled in.

    Rule: blank means NaN/None or an empty or whitespace-only string. A job
    with no operator cannot be credited to anyone, and a GPS point with no
    latitude cannot be placed on a map. One issue is reported per blank
    field, so a row missing two fields gives two issues.

    If ``required_columns`` is not given, the default for ``dataset`` in
    ``REQUIRED_FIELDS`` is used.
    """
    required = list(required_columns if required_columns is not None else REQUIRED_FIELDS[dataset])
    _require_columns(df, [id_column, *required], dataset)

    frames = [
        _issue_frame(df, _is_blank(df[col]), id_column, col, f"required field '{col}' is blank")
        for col in required
    ]
    return ValidationResult(
        check="missing_required_fields",
        dataset=dataset,
        severity=severity,
        rule=f"Required fields must not be blank: {', '.join(required)}.",
        records_checked=len(df),
        issues=_concat_issues(frames),
    )


# ---------------------------------------------------------------------------
# 3. Invalid timestamps
# ---------------------------------------------------------------------------


def check_invalid_timestamps(
    df: pd.DataFrame,
    dataset: str,
    id_column: str,
    timestamp_columns: Iterable[str],
    fmt: str = TIMESTAMP_FORMAT,
    earliest: pd.Timestamp | None = EARLIEST_VALID_TIMESTAMP,
    latest: pd.Timestamp | None = None,
    severity: Severity = Severity.HIGH,
) -> ValidationResult:
    """Flag timestamps that cannot be parsed or fall outside a plausible window.

    Rule: a timestamp is valid only if it matches ``fmt`` exactly and is a
    real date and time. So '2025-02-30', '13th month', '25:61' and text such
    as 'N/A' all fail. Parsing is strict on purpose: a guessed date (for
    example reading 04/05 as 4 May when it meant 5 April) is worse than an
    honest error.

    A timestamp that parses can still be wrong. Values before ``earliest``
    (by default 2020-01-01, which catches 1970-01-01 placeholders) or after
    ``latest`` (normally "now") are flagged as implausible.
    Blank values are left to the missing-fields check.
    """
    columns = list(timestamp_columns)
    _require_columns(df, [id_column, *columns], dataset)

    frames = []
    for col in columns:
        present = ~_is_blank(df[col])
        parsed = _parse_timestamps(df[col], fmt)
        unparseable = present & parsed.isna()
        too_early = present & parsed.notna() & (parsed < earliest if earliest is not None else False)
        too_late = present & parsed.notna() & (parsed > latest if latest is not None else False)

        reason = pd.Series(
            np.select(
                [unparseable, too_early, too_late],
                [
                    f"'{col}' is not a valid date/time in format {fmt}",
                    f"'{col}' is before {earliest} (likely a placeholder or clock reset)",
                    f"'{col}' is after {latest} (in the future)",
                ],
                default="",
            ),
            index=df.index,
        )
        frames.append(_issue_frame(df, unparseable | too_early | too_late, id_column, col, reason))

    window = f" between {earliest or '-inf'} and {latest or '+inf'}"
    return ValidationResult(
        check="invalid_timestamps",
        dataset=dataset,
        severity=severity,
        rule=f"Timestamps in {', '.join(columns)} must match {fmt} exactly and fall{window}.",
        records_checked=len(df),
        issues=_concat_issues(frames),
    )


def check_invalid_job_timestamps(
    jobs: pd.DataFrame,
    earliest: pd.Timestamp | None = EARLIEST_VALID_TIMESTAMP,
    latest: pd.Timestamp | None = None,
) -> ValidationResult:
    """Check ``start_time`` and ``end_time`` in jobs."""
    return check_invalid_timestamps(jobs, "jobs", "job_id", ["start_time", "end_time"], earliest=earliest, latest=latest)


# ---------------------------------------------------------------------------
# 4. End time earlier than start time
# ---------------------------------------------------------------------------


def check_end_before_start(
    df: pd.DataFrame,
    dataset: str = "jobs",
    id_column: str = "job_id",
    start_column: str = "start_time",
    end_column: str = "end_time",
    fmt: str = TIMESTAMP_FORMAT,
    severity: Severity = Severity.HIGH,
) -> ValidationResult:
    """Flag records whose end time is earlier than their start time.

    Rule: a job cannot finish before it starts. This gives a negative
    duration, which corrupts utilisation and hectares-per-hour figures. It
    usually means the two fields were swapped or keyed in wrong.

    Only rows where both timestamps parse are compared. Unparseable values
    are reported by ``check_invalid_timestamps``. An end equal to the start
    (zero duration) is allowed.
    """
    _require_columns(df, [id_column, start_column, end_column], dataset)
    start = _parse_timestamps(df[start_column], fmt)
    end = _parse_timestamps(df[end_column], fmt)
    bad = start.notna() & end.notna() & (end < start)

    gap = (start - end).astype("string")
    reason = f"{end_column} is " + gap.fillna("") + f" before {start_column}"
    value = f"{start_column}=" + start.astype("string").fillna("") + f", {end_column}=" + end.astype("string").fillna("")

    return ValidationResult(
        check="end_before_start",
        dataset=dataset,
        severity=severity,
        rule=f"{end_column} must not be earlier than {start_column}.",
        records_checked=len(df),
        issues=_issue_frame(df, bad, id_column, f"{start_column}/{end_column}", reason, value),
    )


# ---------------------------------------------------------------------------
# 5. Invalid GPS coordinates
# ---------------------------------------------------------------------------


def check_gps_coordinates(
    gps: pd.DataFrame,
    dataset: str = "gps_records",
    id_column: str = "gps_id",
    lat_column: str = "latitude",
    lon_column: str = "longitude",
    bounds: Mapping[str, float] | None = NZ_BOUNDS,
    severity: Severity = Severity.HIGH,
) -> ValidationResult:
    """Flag coordinates that are impossible, placeholders, swapped or outside the operating area.

    Rules are tested in this order. Each point gets the first reason that fits:

    1. not numeric: the value cannot be read as a number.
    2. swapped: the pair lies in ``bounds`` only when latitude and longitude
       are exchanged, a common export or mapping mistake. (Tested before the
       range rule, because a swapped NZ point has latitude ~175, which would
       otherwise just be called "out of range".)
    3. (0, 0), "Null Island": the default many receivers report when they
       have no fix.
    4. outside Earth's range: latitude must be in [-90, 90] and longitude in
       [-180, 180].
    5. outside ``bounds``: a real place, but not where we operate.

    Pass ``bounds=None`` to skip rules 2 and 5. Rows where either coordinate
    is blank are left to the missing-fields check.
    """
    _require_columns(gps, [id_column, lat_column, lon_column], dataset)
    present = ~_is_blank(gps[lat_column]) & ~_is_blank(gps[lon_column])
    lat = pd.to_numeric(gps[lat_column], errors="coerce")
    lon = pd.to_numeric(gps[lon_column], errors="coerce")

    not_numeric = present & (lat.isna() | lon.isna())
    numeric = present & ~not_numeric
    null_island = numeric & (lat == 0) & (lon == 0)
    off_globe = numeric & ~(lat.between(-90, 90) & lon.between(-180, 180))
    if bounds is not None:
        in_lat, in_lon = (lambda s: s.between(bounds["lat_min"], bounds["lat_max"])), (
            lambda s: s.between(bounds["lon_min"], bounds["lon_max"])
        )
        swapped = numeric & in_lat(lon) & in_lon(lat)
        outside = numeric & ~(in_lat(lat) & in_lon(lon))
        region = (
            f"lat {bounds['lat_min']}..{bounds['lat_max']}, lon {bounds['lon_min']}..{bounds['lon_max']}"
        )
    else:
        swapped = outside = pd.Series(False, index=gps.index)
        region = ""

    conditions = [not_numeric, swapped, null_island, off_globe, outside]
    reasons = [
        "latitude/longitude is not numeric",
        "latitude and longitude appear to be swapped",
        "coordinates are (0, 0): receiver placeholder with no GPS fix",
        "outside valid Earth range (lat -90..90, lon -180..180)",
        f"valid coordinate but outside the operating area ({region})",
    ]
    reason = pd.Series(np.select(conditions, reasons, default=""), index=gps.index)
    bad = np.logical_or.reduce(conditions)
    value = "(" + gps[lat_column].astype("string").fillna("") + ", " + gps[lon_column].astype("string").fillna("") + ")"

    rule = "Coordinates must be numeric, within Earth's range, not (0, 0) and not swapped"
    rule += f", and inside the operating area ({region})." if bounds is not None else "."
    return ValidationResult(
        check="invalid_gps_coordinates",
        dataset=dataset,
        severity=severity,
        rule=rule,
        records_checked=len(gps),
        issues=_issue_frame(gps, pd.Series(bad, index=gps.index), id_column, f"{lat_column}/{lon_column}", reason, value),
    )


# ---------------------------------------------------------------------------
# 6 & 8. References to unknown parent records
# ---------------------------------------------------------------------------


def check_unknown_references(
    child: pd.DataFrame,
    parent: pd.DataFrame,
    dataset: str,
    id_column: str,
    foreign_key: str,
    parent_dataset: str,
    parent_key: str,
    severity: Severity = Severity.CRITICAL,
) -> ValidationResult:
    """Flag child records whose foreign key does not exist in the parent table.

    Rule (referential integrity): every reference must point at a real
    record. Orphans vanish silently from inner joins and are miscounted by
    outer joins, so totals stop matching between reports. IDs are compared
    after trimming spaces. Blank keys are left to the missing-fields check.
    """
    _require_columns(child, [id_column, foreign_key], dataset)
    _require_columns(parent, [parent_key], parent_dataset)

    known = set(parent[parent_key].dropna().astype("string").str.strip())
    keys = child[foreign_key].astype("string").str.strip()
    orphan = ~_is_blank(child[foreign_key]) & ~keys.isin(known)

    return ValidationResult(
        check=f"unknown_{foreign_key}",
        dataset=dataset,
        severity=severity,
        rule=f"Every {dataset}.{foreign_key} must exist in {parent_dataset}.{parent_key}.",
        records_checked=len(child),
        issues=_issue_frame(
            child, orphan, id_column, foreign_key, f"{foreign_key} not found in {parent_dataset}.{parent_key}"
        ),
    )


def check_gps_unknown_jobs(gps: pd.DataFrame, jobs: pd.DataFrame) -> ValidationResult:
    """Flag GPS records whose ``job_id`` is not in jobs."""
    return check_unknown_references(gps, jobs, "gps_records", "gps_id", "job_id", "jobs", "job_id")


def check_logs_unknown_devices(device_logs: pd.DataFrame, devices: pd.DataFrame) -> ValidationResult:
    """Flag device logs whose ``device_id`` is not in devices."""
    return check_unknown_references(device_logs, devices, "device_logs", "log_id", "device_id", "devices", "device_id")


# ---------------------------------------------------------------------------
# 7. Numeric range (battery)
# ---------------------------------------------------------------------------


def check_value_range(
    df: pd.DataFrame,
    dataset: str,
    id_column: str,
    column: str,
    minimum: float,
    maximum: float,
    severity: Severity = Severity.MEDIUM,
) -> ValidationResult:
    """Flag values that are not numeric or fall outside ``[minimum, maximum]`` (inclusive).

    Rule: physical quantities have hard limits. A value outside them is a
    sensor or transmission fault, not a real reading, and would skew
    averages. Blank values are left to the missing-fields check.
    """
    _require_columns(df, [id_column, column], dataset)
    present = ~_is_blank(df[column])
    numeric = pd.to_numeric(df[column], errors="coerce")
    not_numeric = present & numeric.isna()
    out_of_range = present & numeric.notna() & ~numeric.between(minimum, maximum)

    reason = pd.Series(
        np.select(
            [not_numeric, out_of_range & (numeric < minimum), out_of_range],
            [f"'{column}' is not numeric", f"'{column}' is below {minimum}", f"'{column}' is above {maximum}"],
            default="",
        ),
        index=df.index,
    )
    return ValidationResult(
        check=f"{column}_out_of_range",
        dataset=dataset,
        severity=severity,
        rule=f"{column} must be a number between {minimum} and {maximum}.",
        records_checked=len(df),
        issues=_issue_frame(df, not_numeric | out_of_range, id_column, column, reason),
    )


def check_battery_range(device_logs: pd.DataFrame) -> ValidationResult:
    """Flag battery readings outside 0-100 %."""
    return check_value_range(device_logs, "device_logs", "log_id", "battery", BATTERY_MIN, BATTERY_MAX)


# ---------------------------------------------------------------------------
# Running everything
# ---------------------------------------------------------------------------


def run_all_checks(datasets: Mapping[str, pd.DataFrame], as_of: pd.Timestamp | None = None) -> ValidationReport:
    """Run the full validation suite on the FieldOps datasets.

    Args:
        datasets: DataFrames keyed ``jobs``, ``gps_records``, ``devices`` and
            ``device_logs``, as returned by ``load_raw_data`` or
            ``generate_data.generate_all``.
        as_of: Timestamps after this are flagged as being in the future.
            Defaults to now. Pass a fixed value to get repeatable results in tests.

    Returns:
        A ``ValidationReport``. The input DataFrames are not modified.
    """
    as_of = as_of if as_of is not None else pd.Timestamp.now()
    jobs, gps = datasets["jobs"], datasets["gps_records"]
    devices, logs = datasets["devices"], datasets["device_logs"]

    results = [
        # Keys and relationships between tables
        *(check_duplicate_ids(datasets[name], name, key) for name, key in PRIMARY_KEYS.items()),
        check_gps_unknown_jobs(gps, jobs),
        check_logs_unknown_devices(logs, devices),
        check_unknown_references(jobs, devices, "jobs", "job_id", "device_id", "devices", "device_id"),
        # Completeness
        *(check_missing_required_fields(datasets[name], name, key) for name, key in PRIMARY_KEYS.items()),
        # Timestamps
        check_invalid_job_timestamps(jobs, latest=as_of),
        check_end_before_start(jobs),
        check_invalid_timestamps(gps, "gps_records", "gps_id", ["timestamp"], latest=as_of),
        check_invalid_timestamps(logs, "device_logs", "log_id", ["timestamp"], latest=as_of),
        # Measurements
        check_gps_coordinates(gps),
        check_battery_range(logs),
    ]
    return ValidationReport(results=results, record_counts={name: len(datasets[name]) for name in PRIMARY_KEYS})


def load_raw_data(raw_dir: Path = DEFAULT_RAW_DIR) -> dict[str, pd.DataFrame]:
    """Load the raw CSVs exactly as written, with every column as text.

    Only truly empty cells become missing. pandas would normally turn strings
    such as 'N/A' into NaN, which would hide a malformed value as a "missing"
    one. Reading as text also keeps values such as '1e3' or ' 95' as they
    are, so the checks see the raw data.
    """
    return {
        name: pd.read_csv(raw_dir / f"{name}.csv", dtype=str, keep_default_na=False, na_values=[""])
        for name in PRIMARY_KEYS
    }


def main(argv: list[str] | None = None) -> None:
    """Command-line entry point: validate the raw CSVs and print a summary."""
    parser = argparse.ArgumentParser(description="Validate FieldOps raw datasets.")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR, help="folder with the raw CSVs")
    parser.add_argument("--show-issues", type=int, default=5, metavar="N", help="example issues to print (default 5)")
    args = parser.parse_args(argv)

    report = run_all_checks(load_raw_data(args.raw_dir))
    totals = report.totals()

    pd.set_option("display.width", 160)
    pd.set_option("display.max_colwidth", 80)
    print(report.summary().to_string(index=False))
    print()
    print(f"Records: {totals['total_records']:,}   Checks: {totals['checks_run']} "
          f"({totals['checks_failed']} failed)   Issues: {totals['total_issues']:,}")
    print("Issues by severity:", ", ".join(f"{k}={v}" for k, v in totals["issues_by_severity"].items()))
    for name, n in totals["records_by_dataset"].items():
        bad = totals["affected_rows_by_dataset"][name]
        print(f"  {name:<12} {n:>6,} rows, {bad:>4} with issues ({100 * bad / n:.2f}%)")
    if args.show_issues:
        print()
        print(report.issues().head(args.show_issues).to_string(index=False))


if __name__ == "__main__":
    main()
