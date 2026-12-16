# Data Dictionary

Every column in every FieldOps Intelligence dataset: what it means, its type, the values it may hold, how it is
generated, and which rules check it.

> All data is **synthetic**, produced by `src/data_generation/generate_data.py` with seed `42`. The same seed always
> produces identical files. No real customers, operators, devices or locations are involved.

**Contents**

- [Overview](#overview)
- [Conventions](#conventions)
- [devices](#devices)
- [jobs](#jobs)
- [gps_records](#gps_records)
- [device_logs](#device_logs)
- [Derived fields used in analytics](#derived-fields-used-in-analytics)
- [Cleaning](#cleaning)
- [Supporting files](#supporting-files)
- [Validation rule reference](#validation-rule-reference)

---

## Overview

| Dataset | File | One row is… | Raw rows | Rows after cleaning¹ |
|---|---|---|---:|---:|
| `devices` | `data/raw/devices.csv` | a field device | 20 | 20 |
| `jobs` | `data/raw/jobs.csv` | a field job (one piece of work for one customer) | 1,000 | 975 |
| `gps_records` | `data/raw/gps_records.csv` | one GPS fix recorded during a job | 20,000 | 19,734 |
| `device_logs` | `data/raw/device_logs.csv` | one health / telemetry reading from a device | 5,000 | 4,990 |

¹ After `python -m src.pipeline`. These cleaned rows (in `data/processed/`) are exactly what the database holds. The
difference is rows cleaning excluded; each is listed with its reason in `data/processed/cleaning_excluded.csv`.
See [Cleaning](#cleaning).

### How the tables relate

```mermaid
erDiagram
    devices ||--o{ jobs : "used for"
    devices ||--o{ device_logs : "reports"
    jobs ||--o{ gps_records : "tracked by"

    devices {
        TEXT device_id PK
        TEXT device_type
        TEXT assigned_operator
    }
    jobs {
        TEXT job_id PK
        TEXT operator_id
        TEXT customer_id
        TEXT device_id FK
        TEXT start_time
        TEXT end_time
        TEXT status
        REAL area_hectares
    }
    gps_records {
        TEXT gps_id PK
        TEXT job_id FK
        REAL latitude
        REAL longitude
        TEXT timestamp
    }
    device_logs {
        TEXT log_id PK
        TEXT device_id FK
        TEXT timestamp
        INTEGER battery
        TEXT status
        TEXT error_code
    }
```

- A **device** can be used for many **jobs** and writes many **device logs**.
- A **job** has zero or more **GPS records**. Zero means there is no evidence the work happened where it was recorded
  (see *Missing GPS evidence*).
- `operator_id`, `assigned_operator` and `customer_id` are plain attributes, not foreign keys: there are no operator or
  customer tables.
- In the database, foreign keys use `ON DELETE/UPDATE RESTRICT`: a parent row cannot be removed or renamed while
  child rows point at it.

---

## Conventions

| Topic | Convention |
|---|---|
| **IDs** | Prefix + zero-padded number: `DEV-001`, `JOB-00001`, `GPS-000001`, `LOG-00001`, `OP-001`, `CUST-0001`. Compared after trimming spaces; letter case matters (`job-00001` ≠ `JOB-00001`). |
| **Timestamps** | Text in exactly `YYYY-MM-DD HH:MM:SS` (24-hour clock), e.g. `2025-03-01 08:00:00`. New Zealand local time, no time-zone offset. Other formats (`2025-03-01T08:00:00`, `01/03/2025`, `2025-03-01 8:00:00`) are invalid. |
| **Plausible dates** | A valid timestamp must also fall between `2020-01-01 00:00:00` and the time of the check. Earlier values (e.g. the `1970-01-01` Unix-epoch placeholder) are flagged as placeholders or clock resets. All generated activity is in calendar year 2025. |
| **Missing values** | An empty cell, or a value of only spaces or tabs, counts as **blank**. Text such as `N/A` or `not recorded` is **not** blank: it is kept as-is and reported as an invalid value. |
| **CSV reading** | Raw files are read with every column as text (`dtype=str`), so the checks see exactly what was written. |
| **Coordinates** | Decimal degrees (WGS 84), 6 decimal places (about 0.1 m). Southern latitudes are negative. |
| **Severity** | Each validation rule has a severity: **critical** (breaks keys or relationships), **high** (the record can't be used for its main purpose), **medium** (one implausible measurement), **low** (informational). |

**Type column notation:** `CSV → SQLite`. The CSV is always text; SQLite tables are `STRICT`, so a value that doesn't
match the column type is rejected rather than stored.

---

## devices

The fleet of field devices. One row per device. Primary key: `device_id`.

| Column | Type | Required | Description | Valid values / format | Example |
|---|---|:---:|---|---|---|
| `device_id` | text → `TEXT` | ✔ | Unique device identifier. | `DEV-001` … `DEV-020`. Must be unique. | `DEV-001` |
| `device_type` | text → `TEXT` | ✔ | Kind of equipment. | `Sprayer drone`, `Tractor GPS unit`, `Spreader controller`, `Handheld GPS` | `Sprayer drone` |
| `assigned_operator` | text → `TEXT` | ✔ | Operator who normally uses the device. | `OP-001` … `OP-025`. Each device has a different operator. | `OP-019` |

**Generation:** 20 devices. Types are drawn at random (currently 6 Handheld GPS, 6 Spreader controller, 5 Sprayer
drone, 3 Tractor GPS unit). Each device gets a different operator, so 5 of the 25 operators have no device of their
own.

**Planted problems:** none. `devices` is the clean reference table.

**Rules:** duplicate `device_id` (critical); blank required field (high). Database: primary key, `NOT NULL` on all
columns.

---

## jobs

One row per field job, such as spraying or spreading a block of land for a customer. Primary key: `job_id`.

| Column | Type | Required | Description | Valid values / format | Example |
|---|---|:---:|---|---|---|
| `job_id` | text → `TEXT` | ✔ | Unique job identifier. | `JOB-00001` … `JOB-00985`. Must be unique. | `JOB-00001` |
| `operator_id` | text → `TEXT` | ✔ in validation · nullable in DB² | Operator who carried out the job. | `OP-001` … `OP-025` | `OP-022` |
| `customer_id` | text → `TEXT` | ✔ | Customer the work was done for. | `CUST-0001` … `CUST-0120` | `CUST-0094` |
| `device_id` | text → `TEXT` | ✔ | Device used. **Foreign key → `devices.device_id`.** | An existing `device_id` | `DEV-014` |
| `start_time` | text → `TEXT` | ✔ | When the job started. | Timestamp format, plausible window. Generated starts are between 06:00 and 15:59. | `2025-10-06 09:58:00` |
| `end_time` | text → `TEXT` | ✔ | When the job ended. | Timestamp format, plausible window, and **not earlier than `start_time`** (equal is allowed). | `2025-10-06 11:07:00` |
| `status` | text → `TEXT` | ✔ | Outcome of the job. | `completed` · `partial` (stopped part-way) · `cancelled` (stopped almost immediately) · `failed` | `completed` |
| `area_hectares` | decimal text → `REAL` | ✔ | Area treated, in hectares. | Number **> 0**, 2 decimal places. Generated range 0.5–400; the cleaned data holds 2.08–250.13 (mean about 28.8). | `18.0` |

² A missing `operator_id` is reported by validation (high severity) because the job can't be credited to anyone.
The database still accepts the job, because it is a real job with real GPS evidence. In the dashboard these jobs are
grouped as **`(unassigned)`**.

**Generation:**

- **Location** (not stored as a column): each job is placed in one of 8 NZ farming regions (Waikato, Canterbury,
  Manawatu-Whanganui, Southland, Otago, Hawke's Bay, Taranaki, Northland), scattered around the region's centre. Its
  GPS points are drawn there.
- **Operator:** usually the device's assigned operator; about 10% of jobs use a borrowed device, run by a random
  operator.
- **Status mix:** about 82% completed, 7% partial, 6% cancelled, 5% failed. In the cleaned data: 805 / 80 / 43 / 47.
- **Area:** right-skewed (log-normal); most jobs are 5–60 ha, with a few large ones.
- **Duration** (`end_time − start_time`): 30 minutes of setup plus 1.5–3 minutes per hectare, capped at 10 hours.
  Partial and failed jobs run 30–80% of that, cancelled jobs 5–20%. Range in the data: 3–600 minutes.

**Planted problems (raw file only):**

| Problem | Rows | Columns affected | What cleaning does |
|---|---:|---|---|
| Exact duplicate rows | 10 | every column identical to another row | 🚫 extra copy excluded, first copy kept |
| Conflicting duplicates (same `job_id`, different values) | 5 | `status`, `area_hectares` | 🚫 both copies excluded (correct one unknown) |
| Missing operator | 25 | `operator_id` blank | ✔ kept, shown as `(unassigned)` |
| End before start (times swapped) | 10 | `start_time`, `end_time` | 🔧 times swapped back |
| Malformed timestamp | 5 | `start_time` or `end_time`, e.g. `2025-02-30 10:00:00`, `N/A`, `31/04/2025 25:61` | 🚫 excluded |
| Completed job with no GPS points | 30 | none in this table; the job simply has no `gps_records` | ✔ kept; reported on GPS Monitoring |

Each problem is planted on a different job, so problems never overlap.

**Rules:** duplicate `job_id` (critical; every copy is flagged); unknown `device_id` (critical); blank required field
(high); invalid or implausible timestamp (high); end before start (high). Database: primary key, foreign key,
`NOT NULL` (except `operator_id`), `ck_jobs_start_time_format`, `ck_jobs_end_time_format`, `ck_jobs_time_order`,
`ck_jobs_status`, `ck_jobs_area_positive`.

---

## gps_records

GPS fixes recorded while a job was running: the evidence of where and when the work happened. Primary key: `gps_id`.

| Column | Type | Required | Description | Valid values / format | Example |
|---|---|:---:|---|---|---|
| `gps_id` | text → `TEXT` | ✔ | Unique GPS fix identifier. | `GPS-000001` … `GPS-020000`. Must be unique. | `GPS-000001` |
| `job_id` | text → `TEXT` | ✔ | Job being tracked. **Foreign key → `jobs.job_id`.** | An existing `job_id` | `JOB-00001` |
| `latitude` | decimal text → `REAL` | ✔ | North–south position, decimal degrees. | Numeric, −90 to 90. Operating area: **−47.5 to −34.0** (NZ). | `-35.604394` |
| `longitude` | decimal text → `REAL` | ✔ | East–west position, decimal degrees. | Numeric, −180 to 180. Operating area: **166.0 to 178.8** (NZ). | `174.481954` |
| `timestamp` | text → `TEXT` | ✔ | When the fix was recorded. | Timestamp format, plausible window. Generated points fall between the job's start and end. | `2025-10-06 09:58:00` |

**Coordinate rules**, checked in this order; each point gets the first reason that fits:

1. **Not numeric:** latitude or longitude can't be read as a number.
2. **Swapped:** the pair lies inside NZ only when latitude and longitude are exchanged (e.g. `174.76, -36.85`).
3. **`(0, 0)`, "Null Island":** the default many receivers report when they have no fix.
4. **Off the globe:** latitude outside −90..90 or longitude outside −180..180.
5. **Outside the operating area:** a real place, but not in New Zealand (e.g. Sydney, `-33.87, 151.21`).

**Generation:** every job except the 30 "no GPS" jobs gets at least 2 points. The remaining points are shared out in
proportion to job duration, so longer jobs report more often (2–143 points per job, mean about 21). Points trace a
back-and-forth pattern of 6 passes over a square field sized to the job's area, with about 2 m of random receiver
noise. Timestamps are spaced evenly from job start to job end.

**Planted problems (raw file only):**

| Problem | Rows | Columns affected | What cleaning does |
|---|---:|---|---|
| Coordinates off the globe | 10 | `latitude` (91–180, either sign) or `longitude` (181–360) | 🚫 excluded |
| `(0, 0)` placeholder | 10 | `latitude`, `longitude` | 🚫 excluded |
| Latitude and longitude swapped | 10 | `latitude`, `longitude` | 🔧 swapped back |
| Blank coordinates | 10 | `latitude` and `longitude` both blank | 🚫 excluded |
| Malformed timestamp | 12 | `timestamp`: 8 unparseable values plus 4 blanks (reported as *missing*, not *invalid*) | 🚫 excluded |
| `1970-01-01 00:00:00` placeholder | 8 | `timestamp` | 🚫 excluded |

Cleaning also excludes the 216 GPS points that belong to the 15 excluded jobs: with no job to attach them to, they
can't be used.

**Rules:** duplicate `gps_id` (critical); unknown `job_id` (critical); blank required field (high); invalid
coordinates (high); invalid or implausible timestamp (high). Database: primary key, foreign key, `NOT NULL`,
`ck_gps_latitude_range`, `ck_gps_longitude_range`, `ck_gps_timestamp_format`.

> **Note:** the database alone checks *ranges and formats*, not *plausibility*. `(0, 0)` points and `1970-01-01`
> timestamps would pass its checks, so the pipeline relies on cleaning to remove them first. (A raw import with
> `--skip-invalid` would store them; the GPS Monitoring page would then flag them.) Swapped NZ points fail the
> database's latitude range check (latitude ≈ 175).

---

## device_logs

Health and telemetry readings sent by devices. Primary key: `log_id`.

| Column | Type | Required | Description | Valid values / format | Example |
|---|---|:---:|---|---|---|
| `log_id` | text → `TEXT` | ✔ | Unique log identifier. | `LOG-00001` … `LOG-05000`. Must be unique. | `LOG-00001` |
| `device_id` | text → `TEXT` | ✔ | Device that sent the log. **Foreign key → `devices.device_id`.** | An existing `device_id` | `DEV-001` |
| `timestamp` | text → `TEXT` | ✔ | When the reading was taken. | Timestamp format, plausible window | `2025-01-02 07:41:02` |
| `battery` | integer text → `INTEGER` | ✔ | Battery charge, percent. | Whole number **0–100**. Validation accepts decimals in range; the database requires a whole number. | `35` |
| `status` | text → `TEXT` | ✔ | Device health at the time of the reading. | `OK`, `WARNING`, `ERROR`. **Uppercase**: queries must compare with `'ERROR'`, not `'error'`. | `OK` |
| `error_code` | text → `TEXT` | Only when status isn't `OK` | Fault or warning code. | Blank when `status = OK`; required for `WARNING` and `ERROR`. See codes below. | `E101` |

**Error and warning codes**

| Code | Status | Meaning |
|---|---|---|
| `E101` | ERROR | GPS signal lost |
| `E102` | ERROR | Flow sensor fault |
| `E203` | ERROR | Hydraulic pressure low |
| `E305` | ERROR | Motor overheating |
| `E404` | ERROR | Telemetry timeout |
| `W201` | WARNING | Low battery (reading below 20%) |

**Generation:** 5,000 readings at random times across 2025, sorted by device and time (as a telemetry export would
be). Battery is skewed towards healthy values (range in the data 13–100, mean about 73). A reading below 20%
becomes `WARNING` / `W201`. Then 250 readings are turned into `ERROR` records with a random `E` code.
**`DEV-007` and `DEV-013` are deliberately faulty**: they are 6× and 4× more likely to receive an error. The
dashboard flags exactly these two for investigation. In the database: 4,732 OK, 8 WARNING, 250 ERROR.

**Planted problems (raw file only):**

| Problem | Rows | Columns affected | What cleaning does |
|---|---:|---|---|
| Malformed timestamp | 10 | `timestamp` (never on an ERROR row) | 🚫 excluded |

The 250 ERROR records are realistic device faults, not data-quality problems.

**Rules:** duplicate `log_id` (critical); unknown `device_id` (critical); blank required field (high; `error_code` is
optional); invalid or implausible timestamp (high); battery not numeric or outside 0–100 (medium). Database: primary
key, foreign key, `NOT NULL`, `ck_logs_timestamp_format`, `ck_logs_battery_range`, `ck_logs_status`,
`ck_logs_error_code` (`error_code` blank exactly when `status = 'OK'`).

---

## Derived fields used in analytics

These fields are not stored. `src/analytics/queries.py` calculates them, and the dashboard shows them.

| Field | Defined as | Used in |
|---|---|---|
| `duration_minutes` | `(julianday(end_time) − julianday(start_time)) × 1440` | Job durations, average duration, operational hours |
| `operational_hours` | Sum of `duration_minutes` of the selected jobs ÷ 60 | Overview KPI |
| `avg_duration_minutes` | Mean `duration_minutes` of **completed** jobs only | Overview KPI, operator table |
| `completion_rate` | completed jobs ÷ all jobs (none when there are no jobs) | Overview, completion rate by operator |
| `times_median` / long-running job | A completed job is **longer than expected** when its duration is more than **2×** the median completed duration in the selection | Job Analytics |
| `gps_points` | Number of `gps_records` for a job (0 = **missing GPS evidence**) | GPS Monitoring |
| `error_rate` | A device's `ERROR` logs ÷ its logs | Device Monitoring |
| `needs_investigation` | `error_rate` ≥ **2×** the fleet error rate **and** at least **5** errors | Device Monitoring |
| `low_battery_readings` | Readings with `battery` ≤ **20** | Device Monitoring |
| `period_start` | Start of the day, week (**Monday**) or month a record falls in | Trend charts |

The thresholds are constants at the top of `queries.py` (`LONG_JOB_MULTIPLIER`, `ERROR_RATE_FLAG_MULTIPLIER`,
`MIN_ERRORS_TO_FLAG`, `LOW_BATTERY_THRESHOLD`).

---

## Cleaning

`src/processing/clean_data.py`, run by `python -m src.pipeline`, turns the raw CSVs into cleaned CSVs in
`data/processed/` with the **same columns**. Every raw row ends up in exactly one of three places: kept unchanged,
kept and fixed (logged cell by cell), or excluded (logged with a reason). The raw files are never modified.

| Rule | Action | Applies to | When |
|---|---|---|---|
| `trim_whitespace` | 🔧 fix | every text column | Spaces around a value are removed; a value of only spaces becomes blank |
| `normalise_status_case` | 🔧 fix | `jobs.status`, `device_logs.status` | A known status in the wrong case (`Completed`, `error`) |
| `swap_start_end` | 🔧 fix | `jobs.start_time`, `jobs.end_time` | Both valid, but end is before start |
| `swap_lat_lon` | 🔧 fix | `gps_records.latitude`, `longitude` | The pair is inside NZ only when exchanged |
| `round_battery` | 🔧 fix | `device_logs.battery` | A decimal reading within 0–100 (rounded half up) |
| `exact_duplicate` | 🚫 exclude | all | Identical copy of an earlier row; the first copy is kept |
| `conflicting_duplicate` | 🚫 exclude | all | Same ID with different values: every copy is excluded |
| `missing_required_field` | 🚫 exclude | all | A required value is blank (except `jobs.operator_id`, `device_logs.error_code`) |
| `invalid_timestamp` | 🚫 exclude | every timestamp column | Unreadable, impossible, before 2020, or in the future |
| `invalid_status` | 🚫 exclude | `jobs.status`, `device_logs.status` | Not an allowed value, even ignoring case |
| `invalid_area` | 🚫 exclude | `jobs.area_hectares` | Not a number greater than 0 |
| `invalid_coordinates` | 🚫 exclude | `gps_records.latitude`, `longitude` | Still invalid after any swap is fixed |
| `invalid_battery` | 🚫 exclude | `device_logs.battery` | Not a number, or outside 0–100 |
| `error_code_mismatch` | 🚫 exclude | `device_logs.error_code` | Set when status is `OK`, or blank when it isn't |
| `unknown_or_excluded_device_id` | 🚫 exclude | `jobs`, `device_logs` | The device doesn't exist or was excluded |
| `unknown_or_excluded_job_id` | 🚫 exclude | `gps_records` | The job doesn't exist or was excluded |

Detection reuses the validation engine's checks, so cleaning and validation always agree on what is wrong. The
pipeline then imports the cleaned files in **strict** mode: if the database refused even one row, nothing would be
committed. On the generated data: 20 rows fixed, 301 excluded, 0 refused by the database.

### `data/processed/cleaning_changes.csv`

One row per changed cell.

| Column | Description | Example |
|---|---|---|
| `dataset` | Dataset changed | `gps_records` |
| `record_id` | The row's primary key | `GPS-001856` |
| `row_index` | 0-based data row in the raw CSV | `1855` |
| `column` | Column changed | `latitude` |
| `old_value` | Value before (blank if it was blank) | `171.708597` |
| `new_value` | Value after | `-43.747384` |
| `rule` | Rule applied (see table above) | `swap_lat_lon` |

### `data/processed/cleaning_excluded.csv`

One row per excluded raw row.

| Column | Description | Example |
|---|---|---|
| `dataset` | Dataset the row came from | `jobs` |
| `record_id` | The row's primary key (`row:<n>` if it is blank) | `JOB-00485` |
| `row_index` | 0-based data row in the raw CSV | `64` |
| `rule` | Rule that excluded it | `conflicting_duplicate` |
| `reason` | Plain-language reason | `job_id 'JOB-00485' has conflicting copies (differ on status, area_hectares); correct one unknown` |

A child row whose parent was excluded says so, e.g. `GPS-002155`: `job_id 'JOB-00106' was excluded from jobs during
cleaning`.

### `data/processed/cleaning_summary.json`

Per dataset: `rows_in`, `rows_out`, `rows_excluded`, `rows_changed`, `cells_changed`; plus `changes_by_rule` and
`excluded_by_rule`.

---

## Supporting files

### `data/raw/data_quality_manifest.json`

Written by the generator. It records exactly which problems were planted, so validation can be checked against a
known answer.

| Key | Contents |
|---|---|
| `seed` | Random seed used (`42`) |
| `row_counts` | Rows written per dataset |
| `valid_coordinate_bounds` | NZ bounding box: `lat_min`, `lat_max`, `lon_min`, `lon_max` |
| `faulty_devices` | `["DEV-007", "DEV-013"]` |
| `issues.<dataset>.<problem>` | List of affected record IDs for each planted problem |

### `data/database/import_rejects.csv`

Only written by a direct raw import, `python -m src.database.db import --skip-invalid`, which bypasses cleaning. The
pipeline doesn't create it and removes an old copy, because its strict import has no rejections. One row per record
the database refused.

| Column | Description | Example |
|---|---|---|
| `table` | Target table | `jobs` |
| `row_index` | 0-based data row in the source CSV | `20` |
| `record_id` | The row's primary key | `JOB-00021` |
| `reason` | Plain-language reason | `end_time is earlier than start_time` |

A child row whose parent was rejected says so, e.g. GPS point `GPS-000517`: `job_id 'JOB-00021' does not exist in jobs.job_id (that jobs row
was rejected in this import)`.

### Validation issue table

`ValidationReport.issues()` in `src/validation/quality_checks.py` returns this table. The Data Quality page shows it,
and you can download it as CSV.

| Column | Description | Example |
|---|---|---|
| `dataset` | Dataset checked | `gps_records` |
| `check` | Rule that failed | `invalid_gps_coordinates` |
| `severity` | `critical`, `high`, `medium` or `low` | `high` |
| `record_id` | ID of the affected record (`row:<n>` if the ID itself is blank) | `GPS-001277` |
| `row_index` | 0-based data row in the source file | `1276` |
| `field` | Column(s) involved | `latitude/longitude` |
| `value` | The offending value, as text | `(0.0, 0.0)` |
| `reason` | Plain-language explanation | `coordinates are (0, 0): receiver placeholder with no GPS fix` |

---

## Validation rule reference

| Check | Applies to | Severity | Rule |
|---|---|---|---|
| `duplicate_ids` | all four datasets | critical | Each primary key appears once. Every copy is flagged, and the reason says whether the copies are identical or which columns differ. |
| `unknown_job_id` | `gps_records.job_id` | critical | Must exist in `jobs.job_id`. |
| `unknown_device_id` | `jobs.device_id`, `device_logs.device_id` | critical | Must exist in `devices.device_id`. |
| `missing_required_fields` | all four datasets | high | Required columns are not blank. One issue per blank field. |
| `invalid_timestamps` | `jobs.start_time`, `jobs.end_time`, `gps_records.timestamp`, `device_logs.timestamp` | high | Exact format, a real date and time, between 2020-01-01 and now. |
| `end_before_start` | `jobs` | high | `end_time` ≥ `start_time`. Compared only when both timestamps are valid. |
| `invalid_gps_coordinates` | `gps_records` | high | The five coordinate rules above. |
| `battery_out_of_range` | `device_logs.battery` | medium | Numeric, 0–100 inclusive. |

To avoid counting one problem twice, a blank value is reported **only** by `missing_required_fields`. The other checks
judge only values that are present.
