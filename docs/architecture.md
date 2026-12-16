# Architecture

How information moves through FieldOps Intelligence, what each stage is responsible for, and why it is built this
way. For the meaning of every column, see the [data dictionary](data_dictionary.md).

**Contents**

- [The flow at a glance](#the-flow-at-a-glance)
- [Stages](#stages)
- [Where each rule is enforced](#where-each-rule-is-enforced)
- [How the dashboard gets its data](#how-the-dashboard-gets-its-data)
- [Testing and CI](#testing-and-ci)
- [Design decisions](#design-decisions)
- [Known limits and how it would grow](#known-limits-and-how-it-would-grow)

---

## The flow at a glance

```text
Synthetic CSVs → Validation → Cleaning → SQLite database → SQL analytics → Streamlit dashboard
   (data/raw)    (reports)   (fixes + logs)  (strict import)   (queries.py)    (5 sections)
```

That is the main line. Two details are easy to miss:

1. **Validation doesn't rewrite the data. Cleaning acts on its findings.** The validation engine only reports. The
   cleaning step calls the same check functions to decide what to fix or exclude, so the two can never disagree about
   what is wrong.
2. **The dashboard reads from three places, not one:** the database (for all operational numbers), the validation
   engine run over the raw files (for the Data Quality page), and the cleaning logs (for what was fixed and excluded).

```mermaid
flowchart TB
    G["① Generate<br/>generate_data.py"] --> RAW[("data/raw<br/>4 CSVs + manifest")]
    RAW --> V["② Validate<br/>quality_checks.py"]
    RAW --> C["③ Clean<br/>clean_data.py"]
    V -. check functions .-> C
    C --> P[("data/processed<br/>cleaned CSVs + logs")]
    P --> I["④ Strict import<br/>db.py"]
    I --> DB[("fieldops.db")]
    DB --> Q["⑤ SQL analytics<br/>queries.py"]
    Q --> D["⑥ Dashboard<br/>dashboard/"]
    V -->|"raw-file report"| D
    P -->|"change + exclusion logs"| D
```

`src/pipeline.py` runs ③ and ④ as one command (`python -m src.pipeline`). ① is run on its own, because regenerating
data is a deliberate act, not part of every rebuild.

---

## Stages

### ① Generate: `src/data_generation/generate_data.py`

| | |
|---|---|
| **In** | A random seed (default `42`) |
| **Out** | `data/raw/devices.csv`, `jobs.csv`, `gps_records.csv`, `device_logs.csv`, and `data_quality_manifest.json` |
| **Does** | Builds clean, realistic data first (jobs in 8 NZ farming regions, back-and-forth GPS tracks, battery and fault logs), then **plants** a fixed set of problems on separate rows and records each one in the manifest. |

The manifest is the answer key: tests compare what validation and cleaning find against what was planted.
`generate_all()` returns everything in memory without touching disk, so tests can call it directly.

### ② Validate: `src/validation/quality_checks.py`

| | |
|---|---|
| **In** | Four DataFrames, read with every column as text (`load_raw_data`), so checks see exactly what was written |
| **Out** | A `ValidationReport`: 17 checks, each a `ValidationResult` with a pass/fail, a severity and an issue table (record ID, row, field, value, reason) |
| **Does** | Duplicate IDs, unknown references, missing required fields, invalid or implausible timestamps, end before start, invalid GPS coordinates, battery range |

Each check is a separate, reusable function. Validation never modifies its input. A blank value is reported only as
missing, so one problem is never counted twice.

### ③ Clean: `src/processing/clean_data.py`

| | |
|---|---|
| **In** | The raw DataFrames |
| **Out** | `data/processed/`: cleaned CSVs (same columns as raw), `cleaning_changes.csv`, `cleaning_excluded.csv`, `cleaning_summary.json` |
| **Does** | Applies fixes with exactly one correct answer (trim spaces, normalise status case, swap reversed start/end times or coordinates back, round decimal battery readings). Excludes everything else that is wrong, with a rule and a reason. |

Datasets are cleaned **parents first** (devices → jobs → GPS records and device logs). That way a child row whose
parent was excluded is caught, and its reason says so: *"job_id 'JOB-00106' was excluded from jobs during
cleaning"*. Every raw row ends up either kept or excluded, and each cleaned row keeps its raw row number as its index,
so any value can be traced back to the source file.

### ④ Store: `src/database/db.py`

| | |
|---|---|
| **In** | The cleaned CSVs |
| **Out** | `data/database/fieldops.db` |
| **Does** | Creates `STRICT` tables with primary keys, foreign keys (`RESTRICT`), `NOT NULL` and `CHECK` constraints (timestamp format, status values, coordinate and battery ranges, end ≥ start, error code matches status). Imports in one transaction. |

The pipeline imports in **strict** mode: if any row is refused, the whole import is rolled back, nothing is
committed, and the refused rows are written with their reasons to `import_rejects.csv`. Cleaning is meant to leave nothing to refuse, so a refusal means a bug, and it fails loudly
instead of quietly losing data. (A lenient `--skip-invalid` mode still exists for importing raw files directly; it
commits the valid rows and writes the refused ones to `import_rejects.csv`.)

### ⑤ Analyse: `src/analytics/queries.py`

| | |
|---|---|
| **In** | An open database connection and a `Filters` value (date range, operators, devices) |
| **Out** | pandas DataFrames or plain dicts |
| **Does** | KPIs, jobs by status/operator/customer/period, durations and long-running jobs, GPS points per job, jobs without GPS, routes, device health, error codes, battery readings |

All SQL lives here, and every value is a bound parameter. Thresholds (`LOW_BATTERY_THRESHOLD`,
`ERROR_RATE_FLAG_MULTIPLIER`, `MIN_ERRORS_TO_FLAG`, `LONG_JOB_MULTIPLIER`) are named constants at the top of the file.
The original standalone SQL queries are kept as headed constants too.

### ⑥ Present: `dashboard/`

| File | Responsibility |
|---|---|
| `app.py` | Layout only: sidebar navigation, filters, the five pages |
| `data.py` | The only file that loads data; calls `queries.py`, `quality_checks.py` and reads the cleaning logs, with caching |
| `charts.py` | Plotly figure builders (bars, lines, histogram, severity bars, route map) |
| `theme.py` | Colours, status and severity labels (each with an icon, never colour alone), Plotly template, CSS |

---

## Where each rule is enforced

The same rule is often enforced in more than one layer on purpose: validation **explains**, cleaning **acts**, and
the database **guarantees**.

| Rule | Validation | Cleaning | Database |
|---|:---:|:---:|:---:|
| Unique primary key | report every copy | drop exact copies, exclude conflicting ones | `PRIMARY KEY` |
| Parent exists (job → device, GPS → job, log → device) | report | exclude, saying whether the parent was excluded or missing | `FOREIGN KEY` |
| Required value present | report | exclude (except `operator_id`, `error_code`) | `NOT NULL` (except `operator_id`, `error_code`) |
| Timestamp format | report | exclude | `CHECK` |
| Timestamp plausible (2020 to now) | report | exclude | — |
| End not before start | report | **fix** (swap back) | `CHECK` |
| Coordinates in range | report | exclude | `CHECK` |
| Coordinates plausible (not 0,0; inside NZ) | report | exclude; **fix** if swapped | — |
| Battery 0–100 | report | exclude; **fix** decimals by rounding | `CHECK` (whole number) |
| Status allowed | — | exclude; **fix** letter case | `CHECK` |
| Error code matches status | — | exclude | `CHECK` |

The two "—" rows in the database column are why cleaning sits before the import: the database can check a
*format*, but not whether a well-formed value like `1970-01-01 00:00:00` or `(0, 0)` is believable.

---

## How the dashboard gets its data

```mermaid
flowchart TB
    subgraph Sources
        DB[("fieldops.db")]
        RAW[("data/raw")]
        P[("data/processed logs")]
    end
    DB --> Q["queries.py"] --> DATA["dashboard/data.py<br/>(cached)"]
    RAW --> V["quality_checks.py"] --> DATA
    P --> DATA
    DATA --> APP["app.py"] --> CH["charts.py + theme.py"]
```

- **Caching.** Results are cached with `st.cache_data`. The cache key includes each source file's modification
  time, so rebuilding the database or rerunning the pipeline is picked up without restarting the app.
- **Filters** are passed as one frozen `Filters` value straight into the query functions. The dashboard never
  filters or aggregates data itself.
- **Empty and missing data.** Every page handles no rows ("No records match the current filters"), an empty
  database, missing raw files and missing cleaning output with a message that says what to run.
- **Paths** can be overridden with `FIELDOPS_DB_PATH`, `FIELDOPS_RAW_DIR` and `FIELDOPS_PROCESSED_DIR`. The tests
  use these to point the app at temporary data.

---

## Testing and CI

Automated tests independently verify the validation, cleaning, database, analytics and dashboard layers. The
suite has 249 tests:

| File | Tests | Verifies |
|---|---:|---|
| `tests/test_validation.py` | 119 | Every rule at two levels: the validation engine and the database constraints |
| `tests/test_analytics.py` | 66 | Each query against hand-calculated answers; missing GPS evidence matched to the manifest; empty database |
| `tests/test_processing.py` | 50 | Each fix and exclusion; every raw row kept or excluded; identical files on every OS; planted problems resolved; cleaned data passes validation and imports with zero rejections; the pipeline |
| `tests/test_dashboard.py` | 14 | Every page renders through Streamlit's `AppTest`; KPIs match the data; filters; empty and missing data |

- **Isolation.** Tests build their own small datasets, temporary databases and folders. A session-wide guard
  (`conftest.py`) fingerprints `data/raw`, `data/processed` and `data/database` before the run and fails it if
  anything changed.
- **Known answers.** End-to-end tests generate the full dataset into a temp folder and compare results with the
  manifest, so "it found 30 jobs without GPS" means *the right* 30 jobs.
- **Tests that can fail.** The cleaning tests were checked by breaking the code on purpose (removing the rounding,
  disabling the coordinate swap) and confirming the right tests failed.
- **CI.** `.github/workflows/tests.yml` runs the suite on Python 3.12 and 3.13 for every push and pull request, with
  read-only permissions and no secrets. `.github/scripts/junit_summary.py` turns the results into a job summary and
  inline annotations on the failing test lines.

---

## Design decisions

| Decision | Why |
|---|---|
| Raw files are never modified | They are the evidence. Every later stage can be rerun from them. |
| Fix only what has exactly one correct answer | A swapped pair has one right repair. A conflicting duplicate or `N/A` timestamp does not, and a guess would look like real data. |
| Exclude with a reason, never drop silently | Someone has to follow up on bad records, and they can't follow up on what they can't see. |
| Cleaning reuses the validation checks | One definition of "wrong", so reports and actions can't drift apart. |
| Strict import after cleaning | Turns a cleaning bug into a loud failure instead of quiet data loss. |
| Keep jobs with no operator or no GPS | They are real jobs. The gaps are findings to report, not reasons to hide the work. |
| All logic outside the dashboard | Everything shown comes from a tested function, so the UI can't show a number the tests haven't checked. |
| SQLite with `STRICT` tables | Zero setup for a reviewer, with real constraint enforcement. |
| Everything as text on read | Validation sees `N/A` as `N/A`, not as a silently converted `NaN`. |

---

## Known limits and how it would grow

- **SQLite** suits one user and about 26,000 rows. The SQL is standard and isolated in `queries.py` and `db.py`, so
  moving to PostgreSQL would mostly be a connection and schema change.
- **Batch, not streaming.** The pipeline rebuilds everything from the raw files. Real telemetry would need
  incremental loads. The append mode in `db.py` and the per-row logs are the starting point.
- **Excluded rows are not estimated back in**, so totals slightly undercount activity. That is deliberate:
  estimates belong in a separate, labelled step, not mixed into the cleaned data.
- **Thresholds are simple rules** (2× the median, 2× the fleet error rate), chosen to be explainable. Statistical
  anomaly detection would be a separate analytics module.
