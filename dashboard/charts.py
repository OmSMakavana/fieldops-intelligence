"""
Plotly figure builders for the dashboard.

These functions only draw. They take DataFrames that the analytics or
validation modules have already calculated and never compute metrics
themselves.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

import theme


def _finish(fig: go.Figure, title: str, height: int) -> go.Figure:
    fig.update_layout(template="fieldops_dark", title=title, height=height)
    return fig


def bar_h(
    df: pd.DataFrame,
    value: str,
    category: str,
    title: str,
    value_label: str,
    colours: Sequence[str] | None = None,
    hover: Mapping[str, str] | None = None,
    value_format: str = ",.0f",
    height: int | None = None,
) -> go.Figure:
    """Horizontal ranked bars, largest at the top.

    One series uses one colour (series slot 1). ``colours`` gives one colour
    per row, for bars whose colour means a status. ``hover`` maps extra
    columns to their labels in the tooltip.
    """
    hover = dict(hover or {})
    custom = df[list(hover)] if hover else None
    lines = [f"<b>%{{y}}</b>", f"{value_label}: %{{x:{value_format}}}"]
    lines += [f"{label}: %{{customdata[{i}]}}" for i, label in enumerate(hover.values())]

    fig = go.Figure(
        go.Bar(
            x=df[value],
            y=df[category],
            orientation="h",
            marker=dict(color=list(colours) if colours is not None else theme.SERIES[0], line=dict(width=0)),
            customdata=custom,
            hovertemplate="<br>".join(lines) + "<extra></extra>",
        )
    )
    fig.update_yaxes(autorange="reversed", showgrid=False, type="category")
    fig.update_xaxes(title=value_label, tickformat=value_format)
    return _finish(fig, title, height or max(260, 28 * len(df) + 90))


def bar_v(
    df: pd.DataFrame,
    category: str,
    value: str,
    title: str,
    value_label: str,
    colour_map: Mapping[str, str] | None = None,
    height: int = 340,
) -> go.Figure:
    """Vertical bars for a few categories. ``colour_map`` colours bars whose category is a status."""
    colours = [colour_map.get(c, theme.NEUTRAL) for c in df[category]] if colour_map else theme.SERIES[0]
    fig = go.Figure(
        go.Bar(
            x=df[category],
            y=df[value],
            marker=dict(color=colours, line=dict(width=0)),
            text=df[value],
            texttemplate="%{text:,}",
            textposition="outside",
            textfont=dict(color=theme.INK_MUTED),
            cliponaxis=False,
            hovertemplate=f"<b>%{{x}}</b><br>{value_label}: %{{y:,}}<extra></extra>",
        )
    )
    fig.update_xaxes(showgrid=False, type="category")
    fig.update_yaxes(title=value_label, rangemode="tozero")
    return _finish(fig, title, height)


def line(
    df: pd.DataFrame,
    x: str,
    series: Mapping[str, str],
    title: str,
    y_label: str,
    height: int = 360,
) -> go.Figure:
    """One or more lines over time on one shared axis.

    ``series`` maps a column to its display name. Each line is also named at
    its last point, so identity never depends on colour alone.
    """
    fig = go.Figure()
    for i, (column, name) in enumerate(series.items()):
        fig.add_trace(
            go.Scatter(
                x=df[x],
                y=df[column],
                name=name,
                mode="lines+markers" if len(df) <= 60 else "lines",
                line=dict(color=theme.SERIES[i], width=2),
                marker=dict(size=8, line=dict(width=2, color=theme.SURFACE)),
                hovertemplate=f"{name}: %{{y:,}}<extra></extra>",
            )
        )
        if len(series) > 1 and len(df):
            fig.add_annotation(
                x=df[x].iloc[-1], y=df[column].iloc[-1], text=name, showarrow=False,
                xanchor="left", xshift=8, font=dict(color=theme.INK_MUTED, size=12),
            )
    fig.update_layout(hovermode="x unified", showlegend=len(series) > 1)
    fig.update_yaxes(title=y_label, rangemode="tozero")
    fig.update_xaxes(showgrid=False)
    return _finish(fig, title, height)


def histogram(
    values: pd.Series,
    title: str,
    x_label: str,
    bins: int = 30,
    marker: tuple[float, str] | None = None,
    height: int = 340,
) -> go.Figure:
    """Distribution of one measure. ``marker`` = (x, label) draws a labelled reference line."""
    fig = go.Figure(
        go.Histogram(
            x=values,
            nbinsx=bins,
            marker=dict(color=theme.SERIES[0], line=dict(width=1, color=theme.SURFACE)),
            hovertemplate=f"{x_label}: %{{x}}<br>Count: %{{y:,}}<extra></extra>",
        )
    )
    if marker is not None:
        fig.add_vline(x=marker[0], line=dict(color=theme.INK_MUTED, width=1))
        fig.add_annotation(
            x=marker[0], y=1, yref="paper", text=marker[1], showarrow=False,
            xanchor="left", xshift=6, yanchor="top", font=dict(color=theme.INK_MUTED, size=12),
        )
    fig.update_xaxes(title=x_label, showgrid=False)
    fig.update_yaxes(title="Count")
    fig.update_layout(bargap=0.04)
    return _finish(fig, title, height)


def severity_bars(summary: pd.DataFrame, title: str) -> go.Figure:
    """Issues per failed check, one bar each, coloured and labelled by severity.

    ``summary`` is ``ValidationReport.summary()``.
    """
    failed = summary[summary["issues"] > 0].copy()
    failed["label"] = failed["dataset"] + " · " + failed["check"]
    # Most severe first; within a severity, most issues first.
    rank = {s: i for i, s in enumerate(theme.SEVERITY)}
    failed = failed.assign(_rank=failed["severity"].map(rank)).sort_values(["_rank", "issues"], ascending=[True, False])
    fig = go.Figure()
    for severity, (colour, icon, label) in theme.SEVERITY.items():
        part = failed[failed["severity"] == severity]
        if part.empty:
            continue
        fig.add_trace(
            go.Bar(
                x=part["issues"],
                y=part["label"],
                orientation="h",
                name=f"{icon} {label}",
                marker=dict(color=colour, line=dict(width=0)),
                customdata=part[["affected_rows", "pct_rows_affected"]],
                hovertemplate=(
                    "<b>%{y}</b><br>" + f"Severity: {icon} {label}<br>"
                    "Issues: %{x:,}<br>Rows affected: %{customdata[0]:,} (%{customdata[1]}%)<extra></extra>"
                ),
            )
        )
    fig.update_yaxes(autorange="reversed", showgrid=False, type="category", categoryorder="array",
                     categoryarray=list(failed["label"]))
    fig.update_xaxes(title="Issues found")
    return _finish(fig, title, max(260, 30 * len(failed) + 110))


def route_map(route: pd.DataFrame, title: str, height: int = 460) -> go.Figure:
    """A job's GPS track on a dark map: the path in time order, start and end marked."""
    fig = px.line_map(route, lat="latitude", lon="longitude", hover_name="gps_id", hover_data={"timestamp": True})
    fig.update_traces(line=dict(color=theme.SERIES[0], width=2), mode="lines+markers", marker=dict(size=8))
    ends = route.iloc[[0, -1]].assign(point=["Start", "End"])
    for (_, row), colour in zip(ends.iterrows(), (theme.SERIES[2], theme.SERIES[1])):
        fig.add_trace(
            go.Scattermap(
                lat=[row["latitude"]], lon=[row["longitude"]], mode="markers+text",
                marker=dict(size=13, color=colour), text=[row["point"]], textposition="top right",
                textfont=dict(color=theme.INK), name=row["point"],
                hovertemplate=f"<b>{row['point']}</b><br>{row['timestamp']}<extra></extra>",
            )
        )
    fig.update_layout(
        map=dict(
            style="carto-darkmatter",
            center=dict(lat=float(route["latitude"].median()), lon=float(route["longitude"].median())),
            zoom=14,
        ),
        showlegend=False,
        margin=dict(l=0, r=0, t=48, b=0),
    )
    return _finish(fig, title, height)
