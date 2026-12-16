"""
Smoke tests for the Streamlit dashboard (dashboard/app.py).

Streamlit's AppTest runs the real app script without a browser. Each test
points the app at its own temporary database and folders through the
FIELDOPS_DB_PATH, FIELDOPS_RAW_DIR and FIELDOPS_PROCESSED_DIR environment
variables, so the production data is never read or written.

These tests check that every section renders without errors, shows the
right headline numbers and handles missing or empty data gracefully. The
numbers themselves are tested in test_analytics.py.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src import pipeline
from src.database import db

APP = str(Path(__file__).resolve().parents[1] / "dashboard" / "app.py")
SECTIONS = ["Operational Overview", "Job Analytics", "GPS Monitoring", "Device Monitoring", "Data Quality"]


def build_database(path: Path, datasets: dict[str, pd.DataFrame] | None) -> Path:
    db.initialise_database(path)
    if datasets:
        with db.open_database(path) as conn:
            db.import_datasets(conn, datasets)
    return path


def write_csvs(folder: Path, datasets: dict[str, pd.DataFrame]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, df in datasets.items():
        df.to_csv(folder / f"{name}.csv", index=False)
    return folder


def run_app(monkeypatch, db_path: Path, raw_dir: Path, section: str | None = None,
            processed_dir: Path | None = None) -> AppTest:
    monkeypatch.setenv("FIELDOPS_DB_PATH", str(db_path))
    monkeypatch.setenv("FIELDOPS_RAW_DIR", str(raw_dir))
    # Always set, so a test never falls back to the real data/processed folder.
    monkeypatch.setenv("FIELDOPS_PROCESSED_DIR", str(processed_dir or Path(raw_dir).parent / "no_processed"))
    at = AppTest.from_file(APP, default_timeout=60).run()
    if section is not None:
        at.sidebar.radio[0].set_value(section).run()
    return at


def metrics(at: AppTest) -> dict[str, str]:
    return {m.label: m.value for m in at.metric}


@pytest.fixture
def app_env(tmp_path, datasets):
    """A temp database and raw CSV folder built from the fixture datasets."""
    return build_database(tmp_path / "fieldops.db", datasets), write_csvs(tmp_path / "raw", datasets)


@pytest.mark.parametrize("section", SECTIONS)
def test_every_section_renders_without_errors(monkeypatch, app_env, section):
    at = run_app(monkeypatch, *app_env, section)

    assert not at.exception, [e.value for e in at.exception]
    assert not at.error
    assert at.title[0].value == section


def test_overview_kpis_come_from_the_database(monkeypatch, app_env):
    at = run_app(monkeypatch, *app_env)

    shown = metrics(at)
    assert shown["Total jobs"] == "3"
    assert shown["Completed jobs"] == "2"
    assert shown["Avg job duration"] == "105 min"


def test_operator_filter_changes_the_kpis(monkeypatch, app_env):
    at = run_app(monkeypatch, *app_env)

    at.sidebar.multiselect[0].set_value(["OP-002"]).run()

    assert metrics(at)["Total jobs"] == "1"


def test_filters_matching_nothing_show_an_empty_state(monkeypatch, app_env):
    at = run_app(monkeypatch, *app_env)
    at.sidebar.multiselect[0].set_value(["OP-001"]).run()
    at.sidebar.multiselect[1].set_value(["DEV-002"]).run()

    for section in SECTIONS[:4]:
        at.sidebar.radio[0].set_value(section).run()
        assert not at.exception
        assert any("No records match" in i.value for i in at.info), section


@pytest.fixture
def piped_env(tmp_path, datasets):
    """Raw CSVs with one duplicated job and one job with swapped times, run through the real pipeline."""
    jobs = pd.concat([datasets["jobs"], datasets["jobs"].iloc[[0]]], ignore_index=True)
    jobs.loc[1, ["start_time", "end_time"]] = jobs.loc[1, ["end_time", "start_time"]].to_numpy()
    raw = write_csvs(tmp_path / "raw", {**datasets, "jobs": jobs})
    processed, db_path = tmp_path / "processed", tmp_path / "fieldops.db"
    pipeline.run_pipeline(raw, processed, db_path, as_of=pd.Timestamp("2026-01-01"))
    return db_path, raw, processed


def test_data_quality_shows_issues_by_severity(monkeypatch, piped_env):
    db_path, raw, processed = piped_env

    at = run_app(monkeypatch, db_path, raw, "Data Quality", processed)

    shown = metrics(at)
    assert shown["⛔ Critical issues"] == "2"  # both copies of the duplicated job
    assert shown["Checks failed"].startswith("2 /")  # duplicates and end-before-start


def test_data_quality_shows_what_cleaning_fixed_and_excluded(monkeypatch, piped_env):
    db_path, raw, processed = piped_env

    at = run_app(monkeypatch, db_path, raw, "Data Quality", processed)

    shown = metrics(at)
    assert (shown["Rows fixed"], shown["Cells changed"], shown["Rows excluded"]) == ("1", "2", "1")
    by_rule = at.dataframe[-3].value  # the per-rule table, before the two log tables
    assert set(by_rule["rule"]) == {"swap_start_end", "exact_duplicate"}
    assert not by_rule["what_it_means"].isna().any()


def test_overview_uses_cleaned_data_and_says_so(monkeypatch, piped_env):
    db_path, raw, processed = piped_env

    at = run_app(monkeypatch, db_path, raw, processed_dir=processed)

    assert metrics(at)["Total jobs"] == "3"  # the duplicate is gone, the swapped job is kept
    assert any("Cleaning fixed 1 raw rows and excluded 1" in m.value for m in at.markdown)


def test_data_quality_without_cleaning_output_explains_how_to_run_it(monkeypatch, app_env):
    at = run_app(monkeypatch, *app_env, "Data Quality")

    assert not at.exception
    assert any("python -m src.pipeline" in i.value for i in at.info)


def test_missing_database_shows_build_instructions(monkeypatch, tmp_path):
    at = run_app(monkeypatch, tmp_path / "does_not_exist.db", tmp_path)

    assert not at.exception
    assert "Database not found" in at.error[0].value


def test_empty_database_renders_every_section(monkeypatch, tmp_path):
    db_path = build_database(tmp_path / "empty.db", None)

    for section in SECTIONS:
        at = run_app(monkeypatch, db_path, tmp_path / "no_csvs", section)
        assert not at.exception, (section, [e.value for e in at.exception])
        assert at.info, section  # an explanatory message instead of a broken chart
