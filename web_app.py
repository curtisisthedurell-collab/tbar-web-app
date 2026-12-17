"""
web_app.py

Streamlit web port of the Mini T-Bar Processing Tool.

Processing pipeline:

    1. Upload a .cdf file from the Seabed Screw T-bar / CPT acquisition
       software (version 2.51). The file is parsed entirely in memory
       (``rdf_parser.parse_cdf_bytes``) -- nothing touches the server's disk
       and nothing persists between sessions. The .cdf format contains
       pre-calibrated engineering-unit data (Pen in metres, Tip in MPa, etc.)
       so no raw sensor calibration is required.
    2. The report-metadata and geometry forms pre-fill from the file's header
       section and remain fully editable.
    3. Two live previews -- (qn,T-bar or Su) vs Depth (inverted depth axis)
       and vs Time -- colour-coded Initial / Cycle N / Final segments.
    4. Download buttons produce the landscape PDF lab report and an auditable
       live-formula Excel workbook.

Access control: a shared passcode is read from ``st.secrets["TBAR_PASSCODE"]``
(Streamlit Cloud / secrets.toml) or the ``TBAR_PASSCODE`` environment
variable (fallback). With no passcode configured anywhere, the app runs
open with a visible warning banner so local development stays frictionless.

Run locally:
    python -m streamlit run web_app.py
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import pathlib
import re
from typing import Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MultipleLocator
import streamlit as st

from rdf_parser import parse_cdf_bytes
import dataclasses

from tbr_calc import (
    CalibrationSettings,
    compute_series,
    header_start_depth_cm,
    initial_withdrawal_end_index,
    rig_cycle_count,
    trim_air_gap,
)
from tbar_excel import build_excel
from tbar_pdf import (
    DEPTH_TICK_STEP_M,
    PlotAxisScale,
    ReportMetadata,
    build_combined_pdf,
    build_pdf,
)
from tbar_plotting import (
    plot_series_by_cycle, plot_static_cyclic_overlay, plot_time_depth_stack,
)

APP_TITLE = "Mini T-Bar Processing Tool"


# ---------------------------------------------------------------------------
# Default logos (bundled in assets/ alongside this file)
# ---------------------------------------------------------------------------

def _load_default_logo(filename: str) -> Optional[bytes]:
    try:
        return (pathlib.Path(__file__).parent / "assets" / filename).read_bytes()
    except Exception:
        return None

_DEFAULT_COMPANY_LOGO: Optional[bytes] = _load_default_logo("default_company_logo.png")
_DEFAULT_CLIENT_LOGO: Optional[bytes] = _load_default_logo("default_client_logo.png")
SERIES_QNT = "qn,T-bar (MPa)"
SERIES_SU = "Su (kPa)"


# ---------------------------------------------------------------------------
# Passcode gate
# ---------------------------------------------------------------------------

def _expected_passcode() -> str:
    try:
        secret = st.secrets.get("TBAR_PASSCODE", "")
        if secret:
            return str(secret)
    except Exception:
        pass
    return os.environ.get("TBAR_PASSCODE", "")


def access_gate() -> None:
    expected = _expected_passcode()
    if not expected:
        st.warning(
            "**Open access:** no `TBAR_PASSCODE` secret is configured, so "
            "anyone with this URL can use the tool. Set the secret before "
            "sharing the link publicly (locally: `.streamlit/secrets.toml`; "
            "on Streamlit Community Cloud: app *Settings > Secrets*)."
        )
        return
    if st.session_state.get("auth_ok"):
        return
    st.title(APP_TITLE)
    st.markdown("Enter the shared access passcode to use the tool.")
    password = st.text_input("Access passcode", type="password")
    if st.button("Unlock", type="primary"):
        if password == expected:
            st.session_state.auth_ok = True
            st.rerun()
        else:
            st.error("Incorrect passcode.")
    st.stop()


# ---------------------------------------------------------------------------
# Parsing and form helpers
# ---------------------------------------------------------------------------

@st.cache_data(show_spinner="Parsing .cdf file…")
def parse_uploaded(data: bytes, name: str):
    """Parse uploaded bytes into (TbarDataset, baseline CalibrationSettings).

    Cached on the raw bytes so repeated Streamlit re-runs (one per widget
    interaction) do not re-parse the file."""
    dataset = parse_cdf_bytes(data, source_name=name)
    base_calibration = CalibrationSettings.from_dataset(dataset)
    return dataset, base_calibration


def _to_float(text):
    """Plain finite number, or None for blank / unparseable / nan / inf."""
    text = (str(text) if text is not None else "").strip()
    if text == "":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def seed_form_defaults(dataset, base_cal: CalibrationSettings) -> None:
    """Pre-fill every form widget from a freshly parsed dataset."""
    # Extract test date from first data timestamp if available
    date_str = ""
    if dataset.timestamps and dataset.timestamps[0]:
        date_str = dataset.timestamps[0].strftime("%d/%m/%Y %H:%M")

    defaults = {
        "md_project": dataset.header_get("Project Name", "Project", default=""),
        "md_client": dataset.header_get("Client Name", "Client", default=""),
        "md_location": dataset.header_get("Location", default=""),
        "md_date": date_str,
        "md_operator": dataset.header_get("Operator", default=""),
        "md_recovery": "",
        "md_comments": "",
        "cal_tip_area": f"{base_cal.tip_area_mm2:g}",
        "cal_cone_id": dataset.header_get(
            "Cone", "Test Number", "Push Name", "Fix Number", default=""
        ),
        "cal_rod_diameter": f"{base_cal.rod_diameter_mm:g}",
        "cal_unit_weight": f"{base_cal.unit_weight_kn_m3:g}",
        "cal_nk": f"{base_cal.nk_factor:g}",
    }
    for key, value in defaults.items():
        st.session_state[key] = value
    # Air-gap trim: on by default whenever the header records a start depth.
    start_cm = header_start_depth_cm(dataset)
    st.session_state["trim_on"] = bool(start_cm and start_cm > 0)
    st.session_state["trim_start_cm"] = float(start_cm) if start_cm else 0.0


# Calibration form fields: (session key, label, rule, rule text). Every field
# must hold a plain number -- a typo must never silently fall back to the
# file's header value while the report prints what was typed.
_CAL_FIELDS = (
    ("cal_tip_area", "Tip Area (mm²)", lambda v: v > 0, "greater than 0"),
    ("cal_rod_diameter", "Rod Diameter (mm)", lambda v: v >= 0, "0 or more"),
    ("cal_unit_weight", "Unit Weight (kN/m³)", lambda v: v >= 0, "0 or more"),
    ("cal_nk", "Nk Factor", lambda v: v > 0, "greater than 0"),
)


def read_calibration() -> tuple:
    """Read the calibration form. Returns (CalibrationSettings or None,
    list of error messages); settings are None when any field is invalid."""
    values, errors = {}, []
    for key, label, ok, rule in _CAL_FIELDS:
        raw = str(st.session_state.get(key, "") or "").strip()
        value = _to_float(raw)
        if raw == "":
            errors.append(f"**{label}** is empty.")
        elif value is None:
            errors.append(
                f"**{label}** must be a plain number (got “{raw}”). Use a dot "
                "for decimals and no thousands separators, e.g. 10.5 or 2500."
            )
        elif not ok(value):
            errors.append(f"**{label}** must be {rule} (got {value:g}).")
        values[key] = value
    if errors:
        return None, errors
    return CalibrationSettings(
        tip_area_mm2=values["cal_tip_area"],
        rod_diameter_mm=values["cal_rod_diameter"],
        unit_weight_kn_m3=values["cal_unit_weight"],
        nk_factor=values["cal_nk"],
    ), []


def _axis_limits(prefix: str):
    auto = bool(st.session_state.get(f"{prefix}_auto", True))
    lo = _to_float(st.session_state.get(f"{prefix}_min"))
    hi = _to_float(st.session_state.get(f"{prefix}_max"))
    return auto, lo, hi


def read_plot_scales():
    dx_auto, dx_min, dx_max = _axis_limits("dx")
    dy_auto, dy_min, dy_max = _axis_limits("dy")
    tx_auto, tx_min, tx_max = _axis_limits("tx")
    ty_auto, ty_min, ty_max = _axis_limits("ty")
    qx_auto, qx_min, qx_max = _axis_limits("qx")
    qy_auto, qy_min, qy_max = _axis_limits("qy")
    depth_scale = PlotAxisScale(
        x_auto=dx_auto, x_min=dx_min, x_max=dx_max,
        y_auto=dy_auto, y_min=dy_min, y_max=dy_max,
    )
    time_scale = PlotAxisScale(
        x_auto=tx_auto, x_min=tx_min, x_max=tx_max,
        y_auto=ty_auto, y_min=ty_min, y_max=ty_max,
    )
    qa_scale = PlotAxisScale(
        x_auto=qx_auto, x_min=qx_min, x_max=qx_max,
        y_auto=qy_auto, y_min=qy_min, y_max=qy_max,
    )
    return depth_scale, time_scale, qa_scale


def read_report_metadata(
    resistance_label: str,
    company_logo_bytes: Optional[bytes] = None,
    client_logo_bytes: Optional[bytes] = None,
) -> ReportMetadata:
    def g(key: str) -> str:
        return str(st.session_state.get(key, "") or "")

    filename = str(st.session_state.get("source_filename", "") or "")
    return ReportMetadata(
        project=g("md_project"),
        client=g("md_client"),
        location_id=g("md_location"),
        test_date=g("md_date"),
        operator=g("md_operator"),
        cone_id=g("cal_cone_id"),
        unit_weight_kn_m3=g("cal_unit_weight"),
        nk_factor=g("cal_nk"),
        comments=g("md_comments"),
        source_filename=os.path.basename(filename),
        resistance_label=resistance_label,
        company_logo_bytes=company_logo_bytes,
        client_logo_bytes=client_logo_bytes,
    )


# ---------------------------------------------------------------------------
# Export builders (in-memory streams)
# ---------------------------------------------------------------------------

def build_pdf_bytes(metadata, series, values, depth_scale, time_scale, qa_scale,
                     single_color=None, highlight_last_n_cycles=None,
                     highlight_color="#ff0000",
                     depth_linewidth=1.0, initial_su_linewidth=1.0,
                     time_linewidth=1.0, qa_linewidth=1.0) -> bytes:
    buf = io.BytesIO()
    build_pdf(
        output_path=buf,
        metadata=metadata,
        depth_m=series.depth_m,
        resistance_series=values,
        su_kpa=series.su_kpa,
        elapsed_s=series.elapsed_s,
        depth_scale=depth_scale,
        time_scale=time_scale,
        qa_scale=qa_scale,
        cycles=series.cycles,
        single_color=single_color,
        highlight_last_n_cycles=highlight_last_n_cycles,
        highlight_color=highlight_color,
        depth_linewidth=depth_linewidth,
        initial_su_linewidth=initial_su_linewidth,
        time_linewidth=time_linewidth,
        qa_linewidth=qa_linewidth,
    )
    return buf.getvalue()


def build_combined_pdf_bytes(metadata, cyclic, static, depth_scale, time_scale,
                             qa_scale, single_color=None,
                             highlight_last_n_cycles=None,
                             highlight_color="#ff0000", depth_linewidth=1.0,
                             time_linewidth=1.0, qa_linewidth=1.0) -> bytes:
    buf = io.BytesIO()
    build_combined_pdf(
        output_path=buf, metadata=metadata, cyclic=cyclic, static=static,
        depth_scale=depth_scale, time_scale=time_scale, qa_scale=qa_scale,
        single_color=single_color,
        highlight_last_n_cycles=highlight_last_n_cycles,
        highlight_color=highlight_color, depth_linewidth=depth_linewidth,
        time_linewidth=time_linewidth, qa_linewidth=qa_linewidth,
    )
    return buf.getvalue()


def build_excel_bytes(dataset, metadata, calibration, series,
                      static_dataset=None, static_calibration=None,
                      static_series=None) -> bytes:
    buf = io.BytesIO()
    build_excel(
        output_path=buf,
        dataset=dataset,
        metadata=metadata,
        calibration=calibration,
        series=series,
        static_dataset=static_dataset,
        static_calibration=static_calibration,
        static_series=static_series,
    )
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Plot rendering
# ---------------------------------------------------------------------------

def _style_axes(ax) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    for spine in ("left", "bottom"):
        ax.spines[spine].set_color("#8a96a1")
    ax.tick_params(colors="#3a444d", labelsize=8)
    ax.title.set_color("#1f2d3a")
    ax.title.set_fontweight("bold")
    ax.xaxis.label.set_color("#3a444d")
    ax.yaxis.label.set_color("#3a444d")
    ax.grid(True, linestyle="--", linewidth=0.5, alpha=0.6)


def render_plot(container, x_values, y_values, cycles, xlabel, ylabel, title,
                scale: PlotAxisScale, invert_y: bool, legend_kwargs=None,
                single_color: Optional[str] = None,
                highlight_last_n_cycles: Optional[int] = None,
                highlight_color: str = "#ff0000",
                y_tick_step: Optional[float] = None,
                linewidth: float = 1.2) -> None:
    fig, ax = plt.subplots(figsize=(5.2, 4.3), dpi=130)
    _lkw = legend_kwargs if legend_kwargs is not None else {}
    plot_series_by_cycle(ax, x_values, y_values, cycles, linewidth=linewidth,
                         show_legend=True, legend_kwargs=_lkw,
                         single_color=single_color,
                         highlight_last_n_cycles=highlight_last_n_cycles,
                         highlight_color=highlight_color)
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    if y_tick_step:
        ax.yaxis.set_major_locator(MultipleLocator(y_tick_step))
    _style_axes(ax)
    if not scale.x_auto and scale.x_min is not None and scale.x_max is not None:
        ax.set_xlim(scale.x_min, scale.x_max)
    if not scale.y_auto and scale.y_min is not None and scale.y_max is not None:
        lo, hi = sorted((scale.y_min, scale.y_max))
        if invert_y:
            ax.set_ylim(hi, lo)
        else:
            ax.set_ylim(lo, hi)
    elif invert_y:
        ax.invert_yaxis()
    fig.tight_layout()
    container.pyplot(fig, use_container_width=True)
    plt.close(fig)


def render_time_stack(container, elapsed_s, values, depth_m, cycles,
                      value_label, time_scale: PlotAxisScale,
                      depth_scale: PlotAxisScale, single_color, linewidth,
                      depth_linewidth) -> None:
    """Full-width resistance vs Time with Depth vs Time beneath it on the
    same time axis -- the same layout as the PDF's time pages."""
    fig, (ax_top, ax_depth) = plt.subplots(
        2, 1, sharex=True, figsize=(10.5, 5.6), dpi=130,
        gridspec_kw=dict(height_ratios=[3, 2]), layout="constrained",
    )
    plot_time_depth_stack(
        ax_top, ax_depth, elapsed_s, values, depth_m, cycles, value_label,
        single_color=single_color, linewidth=linewidth,
        depth_linewidth=depth_linewidth, legend_kwargs=dict(fontsize=6.5),
    )
    ax_depth.yaxis.set_major_locator(MultipleLocator(DEPTH_TICK_STEP_M))
    _style_axes(ax_top)
    _style_axes(ax_depth)
    if not time_scale.x_auto and time_scale.x_min is not None and time_scale.x_max is not None:
        ax_depth.set_xlim(time_scale.x_min, time_scale.x_max)
    if not time_scale.y_auto and time_scale.y_min is not None and time_scale.y_max is not None:
        ax_top.set_ylim(time_scale.y_min, time_scale.y_max)
    if not depth_scale.y_auto and depth_scale.y_min is not None and depth_scale.y_max is not None:
        lo, hi = sorted((depth_scale.y_min, depth_scale.y_max))
        ax_depth.set_ylim(hi, lo)
    else:
        ax_depth.invert_yaxis()
    container.pyplot(fig, use_container_width=True)
    plt.close(fig)


def render_combined_plot(container, static_x, static_depth, cyclic_x,
                         cyclic_depth, xlabel, title, scale: PlotAxisScale,
                         highlight_last_n_cycles, highlight_color,
                         linewidth: float) -> None:
    """Static (green) + cyclic (blue) vs depth, last N cycles highlighted.
    Only the depth (Y) limits of ``scale`` are applied: the X axis differs
    between the qn,T-bar and Su plots, so it is always automatic."""
    fig, ax = plt.subplots(figsize=(5.2, 4.3), dpi=130)
    plot_static_cyclic_overlay(
        ax, static_x, static_depth, cyclic_x, cyclic_depth,
        highlight_last_n_cycles=highlight_last_n_cycles,
        highlight_color=highlight_color, linewidth=linewidth,
    )
    ax.axvline(0, color="#8a96a1", linewidth=0.6, zorder=1)
    ax.set_xlabel(xlabel)
    ax.set_ylabel("Depth (m)")
    ax.set_title(title)
    ax.yaxis.set_major_locator(MultipleLocator(DEPTH_TICK_STEP_M))
    _style_axes(ax)
    if not scale.y_auto and scale.y_min is not None and scale.y_max is not None:
        lo, hi = sorted((scale.y_min, scale.y_max))
        ax.set_ylim(hi, lo)
    else:
        ax.invert_yaxis()
    fig.tight_layout()
    container.pyplot(fig, use_container_width=True)
    plt.close(fig)


# ---------------------------------------------------------------------------
# Page setup and main flow
# ---------------------------------------------------------------------------

st.set_page_config(page_title=APP_TITLE, page_icon="🧪", layout="wide")
access_gate()

st.markdown("""
<style>
/* House colour: rgb(102,255,51) = #66FF33 */
section[data-testid="stSidebar"] { background-color: #f0fff0; }
section[data-testid="stSidebar"] h3 { color: #2d7a00; }
div[data-testid="stMetric"] label { color: #2d7a00 !important; }
div[data-testid="stMetric"] div[data-testid="stMetricValue"] { color: #1a3300 !important; }
.stDownloadButton > button { background-color: #66FF33 !important; color: #1a3300 !important; border: none !important; }
.stDownloadButton > button:hover { background-color: #4db300 !important; }
h1 { color: #1a3300 !important; }
</style>
""", unsafe_allow_html=True)

st.title("🧪 " + APP_TITLE)
st.caption("Mini T-Bar Processing — Web Edition")

# ---- Sidebar: upload, plotted series, axis scales -------------------------
with st.sidebar:
    st.subheader("Data files")
    uploaded = st.file_uploader(
        "Cyclic test .cdf (or any single test)", type=["cdf"],
        help="The main test: drives the forms, all four single-test plots, "
             "the PDF and the Excel workbook.",
    )
    static_uploaded = st.file_uploader(
        "Static test .cdf (optional)", type=["cdf"], key="static_file",
        help="A full up-and-down static stroke from the same location. When "
             "added, it is overlaid in green on combined qn,T-bar and Su vs "
             "depth plots alongside the cyclic test.",
    )

dataset = None
base_cal = None
static_dataset = None

if uploaded is not None:
    data = uploaded.getvalue()
    try:
        dataset, base_cal = parse_uploaded(data, uploaded.name)
    except Exception as exc:
        st.error(f"Could not parse this file:\n\n{exc}")
        st.stop()

    file_key = hashlib.sha256(data).hexdigest()
    if st.session_state.get("_file_key") != file_key:
        # Seed the forms before their widgets are created later in this run.
        # No st.rerun() here: a rerun before the sidebar is drawn makes
        # Streamlit discard every not-yet-drawn widget's value (smoothing,
        # colours, axis limits, the static start depth, ...).
        st.session_state["_file_key"] = file_key
        seed_form_defaults(dataset, base_cal)
    st.session_state["source_filename"] = uploaded.name

    if not dataset.timestamps:
        st.error("No sample rows found — is this a valid .cdf export?")
        st.stop()

    with st.sidebar:
        st.subheader("Air gap")
        st.checkbox(
            "Trim air gap (start depth at mudline)", key="trim_on",
            help="Drops every sample shallower than the start depth below and "
                 "zeroes depth there, so depth (and the overburden "
                 "correction) is measured below mudline. Pre-filled from the "
                 "file header 'Sample Start Depth (cm)'. Turn off for a file "
                 "that has already been trimmed and re-zeroed.",
        )
        st.number_input(
            "Mudline / start depth (cm)" + (" — cyclic" if static_uploaded else ""),
            min_value=0.0, max_value=500.0,
            step=0.5, format="%g", key="trim_start_cm",
            disabled=not st.session_state.get("trim_on"),
        )

if uploaded is None:
    # Forget the removed file, so adding it (or any file) back re-seeds the
    # forms -- its widgets were not drawn meanwhile, so Streamlit dropped them.
    st.session_state.pop("_file_key", None)
if static_uploaded is None:
    st.session_state.pop("_static_file_key", None)
else:
    static_data = static_uploaded.getvalue()
    try:
        static_dataset, _ = parse_uploaded(static_data, static_uploaded.name)
    except Exception as exc:
        st.error(f"Could not parse the static file:\n\n{exc}")
        st.stop()
    if not static_dataset.timestamps:
        st.error("No sample rows found in the static file.")
        st.stop()
    static_key = hashlib.sha256(static_data).hexdigest()
    if (st.session_state.get("_static_file_key") != static_key
            or "static_trim_start_cm" not in st.session_state):
        # Seed the static start depth before its widget is created below --
        # also when Streamlit dropped it while the widget was hidden (e.g.
        # the cyclic file was removed and re-added). No st.rerun() here:
        # rerunning before the forms are drawn would discard their values.
        st.session_state["_static_file_key"] = static_key
        _s_cm = header_start_depth_cm(static_dataset)
        st.session_state["static_trim_start_cm"] = float(_s_cm) if _s_cm else 0.0
    if dataset is not None:
        with st.sidebar:
            st.number_input(
                "Mudline / start depth (cm) — static",
                min_value=0.0, max_value=500.0, step=0.5, format="%g",
                key="static_trim_start_cm",
                disabled=not st.session_state.get("trim_on"),
                help="Pre-filled from the static file's own header.",
            )

# The datasets actually processed: the raw files, or air-gap-trimmed copies.
work_dataset = dataset
trim = None
static_work = static_dataset
static_trim = None
if dataset is not None and st.session_state.get("trim_on"):
    try:
        trim = trim_air_gap(dataset, float(st.session_state["trim_start_cm"]) / 100.0)
        if static_dataset is not None:
            static_trim = trim_air_gap(
                static_dataset,
                float(st.session_state.get("static_trim_start_cm") or 0.0) / 100.0,
            )
    except ValueError as exc:
        st.error(f"Air-gap trim failed: {exc}")
        st.stop()
    work_dataset = trim.dataset
    if static_trim is not None:
        static_work = static_trim.dataset

with st.sidebar:
    st.subheader("Smoothing")
    st.checkbox(
        "Moving average on qn,T-bar / Su", value=False, key="smooth_on",
        help="Centred moving average of qn,T-bar (Su follows, since it is "
             "qn,T-bar / Nk). Each push and pull stroke is smoothed on its "
             "own, so the window never averages across a reversal. Applies "
             "to the previews, the PDF and the Excel workbook (which keeps "
             "the unsmoothed columns alongside).",
    )
    st.number_input(
        "Window (points, odd)", min_value=3, max_value=51, value=5, step=2,
        key="smooth_window", disabled=not st.session_state.get("smooth_on"),
    )

with st.sidebar:
    st.divider()
    st.subheader("Logos (PDF footer)")
    st.caption(
        "Optional. Logos appear side-by-side in the PDF footer — "
        "company on the left, client on the right. PNG or JPG, any size."
    )
    company_logo_file = st.file_uploader(
        "Company logo", type=["png", "jpg", "jpeg"], key="logo_company"
    )
    client_logo_file = st.file_uploader(
        "Client logo", type=["png", "jpg", "jpeg"], key="logo_client"
    )

with st.sidebar:
    st.divider()
    st.subheader("Plotted quantity")
    series_choice = st.radio(
        "Resistance series",
        [SERIES_SU, SERIES_QNT],
        horizontal=True,
        label_visibility="collapsed",
    )
    st.divider()
    st.subheader("Trace colour")
    color_mode = st.radio(
        "Trace colour mode",
        ["Cycle-colour-coded", "Single colour", "Highlight last N cycles"],
        index=2,
        key="trace_color_mode",
        label_visibility="collapsed",
        help="Cycle-colour-coded gives every cycle its own colour (can "
             "look busy on a high cycle count). Single colour draws the "
             "whole trace in one colour. Highlight last N cycles draws the "
             "whole trace in a base colour with only the final remolding "
             "cycles redrawn on top in a bright colour, so the peak "
             "(initial push) and remolded tail both stand out at a glance.",
    )
    trace_color = None
    highlight_last_n_cycles = None
    highlight_color = "#ff0000"
    if color_mode == "Single colour":
        trace_color = st.color_picker(
            "Trace colour", value="#1f4e79", key="single_color_value",
        )
    elif color_mode == "Highlight last N cycles":
        c1, c2 = st.columns(2)
        trace_color = c1.color_picker(
            "Base colour", value="#1f4e79", key="highlight_base_color",
        )
        highlight_color = c2.color_picker(
            "Highlight colour", value="#ff0000", key="highlight_tail_color",
        )
        highlight_last_n_cycles = st.number_input(
            "Number of final cycles to highlight",
            min_value=1, max_value=50, value=5, step=1,
            key="highlight_last_n_cycles",
        )
    st.divider()
    st.subheader("Line thickness")
    st.caption(
        "Thinner lines can make a busy, high-cycle-count plot easier to "
        "read. Applies to both the previews below and the PDF report."
    )
    lw_depth = st.number_input(
        "Depth plot", min_value=0.3, max_value=4.0, value=1.0, step=0.1,
        key="lw_depth",
    )
    lw_initial_su = st.number_input(
        "Initial Su plot", min_value=0.3, max_value=4.0, value=1.0, step=0.1,
        key="lw_initial_su",
    )
    lw_time = st.number_input(
        "Time plot (qn,T-bar / Su)", min_value=0.3, max_value=4.0, value=1.0,
        step=0.1, key="lw_time",
    )
    lw_qa = st.number_input(
        "Depth vs Time", min_value=0.3, max_value=4.0,
        value=1.0, step=0.1, key="lw_qa",
    )
    st.divider()
    st.subheader("Axis scales")
    with st.expander("Depth plot"):
        st.caption("X: resistance  |  Y: depth (inverted)")
        st.checkbox("Auto X", value=True, key="dx_auto")
        c1, c2 = st.columns(2)
        c1.text_input("Min", key="dx_min")
        c2.text_input("Max", key="dx_max")
        st.checkbox("Auto Y", value=True, key="dy_auto")
        c1, c2 = st.columns(2)
        c1.text_input("Min", key="dy_min")
        c2.text_input("Max", key="dy_max")
    with st.expander("Time plot"):
        st.caption("X: time (also the Depth vs Time panel)  |  Y: resistance "
                   "(single-test report only)")
        st.checkbox("Auto X", value=True, key="tx_auto")
        c1, c2 = st.columns(2)
        c1.text_input("Min", key="tx_min")
        c2.text_input("Max", key="tx_max")
        st.checkbox("Auto Y", value=True, key="ty_auto")
        c1, c2 = st.columns(2)
        c1.text_input("Min", key="ty_min")
        c2.text_input("Max", key="ty_max")
    with st.expander("Depth vs Time"):
        st.caption("Y: depth (inverted)  |  X follows the Time plot")
        st.checkbox("Auto Y", value=True, key="qy_auto")
        c1, c2 = st.columns(2)
        c1.text_input("Min", key="qy_min")
        c2.text_input("Max", key="qy_max")

# ---- Landing state --------------------------------------------------------
if dataset is None:
    st.info(
        "**Get started:** upload a `.cdf` file using the sidebar. The tool "
        "pre-fills every editable field from the file's header, draws both "
        "cycle-colour-coded plots, and lets you download the PDF lab report "
        "and the auditable Excel workbook."
    )
    st.markdown(
        "1. **Upload** a T-Bar `.cdf` export (pre-calibrated engineering units) "
        "— optionally add the **static test** too, to overlay it on the cyclic test\n"
        "2. Review/edit the **metadata** and **geometry** forms\n"
        "3. Toggle **qn,T-bar / Su** and adjust **axis scales** as needed\n"
        "4. **Download** the PDF report and/or Excel workbook"
    )
    st.stop()

# ---- Forms (pre-filled from the file, fully editable) ----------------------
st.success(
    f"Loaded **{uploaded.name}** — {len(dataset.timestamps):,} samples."
)
if trim is not None:
    st.info(
        f"**Air gap trimmed at {trim.mudline_pen_m * 100:g} cm:** removed "
        f"{trim.removed_count:,} of {trim.original_count:,} samples above "
        f"mudline; {len(work_dataset.timestamps):,} remain. Depth is now "
        f"measured below mudline."
    )
else:
    st.caption("Air gap not trimmed — depth is measured from the first sample.")
if static_dataset is not None:
    _msg = (f"Static test **{static_uploaded.name}** — "
            f"{len(static_dataset.timestamps):,} samples")
    if static_trim is not None:
        _msg += (f"; air gap trimmed at {static_trim.mudline_pen_m * 100:g} cm "
                 f"({static_trim.removed_count:,} removed, "
                 f"{len(static_work.timestamps):,} remain)")
    st.success(_msg + ". Shown with the cyclic test on the combined plots below.")
if st.session_state.get("smooth_on"):
    st.caption(
        f"Smoothing: {st.session_state.get('smooth_window')}-point moving "
        "average applied to qn,T-bar and Su (within each push/pull stroke)."
    )

form_left, form_right = st.columns(2, gap="medium")
with form_left:
    st.markdown("**Report metadata** *(pre-filled from file, editable)*")
    st.text_input("Project", key="md_project")
    st.text_input("Client", key="md_client",
                  help="Pre-filled from file if present.")
    st.text_input("Location ID", key="md_location")
    st.text_input("Test Date", key="md_date")
    st.text_input("Operator", key="md_operator")
    st.text_input("Box Core Recovery (m)", key="md_recovery",
                  placeholder="e.g. 0.40",
                  help="In metres, typed by the processor (not in the .cdf "
                       "file). Optional. Printed on the PDF as e.g. 0.40 m "
                       "and saved in the Excel workbook.")
with form_right:
    st.markdown("**Geometry & analysis** *(pre-filled from file header, editable)*")
    r1a, r1b = st.columns(2)
    r1a.text_input("Tip Area (mm²)", key="cal_tip_area",
                   help="From file header 'Tip Area (mm)'")
    r1b.text_input("Cone ID", key="cal_cone_id",
                   help="From file header Fix/Test/Push Number")
    r2a, r2b = st.columns(2)
    r2a.text_input("Rod Diameter (mm)", key="cal_rod_diameter")
    r2b.text_input("Unit Weight (kN/m³)", key="cal_unit_weight")
    st.text_input("Nk Factor", key="cal_nk",
                   help="From file header 'N Value'. Must be greater than 0.")

st.text_area("Comments", key="md_comments", height=68)

# ---- Compute ----------------------------------------------------------------
calibration, _cal_errors = read_calibration()
if calibration is None:
    st.error(
        "Please correct the Geometry & analysis form:\n\n"
        + "\n".join(f"- {e}" for e in _cal_errors)
    )
    st.stop()
# Box core recovery: optional, in metres ("0.40" or "0.40 m").
_rec_raw = str(st.session_state.get("md_recovery", "") or "").strip()
_rec_txt = re.sub(r"\s*m$", "", _rec_raw, flags=re.IGNORECASE)
recovery_m = _to_float(_rec_txt) if _rec_raw else None
if _rec_raw and (recovery_m is None or recovery_m < 0):
    st.error(
        f"**Box Core Recovery** must be a length in metres, e.g. 0.40 "
        f"(got “{_rec_raw}”). Leave it blank if not known."
    )
    st.stop()
if recovery_m is not None and recovery_m > 2:
    st.warning(
        f"Box Core Recovery is {recovery_m:g} m — is that in centimetres? "
        "The field is in metres (e.g. 0.40)."
    )
if trim is not None:
    calibration.depth_datum_m = trim.mudline_pen_m
if st.session_state.get("smooth_on"):
    _w = int(st.session_state.get("smooth_window") or 5)
    calibration.smoothing_window = _w if _w % 2 else _w + 1
try:
    series = compute_series(work_dataset, calibration)
except Exception as exc:
    st.error(f"Calculation failed: {exc}")
    st.stop()

# Static test: same probe geometry, Nk and smoothing as the cyclic test,
# depth zeroed at its own mudline.
static_series = None
static_cal = None
if static_work is not None:
    static_cal = dataclasses.replace(
        calibration,
        depth_datum_m=static_trim.mudline_pen_m if static_trim is not None else None,
    )
    try:
        static_series = compute_series(static_work, static_cal)
    except Exception as exc:
        st.error(f"Static test calculation failed: {exc}")
        st.stop()

values, res_label = (
    ((series.su_kpa, "Undrained Shear Strength, Su (kPa)") if series_choice == SERIES_SU
     else (series.qnt_mpa, "qn,T-bar (MPa)"))
)
depth_scale, time_scale, qa_scale = read_plot_scales()

# ---- Summary metrics + live previews ---------------------------------------
max_depth_m = max(series.depth_m) if series.depth_m else 0.0
n_cycles = rig_cycle_count(series.depth_m)
max_tilt = None
tilt_vals = [v for v in work_dataset.extra_columns.get("combined_tilt_deg", [])
             if v is not None]
if tilt_vals:
    max_tilt = max(tilt_vals)

m1, m2, m3, m4 = st.columns(4)
m1.metric("Samples", f"{len(work_dataset.timestamps):,}")
m2.metric("Max penetration" + (" (BML)" if trim is not None else ""),
          f"{max_depth_m:.3f} m")
m3.metric(
    "Cycles", n_cycles,
    help="Counted the way the rig counts them: one per push-down stroke, "
         "so the initial penetration is cycle 1 and the final withdrawal "
         "is the last cycle's pull-up. Should match the file header's "
         f"'Cycle Quantity' ({dataset.header_get('Cycle Quantity', default='n/a')}).",
)
if max_tilt is not None:
    m4.metric("Max combined tilt", f"{max_tilt:.1f}°")
else:
    m4.metric("Nk Factor", f"{calibration.nk_factor:g}")

if static_series is not None:
    st.subheader("Static and cyclic tests")
    st.caption(
        "Static test in green, cyclic test in blue"
        + (f", final {highlight_last_n_cycles} cycles of the cyclic test in "
           "the highlight colour" if highlight_last_n_cycles else "")
        + ". Depth axis limits follow the Depth plot settings."
    )
    comb_1, comb_2 = st.columns(2)
    render_combined_plot(
        comb_1, static_series.qnt_mpa, static_series.depth_m,
        series.qnt_mpa, series.depth_m, "qn,T-bar (MPa)",
        "qn,T-bar vs Depth", depth_scale, highlight_last_n_cycles,
        highlight_color, lw_depth,
    )
    render_combined_plot(
        comb_2, static_series.su_kpa, static_series.depth_m,
        series.su_kpa, series.depth_m, "Undrained Shear Strength, Su (kPa)",
        "Undrained Shear Strength, Su vs Depth", depth_scale,
        highlight_last_n_cycles, highlight_color, lw_depth,
    )
    st.subheader("Cyclic test")

plot_col_1, plot_col_2 = st.columns(2)
_title_label = re.sub(r'\s*\([^)]*\)', '', res_label).strip()
render_plot(plot_col_1, values, series.depth_m, series.cycles,
            res_label, "Depth (m)", f"{_title_label} vs Depth",
            depth_scale, invert_y=True, single_color=trace_color,
            highlight_last_n_cycles=highlight_last_n_cycles,
            highlight_color=highlight_color, y_tick_step=DEPTH_TICK_STEP_M,
            linewidth=lw_depth)
initial_end_idx = initial_withdrawal_end_index(series.depth_m, series.cycles)
initial_depth = series.depth_m[:initial_end_idx + 1]
initial_su = series.su_kpa[:initial_end_idx + 1]
render_plot(plot_col_2, initial_su, initial_depth, [],
            "Su (kPa)", "Depth (m)", "Initial Push and Retraction Su vs Depth",
            PlotAxisScale(), invert_y=True, y_tick_step=DEPTH_TICK_STEP_M,
            single_color=trace_color or "#1f4e79",
            linewidth=lw_initial_su)

# Time plots with Depth vs Time beneath, as on the PDF's time pages: both
# qn,T-bar and Su (time limits only) in combined mode, else the chosen series.
if static_series is not None:
    _time_x_only = PlotAxisScale(x_auto=time_scale.x_auto,
                                 x_min=time_scale.x_min, x_max=time_scale.x_max)
    _stacks = [(series.qnt_mpa, "qn,T-bar (MPa)", _time_x_only),
               (series.su_kpa, "Undrained Shear Strength, Su (kPa)", _time_x_only)]
else:
    _stacks = [(values, res_label, time_scale)]
for _vals, _label, _tscale in _stacks:
    render_time_stack(st, series.elapsed_s, _vals, series.depth_m,
                      series.cycles, _label, _tscale, qa_scale, trace_color,
                      lw_time, lw_qa)

# ---- Exports ----------------------------------------------------------------
_company_logo = company_logo_file.getvalue() if company_logo_file is not None else _DEFAULT_COMPANY_LOGO
_client_logo = client_logo_file.getvalue() if client_logo_file is not None else _DEFAULT_CLIENT_LOGO
metadata = read_report_metadata(res_label, _company_logo, _client_logo)
# Print the numbers actually used, not the raw text typed into the form.
metadata.unit_weight_kn_m3 = f"{calibration.unit_weight_kn_m3:g}"
metadata.nk_factor = f"{calibration.nk_factor:g}"
metadata.box_core_recovery_m = recovery_m
if trim is not None and static_series is not None:
    _c_cm = f"{trim.mudline_pen_m * 100:g}"
    _s_cm = f"{static_trim.mudline_pen_m * 100:g}" if static_trim is not None else None
    metadata.depth_datum = (
        f"Mudline at {_c_cm} cm (air gap trimmed, both tests)" if _s_cm == _c_cm
        else f"Mudline (air gap trimmed: cyclic {_c_cm} cm, static {_s_cm} cm)"
    )
elif trim is not None:
    metadata.depth_datum = (
        f"Mudline at {trim.mudline_pen_m * 100:g} cm "
        f"(air gap trimmed, {trim.removed_count:,} of "
        f"{trim.original_count:,} samples removed)"
    )
else:
    metadata.depth_datum = "First sample (air gap not trimmed)"
if static_series is not None:
    metadata.static_source_filename = static_uploaded.name
    metadata.static_depth_datum = (
        f"Mudline at {static_trim.mudline_pen_m * 100:g} cm (air gap trimmed, "
        f"{static_trim.removed_count:,} of {static_trim.original_count:,} "
        "samples removed)" if static_trim is not None
        else "First sample (air gap not trimmed)"
    )
metadata.smoothing = (
    f"{calibration.smoothing_window}-pt moving avg"
    if calibration.smoothing_window > 1 else "None"
)

# Placeholders are filled with a disabled button *before* the (slow) PDF/Excel
# generation below, so a stale download button from the previous run's edited
# fields cannot stay on screen -- and clickable -- while this run recomputes.
dl1, dl2 = st.columns(2)
pdf_slot = dl1.empty()
xlsx_slot = dl2.empty()
_pdf_label = ("⬇️ Export PDF report (static + cyclic, 3 pages)"
              if static_series is not None else "⬇️ Export PDF report")
pdf_slot.button(_pdf_label, disabled=True, use_container_width=True)
xlsx_slot.button("⬇️ Export Excel workbook (.xlsx)", disabled=True, use_container_width=True)

pdf_bytes = b""
xlsx_bytes = b""
try:
    if static_series is not None:
        pdf_bytes = build_combined_pdf_bytes(
            metadata, series, static_series, depth_scale, time_scale, qa_scale,
            single_color=trace_color,
            highlight_last_n_cycles=highlight_last_n_cycles,
            highlight_color=highlight_color,
            depth_linewidth=lw_depth,
            time_linewidth=lw_time,
            qa_linewidth=lw_qa,
        )
    else:
        pdf_bytes = build_pdf_bytes(
            metadata, series, values, depth_scale, time_scale, qa_scale,
            single_color=trace_color,
            highlight_last_n_cycles=highlight_last_n_cycles,
            highlight_color=highlight_color,
            depth_linewidth=lw_depth,
            initial_su_linewidth=lw_initial_su,
            time_linewidth=lw_time,
            qa_linewidth=lw_qa,
        )
except Exception as exc:
    st.error(f"PDF export failed: {exc}")
try:
    xlsx_bytes = build_excel_bytes(work_dataset, metadata, calibration, series,
                                   static_work, static_cal, static_series)
except Exception as exc:
    st.error(f"Excel export failed: {exc}")

safe_name = "".join(
    ch for ch in metadata.location_id.strip() if ch not in '\\/:*?"<>|'
).strip() or "tbar_report"

pdf_slot.download_button(
    _pdf_label,
    data=pdf_bytes,
    file_name=f"{safe_name}.pdf",
    mime="application/pdf",
    disabled=not pdf_bytes,
    use_container_width=True,
)
xlsx_slot.download_button(
    "⬇️ Export Excel workbook (.xlsx)",
    data=xlsx_bytes,
    file_name=f"{safe_name}.xlsx",
    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    disabled=not xlsx_bytes,
    use_container_width=True,
)

# ---- Provenance -------------------------------------------------------------
with st.expander("Parsed file header (provenance)"):
    for key, val in dataset.header.items():
        if key == "_notes":
            continue
        st.markdown(f"- **{key}:** {val}" if val else f"- **{key}:** *(empty)*")

st.caption(
    "Web edition of the Mini T-Bar Processing Tool · "
    "uploads are processed in memory and never stored."
)
