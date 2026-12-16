"""
FieldOps Intelligence dashboard.

Run from the project root:

    python -m streamlit run dashboard/app.py

Five sections, chosen in the sidebar: Operational Overview, Job Analytics,
GPS Monitoring, Device Monitoring and Data Quality.

This file only handles layout. The numbers come from src/analytics/queries.py,
src/validation/quality_checks.py and the cleaning logs written by
src/processing/clean_data.py (all through dashboard/data.py), and the
charts are drawn by dashboard/charts.py.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import streamlit as st

# Make `src` and the sibling dashboard modules importable when Streamlit runs this file directly.
DASHBOARD_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = DASHBOARD_DIR.parent
for folder in (PROJECT_ROOT, DASHBOARD_DIR):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import charts  # noqa: E402
import data  # noqa: E402
import theme  # noqa: E402
from src.analytics import queries  # noqa: E402
from src.analytics.queries import Filters  # noqa: E402
from src.data_generation.generate_data import ERROR_CODES, LOW_BATTERY_CODE  # noqa: E402
from src.processing import clean_data as cd  # noqa: E402

CODE_MEANINGS = {**ERROR_CODES, LOW_BATTERY_CODE: "Low battery"}
PERIOD_LABELS = {"day": "Daily", "week": "Weekly", "month": "Monthly"}


# ---------------------------------------------------------------------------
# Small layout helpers
# ---------------------------------------------------------------------------


def header(title: str, subtitle: str) -> None:
    st.title(title)
    st.markdown(f'<p class="fo-subtitle">{subtitle}</p>', unsafe_allow_html=True)


def empty(message: str = "No records match the current filters.") -> None:
    st.info(message, icon="🔎")


def show_chart(fig, table: pd.DataFrame, key: str) -> None:
    """Draw a chart with a 'Show data' table under it, so every figure can be read as numbers too."""
    st.plotly_chart(fig, width="stretch", key=f"chart_{key}")
    with st.expander("Show data"):
        st.dataframe(table, hide_index=True, width="stretch")


def fmt_int(value: float | int | None) -> str:
    return "—" if value is None else f"{value:,.0f}"


def fmt_num(value: float | None, digits: int = 1, suffix: str = "") -> str:
    return "—" if value is None else f"{value:,.{digits}f}{suffix}"


def fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def period_picker(key: str) -> str:
    choice = st.segmented_control(
        "Group by", list(PERIOD_LABELS), format_func=PERIOD_LABELS.get, default="month", key=key
    )
    return choice or "month"


# ---------------------------------------------------------------------------
# Sidebar: navigation and filters
# ---------------------------------------------------------------------------


def sidebar_filters(options: dict) -> Filters:
    """Draw the filter controls and return the user's selection."""
    st.sidebar.markdown("### Filters")
    start = end = None
    if options["min_date"] is not None:
        picked = st.sidebar.date_input(
            "Date range",
            value=(options["min_date"], options["max_date"]),
            min_value=options["min_date"],
            max_value=options["max_date"],
            help="Jobs and GPS use the job start time; device logs use the log time.",
        )
        # While the user is picking, Streamlit returns only the first date.
        if isinstance(picked, (tuple, list)):
            start = picked[0] if len(picked) > 0 else None
            end = picked[1] if len(picked) > 1 else None
        else:
            start = picked
    operators = st.sidebar.multiselect(
        "Operators", options["operators"], placeholder="All operators",
        help="For device logs, this selects devices assigned to these operators.",
    )
    devices = st.sidebar.multiselect("Devices", options["devices"], placeholder="All devices")
    return Filters(start_date=start, end_date=end, operators=tuple(operators), devices=tuple(devices))


# ---------------------------------------------------------------------------
# 1. Operational Overview
# ---------------------------------------------------------------------------


def page_overview(f: Filters) -> None:
    header("Operational Overview", "What happened in the field over the selected period.")
    k = data.query("overview_kpis", f)

    cols = st.columns(6)
    cols[0].metric("Total jobs", fmt_int(k["total_jobs"]))
    cols[1].metric("Completed jobs", fmt_int(k["completed_jobs"]), help=f"Completion rate {fmt_pct(k['completion_rate'])}")
    cols[2].metric("Failed jobs", fmt_int(k["failed_jobs"]))
    cols[3].metric("Operational hours", fmt_num(k["operational_hours"], 0), help="Summed duration of all selected jobs")
    cols[4].metric("Area covered", fmt_num(k["total_area_hectares"], 0, " ha"))
    cols[5].metric("Avg job duration", fmt_num(k["avg_duration_minutes"], 0, " min"), help="Completed jobs only")

    if not k["total_jobs"]:
        empty()
        return

    left, right = st.columns([3, 2])
    with left:
        trend = data.query("jobs_over_time", f, "month")
        fig = charts.line(trend, "period_start", {"jobs": "All jobs", "completed": "Completed"},
                          "Jobs started per month", "Jobs")
        show_chart(fig, trend, "overview_trend")
    with right:
        status = data.query("jobs_by_status", f)
        fig = charts.bar_v(status, "status", "jobs", "Jobs by status", "Jobs", theme.JOB_STATUS_COLOURS)
        show_chart(fig, status, "overview_status")

    log = data.cleaning_log()
    if log is not None and len(log["changes"]) + len(log["excluded"]):
        fixed = log["changes"][["dataset", "row_index"]].drop_duplicates()
        st.markdown(
            f'<p class="fo-note">These figures use the cleaned data. Cleaning fixed {len(fixed):,} raw rows and '
            f'excluded {len(log["excluded"]):,}, each with a reason; see <b>Data Quality</b>.</p>',
            unsafe_allow_html=True,
        )


# ---------------------------------------------------------------------------
# 2. Job Analytics
# ---------------------------------------------------------------------------


def page_jobs(f: Filters) -> None:
    header("Job Analytics", "Workload by operator and customer, trends and job durations.")
    if not data.query("overview_kpis", f)["total_jobs"]:
        empty()
        return

    period = period_picker("jobs_period")
    trend = data.query("jobs_over_time", f, period)
    fig = charts.line(trend, "period_start", {"jobs": "All jobs", "completed": "Completed"},
                      f"{PERIOD_LABELS[period]} jobs", "Jobs")
    show_chart(fig, trend, "jobs_trend")

    by_op = data.query("jobs_by_operator", f)
    left, right = st.columns(2)
    with left:
        fig = charts.bar_h(by_op, "jobs", "operator_id", "Jobs by operator", "Jobs",
                           hover={"completed": "Completed", "area_hectares": "Area (ha)"})
        show_chart(fig, by_op, "jobs_by_operator")
    with right:
        ranked = by_op.sort_values(["completion_rate", "jobs"], ascending=[False, False])
        fig = charts.bar_h(ranked, "completion_rate", "operator_id", "Completion rate by operator",
                           "Completion rate", value_format=".0%", hover={"completed": "Completed", "jobs": "Jobs"})
        show_chart(fig, ranked, "completion_by_operator")

    left, right = st.columns(2)
    with left:
        customers = data.query("jobs_by_customer", f, 15)
        fig = charts.bar_h(customers, "jobs", "customer_id", "Top 15 customers by jobs", "Jobs",
                           hover={"area_hectares": "Area (ha)"})
        show_chart(fig, customers, "jobs_by_customer")
    with right:
        durations = data.query("job_durations", f)
        done = durations[durations["status"] == "completed"]
        if done.empty:
            empty("No completed jobs in the selection.")
        else:
            median = float(done["duration_minutes"].median())
            fig = charts.histogram(done["duration_minutes"], "Duration of completed jobs", "Minutes",
                                   bins=40, marker=(median, f"Median {median:,.0f} min"))
            show_chart(fig, done, "durations")

    st.subheader("Jobs that took longer than expected")
    long = data.query("long_running_jobs", f)
    st.caption(f"Completed jobs that took more than {queries.LONG_JOB_MULTIPLIER:g}× the median completed duration.")
    if long.empty:
        empty("No unusually long jobs in the selection.")
    else:
        st.dataframe(
            long, hide_index=True, width="stretch",
            column_config={
                "duration_minutes": st.column_config.NumberColumn("Duration (min)", format="%.0f"),
                "times_median": st.column_config.NumberColumn("× median", format="%.1f×"),
                "area_hectares": st.column_config.NumberColumn("Area (ha)", format="%.2f"),
            },
        )


# ---------------------------------------------------------------------------
# 3. GPS Monitoring
# ---------------------------------------------------------------------------


def page_gps(f: Filters) -> None:
    header("GPS Monitoring", "Is every job backed by GPS evidence, and is that evidence plausible?")
    per_job = data.query("gps_points_per_job", f)
    if per_job.empty:
        empty()
        return

    anomalies = data.gps_anomalies(f)
    missing = per_job[per_job["gps_points"] == 0]

    cols = st.columns(4)
    cols[0].metric("GPS points", fmt_int(per_job["gps_points"].sum()))
    cols[1].metric("Jobs with GPS", fmt_int((per_job["gps_points"] > 0).sum()))
    cols[2].metric("Jobs without GPS", fmt_int(len(missing)), help="No evidence the work happened where recorded")
    cols[3].metric("Coordinate anomalies", fmt_int(len(anomalies)),
                   help="Points failing the validation engine's coordinate check")

    left, right = st.columns(2)
    with left:
        st.subheader("Missing GPS evidence")
        if missing.empty:
            st.success("Every selected job has GPS points.", icon="✅")
        else:
            st.dataframe(missing[["job_id", "operator_id", "device_id", "status", "start_time"]],
                         hide_index=True, width="stretch", height=320)
    with right:
        st.subheader("GPS anomalies")
        if anomalies.empty:
            st.success("No coordinate anomalies in the selection.", icon="✅")
        else:
            # Drop the bounding-box detail, e.g. "(lat -47.5..-34.0, lon 166.0..178.8)", to keep labels short.
            reasons = anomalies.assign(reason=anomalies["reason"].str.replace(r" \(lat .*\)$", "", regex=True))
            counts = reasons.groupby("reason").size().rename("points").reset_index().sort_values("points", ascending=False)
            fig = charts.bar_h(counts, "points", "reason", "Anomalies by type", "GPS points", height=260)
            show_chart(fig, anomalies.rename(columns={"record_id": "gps_id"}), "gps_anomalies")

    tracked = per_job[per_job["gps_points"] > 0]
    left, right = st.columns([2, 3])
    with left:
        fig = charts.histogram(tracked["gps_points"], "GPS points per job", "Points per job", bins=30)
        show_chart(fig, tracked, "gps_per_job")
    with right:
        if tracked.empty:
            empty("No jobs with GPS points in the selection.")
        else:
            job = st.selectbox("Route for job", tracked["job_id"], key="route_job")
            route = data.query("gps_route", job)
            fig = charts.route_map(route, f"Approximate route · {job} ({len(route)} points)")
            show_chart(fig, route, "gps_route")


# ---------------------------------------------------------------------------
# 4. Device Monitoring
# ---------------------------------------------------------------------------


def page_devices(f: Filters) -> None:
    header("Device Monitoring", "Device health, battery levels and fault frequency.")
    health = data.query("device_health", f)
    if health.empty:
        empty()
        return

    flagged = health[health["needs_investigation"]]
    battery = data.query("battery_readings", f)

    cols = st.columns(5)
    cols[0].metric("Devices reporting", fmt_int(len(health)))
    cols[1].metric("Log entries", fmt_int(health["logs"].sum()))
    cols[2].metric("Error logs", fmt_int(health["errors"].sum()),
                   help=f"Fleet error rate {fmt_pct(health['errors'].sum() / health['logs'].sum())}")
    cols[3].metric(f"Low battery (≤{queries.LOW_BATTERY_THRESHOLD}%)", fmt_int(health["low_battery_readings"].sum()))
    cols[4].metric("⚠ Need investigation", fmt_int(len(flagged)))

    if len(flagged):
        st.warning(
            "**Devices requiring investigation:** " + ", ".join(flagged["device_id"])
            + f". Their error rate is at least {queries.ERROR_RATE_FLAG_MULTIPLIER:g}× the fleet rate.",
            icon="⚠️",
        )

    left, right = st.columns(2)
    with left:
        ranked = health.sort_values(["errors", "device_id"], ascending=[False, True])
        ranked = ranked.assign(label=[("⚠ " if flag else "") + d for d, flag in
                                      zip(ranked["device_id"], ranked["needs_investigation"])])
        colours = [theme.CRITICAL if flag else theme.SERIES[0] for flag in ranked["needs_investigation"]]
        fig = charts.bar_h(ranked, "errors", "label", "Error logs by device (⚠ = needs investigation)", "Error logs",
                           colours=colours, hover={"device_type": "Type", "logs": "Logs"})
        show_chart(fig, ranked.drop(columns="label"), "errors_by_device")
    with right:
        fig = charts.histogram(battery["battery"], "Battery level readings", "Battery (%)", bins=20,
                               marker=(queries.LOW_BATTERY_THRESHOLD, f"Low battery ≤{queries.LOW_BATTERY_THRESHOLD}%"))
        show_chart(fig, battery, "battery")

    left, right = st.columns(2)
    with left:
        period = period_picker("device_period")
        trend = data.query("device_errors_over_time", f, period)
        fig = charts.line(trend, "period_start", {"errors": "Error logs"}, f"{PERIOD_LABELS[period]} error logs",
                          "Error logs")
        show_chart(fig, trend, "errors_trend")
    with right:
        codes = data.query("error_code_counts", f)
        if codes.empty:
            empty("No warning or error codes in the selection.")
        else:
            codes = codes.assign(meaning=codes["error_code"].map(CODE_MEANINGS).fillna("Unknown code"))
            codes = codes.assign(label=codes["error_code"] + " · " + codes["meaning"])
            colours = [theme.LOG_STATUS_COLOURS.get(s, theme.NEUTRAL) for s in codes["status"]]
            fig = charts.bar_h(codes, "logs", "label", "Fault codes (red = ERROR, amber = WARNING)", "Logs",
                               colours=colours, hover={"status": "Status"})
            show_chart(fig, codes.drop(columns="label"), "error_codes")

    st.subheader("Device status")
    st.dataframe(
        health, hide_index=True, width="stretch",
        column_config={
            "error_rate": st.column_config.ProgressColumn("Error rate", format="percent", min_value=0.0,
                                                          max_value=max(float(health["error_rate"].max()), 0.01)),
            "avg_battery": st.column_config.NumberColumn("Avg battery (%)", format="%.0f"),
            "needs_investigation": st.column_config.CheckboxColumn("⚠ Investigate"),
        },
    )


# ---------------------------------------------------------------------------
# 5. Data Quality
# ---------------------------------------------------------------------------


def page_quality(_: Filters) -> None:
    header("Data Quality", "Problems found in the raw source files, by severity, and what cleaning did about them.")
    st.caption("The sidebar filters don't apply here: this page checks every raw record before cleaning.")

    report = data.validation_report()
    if report is None:
        empty(f"Raw CSV files not found in {data.raw_dir()}. Generate them with: "
              "python -m src.data_generation.generate_data")
        return

    summary, issues, totals = report["summary"], report["issues"], report["totals"]
    by_sev = totals["issues_by_severity"]

    cols = st.columns(6)
    cols[0].metric("Records checked", fmt_int(totals["total_records"]))
    cols[1].metric("Checks failed", f"{totals['checks_failed']} / {totals['checks_run']}")
    for col, severity in zip(cols[2:], theme.SEVERITY):
        col.metric(f"{theme.severity_label(severity)} issues", fmt_int(by_sev.get(severity, 0)))

    if issues.empty:
        st.success("All checks passed. No issues found.", icon="✅")
        cleaning_section()
        return

    left, right = st.columns([3, 2])
    with left:
        fig = charts.severity_bars(summary, "Issues per check")
        show_chart(fig, summary, "quality_checks")
    with right:
        st.subheader("Clean vs affected rows")
        rows = pd.DataFrame({
            "dataset": list(totals["records_by_dataset"]),
            "records": list(totals["records_by_dataset"].values()),
            "affected_rows": [totals["affected_rows_by_dataset"][d] for d in totals["records_by_dataset"]],
        })
        rows["clean_rows"] = rows["records"] - rows["affected_rows"]
        rows["pct_affected"] = rows["affected_rows"] / rows["records"].where(rows["records"] > 0)
        st.dataframe(rows, hide_index=True, width="stretch",
                     column_config={"pct_affected": st.column_config.NumberColumn("% affected", format="percent")})

    st.subheader("Check results")
    table = summary.assign(severity=summary["severity"].map(theme.severity_label),
                           result=summary["passed"].map({True: "✅ Passed", False: "❌ Failed"}))
    st.dataframe(table.drop(columns="passed"), hide_index=True, width="stretch",
                 column_config={"pct_rows_affected": st.column_config.NumberColumn("% rows affected", format="%.2f%%")})

    st.subheader("Problem records")
    c1, c2, c3 = st.columns([2, 2, 3])
    severities = c1.multiselect("Severity", list(theme.SEVERITY), format_func=theme.severity_label,
                                placeholder="All severities")
    datasets = c2.multiselect("Dataset", sorted(issues["dataset"].unique()), placeholder="All datasets")
    search = c3.text_input("Search record ID or reason", placeholder="e.g. JOB-00021 or swapped")
    shown = issues
    if severities:
        shown = shown[shown["severity"].isin(severities)]
    if datasets:
        shown = shown[shown["dataset"].isin(datasets)]
    if search:
        needle = search.strip().lower()
        shown = shown[shown["record_id"].str.lower().str.contains(needle, regex=False)
                      | shown["reason"].str.lower().str.contains(needle, regex=False)]
    st.caption(f"{len(shown):,} of {len(issues):,} issues")
    st.dataframe(shown.assign(severity=shown["severity"].map(theme.severity_label)),
                 hide_index=True, width="stretch", height=380)
    st.download_button("Download issues (CSV)", shown.to_csv(index=False).encode("utf-8"),
                       "fieldops_data_quality_issues.csv", "text/csv")

    cleaning_section()


def cleaning_section() -> None:
    """What the cleaning step fixed and excluded (the data every other page uses)."""
    st.subheader("What cleaning did")
    log = data.cleaning_log()
    if log is None:
        empty(f"No cleaning output in {data.processed_dir()}. Run: python -m src.pipeline")
        return
    changes, excluded = log["changes"], log["excluded"]
    st.caption("The raw files are never changed. Fixes that are certain are applied and logged cell by cell; "
               "anything that would need a guess is excluded with its reason. Every other page uses the result.")

    fixed_rows = changes[["dataset", "row_index"]].drop_duplicates()
    cols = st.columns(3)
    cols[0].metric("Rows fixed", fmt_int(len(fixed_rows)))
    cols[1].metric("Cells changed", fmt_int(len(changes)))
    cols[2].metric("Rows excluded", fmt_int(len(excluded)))
    if changes.empty and excluded.empty:
        st.success("Cleaning found nothing to fix or exclude.", icon="✅")
        return

    fixes = (fixed_rows.merge(changes[["dataset", "row_index", "rule"]].drop_duplicates())
             .groupby(["dataset", "rule"]).size().rename("rows").reset_index().assign(action="🔧 Fixed"))
    fixes["what_it_means"] = fixes["rule"].map(cd.FIX_RULES)
    drops = excluded.groupby(["dataset", "rule"]).size().rename("rows").reset_index().assign(action="🚫 Excluded")
    drops["what_it_means"] = drops["rule"].map(cd.EXCLUDE_RULES)
    by_rule = pd.concat([fixes, drops], ignore_index=True)[["action", "dataset", "rule", "rows", "what_it_means"]]
    st.dataframe(by_rule.sort_values(["action", "rows"], ascending=[False, False]), hide_index=True, width="stretch")

    for label, frame, filename in (("Show every change", changes, "fieldops_cleaning_changes.csv"),
                                   ("Show every excluded row", excluded, "fieldops_cleaning_excluded.csv")):
        with st.expander(f"{label} ({len(frame):,})"):
            st.dataframe(frame, hide_index=True, width="stretch", height=320)
            st.download_button("Download (CSV)", frame.to_csv(index=False).encode("utf-8"), filename, "text/csv",
                               key=filename)


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

PAGES: dict[str, tuple[str, Callable[[Filters], None]]] = {
    "Operational Overview": ("📊", page_overview),
    "Job Analytics": ("🧭", page_jobs),
    "GPS Monitoring": ("📍", page_gps),
    "Device Monitoring": ("🔋", page_devices),
    "Data Quality": ("🛡️", page_quality),
}


def main() -> None:
    st.set_page_config(page_title="FieldOps Intelligence", page_icon="📡", layout="wide")
    st.markdown(theme.CSS, unsafe_allow_html=True)

    st.sidebar.markdown("## 📡 FieldOps Intelligence")
    st.sidebar.caption("Field operations analytics · synthetic demo data")
    page = st.sidebar.radio("Section", list(PAGES), format_func=lambda p: f"{PAGES[p][0]}  {p}",
                            label_visibility="collapsed")

    if not data.database_exists():
        st.title("FieldOps Intelligence")
        st.error(
            f"Database not found at `{data.db_path()}`.\n\nBuild it from the project root:\n\n"
            "```\npython -m src.data_generation.generate_data\npython -m src.pipeline\n```",
            icon="🗄️",
        )
        return

    options = data.query("filter_options")
    filters = sidebar_filters(options)
    st.sidebar.divider()
    st.sidebar.caption("All data is synthetic and generated for demonstration. "
                       "This project is independent and not affiliated with any company.")

    PAGES[page][1](filters)


main()
