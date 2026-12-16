"""
Colours, Plotly template and page CSS for the dark dashboard.

Colours have fixed jobs, so they mean the same thing on every page:

* SERIES: identity (which series is which), always used in this order.
* STATUS: state (good / warning / serious / critical / neutral). Never used
  for a plain series, and always shown together with a text label or icon,
  so no meaning depends on colour alone.
"""

from __future__ import annotations

import plotly.graph_objects as go
import plotly.io as pio

# Surfaces and ink
PAGE = "#0b0b0b"
SURFACE = "#191919"
INK = "#efefef"
INK_MUTED = "#9c9c9c"
GRID = "#303030"
AXIS = "#474747"
BORDER = "rgba(255,255,255,0.10)"
FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'

# Categorical series colours (dark-mode steps), in fixed order.
SERIES = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]

# Status colours
GOOD = "#0aac23"
WARNING = "#fbb315"
SERIOUS = "#f18a59"
CRITICAL = "#dc3c3d"
NEUTRAL = "#9c9c9c"

# Validation severity -> (colour, icon, label). Icon + label carry the meaning; colour reinforces it.
SEVERITY: dict[str, tuple[str, str, str]] = {
    "critical": (CRITICAL, "⛔", "Critical"),
    "high": (SERIOUS, "▲", "High"),
    "medium": (WARNING, "◆", "Medium"),
    "low": (NEUTRAL, "ℹ", "Low"),
}

JOB_STATUS_COLOURS = {"completed": GOOD, "partial": WARNING, "cancelled": NEUTRAL, "failed": CRITICAL}
LOG_STATUS_COLOURS = {"OK": GOOD, "WARNING": WARNING, "ERROR": CRITICAL}


def severity_label(severity: str) -> str:
    """'critical' -> '⛔ Critical'."""
    _, icon, label = SEVERITY.get(severity, (NEUTRAL, "•", severity.title()))
    return f"{icon} {label}"


# ---------------------------------------------------------------------------
# Plotly template
# ---------------------------------------------------------------------------

_axis = dict(
    gridcolor=GRID,
    gridwidth=1,
    linecolor=AXIS,
    zeroline=False,
    tickfont=dict(color=INK_MUTED, size=12),
    title=dict(font=dict(color=INK_MUTED, size=12)),
    automargin=True,
)

TEMPLATE = go.layout.Template(
    layout=dict(
        paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE,
        font=dict(family=FONT, color=INK, size=13),
        title=dict(font=dict(size=15, color=INK), x=0.01, xanchor="left", yref="container", y=0.98, yanchor="top"),
        colorway=SERIES,
        xaxis=_axis,
        yaxis=_axis,
        # Legend sits on the title row, right-aligned, so it never covers the title or the plot.
        legend=dict(orientation="h", yref="container", y=0.98, yanchor="top", xanchor="right", x=0.99,
                    font=dict(color=INK_MUTED)),
        hoverlabel=dict(bgcolor="#262626", bordercolor=AXIS, font=dict(family=FONT, color=INK, size=13)),
        margin=dict(l=12, r=24, t=56, b=12),
        bargap=0.35,
        barcornerradius=4,
    )
)
pio.templates["fieldops_dark"] = TEMPLATE
pio.templates.default = "fieldops_dark"


# ---------------------------------------------------------------------------
# Page CSS
# ---------------------------------------------------------------------------

CSS = f"""
<style>
  /* KPI tiles */
  div[data-testid="stMetric"] {{
      background: {SURFACE};
      border: 1px solid {BORDER};
      border-radius: 10px;
      padding: 14px 16px;
  }}
  div[data-testid="stMetricLabel"] p {{ color: {INK_MUTED}; font-size: 0.85rem; }}
  div[data-testid="stMetricValue"] {{ font-size: 1.7rem; }}

  /* Chart cards */
  div[data-testid="stPlotlyChart"] {{
      border: 1px solid {BORDER};
      border-radius: 10px;
      overflow: hidden;
  }}

  /* Section headers */
  h1, h2, h3 {{ letter-spacing: -0.01em; }}
  .fo-subtitle {{ color: {INK_MUTED}; margin-top: -0.6rem; margin-bottom: 1.2rem; }}
  .fo-note {{ color: {INK_MUTED}; font-size: 0.85rem; }}
</style>
"""
