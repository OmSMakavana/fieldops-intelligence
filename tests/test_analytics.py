"""
Tests for the analytics queries (src/analytics/queries.py).

* Missing GPS evidence: jobs that have no GPS points at all, so there is no
  proof the work was done where and when it was recorded.
* The filtered query functions behind the dashboard. Expected values are
  worked out by hand from the small fixture datasets in conftest.py.

Everything runs against a temporary SQLite database built with the real
schema and import code, never against data/database/fieldops.db.

Fixture jobs (see conftest.py):
    JOB-00001  OP-001  DEV-001  2025-03-01 08:00-09:30   90 min  completed  12.50 ha
    JOB-00002  OP-002  DEV-002  2025-03-02 09:00-11:00  120 min  completed   8.00 ha
    JOB-00003  OP-001  DEV-001  2025-03-03 10:00-10:45   45 min  partial     3.25 ha
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from src.validation import quality_checks as qc

from src.analytics import queries
from src.data_generation.generate_data import generate_all
from src.database import db


def load(conn, datasets: dict[str, pd.DataFrame]) -> None:
    """Import datasets strictly: a test fixture with a bad row is a bug in the test."""
    db.import_datasets(conn, datasets)


def jobs_without_gps(conn) -> list[str]:
    return sorted(row["job_id"] for row in conn.execute(queries.JOBS_WITHOUT_GPS))


# ===========================================================================
# 8. Missing GPS evidence
# ===========================================================================


class TestMissingGpsEvidence:
    def test_no_jobs_reported_when_every_job_has_gps(self, temp_db, datasets):
        load(temp_db, datasets)

        assert jobs_without_gps(temp_db) == []

    def test_job_with_no_gps_points_is_reported(self, temp_db, datasets):
        datasets["gps_records"] = datasets["gps_records"][datasets["gps_records"]["job_id"] != "JOB-00002"]
        load(temp_db, datasets)

        rows = temp_db.execute(queries.JOBS_WITHOUT_GPS).fetchall()

        assert [dict(r) for r in rows] == [{"job_id": "JOB-00002", "operator_id": "OP-002", "status": "completed"}]

    def test_job_with_a_single_gps_point_counts_as_having_evidence(self, temp_db, datasets):
        # JOB-00003 has exactly one point in the fixture.
        load(temp_db, datasets)

        assert "JOB-00003" not in jobs_without_gps(temp_db)

    def test_job_with_many_gps_points_is_listed_once_or_not_at_all(self, temp_db, datasets):
        # JOB-00001 has two points; a bad join could duplicate rows.
        datasets["gps_records"] = datasets["gps_records"][datasets["gps_records"]["job_id"] == "JOB-00001"]
        load(temp_db, datasets)

        assert jobs_without_gps(temp_db) == ["JOB-00002", "JOB-00003"]

    def test_every_job_reported_when_there_is_no_gps_data(self, temp_db, datasets):
        datasets["gps_records"] = datasets["gps_records"].iloc[0:0]
        load(temp_db, datasets)

        assert jobs_without_gps(temp_db) == ["JOB-00001", "JOB-00002", "JOB-00003"]

    def test_empty_database_returns_no_rows(self, temp_db):
        assert jobs_without_gps(temp_db) == []

    @pytest.mark.parametrize("status", ["completed", "partial", "cancelled", "failed"])
    def test_job_without_gps_is_reported_whatever_its_status(self, temp_db, datasets, status):
        datasets["jobs"] = datasets["jobs"].assign(status=status)
        datasets["gps_records"] = datasets["gps_records"][datasets["gps_records"]["job_id"] != "JOB-00001"]
        load(temp_db, datasets)

        assert jobs_without_gps(temp_db) == ["JOB-00001"]

    def test_query_finds_exactly_the_jobs_planted_by_the_data_generator(self, temp_db):
        """End-to-end: generate the full synthetic dataset in memory, import it
        into the temp database (bad rows rejected) and compare against the
        manifest of jobs that were deliberately given no GPS points."""
        datasets, manifest = generate_all(seed=42)
        db.import_datasets(temp_db, datasets, skip_invalid=True)

        expected = sorted(manifest["issues"]["jobs"]["missing_gps_records"])

        assert jobs_without_gps(temp_db) == expected


# ===========================================================================
# Filtered query functions used by the dashboard
# ===========================================================================

F = queries.Filters


@pytest.fixture
def loaded(temp_db, datasets):
    """The temp database with all four fixture datasets imported."""
    load(temp_db, datasets)
    return temp_db


class TestFilters:
    def test_no_filters_selects_every_job(self, loaded):
        assert queries.overview_kpis(loaded)["total_jobs"] == 3

    def test_date_range_is_inclusive_of_both_end_days(self, loaded):
        k = queries.overview_kpis(loaded, F(start_date=date(2025, 3, 2), end_date=date(2025, 3, 3)))
        assert k["total_jobs"] == 2

    def test_single_day_range_includes_jobs_late_that_day(self, loaded):
        assert queries.overview_kpis(loaded, F(start_date=date(2025, 3, 1), end_date=date(2025, 3, 1)))["total_jobs"] == 1

    def test_operator_filter(self, loaded):
        jobs = queries.job_durations(loaded, F(operators=("OP-001",)))
        assert list(jobs["job_id"]) == ["JOB-00001", "JOB-00003"]

    def test_device_filter(self, loaded):
        assert list(queries.job_durations(loaded, F(devices=("DEV-002",)))["job_id"]) == ["JOB-00002"]

    def test_filters_combine_with_and(self, loaded):
        assert queries.job_durations(loaded, F(operators=("OP-001",), devices=("DEV-002",))).empty

    def test_unassigned_operator_selects_jobs_without_operator(self, temp_db, datasets):
        datasets["jobs"].loc[2, "operator_id"] = None
        load(temp_db, datasets)

        jobs = queries.job_durations(temp_db, F(operators=(queries.UNASSIGNED_OPERATOR,)))

        assert list(jobs["job_id"]) == ["JOB-00003"]

    def test_unassigned_and_named_operator_together(self, temp_db, datasets):
        datasets["jobs"].loc[2, "operator_id"] = None
        load(temp_db, datasets)

        jobs = queries.job_durations(temp_db, F(operators=("OP-002", queries.UNASSIGNED_OPERATOR)))

        assert list(jobs["job_id"]) == ["JOB-00002", "JOB-00003"]

    def test_filter_options_list_dates_operators_and_devices(self, temp_db, datasets):
        datasets["jobs"].loc[2, "operator_id"] = None
        load(temp_db, datasets)

        options = queries.filter_options(temp_db)

        assert options["min_date"] == date(2025, 3, 1)
        assert options["max_date"] == date(2025, 3, 3)
        assert options["operators"] == ["OP-001", "OP-002", queries.UNASSIGNED_OPERATOR]
        assert options["devices"] == ["DEV-001", "DEV-002"]

    def test_filter_values_are_bound_parameters_not_sql(self, loaded):
        sneaky = F(operators=("OP-001') OR 1=1 --",))
        assert queries.overview_kpis(loaded, sneaky)["total_jobs"] == 0


class TestOverviewAndJobAnalytics:
    def test_overview_kpis_match_hand_calculation(self, loaded):
        k = queries.overview_kpis(loaded)

        assert k["total_jobs"] == 3
        assert k["completed_jobs"] == 2
        assert k["failed_jobs"] == 0
        assert k["completion_rate"] == pytest.approx(2 / 3)
        assert k["operational_hours"] == pytest.approx((90 + 120 + 45) / 60)
        assert k["total_area_hectares"] == pytest.approx(23.75)
        assert k["avg_duration_minutes"] == pytest.approx(105)  # completed jobs only: (90 + 120) / 2

    def test_overview_kpis_agree_with_original_sql_queries(self, loaded):
        k = queries.overview_kpis(loaded)
        assert k["completed_jobs"] == loaded.execute(queries.TOTAL_COMPLETED_JOBS).fetchone()[0]
        assert k["avg_duration_minutes"] == pytest.approx(
            loaded.execute(queries.AVERAGE_JOB_DURATION_MINUTES).fetchone()[0]
        )

    def test_overview_kpis_on_empty_selection_has_no_division_by_zero(self, loaded):
        k = queries.overview_kpis(loaded, F(devices=("DEV-404",)))
        assert k == {"total_jobs": 0, "completed_jobs": 0, "failed_jobs": 0, "completion_rate": None,
                     "operational_hours": 0.0, "total_area_hectares": 0.0, "avg_duration_minutes": None}

    def test_jobs_by_status(self, loaded):
        df = queries.jobs_by_status(loaded)
        assert dict(zip(df["status"], df["jobs"])) == {"completed": 2, "partial": 1}

    def test_jobs_over_time_by_month(self, loaded):
        df = queries.jobs_over_time(loaded, period="month")
        assert df.to_dict("records") == [{"period_start": "2025-03-01", "jobs": 3, "completed": 2}]

    def test_jobs_over_time_by_week_starts_on_monday(self, loaded):
        # 1 and 2 March 2025 are a Saturday and Sunday (week of Mon 24 Feb); 3 March is a Monday.
        df = queries.jobs_over_time(loaded, period="week")
        assert dict(zip(df["period_start"], df["jobs"])) == {"2025-02-24": 2, "2025-03-03": 1}

    def test_jobs_over_time_by_day(self, loaded):
        assert list(queries.jobs_over_time(loaded, period="day")["period_start"]) == [
            "2025-03-01", "2025-03-02", "2025-03-03"
        ]

    def test_jobs_by_operator(self, loaded):
        df = queries.jobs_by_operator(loaded).set_index("operator_id")

        assert list(df.index) == ["OP-001", "OP-002"]  # busiest first
        assert df.loc["OP-001", "jobs"] == 2
        assert df.loc["OP-001", "completion_rate"] == pytest.approx(0.5)
        assert df.loc["OP-001", "area_hectares"] == pytest.approx(15.75)
        assert df.loc["OP-001", "avg_duration_minutes"] == pytest.approx(90)

    def test_jobs_by_operator_groups_missing_operator_as_unassigned(self, temp_db, datasets):
        datasets["jobs"].loc[2, "operator_id"] = None
        load(temp_db, datasets)

        df = queries.jobs_by_operator(temp_db)

        assert queries.UNASSIGNED_OPERATOR in set(df["operator_id"])

    def test_jobs_by_customer_respects_limit(self, loaded):
        assert len(queries.jobs_by_customer(loaded, limit=2)) == 2

    def test_job_durations_in_minutes(self, loaded):
        df = queries.job_durations(loaded)
        assert list(df["duration_minutes"].round(6)) == [90, 120, 45]

    def test_long_running_jobs_uses_multiple_of_median(self, temp_db, datasets):
        datasets["jobs"].loc[1, "end_time"] = "2025-03-02 13:00:00"  # 240 min
        datasets["jobs"].loc[2, "status"] = "completed"            # durations 90, 240, 45 -> median 90
        load(temp_db, datasets)

        df = queries.long_running_jobs(temp_db)

        assert list(df["job_id"]) == ["JOB-00002"]
        assert df.loc[0, "times_median"] == pytest.approx(240 / 90)

    def test_job_exactly_at_threshold_is_not_long_running(self, temp_db, datasets):
        datasets["jobs"].loc[1, "end_time"] = "2025-03-02 12:00:00"  # 180 min = 2 x median 90
        datasets["jobs"].loc[2, "status"] = "completed"
        load(temp_db, datasets)

        assert queries.long_running_jobs(temp_db).empty

    def test_long_running_jobs_with_no_completed_jobs(self, loaded):
        assert queries.long_running_jobs(loaded, F(operators=("OP-404",))).empty


class TestGpsQueries:
    def test_gps_points_per_job_includes_jobs_with_none(self, temp_db, datasets):
        datasets["gps_records"] = datasets["gps_records"][datasets["gps_records"]["job_id"] != "JOB-00002"]
        load(temp_db, datasets)

        df = queries.gps_points_per_job(temp_db)

        assert dict(zip(df["job_id"], df["gps_points"])) == {"JOB-00001": 2, "JOB-00002": 0, "JOB-00003": 1}

    def test_filtered_jobs_without_gps_matches_original_query(self, temp_db, datasets):
        datasets["gps_records"] = datasets["gps_records"][datasets["gps_records"]["job_id"] != "JOB-00002"]
        load(temp_db, datasets)

        assert list(queries.jobs_without_gps(temp_db)["job_id"]) == jobs_without_gps(temp_db)
        assert queries.jobs_without_gps(temp_db, F(operators=("OP-001",))).empty

    def test_gps_records_follow_job_filters(self, loaded):
        assert list(queries.gps_records(loaded, F(devices=("DEV-002",)))["gps_id"]) == ["GPS-000003"]

    def test_gps_route_is_in_time_order(self, temp_db, datasets):
        datasets["gps_records"] = datasets["gps_records"].iloc[[1, 0, 2, 3]]  # out of order on purpose
        load(temp_db, datasets)

        assert list(queries.gps_route(temp_db, "JOB-00001")["gps_id"]) == ["GPS-000001", "GPS-000002"]

    def test_gps_route_of_unknown_job_is_empty(self, loaded):
        assert queries.gps_route(loaded, "JOB-99999").empty

    def test_stored_gps_points_feed_the_coordinate_check(self, temp_db, datasets):
        datasets["gps_records"].loc[0, ["latitude", "longitude"]] = ["0", "0"]  # allowed by the database
        load(temp_db, datasets)

        issues = qc.check_gps_coordinates(queries.gps_records(temp_db)).issues

        assert list(issues["record_id"]) == ["GPS-000001"]


class TestDeviceQueries:
    def test_device_health_matches_hand_calculation(self, loaded):
        df = queries.device_health(loaded).set_index("device_id")

        assert list(df.index) == ["DEV-001", "DEV-002"]  # worst error rate first
        assert df.loc["DEV-001", ["logs", "errors", "warnings"]].tolist() == [2, 1, 0]
        assert df.loc["DEV-001", "error_rate"] == pytest.approx(0.5)
        assert df.loc["DEV-001", "avg_battery"] == pytest.approx(72.5)
        assert df.loc["DEV-002", "low_battery_readings"] == 1  # 15% <= 20%
        assert not df["needs_investigation"].any()  # too few errors to flag anyone

    @staticmethod
    def _logs(errors_by_device: dict[str, int], logs_per_device: int = 20) -> pd.DataFrame:
        rows = []
        for device, errors in errors_by_device.items():
            for i in range(logs_per_device):
                is_error = i < errors
                rows.append({
                    "log_id": f"LOG-{device}-{i:03d}", "device_id": device,
                    "timestamp": f"2025-03-01 {i:02d}:00:00", "battery": "80",
                    "status": "ERROR" if is_error else "OK", "error_code": "E101" if is_error else None,
                })
        return pd.DataFrame(rows)

    def test_device_with_twice_the_fleet_error_rate_needs_investigation(self, temp_db, datasets):
        # DEV-001: 10/20 errors; DEV-002: 0/20. Fleet rate 10/40 = 25%, so DEV-001 is at exactly 2x.
        datasets["device_logs"] = self._logs({"DEV-001": 10, "DEV-002": 0})
        load(temp_db, datasets)

        df = queries.device_health(temp_db).set_index("device_id")

        assert bool(df.loc["DEV-001", "needs_investigation"]) is True
        assert bool(df.loc["DEV-002", "needs_investigation"]) is False

    def test_uniformly_bad_fleet_flags_nobody(self, temp_db, datasets):
        datasets["device_logs"] = self._logs({"DEV-001": 10, "DEV-002": 10})
        load(temp_db, datasets)

        assert not queries.device_health(temp_db)["needs_investigation"].any()

    def test_device_operator_filter_uses_assigned_operator(self, loaded):
        assert list(queries.device_health(loaded, F(operators=("OP-002",)))["device_id"]) == ["DEV-002"]

    def test_unassigned_operator_matches_no_device(self, loaded):
        df = queries.device_health(loaded, F(operators=(queries.UNASSIGNED_OPERATOR,)))
        assert df.empty and "needs_investigation" in df.columns

    def test_error_code_counts(self, loaded):
        df = queries.error_code_counts(loaded)
        assert df.to_dict("records") == [
            {"error_code": "E101", "status": "ERROR", "logs": 1},
            {"error_code": "W201", "status": "WARNING", "logs": 1},
        ]

    def test_error_code_counts_with_date_filter(self, loaded):
        df = queries.error_code_counts(loaded, F(start_date=date(2025, 3, 3), end_date=date(2025, 3, 3)))
        assert list(df["error_code"]) == ["E101"]

    def test_device_errors_over_time_agrees_with_original_query(self, loaded):
        total = queries.device_errors_over_time(loaded)["errors"].sum()
        assert total == sum(row[1] for row in loaded.execute(queries.DEVICE_ERROR_COUNT))

    def test_device_status_counts(self, loaded):
        df = queries.device_status_counts(loaded)
        assert dict(zip(df["status"], df["logs"])) == {"OK": 1, "WARNING": 1, "ERROR": 1}

    def test_battery_readings_follow_device_filter(self, loaded):
        assert list(queries.battery_readings(loaded, F(devices=("DEV-002",)))["battery"]) == [15]


class TestEmptyDatabase:
    @pytest.mark.parametrize(
        "name",
        ["jobs_by_status", "jobs_over_time", "jobs_by_operator", "jobs_by_customer", "job_durations",
         "long_running_jobs", "gps_points_per_job", "jobs_without_gps", "gps_records", "device_health",
         "device_status_counts", "error_code_counts", "device_errors_over_time", "battery_readings"],
    )
    def test_every_query_returns_an_empty_frame(self, temp_db, name):
        df = getattr(queries, name)(temp_db)
        assert isinstance(df, pd.DataFrame) and df.empty and len(df.columns) > 0

    def test_filter_options_on_empty_database(self, temp_db):
        assert queries.filter_options(temp_db) == {"min_date": None, "max_date": None, "operators": [], "devices": []}
