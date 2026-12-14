"""
tbr_calc.py

Engineering-unit processing for T-bar/CPT penetrometer data from .cdf files.

Input data (from rdf_parser.parse_cdf_*) is already in engineering units:
  - Penetration:      Pen (m)          → stored in dataset.position_raw
  - Tip resistance:   Tip (MPa Qc)     → stored in dataset.load_raw

The calculations applied here are:

Depth zeroing:
    Depth [m] = Pen [m] - Pen_first_sample [m]

    Pen values in the .cdf file are absolute readings from the start of the
    test; zeroing at the first sample makes depth relative to the surface.

Air-gap trim (optional, see ``trim_air_gap``):
    Depth [m] = Pen [m] - Mudline Pen [m]   (samples with Pen < Mudline dropped)

    The probe usually starts some distance above the seabed / sample surface;
    the .cdf header records this as "Sample Start Depth (cm)". Trimming drops
    every sample shallower than that Pen and zeroes depth at it, so depth
    (and therefore the overburden correction) is measured below mudline.

Overburden correction:
    Overburden [MPa]
        = Unit Weight [kN/m³] × Depth [m] × (Rod Area [m²] / Tip Area [m²]) / 1000

    Unit weight × depth gives in-situ overburden stress in kPa; the rod/tip
    area ratio accounts for the push-rod displacing soil above the probe
    (analogous to the unequal end-area correction for cone penetrometers);
    /1000 converts kPa → MPa to match the resistance units.

Net tip resistance (qn,T-bar):
    qn,T-bar [MPa] = Tip Resistance [MPa] - Overburden Correction [MPa]

Undrained shear strength (Su):
    Su [kPa] = qn,T-bar [MPa] / Nk × 1000

    Su is reported in kPa (standard geotechnical convention); ×1000 converts
    MPa → kPa before dividing by the bearing factor Nk.  Nk defaults to the
    value in the file's "N Value" header field (typically 10–12 for T-bar
    tests); the user can override it in the UI.

Moving-average smoothing (optional, ``CalibrationSettings.smoothing_window``):
    qn,T-bar_smoothed[i] = mean(qn,T-bar[j]) for j in a centred N-point window
    Su_smoothed[i]       = qn,T-bar_smoothed[i] / Nk × 1000

    The window never crosses a push/pull reversal: each stroke (a
    monotonic run of depth between turning points) is smoothed on its own,
    with the window shrinking at stroke ends, so push and pull resistances
    (opposite signs) are never averaged together at the turning points.

Tip Area is read directly from the "Tip Area (mm)" header field and converted
to m²; it replaces the old diameter × length projected-area calculation.
Rod Diameter is user-editable and drives the overburden correction only.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from tbr_parser import TbarDataset

DEFAULT_UNIT_WEIGHT_KN_M3 = 16.0
DEFAULT_NK_FACTOR = 10.5
DEFAULT_TIP_AREA_MM2 = 2500.0
DEFAULT_ROD_DIAMETER_MM = 16.0


@dataclass
class CalibrationSettings:
    """User-editable geometry and analysis parameters.

    For .cdf files the tip resistance is already in MPa and penetration
    already in metres, so no sensor calibration factors are needed — only the
    geometry required for the overburden correction and Su derivation.
    """

    tip_area_mm2: float = DEFAULT_TIP_AREA_MM2
    rod_diameter_mm: float = DEFAULT_ROD_DIAMETER_MM
    unit_weight_kn_m3: float = DEFAULT_UNIT_WEIGHT_KN_M3
    nk_factor: float = DEFAULT_NK_FACTOR
    depth_reference_index: int = 0
    # When set, depth is zeroed at this absolute Pen value (the mudline after
    # an air-gap trim) instead of at Pen[depth_reference_index].
    depth_datum_m: Optional[float] = None
    # Centred moving-average window (points) applied to qn,T-bar and hence
    # Su; 1 = no smoothing. Must be odd so the window is symmetric.
    smoothing_window: int = 1

    @classmethod
    def from_dataset(cls, dataset: TbarDataset) -> "CalibrationSettings":
        """Build defaults from parsed dataset header fields, falling back to
        sensible values so the tool never crashes on an incomplete file."""
        tip_area = dataset.header_get_float(
            "Tip Area (mm)", "Tip Area", default=DEFAULT_TIP_AREA_MM2
        )
        n_value = dataset.header_get_float("N Value", default=DEFAULT_NK_FACTOR)
        rod_dia = dataset.header_get_float(
            "Rod Diameter (mm)", "Rod Diameter", default=DEFAULT_ROD_DIAMETER_MM
        )
        return cls(
            tip_area_mm2=tip_area if tip_area else DEFAULT_TIP_AREA_MM2,
            rod_diameter_mm=rod_dia if rod_dia else DEFAULT_ROD_DIAMETER_MM,
            unit_weight_kn_m3=DEFAULT_UNIT_WEIGHT_KN_M3,
            nk_factor=n_value if n_value else DEFAULT_NK_FACTOR,
        )

    @property
    def projected_area_m2(self) -> float:
        """Tip projected area in m², converted from the mm² header value."""
        return self.tip_area_mm2 * 1e-6

    @property
    def rod_area_m2(self) -> float:
        """Push-rod circular cross-sectional area in m²."""
        return math.pi * (self.rod_diameter_mm / 2.0) ** 2 * 1e-6


def compute_overburden_correction_mpa(
    depth_m: Sequence[float], cal: CalibrationSettings
) -> List[float]:
    """Overburden correction [MPa]
    = UnitWeight [kN/m³] × Depth [m] × (RodArea / TipArea) / 1000."""
    area = cal.projected_area_m2
    if not area:
        return [0.0] * len(list(depth_m))
    ratio = cal.rod_area_m2 / area
    return [cal.unit_weight_kn_m3 * d * ratio / 1000.0 for d in depth_m]


def compute_qnt_mpa(
    resistance_mpa: Sequence[float], overburden_mpa: Sequence[float]
) -> List[float]:
    """qn,T-bar [MPa] = Tip Resistance [MPa] − Overburden Correction [MPa]."""
    return [r - o for r, o in zip(resistance_mpa, overburden_mpa)]


def compute_su_kpa(qnt_mpa: Sequence[float], cal: CalibrationSettings) -> List[float]:
    """Su [kPa] = qn,T-bar [MPa] / Nk × 1000.

    ``cal.nk_factor`` must be > 0 (validated by the caller — see
    ``web_app.read_calibration``); this is a physical bearing factor and
    silently substituting a fallback for an invalid value (e.g. 0) would
    produce a plausible-looking but wrong Su with no indication anything
    was overridden.
    """
    if cal.nk_factor <= 0:
        raise ValueError(
            f"Nk Factor must be greater than 0 (got {cal.nk_factor:g})."
        )
    return [(q * 1000.0) / cal.nk_factor for q in qnt_mpa]


@dataclass
class CycleSegment:
    """One labeled monotonic segment of the penetration trace:
    the Initial push-down, numbered remoulding Cycle N, or the Final
    withdrawal. ``start_idx``/``end_idx`` are inclusive sample indices."""

    label: str
    start_idx: int
    end_idx: int
    kind: str  # "initial", "cycle", "final"


def turning_points(
    depth_m: Sequence[float], noise_floor_m: float = 0.003
) -> List[int]:
    """Sorted sample indices where the depth trace reverses direction,
    always including the first and last sample. ``noise_floor_m`` filters
    out jitter-induced reversals (a real turning point must move at least
    this far in the new direction)."""
    n = len(depth_m)
    if n < 2:
        return [0] if n else []
    turning_idx = [0]
    candidate_idx = 0
    candidate_val = depth_m[0]
    direction = None
    for i in range(1, n):
        val = depth_m[i]
        if direction is None:
            if val != candidate_val:
                direction = 1 if val > candidate_val else -1
                candidate_idx, candidate_val = i, val
            continue
        if direction == 1:
            if val >= candidate_val:
                candidate_idx, candidate_val = i, val
            elif candidate_val - val >= noise_floor_m:
                turning_idx.append(candidate_idx)
                direction = -1
                candidate_idx, candidate_val = i, val
        else:
            if val <= candidate_val:
                candidate_idx, candidate_val = i, val
            elif val - candidate_val >= noise_floor_m:
                turning_idx.append(candidate_idx)
                direction = 1
                candidate_idx, candidate_val = i, val
    turning_idx.append(n - 1)
    return sorted(set(turning_idx))


def detect_cycles(
    depth_m: Sequence[float], noise_floor_m: float = 0.003
) -> List[CycleSegment]:
    """Split the depth trace into labeled segments based on direction changes.

    Returns Initial push, alternating Cycle N pairs, and a Final withdrawal.
    ``noise_floor_m`` filters out jitter-induced direction reversals (a real
    turning point must move at least this far in the new direction).
    """
    n = len(depth_m)
    if n < 2:
        return [CycleSegment("Initial", 0, max(n - 1, 0), "initial")]

    tps = turning_points(depth_m, noise_floor_m)
    raw_segments = [(tps[i], tps[i + 1]) for i in range(len(tps) - 1)]
    if not raw_segments:
        return [CycleSegment("Initial", 0, n - 1, "initial")]
    if len(raw_segments) == 1:
        start, end = raw_segments[0]
        return [CycleSegment("Initial", start, end, "initial")]

    segments: List[CycleSegment] = []
    first_start, first_end = raw_segments[0]
    segments.append(CycleSegment("Initial", first_start, first_end, "initial"))

    middle = raw_segments[1:-1]
    last_start, last_end = raw_segments[-1]

    cycle_num = 1
    i = 0
    while i < len(middle):
        seg_start = middle[i][0]
        if i + 1 < len(middle):
            seg_end = middle[i + 1][1]
            i += 2
        else:
            seg_end = middle[i][1]
            i += 1
        segments.append(CycleSegment(f"Cycle {cycle_num}", seg_start, seg_end, "cycle"))
        cycle_num += 1

    segments.append(CycleSegment("Final", last_start, last_end, "final"))

    if len(raw_segments) == 2:
        segments = [
            CycleSegment("Initial", first_start, first_end, "initial"),
            CycleSegment("Final", last_start, last_end, "final"),
        ]
    return segments


def initial_withdrawal_end_index(
    depth_m: Sequence[float], cycles: Sequence[CycleSegment]
) -> int:
    """Index marking the end of the initial push + first withdrawal -- the
    turning point where the first remolding push-down begins, or the last
    sample if the test never gets that far (a single push, or a push and
    one withdrawal with no further cycling).

    Used to isolate the "virgin" (un-remolded) portion of a cyclic test --
    the initial penetration and the pull-back immediately after it -- from
    the remolding cycles that follow, so the initial (peak) Su reads
    cleanly on its own without the cyclic trace overlapping it.
    """
    n = len(depth_m)
    if not cycles:
        return max(n - 1, 0)
    if len(cycles) == 1:
        return cycles[0].end_idx

    second = cycles[1]
    if second.kind != "cycle":
        # Initial push + Final withdrawal only (no remolding cycles) --
        # Final *is* exactly the first withdrawal in this case.
        return second.end_idx

    # "Cycle 1" bundles the first withdrawal together with the push-down
    # that follows it, so isolate the withdrawal-only portion by finding
    # the shallowest point within it -- the turning point where the
    # withdrawal ends and the next push begins.
    lo, hi = second.start_idx, min(second.end_idx, n - 1)
    if lo >= hi:
        return lo
    window = depth_m[lo:hi + 1]
    return lo + window.index(min(window))


def compute_elapsed_seconds(timestamps) -> List[Optional[float]]:
    """Elapsed time [s] from the first valid timestamp; None for missing.

    The .cdf timestamp column only has whole-second resolution, but the
    acquisition software samples much faster (commonly ~10 Hz), so several
    consecutive rows share the same timestamp. Assigning them all the same
    elapsed time produces a "staircase" depth-vs-time plot -- flat treads
    and vertical risers -- even though the underlying signal changes
    smoothly from sample to sample.

    To recover the true sample spacing, consecutive rows sharing a
    timestamp are treated as one "bin" and spread evenly across it at a
    single nominal per-sample interval, derived (via median, so a handful
    of outliers can't skew it) from every other bin in the file rather
    than from that bin's own span to the next label. Real acquisitions
    occasionally have a bin whose label is several seconds stale even
    though the signal kept changing at the usual rate (a clock/logging
    hiccup, not an actual pause) -- spacing that bin's few samples across
    its own bogus multi-second span would smear them out and flatten the
    curve right at that point. A bin with unusually many samples for the
    nominal rate (more than would fit before the next label) falls back
    to its own span so consecutive bins never overlap in time.
    """
    n = len(timestamps)
    result: List[Optional[float]] = [None] * n

    valid_idx = [i for i, t in enumerate(timestamps) if t is not None]
    if not valid_idx:
        return result

    t0 = timestamps[valid_idx[0]]

    # Group consecutive valid samples that share the same timestamp.
    groups: List[List[int]] = []
    for i in valid_idx:
        if groups and timestamps[groups[-1][-1]] == timestamps[i]:
            groups[-1].append(i)
        else:
            groups.append([i])

    group_seconds = [(timestamps[g[0]] - t0).total_seconds() for g in groups]

    spacing_samples = [
        (group_seconds[gi + 1] - group_seconds[gi]) / len(groups[gi])
        for gi in range(len(groups) - 1)
        if len(groups[gi]) > 1 and group_seconds[gi + 1] > group_seconds[gi]
    ]
    nominal_spacing = statistics.median(spacing_samples) if spacing_samples else 0.0

    for gi, (indices, t_sec) in enumerate(zip(groups, group_seconds)):
        n_g = len(indices)
        spacing = nominal_spacing
        if gi + 1 < len(groups):
            dt = group_seconds[gi + 1] - t_sec
            if dt <= 0:
                spacing = 0.0
            elif n_g > 1 and (n_g - 1) * spacing >= dt:
                # More samples in this bin than the nominal rate can fit
                # before the next label -- spread across its own span
                # instead, to avoid overlapping the next bin.
                spacing = dt / n_g
        for k, idx in enumerate(indices):
            result[idx] = t_sec + k * spacing

    return result


def moving_average_windows(
    depth_m: Sequence[float], window: int
) -> List[tuple]:
    """Inclusive (lo, hi) sample-index window for each sample's centred
    moving average, clipped so it never crosses a push/pull reversal.

    Strokes run between consecutive turning points; each turning-point
    sample belongs to the stroke that *ends* there (it is the extreme of
    that stroke), and the next stroke starts on the following sample.
    Near a stroke end the window shrinks symmetrically-as-possible by
    simply clipping, so every average uses real, same-direction samples.
    """
    n = len(depth_m)
    if window < 1 or window % 2 == 0:
        raise ValueError(f"Smoothing window must be an odd number ≥ 1 (got {window}).")
    half = window // 2
    tps = turning_points(depth_m)
    stroke_of = [0] * n
    bounds = []  # (start, end) inclusive per stroke
    start = 0
    for tp in tps[1:]:
        if tp < start:
            continue
        bounds.append((start, tp))
        start = tp + 1
    if start < n:
        bounds.append((start, n - 1))
    for k, (a, b) in enumerate(bounds):
        for i in range(a, b + 1):
            stroke_of[i] = k
    windows = []
    for i in range(n):
        a, b = bounds[stroke_of[i]]
        windows.append((max(a, i - half), min(b, i + half)))
    return windows


def apply_windows(values: Sequence[float], windows: Sequence[tuple]) -> List[float]:
    """Mean of ``values[lo..hi]`` for each (lo, hi) window."""
    vals = list(values)
    return [sum(vals[lo:hi + 1]) / (hi - lo + 1) for lo, hi in windows]


@dataclass
class ComputedSeries:
    """Fully processed engineering-unit series ready for plotting/export."""

    depth_m: List[float]
    resistance_mpa: List[float]
    elapsed_s: List[Optional[float]]
    overburden_mpa: List[float]
    qnt_mpa: List[float]
    su_kpa: List[float]
    cycles: List[CycleSegment]
    # Pre-smoothing values and the per-sample averaging windows. When
    # smoothing is off these equal qnt_mpa/su_kpa and every window is (i, i).
    qnt_unsmoothed_mpa: List[float] = field(default_factory=list)
    su_unsmoothed_kpa: List[float] = field(default_factory=list)
    smoothing_windows: List[tuple] = field(default_factory=list)
    smoothing_window: int = 1


def compute_series(dataset: TbarDataset, cal: CalibrationSettings) -> ComputedSeries:
    """Compute the full engineering series from a parsed .cdf dataset."""
    resistance_mpa = list(dataset.load_raw)   # Tip (MPa Qc) from .cdf

    pen = list(dataset.position_raw)           # Pen (m) from .cdf
    if pen:
        if cal.depth_datum_m is not None:
            ref = cal.depth_datum_m
        else:
            ref_idx = min(max(cal.depth_reference_index, 0), len(pen) - 1)
            ref = pen[ref_idx]
        depth_m = [p - ref for p in pen]
    else:
        depth_m = []

    elapsed_s = compute_elapsed_seconds(dataset.timestamps)
    overburden_mpa = compute_overburden_correction_mpa(depth_m, cal)
    qnt_unsmoothed = compute_qnt_mpa(resistance_mpa, overburden_mpa)
    su_unsmoothed = compute_su_kpa(qnt_unsmoothed, cal)
    windows = moving_average_windows(depth_m, cal.smoothing_window)
    if cal.smoothing_window > 1:
        qnt_mpa = apply_windows(qnt_unsmoothed, windows)
        su_kpa = compute_su_kpa(qnt_mpa, cal)
    else:
        qnt_mpa, su_kpa = list(qnt_unsmoothed), list(su_unsmoothed)
    cycles = detect_cycles(depth_m)

    return ComputedSeries(
        depth_m=depth_m,
        resistance_mpa=resistance_mpa,
        elapsed_s=elapsed_s,
        overburden_mpa=overburden_mpa,
        qnt_mpa=qnt_mpa,
        su_kpa=su_kpa,
        cycles=cycles,
        qnt_unsmoothed_mpa=qnt_unsmoothed,
        su_unsmoothed_kpa=su_unsmoothed,
        smoothing_windows=windows,
        smoothing_window=cal.smoothing_window,
    )


# ---------------------------------------------------------------------------
# Air-gap trim
# ---------------------------------------------------------------------------

SAMPLE_START_DEPTH_HEADER = "Sample Start Depth (cm)"


def header_start_depth_cm(dataset: TbarDataset) -> Optional[float]:
    """The "Sample Start Depth (cm)" header value -- the air gap between the
    probe's start position and the mudline -- or None if absent."""
    return dataset.header_get_float(SAMPLE_START_DEPTH_HEADER, default=None)


@dataclass
class TrimResult:
    """Outcome of :func:`trim_air_gap`."""

    dataset: TbarDataset
    mudline_pen_m: float
    original_count: int
    removed_count: int


def trim_air_gap(dataset: TbarDataset, start_depth_m: float) -> TrimResult:
    """Return a copy of ``dataset`` with every sample shallower than
    ``start_depth_m`` (absolute Pen) removed -- the air gap above mudline.

    Every per-sample list (timestamps, Pen, Tip and the extra .cdf columns)
    is filtered with the same mask, so rows stay aligned. Pair the result
    with ``CalibrationSettings(depth_datum_m=start_depth_m)`` so depth is
    zeroed at the mudline itself rather than at the first retained sample.

    Raises ValueError if the start depth is negative or no sample reaches it.
    """
    if start_depth_m < 0:
        raise ValueError(f"Start depth must not be negative (got {start_depth_m:g} m).")
    pen = list(dataset.position_raw)
    n = len(pen)
    # Tiny tolerance so a sample sitting exactly on the mudline (Pen is
    # stored to 0.1 mm) is never lost to float round-off.
    keep = [i for i, p in enumerate(pen) if p is not None and p >= start_depth_m - 1e-9]
    if not keep:
        max_pen = max((p for p in pen if p is not None), default=0.0)
        raise ValueError(
            f"No samples at or below the start depth of {start_depth_m * 100:g} cm "
            f"(the deepest Pen reading is {max_pen * 100:.1f} cm)."
        )

    def pick(values):
        values = list(values)
        return [values[i] for i in keep if i < len(values)]

    trimmed = TbarDataset(
        source_path=dataset.source_path,
        header=dict(dataset.header),
        sensors=dict(dataset.sensors),
        load_sensor=dataset.load_sensor,
        position_sensor=dataset.position_sensor,
        timestamps=pick(dataset.timestamps),
        load_raw=pick(dataset.load_raw),
        position_raw=pick(dataset.position_raw),
        step_boundaries=[],
        extra_columns={k: pick(v) for k, v in dataset.extra_columns.items()},
        is_precalculated=dataset.is_precalculated,
    )
    return TrimResult(
        dataset=trimmed,
        mudline_pen_m=start_depth_m,
        original_count=n,
        removed_count=n - len(keep),
    )


# ---------------------------------------------------------------------------
# Rig cycle convention
# ---------------------------------------------------------------------------
#
# The acquisition rig (and the .cdf "Cycle Quantity" header) counts one
# cycle per push-down stroke, each followed by its pull-up: cycle 1 is the
# initial penetration plus the first withdrawal, and the last cycle's pull-up
# is the final withdrawal. ``detect_cycles`` labels segments differently
# (Initial / pull+push "Cycle N" pairs / Final), which yields one fewer
# numbered cycle -- these helpers give the rig-convention view.

def _strokes(depth_m: Sequence[float]) -> List[tuple]:
    """(start_idx, end_idx, direction) per monotonic stroke; direction is
    +1 for a push-down (depth increasing) and -1 for a pull-up."""
    tps = turning_points(depth_m)
    return [
        (a, b, 1 if depth_m[b] > depth_m[a] else -1)
        for a, b in zip(tps, tps[1:])
        if depth_m[b] != depth_m[a]
    ]


def rig_cycle_count(depth_m: Sequence[float]) -> int:
    """Number of cycles as the rig counts them: one per push-down stroke."""
    return sum(1 for _a, _b, d in _strokes(depth_m) if d > 0)


def last_cycles_range(
    depth_m: Sequence[float], n: int
) -> Optional[tuple]:
    """Inclusive (start_idx, end_idx) of the last ``n`` rig cycles -- e.g.
    the "Failure - Final 5 Cycles" highlight.

    The range runs from the start of the n-th-last push-down to the end of
    the last pull-up. That last pull-up is the final withdrawal, which keeps
    going to the surface; it is cut where it rises above the shallowest
    cycle top, so only the part inside the cycling zone is included.

    Returns None when there is nothing to highlight: ``n`` < 1, or a single
    push-and-pull test (static) with no repeated cycling.
    """
    if n < 1:
        return None
    strokes = _strokes(depth_m)
    downs = [i for i, (_a, _b, d) in enumerate(strokes) if d > 0]
    if len(downs) < 2:
        return None
    first_down = downs[max(len(downs) - n, 0)]
    start = strokes[first_down][0]
    end = strokes[-1][1]
    # Cycle tops: the turning points that end an interior pull-up.
    tops = [depth_m[b] for (_a, b, d) in strokes[:-1] if d < 0]
    last_a, last_b, last_d = strokes[-1]
    if tops and last_d < 0:
        top = min(tops)
        end = last_a
        for i in range(last_a, last_b + 1):
            if depth_m[i] < top:
                break
            end = i
    return start, end


def rig_cycle_labels(depth_m: Sequence[float]) -> List[str]:
    """Per-sample label in the rig convention: "Cycle k push" for the k-th
    push-down stroke and "Cycle k pull" for the pull-up that follows it.
    A turning-point sample belongs to the stroke that ends there (it is
    that stroke's extreme). Samples on a flat run between strokes keep the
    previous label."""
    n = len(depth_m)
    labels = [""] * n
    k = 0
    for a, b, d in _strokes(depth_m):
        if d > 0:
            k += 1
        text = f"Cycle {max(k, 1)} {'push' if d > 0 else 'pull'}"
        for i in range(a if a == 0 else a + 1, b + 1):
            labels[i] = text
    for i in range(1, n):
        if not labels[i]:
            labels[i] = labels[i - 1]
    return labels
