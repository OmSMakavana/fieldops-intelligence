"""
Tests for the data cleaning module (src/processing/clean_data.py).

The cleaning contract:

* certain fixes are applied and every changed cell is logged;
* anything uncertain is excluded with a rule and a reason, never dropped silently;
* every raw row is either kept or excluded (nothing lost);
* the cleaned data imports into the database with zero rejections.

Small cases use the fixture datasets from conftest.py. The end-to-end tests
generate the full synthetic dataset into pytest's temp folder, so the real
data/raw and data/processed folders are never touched.
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

from src.data_generation.generate_data import generate_all, save_datasets
from src.database import db
from src.processing import clean_data as cd
from src.validation import quality_checks as qc

AS_OF = pd.Timestamp("2026-01-01")


def clean(datasets) -> cd.CleaningResult:
    return cd.clean_datasets(datasets, as_of=AS_OF)


def set_value(df: pd.DataFrame, row: int, column: str, value) -> pd.DataFrame:
    out = df.copy()
    out[column] = out[column].astype(object)
    out.at[row, column] = value
    return out


def excluded_ids(result: cd.CleaningResult, dataset: str) -> list[str]:
    return list(result.excluded.loc[result.excluded["dataset"] == dataset, "record_id"])


def rules_for(result: cd.CleaningResult, record_id: str) -> set[str]:
    return set(result.changes.loc[result.changes["record_id"] == record_id, "rule"]) | set(
        result.excluded.loc[result.excluded["record_id"] == record_id, "rule"]
    )


# ===========================================================================
# Clean data passes through untouched
# ===========================================================================


class TestCleanInput:
    def test_valid_data_is_kept_without_changes(self, datasets):
        result = clean(datasets)

        assert result.changes.empty
        assert result.excluded.empty
        for name, df in datasets.items():
            pd.testing.assert_frame_equal(result.datasets[name], df, check_dtype=False)

    def test_input_frames_are_not_modified(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "status", " Completed ")
        before = {name: df.copy() for name, df in datasets.items()}

        clean(datasets)

        for name, df in datasets.items():
            pd.testing.assert_frame_equal(df, before[name])

    def test_cleaned_rows_keep_their_raw_row_number(self, datasets):
        datasets["jobs"] = pd.concat([datasets["jobs"], datasets["jobs"].iloc[[0]]], ignore_index=True)

        result = clean(datasets)

        assert list(result.datasets["jobs"].index) == [0, 1, 2]


# ===========================================================================
# Certain fixes: applied and logged
# ===========================================================================


class TestFixes:
    def test_surrounding_spaces_are_trimmed_and_logged(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 1, "customer_id", "  CUST-0002 ")

        result = clean(datasets)

        assert result.datasets["jobs"].at[1, "customer_id"] == "CUST-0002"
        change = result.changes.iloc[0]
        assert (change["record_id"], change["column"], change["rule"]) == ("JOB-00002", "customer_id", "trim_whitespace")
        assert change["old_value"] == "  CUST-0002 "

    @pytest.mark.parametrize("dataset, value, expected", [("jobs", "Completed", "completed"),
                                                           ("device_logs", "error", "ERROR")])
    def test_status_case_is_normalised(self, datasets, dataset, value, expected):
        row = 0 if dataset == "jobs" else 2
        datasets[dataset] = set_value(datasets[dataset], row, "status", value)

        result = clean(datasets)

        assert result.datasets[dataset].at[row, "status"] == expected
        assert list(result.changes["rule"]) == ["normalise_status_case"]

    def test_end_before_start_is_swapped_back(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "start_time", "2025-03-01 09:30:00")
        datasets["jobs"] = set_value(datasets["jobs"], 0, "end_time", "2025-03-01 08:00:00")

        result = clean(datasets)

        job = result.datasets["jobs"].loc[0]
        assert (job["start_time"], job["end_time"]) == ("2025-03-01 08:00:00", "2025-03-01 09:30:00")
        assert len(result.changes) == 2 and set(result.changes["column"]) == {"start_time", "end_time"}
        assert qc.check_end_before_start(result.datasets["jobs"]).passed

    def test_zero_duration_job_is_not_swapped(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "end_time", datasets["jobs"].at[0, "start_time"])

        assert clean(datasets).changes.empty

    def test_swapped_coordinates_are_swapped_back(self, datasets):
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "latitude", "174.7633")
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "longitude", "-36.8485")

        result = clean(datasets)

        point = result.datasets["gps_records"].loc[0]
        assert (point["latitude"], point["longitude"]) == ("-36.8485", "174.7633")
        assert rules_for(result, "GPS-000001") == {"swap_lat_lon"}

    @pytest.mark.parametrize("value, expected", [("50.4", "50"), ("50.5", "51"), ("99.6", "100"), ("0.2", "0")])
    def test_fractional_battery_is_rounded_half_up(self, datasets, value, expected):
        datasets["device_logs"] = set_value(datasets["device_logs"], 0, "battery", value)

        result = clean(datasets)

        assert result.datasets["device_logs"].at[0, "battery"] == expected
        assert rules_for(result, "LOG-00001") == {"round_battery"}

    def test_job_with_missing_operator_is_kept(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 2, "operator_id", None)

        result = clean(datasets)

        assert "JOB-00003" in set(result.datasets["jobs"]["job_id"])
        assert result.excluded.empty

    def test_healthy_log_without_error_code_is_kept(self, datasets):
        assert "LOG-00001" in set(clean(datasets).datasets["device_logs"]["log_id"])


# ===========================================================================
# Uncertain problems: excluded with a reason
# ===========================================================================


class TestExclusions:
    def test_exact_duplicate_keeps_first_copy(self, datasets):
        datasets["jobs"] = pd.concat([datasets["jobs"], datasets["jobs"].iloc[[0]]], ignore_index=True)

        result = clean(datasets)

        assert list(result.datasets["jobs"]["job_id"]) == ["JOB-00001", "JOB-00002", "JOB-00003"]
        row = result.excluded.iloc[0]
        assert (row["row_index"], row["rule"]) == (3, "exact_duplicate")

    def test_duplicate_differing_only_by_spaces_counts_as_exact(self, datasets):
        copy = datasets["jobs"].iloc[[0]].assign(job_id=" JOB-00001 ")
        datasets["jobs"] = pd.concat([datasets["jobs"], copy], ignore_index=True)

        result = clean(datasets)

        assert list(result.excluded["rule"]) == ["exact_duplicate"]

    def test_conflicting_duplicates_are_all_excluded(self, datasets):
        conflict = datasets["jobs"].iloc[[0]].assign(status="failed")
        datasets["jobs"] = pd.concat([datasets["jobs"], conflict], ignore_index=True)
        datasets["gps_records"] = datasets["gps_records"].iloc[2:]  # keep the example focused on jobs

        result = clean(datasets)

        assert "JOB-00001" not in set(result.datasets["jobs"]["job_id"])
        rows = result.excluded[result.excluded["dataset"] == "jobs"]
        assert len(rows) == 2 and set(rows["rule"]) == {"conflicting_duplicate"}
        assert "differ on status" in rows["reason"].iloc[0]

    @pytest.mark.parametrize("value", ["", "   ", None])
    def test_blank_required_field_is_excluded(self, datasets, value):
        datasets["jobs"] = set_value(datasets["jobs"], 1, "customer_id", value)
        datasets["gps_records"] = datasets["gps_records"][datasets["gps_records"]["job_id"] != "JOB-00002"]

        result = clean(datasets)

        assert excluded_ids(result, "jobs") == ["JOB-00002"]
        assert "missing_required_field" in set(result.excluded["rule"])

    @pytest.mark.parametrize("value", ["2025-02-30 10:00:00", "N/A", "1970-01-01 00:00:00", "2026-01-02 00:00:00"])
    def test_invalid_or_implausible_timestamp_is_excluded(self, datasets, value):
        datasets["device_logs"] = set_value(datasets["device_logs"], 1, "timestamp", value)

        result = clean(datasets)

        assert excluded_ids(result, "device_logs") == ["LOG-00002"]
        assert result.excluded.iloc[0]["rule"] == "invalid_timestamp"

    @pytest.mark.parametrize("lat, lon", [("0", "0"), ("95", "174.7"), ("-33.8688", "151.2093"), ("abc", "174.7")])
    def test_unrepairable_coordinates_are_excluded(self, datasets, lat, lon):
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "latitude", lat)
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "longitude", lon)

        result = clean(datasets)

        assert excluded_ids(result, "gps_records") == ["GPS-000001"]
        assert result.excluded.iloc[0]["rule"] == "invalid_coordinates"

    @pytest.mark.parametrize("value", ["-1", "101", "full"])
    def test_invalid_battery_is_excluded(self, datasets, value):
        datasets["device_logs"] = set_value(datasets["device_logs"], 0, "battery", value)

        result = clean(datasets)

        assert excluded_ids(result, "device_logs") == ["LOG-00001"]
        assert result.excluded.iloc[0]["rule"] == "invalid_battery"

    def test_unknown_job_status_is_excluded(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 2, "status", "in progress")
        datasets["gps_records"] = datasets["gps_records"].iloc[:3]

        result = clean(datasets)

        assert excluded_ids(result, "jobs") == ["JOB-00003"]
        assert "not one of completed" in result.excluded.iloc[0]["reason"]

    @pytest.mark.parametrize("row, status, code", [(0, "OK", "E101"), (2, "ERROR", None)])
    def test_error_code_must_match_status(self, datasets, row, status, code):
        datasets["device_logs"] = set_value(datasets["device_logs"], row, "status", status)
        datasets["device_logs"] = set_value(datasets["device_logs"], row, "error_code", code)

        result = clean(datasets)

        assert result.excluded.iloc[0]["rule"] == "error_code_mismatch"

    def test_gps_points_of_an_excluded_job_are_excluded_with_that_reason(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "start_time", "N/A")

        result = clean(datasets)

        orphans = result.excluded[result.excluded["dataset"] == "gps_records"]
        assert list(orphans["record_id"]) == ["GPS-000001", "GPS-000002"]
        assert orphans["reason"].str.contains("excluded from jobs during cleaning").all()

    def test_gps_point_for_job_that_never_existed_says_so(self, datasets):
        datasets["gps_records"] = set_value(datasets["gps_records"], 3, "job_id", "JOB-99999")

        result = clean(datasets)

        assert result.excluded.iloc[0]["reason"] == "job_id 'JOB-99999' not found in jobs"

    def test_log_for_unknown_device_is_excluded(self, datasets):
        datasets["device_logs"] = set_value(datasets["device_logs"], 0, "device_id", "DEV-404")

        assert excluded_ids(clean(datasets), "device_logs") == ["LOG-00001"]


# ===========================================================================
# End to end on the full synthetic dataset
# ===========================================================================


@pytest.fixture(scope="module")
def full_run(tmp_path_factory):
    """Generate the full dataset to a temp folder, read it back like real CSVs, and clean it."""
    raw_dir = tmp_path_factory.mktemp("raw")
    datasets, manifest = generate_all(seed=42)
    save_datasets(datasets, manifest, raw_dir)
    raw = qc.load_raw_data(raw_dir)
    return raw, manifest, cd.clean_datasets(raw, as_of=AS_OF)


class TestFullDataset:
    def test_every_raw_row_is_kept_or_excluded(self, full_run):
        raw, _, result = full_run
        for name, df in raw.items():
            kept = len(result.datasets[name])
            dropped = (result.excluded["dataset"] == name).sum()
            assert kept + dropped == len(df), name

    def test_no_row_is_both_kept_and_excluded(self, full_run):
        _, _, result = full_run
        for name, df in result.datasets.items():
            dropped = set(result.excluded.loc[result.excluded["dataset"] == name, "row_index"])
            assert not dropped & set(df.index), name

    def test_planted_fixable_problems_are_fixed(self, full_run):
        _, manifest, result = full_run
        swapped_jobs = set(result.changes.loc[result.changes["rule"] == "swap_start_end", "record_id"])
        swapped_gps = set(result.changes.loc[result.changes["rule"] == "swap_lat_lon", "record_id"])

        assert swapped_jobs == set(manifest["issues"]["jobs"]["end_before_start"])
        assert swapped_gps == set(manifest["issues"]["gps_records"]["coords_swapped"])

    def test_planted_duplicates_are_resolved(self, full_run):
        _, manifest, result = full_run
        jobs = result.datasets["jobs"]

        assert jobs["job_id"].is_unique
        assert set(manifest["issues"]["jobs"]["duplicate_exact"]) <= set(jobs["job_id"])  # one copy kept
        assert not set(manifest["issues"]["jobs"]["duplicate_conflicting"]) & set(jobs["job_id"])  # all excluded

    def test_cleaned_data_passes_validation_except_known_missing_operators(self, full_run):
        _, manifest, result = full_run

        issues = qc.run_all_checks(result.datasets, as_of=AS_OF).issues()

        assert set(issues["check"]) == {"missing_required_fields"}
        assert set(issues["field"]) == {"operator_id"}
        assert set(issues["record_id"]) == set(manifest["issues"]["jobs"]["missing_operator_id"])

    def test_cleaned_data_imports_strictly_with_zero_rejections(self, full_run, temp_db):
        _, _, result = full_run

        outcome = db.import_datasets(temp_db, result.datasets)  # strict: any rejection raises

        assert outcome.total_rejected == 0
        assert outcome.total_inserted == sum(len(df) for df in result.datasets.values())

    def test_cleaning_is_repeatable(self, full_run):
        raw, _, first = full_run
        second = cd.clean_datasets(raw, as_of=AS_OF)

        pd.testing.assert_frame_equal(first.changes, second.changes)
        pd.testing.assert_frame_equal(first.excluded, second.excluded)

    def test_save_writes_all_outputs(self, full_run, tmp_path):
        _, _, result = full_run

        written = {p.name for p in cd.save_cleaned(result, tmp_path)}

        assert written == {"devices.csv", "jobs.csv", "gps_records.csv", "device_logs.csv",
                           "cleaning_changes.csv", "cleaning_excluded.csv", "cleaning_summary.json"}
        summary = json.loads((tmp_path / "cleaning_summary.json").read_text(encoding="utf-8"))
        assert summary["datasets"]["jobs"]["rows_in"] == 1000
        assert len(pd.read_csv(tmp_path / "jobs.csv")) == len(result.datasets["jobs"])


# ===========================================================================
# Rule descriptions and the pipeline
# ===========================================================================


def test_every_rule_used_has_a_plain_language_description(full_run):
    _, _, result = full_run
    assert set(result.changes["rule"]) <= set(cd.FIX_RULES)
    assert set(result.excluded["rule"]) <= set(cd.EXCLUDE_RULES)


def test_pipeline_rebuilds_the_database_from_cleaned_data(tmp_path, datasets):
    from src import pipeline

    raw = tmp_path / "raw"
    raw.mkdir()
    jobs = pd.concat([datasets["jobs"], datasets["jobs"].iloc[[0]]], ignore_index=True)  # one exact duplicate
    for name, df in {**datasets, "jobs": jobs}.items():
        df.to_csv(raw / f"{name}.csv", index=False)
    db_path = tmp_path / "db" / "fieldops.db"
    db_path.parent.mkdir()
    (db_path.parent / "import_rejects.csv").write_text("stale", encoding="utf-8")

    result, imported = pipeline.run_pipeline(raw, tmp_path / "processed", db_path, as_of=AS_OF)
    pipeline.run_pipeline(raw, tmp_path / "processed", db_path, as_of=AS_OF)  # rerunning is safe

    assert imported.total_rejected == 0
    with db.open_database(db_path) as conn:
        assert db.table_row_counts(conn)["jobs"] == 3
    assert list(result.excluded["rule"]) == ["exact_duplicate"]
    assert not (db_path.parent / "import_rejects.csv").exists()  # a stale rejects file would mislead


def test_pipeline_command_reports_refused_rows_if_cleaning_ever_misses_one(tmp_path, datasets, monkeypatch, capsys):
    from src import pipeline

    raw = tmp_path / "raw"
    raw.mkdir()
    for name, df in datasets.items():
        df.to_csv(raw / f"{name}.csv", index=False)
    real_clean = cd.clean_datasets

    def leaky_clean(raw_data, as_of=None):
        """Simulate a cleaning bug: let a negative area through to the database."""
        result = real_clean(raw_data, as_of)
        result.datasets["jobs"].loc[0, "area_hectares"] = "-5"
        return result

    monkeypatch.setattr(cd, "clean_datasets", leaky_clean)
    db_path = tmp_path / "db" / "fieldops.db"

    code = pipeline.main(["--raw-dir", str(raw), "--processed-dir", str(tmp_path / "out"), "--db", str(db_path)])

    assert code == 1
    assert "cleaning missed a rule" in capsys.readouterr().err
    rejects = pd.read_csv(db_path.parent / "import_rejects.csv")
    assert list(rejects["record_id"]) == ["JOB-00001", "GPS-000001", "GPS-000002"]  # the job, then its points
    assert rejects["reason"].iloc[1:].str.contains("that jobs row was rejected").all()
    with db.open_database(db_path) as conn:
        assert sum(db.table_row_counts(conn).values()) == 0  # strict: nothing committed


def test_generated_and_cleaned_files_use_unix_line_endings_on_every_os(tmp_path, full_run):
    """Files must be byte-identical on Windows, macOS and Linux, so regenerating never shows as a change in git."""
    _, _, result = full_run
    datasets, manifest = generate_all(seed=42)
    raw_files = save_datasets(datasets, manifest, tmp_path / "raw")
    cleaned_files = cd.save_cleaned(result, tmp_path / "processed")

    for path in [*raw_files, *cleaned_files]:
        assert b"\r\n" not in path.read_bytes(), path.name
