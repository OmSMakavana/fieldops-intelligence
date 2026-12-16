"""
Tests for the data-quality rules of FieldOps Intelligence.

Each rule is tested at two layers of the real application:

* the validation engine (src/validation/quality_checks.py), which reports
  problems in raw data without changing it, and
* the SQLite database (src/database/db.py), which must refuse bad rows.

Every test builds its own small dataset from fixtures in conftest.py, so the
tests are independent and never read or write the production data.
"""

from __future__ import annotations

import pandas as pd
import pytest

from src.database import db
from src.validation import quality_checks as qc

AS_OF = pd.Timestamp("2026-01-01")  # fixed "now" so results never depend on the clock


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def set_value(df: pd.DataFrame, row: int, column: str, value) -> pd.DataFrame:
    """Return a copy of ``df`` with one cell changed."""
    out = df.copy()
    out[column] = out[column].astype(object)
    out.at[row, column] = value
    return out


def import_and_get_rejects(conn, datasets: dict[str, pd.DataFrame]) -> db.ImportResult:
    """Import into the temp database, keeping valid rows and reporting rejected ones."""
    return db.import_datasets(conn, datasets, skip_invalid=True)


def reasons_for(result: db.ImportResult, table: str) -> list[str]:
    return [r.reason for r in result.tables[table].rejected]


# ===========================================================================
# 1. Duplicate job detection
# ===========================================================================


class TestDuplicateJobDetection:
    def test_unique_job_ids_pass(self, jobs_df):
        result = qc.check_duplicate_job_ids(jobs_df)
        assert result.passed
        assert result.records_checked == 3

    def test_exact_duplicate_flags_every_copy_as_identical(self, jobs_df):
        jobs = pd.concat([jobs_df, jobs_df.iloc[[0]]], ignore_index=True)

        result = qc.check_duplicate_job_ids(jobs)

        assert result.issue_count == 2  # both copies, not only the second
        assert result.affected_ids == ["JOB-00001"]
        assert set(result.issues["row_index"]) == {0, 3}
        assert all("all copies are identical" in r for r in result.issues["reason"])

    def test_conflicting_duplicate_names_the_columns_that_differ(self, jobs_df):
        conflict = jobs_df.iloc[[0]].assign(status="failed")
        jobs = pd.concat([jobs_df, conflict], ignore_index=True)

        result = qc.check_duplicate_job_ids(jobs)

        assert result.issue_count == 2
        assert all("disagree on status" in r for r in result.issues["reason"])

    def test_triplicate_reports_three_copies(self, jobs_df):
        jobs = pd.concat([jobs_df, jobs_df.iloc[[1]], jobs_df.iloc[[1]]], ignore_index=True)

        result = qc.check_duplicate_job_ids(jobs)

        assert result.issue_count == 3
        assert "appears 3 times" in result.issues["reason"].iloc[0]

    def test_ids_differing_only_by_surrounding_spaces_are_duplicates(self, jobs_df):
        jobs = pd.concat([jobs_df, jobs_df.iloc[[0]].assign(job_id="  JOB-00001 ")], ignore_index=True)

        assert qc.check_duplicate_job_ids(jobs).issue_count == 2

    def test_ids_differing_by_case_are_not_duplicates(self, jobs_df):
        jobs = pd.concat([jobs_df, jobs_df.iloc[[0]].assign(job_id="job-00001")], ignore_index=True)

        assert qc.check_duplicate_job_ids(jobs).passed

    def test_blank_ids_are_left_to_missing_field_check(self, jobs_df):
        jobs = set_value(set_value(jobs_df, 0, "job_id", None), 1, "job_id", "")

        assert qc.check_duplicate_job_ids(jobs).passed

    def test_empty_jobs_table_passes(self, jobs_df):
        result = qc.check_duplicate_job_ids(jobs_df.iloc[0:0])
        assert result.passed and result.records_checked == 0

    def test_check_does_not_modify_its_input(self, jobs_df):
        jobs = pd.concat([jobs_df, jobs_df.iloc[[0]]], ignore_index=True)
        before = jobs.copy()

        qc.check_duplicate_job_ids(jobs)

        pd.testing.assert_frame_equal(jobs, before)

    def test_database_keeps_first_exact_copy_and_rejects_the_rest(self, temp_db, datasets):
        datasets["jobs"] = pd.concat([datasets["jobs"], datasets["jobs"].iloc[[0]]], ignore_index=True)

        result = import_and_get_rejects(temp_db, datasets)

        assert result.tables["jobs"].rows_inserted == 3
        assert reasons_for(result, "jobs") == ["identical duplicate of an earlier row with job_id 'JOB-00001'"]

    def test_database_rejects_all_conflicting_copies(self, temp_db, datasets):
        conflict = datasets["jobs"].iloc[[0]].assign(area_hectares="99.0")
        datasets["jobs"] = pd.concat([datasets["jobs"], conflict], ignore_index=True)

        result = import_and_get_rejects(temp_db, datasets)

        assert result.tables["jobs"].rows_inserted == 2
        assert len(result.tables["jobs"].rejected) == 2
        assert temp_db.execute("SELECT COUNT(*) FROM jobs WHERE job_id = 'JOB-00001'").fetchone()[0] == 0

    def test_database_never_overwrites_an_existing_job(self, temp_db, datasets):
        db.import_datasets(temp_db, datasets)
        changed = datasets["jobs"].iloc[[0]].assign(status="failed")

        result = db.import_datasets(temp_db, {"jobs": changed}, mode="append", skip_invalid=True)

        assert "already exists" in reasons_for(result, "jobs")[0]
        status = temp_db.execute("SELECT status FROM jobs WHERE job_id = 'JOB-00001'").fetchone()[0]
        assert status == "completed"


# ===========================================================================
# 2. Missing required fields
# ===========================================================================


class TestMissingRequiredFields:
    def test_complete_jobs_pass(self, jobs_df):
        assert qc.check_missing_required_fields(jobs_df, "jobs", "job_id").passed

    @pytest.mark.parametrize("blank", [None, float("nan"), "", "   ", "\t"])
    def test_blank_operator_id_is_flagged(self, jobs_df, blank):
        jobs = set_value(jobs_df, 1, "operator_id", blank)

        result = qc.check_missing_required_fields(jobs, "jobs", "job_id")

        assert result.issue_count == 1
        issue = result.issues.iloc[0]
        assert (issue["record_id"], issue["field"]) == ("JOB-00002", "operator_id")
        assert issue["reason"] == "required field 'operator_id' is blank"

    @pytest.mark.parametrize("value", ["0", "N/A", "-"])
    def test_placeholder_text_is_not_treated_as_blank(self, jobs_df, value):
        jobs = set_value(jobs_df, 1, "operator_id", value)

        assert qc.check_missing_required_fields(jobs, "jobs", "job_id").passed

    def test_row_missing_two_fields_gives_two_issues(self, jobs_df):
        jobs = set_value(set_value(jobs_df, 0, "customer_id", ""), 0, "end_time", None)

        result = qc.check_missing_required_fields(jobs, "jobs", "job_id")

        assert result.issue_count == 2
        assert result.affected_rows == 1
        assert sorted(result.issues["field"]) == ["customer_id", "end_time"]

    def test_record_with_blank_id_is_identified_by_row_number(self, jobs_df):
        jobs = set_value(jobs_df, 2, "job_id", None)

        result = qc.check_missing_required_fields(jobs, "jobs", "job_id")

        assert result.affected_ids == ["row:2"]

    def test_blank_error_code_on_healthy_log_is_allowed(self, logs_df):
        assert pd.isna(logs_df.loc[0, "error_code"])  # the healthy log really has no code
        assert qc.check_missing_required_fields(logs_df, "device_logs", "log_id").passed

    @pytest.mark.parametrize(
        "dataset, fixture_name, id_column, field",
        [
            ("gps_records", "gps_df", "gps_id", "latitude"),
            ("devices", "devices_df", "device_id", "device_type"),
            ("device_logs", "logs_df", "log_id", "battery"),
        ],
    )
    def test_blank_required_field_is_flagged_in_every_dataset(self, request, dataset, fixture_name, id_column, field):
        df = set_value(request.getfixturevalue(fixture_name), 0, field, "")

        result = qc.check_missing_required_fields(df, dataset, id_column)

        assert result.issue_count == 1 and result.issues.iloc[0]["field"] == field

    def test_missing_column_raises_schema_error(self, jobs_df):
        with pytest.raises(ValueError, match="operator_id"):
            qc.check_missing_required_fields(jobs_df.drop(columns="operator_id"), "jobs", "job_id")

    def test_custom_required_columns_override_defaults(self, jobs_df):
        jobs = set_value(jobs_df, 0, "operator_id", None)

        result = qc.check_missing_required_fields(jobs, "jobs", "job_id", required_columns=["job_id", "status"])

        assert result.passed

    def test_database_rejects_blank_customer_id(self, temp_db, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "customer_id", "  ")
        datasets["gps_records"] = datasets["gps_records"].iloc[2:]  # drop GPS points of the rejected job

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "jobs") == ["customer_id is blank but is required"]

    def test_database_strict_import_rolls_back_everything_on_a_bad_row(self, temp_db, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "customer_id", None)

        with pytest.raises(db.ImportValidationError):
            db.import_datasets(temp_db, datasets)

        assert db.table_row_counts(temp_db) == {t: 0 for t in db.TABLE_COLUMNS}


# ===========================================================================
# 3. Invalid timestamps
# ===========================================================================


class TestInvalidTimestamps:
    def test_valid_job_timestamps_pass(self, jobs_df):
        assert qc.check_invalid_job_timestamps(jobs_df, latest=AS_OF).passed

    @pytest.mark.parametrize(
        "bad_value",
        [
            "2025-02-30 10:00:00",  # day that does not exist
            "2025-13-01 08:15:00",  # month 13
            "2025-03-01 25:61:00",  # hour 25, minute 61
            "31/04/2025 10:00:00",  # wrong format
            "2025-03-01T08:00:00",  # ISO 'T' separator is not the agreed format
            "2025-03-01",           # date only
            "N/A",
            "not recorded",
        ],
    )
    def test_unparseable_start_time_is_flagged(self, jobs_df, bad_value):
        jobs = set_value(jobs_df, 0, "start_time", bad_value)

        result = qc.check_invalid_job_timestamps(jobs, latest=AS_OF)

        assert result.issue_count == 1
        issue = result.issues.iloc[0]
        assert (issue["record_id"], issue["field"], issue["value"]) == ("JOB-00001", "start_time", bad_value)
        assert "not a valid date/time" in issue["reason"]

    def test_leap_day_in_leap_year_is_valid(self, jobs_df):
        jobs = set_value(set_value(jobs_df, 0, "start_time", "2024-02-29 08:00:00"), 0, "end_time", "2024-02-29 09:00:00")

        assert qc.check_invalid_job_timestamps(jobs, latest=AS_OF).passed

    def test_leap_day_in_non_leap_year_is_invalid(self, jobs_df):
        jobs = set_value(jobs_df, 0, "end_time", "2025-02-29 09:00:00")

        assert qc.check_invalid_job_timestamps(jobs, latest=AS_OF).issue_count == 1

    def test_unix_epoch_placeholder_is_flagged_as_too_early(self, gps_df):
        gps = set_value(gps_df, 0, "timestamp", "1970-01-01 00:00:00")

        result = qc.check_invalid_timestamps(gps, "gps_records", "gps_id", ["timestamp"], latest=AS_OF)

        assert result.issue_count == 1
        assert "placeholder" in result.issues.iloc[0]["reason"]

    def test_earliest_allowed_timestamp_is_valid(self, jobs_df):
        jobs = set_value(jobs_df, 0, "start_time", "2020-01-01 00:00:00")

        assert qc.check_invalid_job_timestamps(jobs, latest=AS_OF).passed

    def test_one_second_before_earliest_is_flagged(self, jobs_df):
        jobs = set_value(jobs_df, 0, "start_time", "2019-12-31 23:59:59")

        assert qc.check_invalid_job_timestamps(jobs, latest=AS_OF).issue_count == 1

    def test_future_timestamp_is_flagged(self, logs_df):
        logs = set_value(logs_df, 0, "timestamp", "2026-01-01 00:00:01")

        result = qc.check_invalid_timestamps(logs, "device_logs", "log_id", ["timestamp"], latest=AS_OF)

        assert result.issue_count == 1
        assert "in the future" in result.issues.iloc[0]["reason"]

    def test_timestamp_equal_to_now_is_valid(self, logs_df):
        logs = set_value(logs_df, 0, "timestamp", "2026-01-01 00:00:00")

        assert qc.check_invalid_timestamps(logs, "device_logs", "log_id", ["timestamp"], latest=AS_OF).passed

    def test_surrounding_spaces_are_tolerated(self, jobs_df):
        jobs = set_value(jobs_df, 0, "start_time", " 2025-03-01 08:00:00 ")

        assert qc.check_invalid_job_timestamps(jobs, latest=AS_OF).passed

    def test_blank_timestamp_is_left_to_missing_field_check(self, jobs_df):
        jobs = set_value(jobs_df, 0, "end_time", "")

        assert qc.check_invalid_job_timestamps(jobs, latest=AS_OF).passed

    def test_both_bad_timestamps_on_one_job_give_two_issues(self, jobs_df):
        jobs = set_value(set_value(jobs_df, 2, "start_time", "N/A"), 2, "end_time", "1970-01-01 00:00:00")

        result = qc.check_invalid_job_timestamps(jobs, latest=AS_OF)

        assert result.issue_count == 2 and result.affected_rows == 1

    @pytest.mark.parametrize("bad_value", ["2025-02-30 10:00:00", "N/A", "2025-03-01T08:00:00", "2025-03-01 8:00:00"])
    def test_database_rejects_invalid_timestamp(self, temp_db, datasets, bad_value):
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "timestamp", bad_value)

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "gps_records") == ["timestamp is not a valid 'YYYY-MM-DD HH:MM:SS' timestamp"]


# ===========================================================================
# 4. End time before start time
# ===========================================================================


class TestEndBeforeStart:
    def test_jobs_in_order_pass(self, jobs_df):
        assert qc.check_end_before_start(jobs_df).passed

    def test_swapped_start_and_end_is_flagged(self, jobs_df):
        jobs = set_value(set_value(jobs_df, 0, "start_time", "2025-03-01 09:30:00"), 0, "end_time", "2025-03-01 08:00:00")

        result = qc.check_end_before_start(jobs)

        assert result.affected_ids == ["JOB-00001"]
        issue = result.issues.iloc[0]
        assert issue["field"] == "start_time/end_time"
        assert issue["reason"] == "end_time is 0 days 01:30:00 before start_time"

    def test_end_one_second_before_start_is_flagged(self, jobs_df):
        jobs = set_value(jobs_df, 1, "end_time", "2025-03-02 08:59:59")

        assert qc.check_end_before_start(jobs).affected_ids == ["JOB-00002"]

    def test_end_on_previous_day_is_flagged(self, jobs_df):
        jobs = set_value(jobs_df, 1, "end_time", "2025-03-01 23:00:00")

        assert qc.check_end_before_start(jobs).issue_count == 1

    def test_zero_duration_job_is_allowed(self, jobs_df):
        jobs = set_value(jobs_df, 0, "end_time", jobs_df.loc[0, "start_time"])

        assert qc.check_end_before_start(jobs).passed

    def test_job_running_past_midnight_is_valid(self, jobs_df):
        jobs = set_value(set_value(jobs_df, 0, "start_time", "2025-03-01 22:00:00"), 0, "end_time", "2025-03-02 01:00:00")

        assert qc.check_end_before_start(jobs).passed

    @pytest.mark.parametrize("bad_value", ["N/A", None, "2025-02-30 10:00:00"])
    def test_unparseable_time_is_not_compared(self, jobs_df, bad_value):
        jobs = set_value(jobs_df, 0, "end_time", bad_value)

        assert qc.check_end_before_start(jobs).passed  # reported by the timestamp check instead

    def test_database_rejects_end_before_start(self, temp_db, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 2, "end_time", "2025-03-03 09:00:00")
        datasets["gps_records"] = datasets["gps_records"].iloc[:3]  # drop the GPS point of the rejected job

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "jobs") == ["end_time is earlier than start_time"]
        assert result.tables["jobs"].rows_inserted == 2

    def test_database_accepts_zero_duration_job(self, temp_db, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "end_time", datasets["jobs"].loc[0, "start_time"])

        result = db.import_datasets(temp_db, datasets)

        assert result.total_rejected == 0


# ===========================================================================
# 5. Invalid GPS coordinates
# ===========================================================================


class TestInvalidGpsCoordinates:
    def test_valid_new_zealand_points_pass(self, gps_df):
        assert qc.check_gps_coordinates(gps_df).passed

    @pytest.mark.parametrize(
        "lat, lon, expected_reason",
        [
            ("174.7633", "-36.8485", "latitude and longitude appear to be swapped"),
            ("0", "0", "coordinates are (0, 0): receiver placeholder with no GPS fix"),
            ("0.0", "0.000", "coordinates are (0, 0): receiver placeholder with no GPS fix"),
            ("95.0", "174.7", "outside valid Earth range (lat -90..90, lon -180..180)"),
            ("-36.8", "181.0", "outside valid Earth range (lat -90..90, lon -180..180)"),
            ("-90.0001", "174.7", "outside valid Earth range (lat -90..90, lon -180..180)"),
            ("-33.8688", "151.2093", "valid coordinate but outside the operating area"),  # Sydney
            ("abc", "174.7", "latitude/longitude is not numeric"),
            ("-36.8", "N/A", "latitude/longitude is not numeric"),
        ],
    )
    def test_bad_coordinates_are_flagged_with_specific_reason(self, gps_df, lat, lon, expected_reason):
        gps = set_value(set_value(gps_df, 0, "latitude", lat), 0, "longitude", lon)

        result = qc.check_gps_coordinates(gps)

        assert result.affected_ids == ["GPS-000001"]
        assert result.issues.iloc[0]["reason"].startswith(expected_reason)
        assert result.issues.iloc[0]["value"] == f"({lat}, {lon})"

    @pytest.mark.parametrize(
        "lat, lon",
        [("-34.0", "166.0"), ("-47.5", "178.8"), ("-34.0", "178.8"), ("-47.5", "166.0")],
    )
    def test_corners_of_operating_area_are_valid(self, gps_df, lat, lon):
        gps = set_value(set_value(gps_df, 0, "latitude", lat), 0, "longitude", lon)

        assert qc.check_gps_coordinates(gps).passed

    def test_just_outside_operating_area_is_flagged(self, gps_df):
        gps = set_value(gps_df, 0, "latitude", "-33.9999")

        assert qc.check_gps_coordinates(gps).issue_count == 1

    def test_numeric_floats_are_accepted_as_well_as_text(self, gps_df):
        gps = gps_df.assign(latitude=gps_df["latitude"].astype(float), longitude=gps_df["longitude"].astype(float))

        assert qc.check_gps_coordinates(gps).passed

    def test_blank_coordinate_is_left_to_missing_field_check(self, gps_df):
        gps = set_value(gps_df, 0, "latitude", "")

        assert qc.check_gps_coordinates(gps).passed

    def test_without_bounds_only_earth_range_is_enforced(self, gps_df):
        sydney = set_value(set_value(gps_df, 0, "latitude", "-33.8688"), 0, "longitude", "151.2093")
        off_globe = set_value(gps_df, 1, "latitude", "123")

        assert qc.check_gps_coordinates(sydney, bounds=None).passed
        assert qc.check_gps_coordinates(off_globe, bounds=None).issue_count == 1

    def test_every_bad_point_is_reported_once(self, gps_df):
        gps = set_value(set_value(gps_df, 0, "latitude", "0"), 0, "longitude", "0")
        gps = set_value(set_value(gps, 3, "latitude", "174.7762"), 3, "longitude", "-41.2865")

        result = qc.check_gps_coordinates(gps)

        assert result.affected_ids == ["GPS-000001", "GPS-000004"]
        assert result.issue_count == 2

    @pytest.mark.parametrize(
        "column, value, reason",
        [
            ("latitude", "-91", "latitude must be between -90 and 90"),
            ("longitude", "180.5", "longitude must be between -180 and 180"),
        ],
    )
    def test_database_rejects_coordinates_off_the_globe(self, temp_db, datasets, column, value, reason):
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, column, value)

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "gps_records") == [reason]

    def test_database_rejects_non_numeric_latitude(self, temp_db, datasets):
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "latitude", "abc")

        result = import_and_get_rejects(temp_db, datasets)

        assert "wrong type" in reasons_for(result, "gps_records")[0]


# ===========================================================================
# 6. Unknown job references
# ===========================================================================


class TestUnknownJobReferences:
    def test_gps_points_for_known_jobs_pass(self, gps_df, jobs_df):
        assert qc.check_gps_unknown_jobs(gps_df, jobs_df).passed

    def test_gps_point_for_unknown_job_is_flagged(self, gps_df, jobs_df):
        gps = set_value(gps_df, 2, "job_id", "JOB-99999")

        result = qc.check_gps_unknown_jobs(gps, jobs_df)

        assert result.check == "unknown_job_id"
        assert result.severity == qc.Severity.CRITICAL
        assert result.affected_ids == ["GPS-000003"]
        assert result.issues.iloc[0]["reason"] == "job_id not found in jobs.job_id"

    def test_reference_with_surrounding_spaces_still_matches(self, gps_df, jobs_df):
        gps = set_value(gps_df, 0, "job_id", "  JOB-00001  ")

        assert qc.check_gps_unknown_jobs(gps, jobs_df).passed

    def test_reference_with_different_case_is_unknown(self, gps_df, jobs_df):
        gps = set_value(gps_df, 0, "job_id", "job-00001")

        assert qc.check_gps_unknown_jobs(gps, jobs_df).issue_count == 1

    def test_blank_reference_is_left_to_missing_field_check(self, gps_df, jobs_df):
        gps = set_value(gps_df, 0, "job_id", None)

        assert qc.check_gps_unknown_jobs(gps, jobs_df).passed

    def test_every_point_is_orphaned_when_jobs_table_is_empty(self, gps_df, jobs_df):
        result = qc.check_gps_unknown_jobs(gps_df, jobs_df.iloc[0:0])

        assert result.issue_count == len(gps_df)

    def test_device_log_for_unknown_device_is_flagged(self, logs_df, devices_df):
        logs = set_value(logs_df, 1, "device_id", "DEV-404")

        assert qc.check_logs_unknown_devices(logs, devices_df).affected_ids == ["LOG-00002"]

    def test_database_rejects_gps_point_for_unknown_job(self, temp_db, datasets):
        datasets["gps_records"] = set_value(datasets["gps_records"], 0, "job_id", "JOB-99999")

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "gps_records") == ["job_id 'JOB-99999' does not exist in jobs.job_id"]

    def test_database_explains_orphan_caused_by_rejected_parent_job(self, temp_db, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 2, "status", "unknown-status")

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "gps_records") == [
            "job_id 'JOB-00003' does not exist in jobs.job_id (that jobs row was rejected in this import)"
        ]


# ===========================================================================
# 7. Invalid device battery levels
# ===========================================================================


class TestInvalidBatteryLevels:
    def test_valid_battery_levels_pass(self, logs_df):
        assert qc.check_battery_range(logs_df).passed

    @pytest.mark.parametrize("value", ["0", "100", "0.0", "100.0", "50.5"])
    def test_boundary_and_decimal_values_are_valid(self, logs_df, value):
        assert qc.check_battery_range(set_value(logs_df, 0, "battery", value)).passed

    @pytest.mark.parametrize(
        "value, reason",
        [
            ("-1", "'battery' is below 0"),
            ("-0.1", "'battery' is below 0"),
            ("101", "'battery' is above 100"),
            ("100.01", "'battery' is above 100"),
            ("255", "'battery' is above 100"),
            ("full", "'battery' is not numeric"),
            ("85%", "'battery' is not numeric"),
        ],
    )
    def test_out_of_range_or_non_numeric_battery_is_flagged(self, logs_df, value, reason):
        result = qc.check_battery_range(set_value(logs_df, 0, "battery", value))

        assert result.affected_ids == ["LOG-00001"]
        assert result.issues.iloc[0]["reason"] == reason
        assert result.severity == qc.Severity.MEDIUM

    def test_blank_battery_is_left_to_missing_field_check(self, logs_df):
        assert qc.check_battery_range(set_value(logs_df, 0, "battery", "")).passed

    def test_integer_dtype_column_is_supported(self, logs_df):
        logs = logs_df.assign(battery=[0, 100, 101])

        assert qc.check_battery_range(logs).affected_ids == ["LOG-00003"]

    @pytest.mark.parametrize("value", ["-1", "101"])
    def test_database_rejects_battery_out_of_range(self, temp_db, datasets, value):
        datasets["device_logs"] = set_value(datasets["device_logs"], 0, "battery", value)

        result = import_and_get_rejects(temp_db, datasets)

        assert reasons_for(result, "device_logs") == ["battery must be between 0 and 100"]

    def test_database_rejects_fractional_battery(self, temp_db, datasets):
        datasets["device_logs"] = set_value(datasets["device_logs"], 0, "battery", "50.5")

        result = import_and_get_rejects(temp_db, datasets)

        assert "wrong type" in reasons_for(result, "device_logs")[0]

    @pytest.mark.parametrize("value", ["0", "100"])
    def test_database_accepts_battery_boundaries(self, temp_db, datasets, value):
        datasets["device_logs"] = set_value(datasets["device_logs"], 0, "battery", value)

        assert db.import_datasets(temp_db, datasets).total_rejected == 0


# ===========================================================================
# Full validation run
# ===========================================================================


class TestRunAllChecks:
    def test_clean_datasets_pass_every_check(self, datasets):
        report = qc.run_all_checks(datasets, as_of=AS_OF)

        assert report.totals()["checks_failed"] == 0
        assert report.issues().empty

    def test_each_planted_problem_is_found_by_the_right_check(self, datasets):
        datasets["jobs"] = set_value(datasets["jobs"], 0, "end_time", "2025-03-01 07:00:00")
        datasets["gps_records"] = set_value(datasets["gps_records"], 1, "latitude", "0")
        datasets["gps_records"] = set_value(datasets["gps_records"], 1, "longitude", "0")
        datasets["device_logs"] = set_value(datasets["device_logs"], 2, "battery", "150")

        failed = set(qc.run_all_checks(datasets, as_of=AS_OF).issues()["check"])

        assert failed == {"end_before_start", "invalid_gps_coordinates", "battery_out_of_range"}

    def test_full_run_does_not_modify_inputs(self, datasets):
        before = {name: df.copy() for name, df in datasets.items()}

        qc.run_all_checks(datasets, as_of=AS_OF)

        for name, df in datasets.items():
            pd.testing.assert_frame_equal(df, before[name])
