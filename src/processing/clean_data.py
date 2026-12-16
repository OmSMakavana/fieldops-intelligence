"""
Data cleaning for FieldOps Intelligence.

Turns the raw CSVs into a cleaned set that the database accepts in full,
without hiding anything. Every record ends up in exactly one of three places:

* **kept unchanged**;
* **kept and fixed**, with each change written to the change log (record,
  column, old value, new value, rule);
* **excluded** (quarantined), with the rule and a plain-language reason.

Nothing disappears silently, and the raw files are never modified.

Only fixes that are certain are applied:

* surrounding spaces are trimmed, and a whitespace-only value becomes blank;
* status values are put into their canonical case (``Completed`` ->
  ``completed``, ``error`` -> ``ERROR``);
* an exact copy of an earlier row is dropped (the first copy is kept);
* a job whose start and end times are the wrong way round has them swapped back;
* a GPS point whose latitude and longitude are swapped has them swapped back;
* a battery reading with a decimal (``50.4``) is rounded to a whole percent.

Anything that would need a guess is excluded instead: conflicting duplicates,
blank required values, unreadable or implausible timestamps, impossible
coordinates, battery outside 0-100, unknown statuses, and child records whose
parent was excluded. A job with no operator is kept, because it is still a real
job with real GPS evidence (the dashboard shows it as "(unassigned)").

Detection reuses the validation engine (``src/validation/quality_checks.py``)
wherever it has a matching check, so the two modules can't disagree.

Run it from the project root::

    python -m src.processing.clean_data
    python -m src.database.db init --reset --db data/database/fieldops_clean.db
    python -m src.database.db import --csv-dir data/processed --db data/database/fieldops_clean.db

Outputs in ``data/processed/``: one cleaned CSV per dataset,
``cleaning_changes.csv``, ``cleaning_excluded.csv`` and ``cleaning_summary.json``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.validation import quality_checks as qc

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "data" / "processed"

DATASETS = ["devices", "jobs", "gps_records", "device_logs"]  # parents first
JOB_STATUSES = ("completed", "partial", "cancelled", "failed")
LOG_STATUSES = ("OK", "WARNING", "ERROR")

# Required columns that may stay blank in cleaned data (and why).
ALLOWED_BLANK: dict[str, set[str]] = {
    "jobs": {"operator_id"},  # a real job with an unknown operator; shown as "(unassigned)"
    "device_logs": {"error_code"},  # blank when the device is healthy
}

CHANGE_COLUMNS = ["dataset", "record_id", "row_index", "column", "old_value", "new_value", "rule"]
EXCLUDED_COLUMNS = ["dataset", "record_id", "row_index", "rule", "reason"]

# What each rule does, in plain language (shown on the dashboard's Data Quality page).
FIX_RULES = {
    "trim_whitespace": "Removed spaces around a value",
    "normalise_status_case": "Put a status into its standard case",
    "swap_start_end": "Swapped start and end times that were the wrong way round",
    "swap_lat_lon": "Swapped latitude and longitude back",
    "round_battery": "Rounded a decimal battery reading to a whole percent",
}
EXCLUDE_RULES = {
    "exact_duplicate": "Identical copy of an earlier row (first copy kept)",
    "conflicting_duplicate": "Same ID with different values; correct copy unknown",
    "missing_required_field": "Required value is blank",
    "invalid_timestamp": "Timestamp unreadable, impossible, or outside the plausible window",
    "invalid_status": "Status is not an allowed value",
    "invalid_area": "Area is not a number greater than 0",
    "invalid_coordinates": "Coordinates impossible or outside New Zealand",
    "invalid_battery": "Battery not a number from 0 to 100",
    "error_code_mismatch": "Error code doesn't match the status",
    "unknown_or_excluded_device_id": "Device missing or excluded",
    "unknown_or_excluded_job_id": "Job missing or excluded (no job to attach the point to)",
}


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(eq=False)
class CleaningResult:
    """Output of ``clean_datasets``.

    Attributes:
        datasets: Cleaned DataFrames, same columns as the input. The index is
            the row's position in the raw file, so every row can be traced back.
        changes: One row per changed cell (columns ``CHANGE_COLUMNS``).
        excluded: One row per excluded record (columns ``EXCLUDED_COLUMNS``).
        input_counts: Rows per dataset before cleaning.
    """

    datasets: dict[str, pd.DataFrame]
    changes: pd.DataFrame
    excluded: pd.DataFrame
    input_counts: dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        """Per-dataset counts plus how many records each rule changed or excluded."""
        per_dataset = {}
        for name, rows_in in self.input_counts.items():
            ex = self.excluded[self.excluded["dataset"] == name]
            ch = self.changes[self.changes["dataset"] == name]
            per_dataset[name] = {
                "rows_in": rows_in,
                "rows_out": len(self.datasets[name]),
                "rows_excluded": len(ex),
                "rows_changed": int(ch["row_index"].nunique()),
                "cells_changed": len(ch),
            }
        return {
            "datasets": per_dataset,
            "changes_by_rule": self.changes.groupby("rule").size().sort_values(ascending=False).to_dict(),
            "excluded_by_rule": self.excluded.groupby("rule").size().sort_values(ascending=False).to_dict(),
        }


class _Log:
    """Collects changes and exclusions while cleaning."""

    def __init__(self) -> None:
        self.changes: list[dict[str, Any]] = []
        self.excluded: list[dict[str, Any]] = []

    def change(self, dataset: str, df: pd.DataFrame, idx: Any, id_col: str, column: str,
               old: Any, new: Any, rule: str) -> None:
        self.changes.append({
            "dataset": dataset, "record_id": _record_id(df, idx, id_col), "row_index": idx,
            "column": column, "old_value": _text(old), "new_value": _text(new), "rule": rule,
        })

    def exclude(self, dataset: str, df: pd.DataFrame, rows: Mapping[Any, str], id_col: str, rule: str) -> pd.DataFrame:
        """Record ``rows`` ({index: reason}) as excluded and return ``df`` without them."""
        for idx, reason in rows.items():
            self.excluded.append({
                "dataset": dataset, "record_id": _record_id(df, idx, id_col), "row_index": idx,
                "rule": rule, "reason": reason,
            })
        return df.drop(index=list(rows))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    return str(value)


def _record_id(df: pd.DataFrame, idx: Any, id_col: str) -> str:
    value = df.at[idx, id_col] if idx in df.index else None
    return f"row:{idx}" if _text(value) in (None, "") else str(value)


def _reasons_by_row(issues: pd.DataFrame) -> dict[Any, str]:
    """Collapse a validation issue table to one reason per row."""
    if issues.empty:
        return {}
    return issues.groupby("row_index", sort=True)["reason"].agg("; ".join).to_dict()


# ---------------------------------------------------------------------------
# Cleaning steps (each returns the cleaned frame and logs what it did)
# ---------------------------------------------------------------------------


def _normalise_text(name: str, df: pd.DataFrame, id_col: str, log: _Log) -> pd.DataFrame:
    """Trim surrounding whitespace; a value that is only whitespace becomes blank."""
    df = df.copy()
    for col in df.columns:
        values = df[col]
        is_text = values.map(lambda v: isinstance(v, str))
        if not is_text.any():
            continue
        stripped = values.where(~is_text, values[is_text].str.strip() if is_text.any() else values)
        stripped = stripped.mask(is_text & stripped.eq(""), None)
        changed = is_text & (stripped.fillna("\0") != values.fillna("\0"))
        for idx in df.index[changed]:
            log.change(name, df, idx, id_col, col, values[idx], stripped[idx], "trim_whitespace")
        df[col] = stripped.astype(object)
    return df


def _normalise_status(name: str, df: pd.DataFrame, id_col: str, allowed: Iterable[str], log: _Log) -> pd.DataFrame:
    """Put status values into the canonical case used by the database."""
    canonical = {s.lower(): s for s in allowed}
    df = df.copy()
    for idx, value in df["status"].items():
        if isinstance(value, str) and value not in canonical.values() and value.lower() in canonical:
            new = canonical[value.lower()]
            log.change(name, df, idx, id_col, "status", value, new, "normalise_status_case")
            df.at[idx, "status"] = new
    return df


def _remove_duplicates(name: str, df: pd.DataFrame, id_col: str, log: _Log) -> pd.DataFrame:
    """Drop exact copies of an earlier row; exclude every copy of a conflicting duplicate.

    Identical copies are redundant, so the first is kept. Copies that
    disagree can't be resolved without guessing which is right, so all of
    them are excluded and the differing columns are named in the reason.
    """
    keys = df[id_col]
    present = keys.notna()
    exact = df.astype("string").duplicated(keep="first") & present
    df = log.exclude(name, df, {i: f"identical copy of an earlier row with {id_col} '{keys[i]}'"
                                for i in df.index[exact]}, id_col, "exact_duplicate")

    dup = df[id_col].duplicated(keep=False) & df[id_col].notna()
    if dup.any():
        varying = df[dup].astype("string").groupby(df.loc[dup, id_col]).nunique()
        reasons = {}
        for idx in df.index[dup]:
            key = df.at[idx, id_col]
            cols = [c for c in varying.columns if varying.at[key, c] > 1]
            reasons[idx] = f"{id_col} '{key}' has conflicting copies (differ on {', '.join(cols)}); correct one unknown"
        df = log.exclude(name, df, reasons, id_col, "conflicting_duplicate")
    return df


def _exclude_blank_required(name: str, df: pd.DataFrame, id_col: str, log: _Log) -> pd.DataFrame:
    required = [c for c in qc.REQUIRED_FIELDS[name] if c not in ALLOWED_BLANK.get(name, set())]
    issues = qc.check_missing_required_fields(df, name, id_col, required).issues
    return log.exclude(name, df, _reasons_by_row(issues), id_col, "missing_required_field")


def _exclude_invalid_timestamps(name: str, df: pd.DataFrame, id_col: str, columns: list[str],
                                as_of: pd.Timestamp, log: _Log) -> pd.DataFrame:
    issues = qc.check_invalid_timestamps(df, name, id_col, columns, latest=as_of).issues
    return log.exclude(name, df, _reasons_by_row(issues), id_col, "invalid_timestamp")


def _exclude_not_in(name: str, df: pd.DataFrame, id_col: str, column: str, allowed: Iterable[str],
                    log: _Log) -> pd.DataFrame:
    allowed = tuple(allowed)
    bad = df[column].notna() & ~df[column].isin(allowed)
    reasons = {i: f"{column} '{df.at[i, column]}' is not one of {', '.join(allowed)}" for i in df.index[bad]}
    return log.exclude(name, df, reasons, id_col, f"invalid_{column}")


def _exclude_orphans(name: str, df: pd.DataFrame, id_col: str, fk: str, parent_name: str,
                     cleaned_parent_ids: set[str], raw_parent_ids: set[str], log: _Log) -> pd.DataFrame:
    """Exclude rows whose parent is missing, saying whether the parent was excluded or never existed."""
    orphan = df[fk].notna() & ~df[fk].isin(cleaned_parent_ids)
    reasons = {}
    for idx in df.index[orphan]:
        key = df.at[idx, fk]
        reasons[idx] = (f"{fk} '{key}' was excluded from {parent_name} during cleaning" if key in raw_parent_ids
                        else f"{fk} '{key}' not found in {parent_name}")
    return log.exclude(name, df, reasons, id_col, f"unknown_or_excluded_{fk}")


# ---------------------------------------------------------------------------
# Per-dataset cleaning
# ---------------------------------------------------------------------------


def _clean_devices(df: pd.DataFrame, log: _Log) -> pd.DataFrame:
    name, key = "devices", "device_id"
    df = _normalise_text(name, df, key, log)
    df = _remove_duplicates(name, df, key, log)
    return _exclude_blank_required(name, df, key, log)


def _clean_jobs(df: pd.DataFrame, devices: pd.DataFrame, raw_devices: set[str], as_of: pd.Timestamp,
                log: _Log) -> pd.DataFrame:
    name, key = "jobs", "job_id"
    df = _normalise_text(name, df, key, log)
    df = _normalise_status(name, df, key, JOB_STATUSES, log)
    df = _remove_duplicates(name, df, key, log)
    df = _exclude_blank_required(name, df, key, log)
    df = _exclude_invalid_timestamps(name, df, key, ["start_time", "end_time"], as_of, log)

    # Start and end the wrong way round: the times are real, only their order is wrong.
    swapped = qc.check_end_before_start(df).issues["row_index"]
    for idx in swapped:
        start, end = df.at[idx, "start_time"], df.at[idx, "end_time"]
        log.change(name, df, idx, key, "start_time", start, end, "swap_start_end")
        log.change(name, df, idx, key, "end_time", end, start, "swap_start_end")
        df.at[idx, "start_time"], df.at[idx, "end_time"] = end, start

    df = _exclude_not_in(name, df, key, "status", JOB_STATUSES, log)
    area = pd.to_numeric(df["area_hectares"], errors="coerce")
    bad_area = ~(area > 0)
    df = log.exclude(name, df, {i: f"area_hectares '{df.at[i, 'area_hectares']}' is not a number greater than 0"
                                for i in df.index[bad_area]}, key, "invalid_area")
    return _exclude_orphans(name, df, key, "device_id", "devices", set(devices["device_id"]), raw_devices, log)


def _clean_gps(df: pd.DataFrame, jobs: pd.DataFrame, raw_jobs: set[str], as_of: pd.Timestamp,
               log: _Log) -> pd.DataFrame:
    name, key = "gps_records", "gps_id"
    df = _normalise_text(name, df, key, log)
    df = _remove_duplicates(name, df, key, log)
    df = _exclude_blank_required(name, df, key, log)
    df = _exclude_invalid_timestamps(name, df, key, ["timestamp"], as_of, log)

    # Latitude and longitude exchanged: valid in the operating area once swapped back.
    issues = qc.check_gps_coordinates(df).issues
    swapped = issues.loc[issues["reason"].str.startswith("latitude and longitude appear to be swapped"), "row_index"]
    for idx in swapped:
        lat, lon = df.at[idx, "latitude"], df.at[idx, "longitude"]
        log.change(name, df, idx, key, "latitude", lat, lon, "swap_lat_lon")
        log.change(name, df, idx, key, "longitude", lon, lat, "swap_lat_lon")
        df.at[idx, "latitude"], df.at[idx, "longitude"] = lon, lat

    # Whatever is still wrong after the swap can't be repaired.
    remaining = qc.check_gps_coordinates(df).issues
    df = log.exclude(name, df, _reasons_by_row(remaining), key, "invalid_coordinates")
    return _exclude_orphans(name, df, key, "job_id", "jobs", set(jobs["job_id"]), raw_jobs, log)


def _clean_logs(df: pd.DataFrame, devices: pd.DataFrame, raw_devices: set[str], as_of: pd.Timestamp,
                log: _Log) -> pd.DataFrame:
    name, key = "device_logs", "log_id"
    df = _normalise_text(name, df, key, log)
    df = _normalise_status(name, df, key, LOG_STATUSES, log)
    df = _remove_duplicates(name, df, key, log)
    df = _exclude_blank_required(name, df, key, log)
    df = _exclude_invalid_timestamps(name, df, key, ["timestamp"], as_of, log)

    issues = qc.check_battery_range(df).issues
    df = log.exclude(name, df, _reasons_by_row(issues), key, "invalid_battery")
    battery = pd.to_numeric(df["battery"], errors="coerce")
    fractional = battery.notna() & (battery % 1 != 0)
    for idx in df.index[fractional]:
        rounded = str(int(np.floor(battery[idx] + 0.5)))  # round half up: 50.5 -> 51
        log.change(name, df, idx, key, "battery", df.at[idx, "battery"], rounded, "round_battery")
        df.at[idx, "battery"] = rounded

    df = _exclude_not_in(name, df, key, "status", LOG_STATUSES, log)
    ok = df["status"].eq("OK")
    has_code = df["error_code"].notna()
    bad = ok == has_code  # OK must have no code; WARNING/ERROR must have one
    reasons = {i: ("status is OK but error_code is set" if ok[i] else f"status is {df.at[i, 'status']} but error_code is blank")
               for i in df.index[bad]}
    df = log.exclude(name, df, reasons, key, "error_code_mismatch")
    return _exclude_orphans(name, df, key, "device_id", "devices", set(devices["device_id"]), raw_devices, log)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def clean_datasets(raw: Mapping[str, pd.DataFrame], as_of: pd.Timestamp | None = None) -> CleaningResult:
    """Clean all four datasets. The input DataFrames are not modified.

    Args:
        raw: DataFrames keyed ``devices``, ``jobs``, ``gps_records`` and
            ``device_logs``, as returned by ``quality_checks.load_raw_data``.
        as_of: Timestamps after this are treated as in the future. Defaults
            to now; pass a fixed value for repeatable results.
    """
    as_of = as_of if as_of is not None else pd.Timestamp.now()
    log = _Log()
    raw_ids = {name: set(raw[name][qc.PRIMARY_KEYS[name]].dropna().astype(str).str.strip()) for name in DATASETS}

    devices = _clean_devices(raw["devices"], log)
    jobs = _clean_jobs(raw["jobs"], devices, raw_ids["devices"], as_of, log)
    gps = _clean_gps(raw["gps_records"], jobs, raw_ids["jobs"], as_of, log)
    logs = _clean_logs(raw["device_logs"], devices, raw_ids["devices"], as_of, log)

    return CleaningResult(
        datasets={"devices": devices, "jobs": jobs, "gps_records": gps, "device_logs": logs},
        changes=pd.DataFrame(log.changes, columns=CHANGE_COLUMNS),
        excluded=pd.DataFrame(log.excluded, columns=EXCLUDED_COLUMNS),
        input_counts={name: len(raw[name]) for name in DATASETS},
    )


def save_cleaned(result: CleaningResult, output_dir: Path = DEFAULT_OUTPUT_DIR) -> list[Path]:
    """Write the cleaned CSVs, the change log, the exclusions and a JSON summary."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, df in result.datasets.items():
        path = output_dir / f"{name}.csv"
        df.to_csv(path, index=False, lineterminator="\n")
        written.append(path)
    for label, df in (("cleaning_changes", result.changes), ("cleaning_excluded", result.excluded)):
        path = output_dir / f"{label}.csv"
        df.to_csv(path, index=False, lineterminator="\n")
        written.append(path)
    path = output_dir / "cleaning_summary.json"
    path.write_text(json.dumps(result.summary(), indent=2) + "\n", encoding="utf-8", newline="\n")
    written.append(path)
    return written


def main(argv: list[str] | None = None) -> None:
    """Command-line entry point: clean the raw CSVs and save the results."""
    parser = argparse.ArgumentParser(description="Clean the FieldOps raw datasets.")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR, help="folder with the raw CSVs")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="where to write cleaned files")
    args = parser.parse_args(argv)

    result = clean_datasets(qc.load_raw_data(args.raw_dir))
    paths = save_cleaned(result, args.output_dir)

    summary = result.summary()
    print(f"{'dataset':<12} {'in':>7} {'out':>7} {'excluded':>9} {'changed':>8}")
    for name, s in summary["datasets"].items():
        print(f"{name:<12} {s['rows_in']:>7,} {s['rows_out']:>7,} {s['rows_excluded']:>9,} {s['rows_changed']:>8,}")
    print("\nChanges by rule:  ", summary["changes_by_rule"] or "none")
    print("Excluded by rule: ", summary["excluded_by_rule"] or "none")
    print(f"\nWrote {len(paths)} files to {args.output_dir}")


if __name__ == "__main__":
    main()
