"""
Synthetic data generator for FieldOps Intelligence.

Builds four related datasets that look like what an agricultural field-operations
company would collect, and writes them to ``data/raw/`` as CSV:

    devices.csv      20 field devices (sprayer drones, tractor GPS units, ...)
    jobs.csv         1,000 job records (985 unique jobs + 15 duplicate rows)
    gps_records.csv  20,000 GPS points recorded while jobs were running
    device_logs.csv  5,000 device telemetry / health log entries

It also writes ``data_quality_manifest.json``. That file records exactly which
data-quality problems were planted and where, so later validation and cleaning
code can be tested against a known answer.

How it works
------------
1. One ``numpy.random.Generator`` is created from a fixed seed, and every
   random draw comes from it in a fixed order. The same seed always produces
   byte-identical CSV files.
2. Clean data is generated first, in dependency order:
   devices -> jobs -> GPS records -> device logs.
   GPS points are derived from each job's location, area and time window, so
   the datasets stay consistent with one another.
3. A controlled number of data-quality problems is then injected into each
   dataset (counts are set in the ``*_ISSUES`` constants below). Each problem
   is placed on a distinct row, so the problems never overlap or hide each other.

Run it from the project root::

    python -m src.data_generation.generate_data
    python -m src.data_generation.generate_data --seed 7 --output-dir data/raw
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_SEED = 42
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "data" / "raw"

# Dataset sizes (rows written to each CSV).
N_DEVICES = 20
N_JOBS = 1_000
N_GPS_RECORDS = 20_000
N_DEVICE_LOGS = 5_000

# Supporting entity counts (these are not written as separate tables).
N_OPERATORS = 25
N_CUSTOMERS = 120

# Every job and log falls inside the 2025 calendar year (NZ local time).
PERIOD_START = datetime(2025, 1, 1)
PERIOD_DAYS = 365
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

# Main New Zealand farming regions: (name, centre latitude, centre longitude,
# relative share of jobs). Job sites are scattered around these centres.
NZ_REGIONS = [
    ("Waikato", -37.78, 175.28, 0.20),
    ("Canterbury", -43.60, 171.90, 0.20),
    ("Manawatu-Whanganui", -40.35, 175.61, 0.12),
    ("Southland", -46.20, 168.40, 0.12),
    ("Otago", -45.60, 169.90, 0.08),
    ("Hawke's Bay", -39.60, 176.70, 0.10),
    ("Taranaki", -39.35, 174.25, 0.10),
    ("Northland", -35.73, 174.32, 0.08),
]
REGION_SPREAD_DEG = 0.15  # standard deviation of job sites around a region centre

# Bounding box for valid NZ mainland coordinates (used only to describe
# what "invalid" means in the manifest; validation code lives elsewhere).
NZ_BOUNDS = {"lat_min": -47.5, "lat_max": -34.0, "lon_min": 166.0, "lon_max": 178.8}

DEVICE_TYPES = ["Sprayer drone", "Tractor GPS unit", "Spreader controller", "Handheld GPS"]

# Job outcomes and how often each occurs.
JOB_STATUSES = ["completed", "partial", "cancelled", "failed"]
JOB_STATUS_WEIGHTS = [0.82, 0.07, 0.06, 0.05]

# Device fault codes used in device logs.
ERROR_CODES = {
    "E101": "GPS signal lost",
    "E102": "Flow sensor fault",
    "E203": "Hydraulic pressure low",
    "E305": "Motor overheating",
    "E404": "Telemetry timeout",
}
LOW_BATTERY_CODE = "W201"  # warning, not an error
LOW_BATTERY_THRESHOLD = 20  # percent

# Two devices are deliberately unreliable, so analytics have a pattern to find.
FAULTY_DEVICES = {"DEV-007": 6.0, "DEV-013": 4.0}  # device -> relative error weight

# --- Data-quality problems to inject ------------------------------------------
JOB_ISSUES = {
    "duplicate_exact": 10,  # rows that are exact copies of another job
    "duplicate_conflicting": 5,  # same job_id, different details
    "missing_operator_id": 25,
    "end_before_start": 10,  # start/end swapped
    "malformed_timestamp": 5,  # unparseable start or end time
    "missing_gps_records": 30,  # completed jobs with no GPS points at all
}
GPS_ISSUES = {
    "coords_out_of_range": 10,  # latitude/longitude outside valid ranges
    "coords_null_island": 10,  # (0, 0)
    "coords_swapped": 10,  # latitude and longitude swapped
    "coords_missing": 10,  # blank latitude/longitude
    "malformed_timestamp": 12,
    "epoch_timestamp": 8,  # 1970-01-01 placeholder value
}
DEVICE_LOG_ISSUES = {
    "error_records": 250,  # status ERROR with a fault code
    "malformed_timestamp": 10,
}

# Strings used to simulate broken timestamp values.
MALFORMED_TIMESTAMPS = ["2025-02-30 10:00:00", "2025-13-01 08:15:00", "N/A", "not recorded", "31/04/2025 25:61"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fmt(ts: pd.Series | pd.DatetimeIndex) -> pd.Series:
    """Format datetimes as ``YYYY-MM-DD HH:MM:SS`` strings (how they appear in CSV)."""
    return pd.Series(pd.to_datetime(ts)).dt.strftime(TIMESTAMP_FORMAT).to_numpy(dtype=object)


class _RowPicker:
    """Hand out row positions so each injected problem lands on its own row.

    Positions come from one random permutation, so every ``take`` returns
    rows that have never been returned before.
    """

    def __init__(self, rng: np.random.Generator, candidates: np.ndarray):
        self._pool = list(rng.permutation(candidates))

    def take(self, n: int) -> np.ndarray:
        if n > len(self._pool):
            raise ValueError(f"Cannot pick {n} rows; only {len(self._pool)} left.")
        picked, self._pool = self._pool[:n], self._pool[n:]
        return np.array(picked, dtype=int)


# ---------------------------------------------------------------------------
# Clean data generation
# ---------------------------------------------------------------------------


def generate_devices(rng: np.random.Generator) -> pd.DataFrame:
    """Create the device fleet. Each device belongs to one operator."""
    operator_ids = np.array([f"OP-{i:03d}" for i in range(1, N_OPERATORS + 1)])
    return pd.DataFrame(
        {
            "device_id": [f"DEV-{i:03d}" for i in range(1, N_DEVICES + 1)],
            "device_type": rng.choice(DEVICE_TYPES, size=N_DEVICES),
            # Each device has a different operator; 5 operators have no device of their own.
            "assigned_operator": rng.choice(operator_ids, size=N_DEVICES, replace=False),
        }
    )


def generate_jobs(rng: np.random.Generator, devices: pd.DataFrame, n_jobs: int) -> pd.DataFrame:
    """Create clean, unique jobs.

    The returned frame also has helper columns (prefixed ``_``) holding each
    job's true site centre and start/end datetimes. GPS generation uses them;
    they are dropped before saving.
    """
    # Usually a device's own operator runs the job; 10% of jobs use a borrowed device.
    device_idx = rng.integers(0, N_DEVICES, size=n_jobs)
    operators = devices["assigned_operator"].to_numpy()[device_idx].astype(object)
    borrowed = rng.random(n_jobs) < 0.10
    operators[borrowed] = rng.choice([f"OP-{i:03d}" for i in range(1, N_OPERATORS + 1)], size=borrowed.sum())

    # Site location: pick a region, then scatter around its centre.
    weights = np.array([r[3] for r in NZ_REGIONS])
    region_idx = rng.choice(len(NZ_REGIONS), size=n_jobs, p=weights / weights.sum())
    lat = np.array([NZ_REGIONS[i][1] for i in region_idx]) + rng.normal(0, REGION_SPREAD_DEG, n_jobs)
    lon = np.array([NZ_REGIONS[i][2] for i in region_idx]) + rng.normal(0, REGION_SPREAD_DEG, n_jobs)

    # Field size: right-skewed, most jobs 5-60 ha, a few large ones.
    area = np.clip(rng.lognormal(mean=np.log(22), sigma=0.75, size=n_jobs), 0.5, 400).round(2)

    status = rng.choice(JOB_STATUSES, size=n_jobs, p=JOB_STATUS_WEIGHTS)

    # Daytime start between 06:00 and 15:59 on a random day of the year.
    start = (
        pd.Timestamp(PERIOD_START)
        + pd.to_timedelta(rng.integers(0, PERIOD_DAYS, n_jobs), unit="D")
        + pd.to_timedelta(rng.integers(6, 16, n_jobs), unit="h")
        + pd.to_timedelta(rng.integers(0, 60, n_jobs), unit="min")
    )
    # Duration grows with area (about 1.5-3 min per hectare plus setup), capped at 10 h.
    # Jobs that stopped early ran for a fraction of that.
    minutes = np.clip(30 + area * rng.uniform(1.5, 3.0, n_jobs), 30, 600)
    minutes = np.where(status == "cancelled", minutes * rng.uniform(0.05, 0.2, n_jobs), minutes)
    minutes = np.where(np.isin(status, ["partial", "failed"]), minutes * rng.uniform(0.3, 0.8, n_jobs), minutes)
    end = start + pd.to_timedelta(np.round(minutes), unit="min")

    return pd.DataFrame(
        {
            "job_id": [f"JOB-{i:05d}" for i in range(1, n_jobs + 1)],
            "operator_id": operators,
            "customer_id": [f"CUST-{i:04d}" for i in rng.integers(1, N_CUSTOMERS + 1, n_jobs)],
            "device_id": devices["device_id"].to_numpy()[device_idx],
            "start_time": _fmt(start),
            "end_time": _fmt(end),
            "status": status,
            "area_hectares": area,
            "_lat": lat,
            "_lon": lon,
            "_start": start,
            "_end": end,
        }
    )


def generate_gps_records(
    rng: np.random.Generator, jobs: pd.DataFrame, n_records: int, jobs_without_gps: np.ndarray
) -> pd.DataFrame:
    """Create GPS points that trace each job's field in a back-and-forth pattern.

    Every job except those in ``jobs_without_gps`` gets at least 2 points.
    The rest of the points are shared out in proportion to job duration
    (longer jobs report more often). Timestamps are spaced evenly from job
    start to job end.
    """
    tracked = jobs.drop(index=jobs_without_gps).reset_index(drop=True)
    n_jobs = len(tracked)

    duration_s = (tracked["_end"] - tracked["_start"]).dt.total_seconds().to_numpy()
    counts = 2 + rng.multinomial(n_records - 2 * n_jobs, duration_s / duration_s.sum())

    # Expand to one row per GPS point; `frac` is how far through the job (0..1) the point is.
    job_pos = np.repeat(np.arange(n_jobs), counts)
    first_row = np.repeat(np.cumsum(counts) - counts, counts)
    frac = (np.arange(len(job_pos)) - first_row) / (np.repeat(counts, counts) - 1)

    # Back-and-forth pattern over a square field of the job's area.
    passes = 6
    t = frac * passes
    pass_no = np.minimum(np.floor(t), passes - 1)
    along = t - pass_no
    along = np.where(pass_no % 2 == 1, 1 - along, along)  # reverse direction every other pass
    across = (pass_no + 0.5) / passes

    centre_lat = tracked["_lat"].to_numpy()[job_pos]
    centre_lon = tracked["_lon"].to_numpy()[job_pos]
    side_km = np.sqrt(tracked["area_hectares"].to_numpy()[job_pos] / 100.0)  # 100 ha = 1 km^2
    side_lat_deg = side_km / 111.0
    side_lon_deg = side_km / (111.0 * np.cos(np.radians(centre_lat)))
    jitter = rng.normal(0, 0.00002, size=(2, len(job_pos)))  # roughly 2 m of receiver noise

    latitude = centre_lat + (across - 0.5) * side_lat_deg + jitter[0]
    longitude = centre_lon + (along - 0.5) * side_lon_deg + jitter[1]

    start = tracked["_start"].to_numpy()[job_pos]
    timestamp = start + pd.to_timedelta(np.round(frac * duration_s[job_pos]), unit="s")

    return pd.DataFrame(
        {
            "gps_id": [f"GPS-{i:06d}" for i in range(1, len(job_pos) + 1)],
            "job_id": tracked["job_id"].to_numpy()[job_pos],
            "latitude": latitude.round(6),
            "longitude": longitude.round(6),
            "timestamp": _fmt(timestamp),
        }
    )


def generate_device_logs(rng: np.random.Generator, devices: pd.DataFrame, n_logs: int) -> pd.DataFrame:
    """Create device health logs (battery level, status and fault codes).

    Every log starts with status ``OK``. Logs with battery below
    ``LOW_BATTERY_THRESHOLD`` become ``WARNING`` with code ``W201``. ERROR
    records are added later by ``inject_device_log_issues``.
    """
    device_ids = devices["device_id"].to_numpy()
    seconds = rng.integers(0, PERIOD_DAYS * 24 * 3600, n_logs)
    timestamp = pd.Timestamp(PERIOD_START) + pd.to_timedelta(seconds, unit="s")

    # Battery mostly healthy (Beta distribution skews high); a few readings are low.
    battery = np.round(5 + 95 * rng.beta(4, 1.6, n_logs)).astype(int)
    low = battery < LOW_BATTERY_THRESHOLD

    logs = pd.DataFrame(
        {
            "device_id": rng.choice(device_ids, size=n_logs),
            "_ts": timestamp,
            "battery": battery,
            "status": np.where(low, "WARNING", "OK").astype(object),
            "error_code": np.where(low, LOW_BATTERY_CODE, None).astype(object),
        }
    )
    # Order logs by time per device, the way a telemetry export would be.
    logs = logs.sort_values(["device_id", "_ts"], kind="stable").reset_index(drop=True)
    logs.insert(0, "log_id", [f"LOG-{i:05d}" for i in range(1, n_logs + 1)])
    logs.insert(2, "timestamp", _fmt(logs.pop("_ts")))
    return logs


# ---------------------------------------------------------------------------
# Data-quality problem injection
# ---------------------------------------------------------------------------


def inject_job_issues(rng: np.random.Generator, jobs: pd.DataFrame, picker: _RowPicker) -> tuple[pd.DataFrame, dict]:
    """Add missing operators, bad timestamps and duplicate job IDs.

    ``picker`` must be the same one used to choose the missing-GPS jobs, so
    no job gets more than one problem. Returns the modified jobs and a
    manifest of affected job IDs.
    """
    jobs = jobs.copy()
    manifest: dict[str, list[str]] = {}

    rows = picker.take(JOB_ISSUES["missing_operator_id"])
    jobs.loc[rows, "operator_id"] = None
    manifest["missing_operator_id"] = jobs.loc[rows, "job_id"].tolist()

    rows = picker.take(JOB_ISSUES["end_before_start"])
    jobs.loc[rows, ["start_time", "end_time"]] = jobs.loc[rows, ["end_time", "start_time"]].to_numpy()
    manifest["end_before_start"] = jobs.loc[rows, "job_id"].tolist()

    rows = picker.take(JOB_ISSUES["malformed_timestamp"])
    for row in rows:
        column = rng.choice(["start_time", "end_time"])
        jobs.loc[row, column] = rng.choice(MALFORMED_TIMESTAMPS)
    manifest["malformed_timestamp"] = jobs.loc[rows, "job_id"].tolist()

    # Duplicates are copies of jobs that have no other problem. They are added as
    # extra rows, so every GPS record still points at a real job.
    exact_src = picker.take(JOB_ISSUES["duplicate_exact"])
    conflict_src = picker.take(JOB_ISSUES["duplicate_conflicting"])
    exact = jobs.loc[exact_src].copy()
    conflicting = jobs.loc[conflict_src].copy()
    conflicting["status"] = rng.choice(JOB_STATUSES, size=len(conflicting))
    conflicting["area_hectares"] = (conflicting["area_hectares"] * rng.uniform(0.5, 1.5, len(conflicting))).round(2)
    manifest["duplicate_exact"] = exact["job_id"].tolist()
    manifest["duplicate_conflicting"] = conflicting["job_id"].tolist()

    # Put each duplicate at a random position so it is not obvious at the end of the file.
    combined = pd.concat([jobs, exact, conflicting], ignore_index=True)
    sort_key = np.concatenate([np.arange(len(jobs)), rng.uniform(0, len(jobs), len(exact) + len(conflicting))])
    combined = combined.iloc[np.argsort(sort_key, kind="stable")].reset_index(drop=True)
    return combined, manifest


def inject_gps_issues(rng: np.random.Generator, gps: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Add invalid coordinates and invalid timestamps to GPS records."""
    gps = gps.copy()
    gps["timestamp"] = gps["timestamp"].astype(object)
    picker = _RowPicker(rng, np.arange(len(gps)))
    manifest: dict[str, list[str]] = {}

    rows = picker.take(GPS_ISSUES["coords_out_of_range"])
    half = len(rows) // 2
    gps.loc[rows[:half], "latitude"] = rng.uniform(91, 180, half).round(6) * rng.choice([-1, 1], half)
    gps.loc[rows[half:], "longitude"] = rng.uniform(181, 360, len(rows) - half).round(6)
    manifest["coords_out_of_range"] = gps.loc[rows, "gps_id"].tolist()

    rows = picker.take(GPS_ISSUES["coords_null_island"])
    gps.loc[rows, ["latitude", "longitude"]] = 0.0
    manifest["coords_null_island"] = gps.loc[rows, "gps_id"].tolist()

    rows = picker.take(GPS_ISSUES["coords_swapped"])
    gps.loc[rows, ["latitude", "longitude"]] = gps.loc[rows, ["longitude", "latitude"]].to_numpy()
    manifest["coords_swapped"] = gps.loc[rows, "gps_id"].tolist()

    rows = picker.take(GPS_ISSUES["coords_missing"])
    gps.loc[rows, ["latitude", "longitude"]] = np.nan
    manifest["coords_missing"] = gps.loc[rows, "gps_id"].tolist()

    rows = picker.take(GPS_ISSUES["malformed_timestamp"])
    gps.loc[rows, "timestamp"] = rng.choice(MALFORMED_TIMESTAMPS + [""], size=len(rows))
    manifest["malformed_timestamp"] = gps.loc[rows, "gps_id"].tolist()

    rows = picker.take(GPS_ISSUES["epoch_timestamp"])
    gps.loc[rows, "timestamp"] = "1970-01-01 00:00:00"
    manifest["epoch_timestamp"] = gps.loc[rows, "gps_id"].tolist()

    return gps, manifest


def inject_device_log_issues(rng: np.random.Generator, logs: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Add device ERROR records (more on the faulty devices) and malformed timestamps."""
    logs = logs.copy()
    logs["timestamp"] = logs["timestamp"].astype(object)
    manifest: dict[str, list[str]] = {}

    # ERROR records: faulty devices are more likely to be chosen.
    weights = logs["device_id"].map(FAULTY_DEVICES).fillna(1.0).to_numpy()
    rows = rng.choice(len(logs), size=DEVICE_LOG_ISSUES["error_records"], replace=False, p=weights / weights.sum())
    logs.loc[rows, "status"] = "ERROR"
    logs.loc[rows, "error_code"] = rng.choice(list(ERROR_CODES), size=len(rows))
    manifest["error_records"] = logs.loc[rows, "log_id"].tolist()

    # Malformed timestamps go only on rows that are not ERROR records.
    picker = _RowPicker(rng, np.setdiff1d(np.arange(len(logs)), rows))
    rows = picker.take(DEVICE_LOG_ISSUES["malformed_timestamp"])
    logs.loc[rows, "timestamp"] = rng.choice(MALFORMED_TIMESTAMPS, size=len(rows))
    manifest["malformed_timestamp"] = logs.loc[rows, "log_id"].tolist()

    return logs, manifest


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def generate_all(seed: int = DEFAULT_SEED) -> tuple[dict[str, pd.DataFrame], dict]:
    """Generate every dataset in memory.

    Returns ``(datasets, manifest)``. ``datasets`` maps a file stem
    (``"jobs"``, ``"gps_records"``, ...) to its DataFrame. ``manifest``
    describes every injected problem. Nothing is written to disk, so tests
    can call this function directly.
    """
    rng = np.random.default_rng(seed)

    devices = generate_devices(rng)

    n_duplicates = JOB_ISSUES["duplicate_exact"] + JOB_ISSUES["duplicate_conflicting"]
    jobs = generate_jobs(rng, devices, N_JOBS - n_duplicates)

    # Jobs that will have no GPS: completed jobs (they should have GPS). The
    # same picker is reused for job issues, so these rows get no other problem.
    picker = _RowPicker(rng, np.flatnonzero(jobs["status"].to_numpy() == "completed"))
    no_gps_rows = picker.take(JOB_ISSUES["missing_gps_records"])
    gps = generate_gps_records(rng, jobs, N_GPS_RECORDS, no_gps_rows)

    # The remaining job problems can land on any job that has not been picked yet.
    picker = _RowPicker(rng, np.setdiff1d(np.arange(len(jobs)), no_gps_rows))
    jobs_out, job_manifest = inject_job_issues(rng, jobs, picker)
    job_manifest = {"missing_gps_records": jobs.loc[no_gps_rows, "job_id"].tolist(), **job_manifest}

    gps_out, gps_manifest = inject_gps_issues(rng, gps)
    logs_out, log_manifest = inject_device_log_issues(rng, generate_device_logs(rng, devices, N_DEVICE_LOGS))

    jobs_out = jobs_out.drop(columns=["_lat", "_lon", "_start", "_end"])

    datasets = {"devices": devices, "jobs": jobs_out, "gps_records": gps_out, "device_logs": logs_out}
    manifest = {
        "seed": seed,
        "row_counts": {name: len(df) for name, df in datasets.items()},
        "valid_coordinate_bounds": NZ_BOUNDS,
        "faulty_devices": list(FAULTY_DEVICES),
        "issues": {"jobs": job_manifest, "gps_records": gps_manifest, "device_logs": log_manifest},
    }
    return datasets, manifest


def save_datasets(datasets: dict[str, pd.DataFrame], manifest: dict, output_dir: Path) -> list[Path]:
    """Write each dataset to ``<output_dir>/<name>.csv`` and save the manifest as JSON."""
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, df in datasets.items():
        path = output_dir / f"{name}.csv"
        df.to_csv(path, index=False, lineterminator="\n")
        written.append(path)
    manifest_path = output_dir / "data_quality_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    written.append(manifest_path)
    return written


def main(argv: list[str] | None = None) -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="Generate synthetic FieldOps Intelligence datasets.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"random seed (default {DEFAULT_SEED})")
    parser.add_argument(
        "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="folder for the CSV files (default data/raw)"
    )
    args = parser.parse_args(argv)

    datasets, manifest = generate_all(args.seed)
    paths = save_datasets(datasets, manifest, args.output_dir)

    print(f"Generated FieldOps data with seed {args.seed}:")
    for path in paths:
        rows = manifest["row_counts"].get(path.stem)
        print(f"  {path}" + (f"  ({rows:,} rows)" if rows is not None else ""))
    print("Injected data-quality issues:")
    for dataset, issues in manifest["issues"].items():
        for issue, ids in issues.items():
            print(f"  {dataset:<12} {issue:<24} {len(ids):>4}")


if __name__ == "__main__":
    main()
