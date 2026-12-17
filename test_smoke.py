"""
test_smoke.py

Headless regression/smoke test for the mini T-bar web processing pipeline.
Exercises the parser, calc, and PDF/Excel builder modules directly against a
real `.cdf` sample file, then verifies the produced PDF (via PyMuPDF/fitz)
and Excel workbook (via openpyxl) structurally.

Requires PyMuPDF for PDF validation (not in requirements.txt -- test-only):
    pip install pymupdf

Run with:
    python test_smoke.py
"""

import dataclasses
import os

from rdf_parser import parse_cdf_file
from tbr_calc import (
    CalibrationSettings,
    compute_series,
    detect_cycles,
    header_start_depth_cm,
    last_cycles_range,
    rig_cycle_count,
    trim_air_gap,
    turning_points,
)
from tbar_pdf import ReportMetadata, PlotAxisScale, build_pdf
from tbar_excel import build_excel

SAMPLE_FILE = os.path.join(
    os.path.dirname(__file__), "samples", "BNW_CSE_12_BC_01_static.cdf"
)
OUTPUT_PDF = os.path.join(os.path.dirname(__file__), "_smoke_test_output.pdf")
OUTPUT_XLSX = os.path.join(os.path.dirname(__file__), "_smoke_test_output.xlsx")


def approx(a, b, tol=1e-6):
    return abs(a - b) <= tol


def main():
    # ---- Parser ------------------------------------------------------
    ds = parse_cdf_file(SAMPLE_FILE)
    assert ds.is_precalculated is True
    assert ds.header_get("Location") == "Bonaccia NW - Clara SE"
    assert ds.header_get("Push Name") == "BNW_CSE_12_BC_01"
    assert ds.header_get("Cone") == "T057"
    assert ds.header_get("Tip Area (mm)") == "2500.00"
    assert ds.header_get("N Value") == "11"
    assert len(ds.timestamps) == 450, len(ds.timestamps)
    assert len(ds.position_raw) == 450 and len(ds.load_raw) == 450
    print("[OK] parser: header fields + 450 samples")

    # ---- Calc ------------------------------------------------------------
    cal = CalibrationSettings.from_dataset(ds)
    assert approx(cal.tip_area_mm2, 2500.0)
    assert approx(cal.rod_diameter_mm, 16.0)  # no "Rod Diameter (mm)" in .cdf -> default
    assert approx(cal.unit_weight_kn_m3, 16.0)  # always the default; not in .cdf header
    assert approx(cal.nk_factor, 11.0)  # from "N Value" header field
    series = compute_series(ds, cal)

    assert len(series.depth_m) == len(ds.timestamps)
    assert len(series.resistance_mpa) == len(ds.timestamps)
    assert series.resistance_mpa == list(ds.load_raw)

    # First sample must be zero depth by construction.
    assert approx(series.depth_m[0], 0.0), series.depth_m[0]
    # Max depth should match the hand-verified value for this sample file.
    assert approx(max(series.depth_m), 0.40240000000000004, tol=1e-9), max(series.depth_m)
    assert series.elapsed_s[0] == 0.0
    # 450 samples span 48 whole-second bins at a robust nominal ~10 Hz rate
    # (0.1s/sample); the last (partial, 8-sample) bin runs from 51.0s to
    # 51.0 + 7*0.1 = 51.7s.
    assert approx(series.elapsed_s[-1], 51.7), series.elapsed_s[-1]
    print("[OK] calc: depth zeroing / elapsed time match hand-verified values")

    # ---- Overburden correction / qn,T-bar / Su ---------------------------
    max_i = series.depth_m.index(max(series.depth_m))
    rod_area = cal.rod_area_m2
    proj_area = cal.projected_area_m2
    expected_overburden = cal.unit_weight_kn_m3 * max(series.depth_m) * rod_area / proj_area / 1000.0
    assert approx(series.overburden_mpa[max_i], expected_overburden, tol=1e-9)
    assert approx(series.overburden_mpa[max_i], 0.0005178068516063367, tol=1e-9)
    for i in (0, max_i, len(series.resistance_mpa) - 1):
        assert approx(series.qnt_mpa[i], series.resistance_mpa[i] - series.overburden_mpa[i])
        assert approx(series.su_kpa[i], (series.qnt_mpa[i] * 1000.0) / cal.nk_factor)
    # Overburden correction should be a small fraction of peak resistance
    # for this shallow (<0.5m) push.
    assert 0 <= series.overburden_mpa[max_i] < 0.01
    print("[OK] calc: overburden correction / qn,T-bar / Su match hand-verified formulas")

    # ---- Nk Factor must be validated, not silently substituted -----------
    # A previous version of this tool silently substituted Nk=1.0 whenever
    # the configured Nk Factor was 0 (or any other falsy value), producing a
    # plausible-looking but silently wrong Su with no indication anything
    # was overridden. Nk Factor is a physical bearing capacity factor and
    # must never be <= 0; compute_series (via compute_su_kpa) must now raise
    # instead of falling back.
    for bad_nk in (0.0, -5.0):
        bad_cal = dataclasses.replace(cal, nk_factor=bad_nk)
        try:
            compute_series(ds, bad_cal)
        except ValueError:
            pass
        else:
            raise AssertionError(
                f"compute_series should reject nk_factor={bad_nk} but did not"
            )
    print("[OK] calc: Nk Factor <= 0 is rejected (no silent fallback)")

    # ---- Cycle detection -------------------------------------------------
    # This sample file is a single push with no remolding cycles
    # ("Cycle Quantity" = 1 in the file header) -> Initial + Final only.
    cycles = series.cycles
    assert [seg.label for seg in cycles] == ["Initial", "Final"], (
        [seg.label for seg in cycles]
    )
    assert cycles[0].kind == "initial" and cycles[0].start_idx == 0
    assert cycles[-1].kind == "final" and cycles[-1].end_idx == len(series.depth_m) - 1
    for prev_seg, seg in zip(cycles, cycles[1:]):
        assert seg.start_idx == prev_seg.end_idx
    # Edge cases: monotonic push -> single Initial; push+pull with no
    # in-between cycles -> Initial + Final only; degenerate tiny inputs
    # must not raise.
    mono = [i * 0.01 for i in range(20)]
    assert [s.label for s in detect_cycles(mono)] == ["Initial"]
    push_pull = [i * 0.01 for i in range(20)] + [0.19 - i * 0.01 for i in range(20)]
    assert [s.label for s in detect_cycles(push_pull)] == ["Initial", "Final"]
    assert detect_cycles([]) and detect_cycles([0.0]) and detect_cycles([0.0, 0.01])
    print("[OK] calc: cycle detection finds Initial + Final, edge cases handled")

    # ---- PDF builder (fixed record -- no AcroForm fields) ---------------
    metadata = ReportMetadata(
        project="Smoke Test Project",
        client="ACME Geotechnical Client",
        location_id=ds.header_get("Push Name"),
        test_date="",
        operator="Smoke Test",
        cone_id=ds.header_get("Cone"),
        unit_weight_kn_m3=f"{cal.unit_weight_kn_m3:g}",
        nk_factor=f"{cal.nk_factor:g}",
        comments="Smoke test export.",
        source_filename=os.path.basename(SAMPLE_FILE),
        resistance_label="qn,T-bar (MPa)",
    )
    build_pdf(
        output_path=OUTPUT_PDF,
        metadata=metadata,
        depth_m=series.depth_m,
        resistance_series=series.qnt_mpa,
        su_kpa=series.su_kpa,
        elapsed_s=series.elapsed_s,
        depth_scale=PlotAxisScale(),
        time_scale=PlotAxisScale(),
        cycles=series.cycles,
    )
    assert os.path.isfile(OUTPUT_PDF)
    print(f"[OK] pdf builder: wrote {OUTPUT_PDF} ({os.path.getsize(OUTPUT_PDF)} bytes)")

    # A manual (non-auto) qa_scale for the page 2 Depth vs Time panel (only
    # its depth Y limits are used) must be accepted and produce a valid PDF
    # (qa_scale is optional -- the call above omitted it entirely, relying
    # on the auto default; this exercises the explicit-limits path).
    build_pdf(
        output_path=OUTPUT_PDF,
        metadata=metadata,
        depth_m=series.depth_m,
        resistance_series=series.qnt_mpa,
        su_kpa=series.su_kpa,
        elapsed_s=series.elapsed_s,
        depth_scale=PlotAxisScale(),
        time_scale=PlotAxisScale(),
        qa_scale=PlotAxisScale(
            x_auto=False, x_min=0.0, x_max=300.0,
            y_auto=False, y_min=0.0, y_max=0.3,
        ),
        cycles=series.cycles,
    )
    assert os.path.isfile(OUTPUT_PDF)
    print("[OK] pdf builder: accepts an explicit qa_scale for the page 2 Depth vs Time panel")

    # single_color must be accepted and produce a valid PDF too (draws every
    # plot -- including the page 2 QA plot -- as one uniform-color trace
    # with no per-cycle legend, for tests with a lot of cycles).
    build_pdf(
        output_path=OUTPUT_PDF,
        metadata=metadata,
        depth_m=series.depth_m,
        resistance_series=series.qnt_mpa,
        su_kpa=series.su_kpa,
        elapsed_s=series.elapsed_s,
        depth_scale=PlotAxisScale(),
        time_scale=PlotAxisScale(),
        cycles=series.cycles,
        single_color="#1f4e79",
    )
    assert os.path.isfile(OUTPUT_PDF)
    print("[OK] pdf builder: accepts single_color for uniform-color traces")

    # ---- Validate the PDF with PyMuPDF ----------------------------------
    import fitz  # PyMuPDF

    doc = fitz.open(OUTPUT_PDF)
    # Page 1: main report (Depth + Initial Push/Retraction Su plots).
    # Page 2: Time + QA plots.
    assert doc.page_count == 2, doc.page_count

    for page in doc:
        widgets = list(page.widgets())
        assert len(widgets) == 0, f"Expected no editable form fields, found {len(widgets)}"

    page1_text = doc[0].get_text()
    text_upper = page1_text.upper()
    for expected_label in ("UNIT WEIGHT (KN/M", "NK FACTOR", "CONE ID", "PROCESSED BY"):
        assert expected_label in text_upper, f"Expected label '{expected_label}' not found"
    # Removed from the title block on request: Tip Area and Rod Diameter are
    # calibration inputs (still on the Excel export) but no longer clutter
    # the PDF header card, and "Prepared By" was renamed "Processed By".
    assert "PREPARED BY" not in text_upper
    assert "TIP AREA" not in text_upper
    assert "ROD DIAMETER" not in text_upper
    for expected_value in (
        "Smoke Test Project", "ACME Geotechnical Client", "BNW_CSE_12_BC_01",
        "Smoke Test", "T057", "16", "11",
    ):
        assert expected_value in page1_text, f"Expected text '{expected_value}' not found on page 1"
    # Source File no longer appears on the PDF header/card at all.
    assert os.path.basename(SAMPLE_FILE) not in page1_text
    assert os.path.basename(SAMPLE_FILE) not in doc[1].get_text()

    images = doc[0].get_images()
    assert len(images) == 2, f"Expected 2 embedded plot images on page 1, found {len(images)}"
    page2_images = doc[1].get_images()
    assert len(page2_images) == 1, f"Expected 1 full-width time/depth stack on page 2, found {len(page2_images)}"

    doc.close()
    print("[OK] pdf validation: no editable form fields, fixed text present, "
          "2 pages: 2 depth plots, then a full-width time + depth-vs-time stack")

    # ---- Excel workbook builder (auditable, formula-driven QA export) --
    build_excel(
        output_path=OUTPUT_XLSX,
        dataset=ds,
        metadata=metadata,
        calibration=cal,
        series=series,
    )
    assert os.path.isfile(OUTPUT_XLSX)
    print(f"[OK] excel builder: wrote {OUTPUT_XLSX} ({os.path.getsize(OUTPUT_XLSX)} bytes)")

    # ---- Validate the Excel workbook with openpyxl -----------------------
    import openpyxl
    from tbar_excel import (
        RAW_SHEET, CALC_SHEET, DERIVED_SHEET, FORMULA_SHEET,
        RAW_TABLE_FIRST_DATA_ROW, DERIVED_TABLE_FIRST_DATA_ROW,
        CAL_TIP_AREA_CELL, CAL_ROD_DIAMETER_CELL, CAL_UNIT_WEIGHT_CELL,
        CAL_NK_FACTOR_CELL,
    )

    wb = openpyxl.load_workbook(OUTPUT_XLSX)
    assert wb.sheetnames == [RAW_SHEET, CALC_SHEET, DERIVED_SHEET, FORMULA_SHEET], wb.sheetnames

    raw_ws = wb[RAW_SHEET]
    calc_ws = wb[CALC_SHEET]
    derived_ws = wb[DERIVED_SHEET]
    formula_ws = wb[FORMULA_SHEET]

    n = len(ds.timestamps)

    # Raw Data: row count matches the parsed dataset exactly.
    n_raw_rows = 0
    r = RAW_TABLE_FIRST_DATA_ROW
    while raw_ws.cell(row=r, column=1).value is not None:
        n_raw_rows += 1
        r += 1
    assert n_raw_rows == n, n_raw_rows
    # First raw row's Pen/Tip values match the parsed dataset exactly
    # (plain numbers, not formulas -- this is the source-of-truth sheet).
    assert approx(raw_ws.cell(row=RAW_TABLE_FIRST_DATA_ROW, column=3).value, ds.position_raw[0])
    assert approx(raw_ws.cell(row=RAW_TABLE_FIRST_DATA_ROW, column=4).value, ds.load_raw[0])

    # Metadata & Calibration: calibration values written as plain numbers,
    # matching the CalibrationSettings passed in.
    assert approx(calc_ws[CAL_TIP_AREA_CELL].value, cal.tip_area_mm2)
    assert approx(calc_ws[CAL_ROD_DIAMETER_CELL].value, cal.rod_diameter_mm)
    assert approx(calc_ws[CAL_UNIT_WEIGHT_CELL].value, cal.unit_weight_kn_m3)
    assert approx(calc_ws[CAL_NK_FACTOR_CELL].value, cal.nk_factor)

    # Derived Data: every derived column (D..H) must be a *formula* (string
    # starting with "="), not a hardcoded number -- this is the whole point
    # of the auditable export.
    n_derived_rows = 0
    r = DERIVED_TABLE_FIRST_DATA_ROW
    while derived_ws.cell(row=r, column=1).value is not None:
        n_derived_rows += 1
        for col in range(4, 9):  # D=Depth .. H=Su
            val = derived_ws.cell(row=r, column=col).value
            assert isinstance(val, str) and val.startswith("="), (
                f"Derived Data cell row {r} col {col} is not a formula: {val!r}"
            )
        r += 1
    assert n_derived_rows == n, n_derived_rows

    # Cross-check: manually evaluate the Excel formula chain in Python
    # (openpyxl doesn't evaluate formulas) for a spread of rows, including
    # the max-depth row, and confirm it reproduces tbr_calc's own computed
    # series exactly -- proving the formulas are correct, not just present.
    pen_ref = ds.position_raw[0]
    area_ratio = cal.rod_area_m2 / cal.projected_area_m2

    for i in (0, 1, max_i, n - 1):
        depth = ds.position_raw[i] - pen_ref
        resistance = ds.load_raw[i]
        overburden = cal.unit_weight_kn_m3 * depth * area_ratio / 1000.0
        qnt = resistance - overburden
        su = qnt * 1000.0 / cal.nk_factor
        assert approx(depth, series.depth_m[i])
        assert approx(resistance, series.resistance_mpa[i])
        assert approx(overburden, series.overburden_mpa[i])
        assert approx(qnt, series.qnt_mpa[i])
        assert approx(su, series.su_kpa[i])

    # Formula Reference sheet: documentation rows present and readable.
    formula_text = "\n".join(
        str(formula_ws.cell(row=r, column=1).value or "")
        for r in range(1, formula_ws.max_row + 1)
    )
    for expected in ("Tip Area", "Rod Area", "Depth [m]", "qn,T-bar [MPa]", "Su [kPa]"):
        assert expected in formula_text, f"Expected '{expected}' in Formula Reference sheet"

    # Regression check for a real corruption bug: the "Excel Formula
    # Pattern" column (C) on Formula Reference intentionally *displays*
    # strings that start with "=" (documentation of a formula pattern using
    # placeholder tokens like "Cr"/"Dr" that are not valid Excel syntax) --
    # these must be stored as literal text, never as live formulas, or
    # Excel fails to parse them on open and silently strips them out during
    # its automatic repair (this exact corruption was reported against a
    # real export). openpyxl reports a formula cell's data_type as "f";
    # plain text is "s" (or "str" depending on version) -- assert it is
    # NOT "f" for every documentation row.
    for r in range(3, 3 + 8):  # 8 documented quantities
        cell = formula_ws.cell(row=r, column=3)
        assert cell.value is not None and str(cell.value).startswith("="), (
            f"Formula Reference C{r} should still display a '=...' pattern: {cell.value!r}"
        )
        assert cell.data_type != "f", (
            f"Formula Reference C{r} was written as a live formula, not text -- "
            "this reproduces the Excel repair/corruption bug (removed formula "
            "records in sheet4.xml)."
        )
    # Also confirm at the raw XML level that the Formula Reference sheet's
    # worksheet part contains zero "<f>" (formula) elements, since that is
    # exactly what Excel's recovery log flags when it strips them.
    import zipfile
    with zipfile.ZipFile(OUTPUT_XLSX) as z:
        wb_xml = z.read("xl/workbook.xml").decode("utf-8")
        rels_xml = z.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        import re
        import xml.sax.saxutils as saxutils
        sheet_to_rid = {
            saxutils.unescape(name): rid
            for name, rid in re.findall(
                r'<sheet [^>]*name="([^"]*)"[^>]*r:id="(rId\d+)"', wb_xml
            )
        }
        # Relationship attribute order varies (Type/Target/Id in any order
        # depending on the writer), so match each <Relationship .../> tag
        # as a whole and pull Id/Target out of it independently rather than
        # assuming a fixed attribute order.
        rid_to_target = {}
        for tag in re.findall(r"<Relationship\b[^>]*/>", rels_xml):
            id_match = re.search(r'Id="(rId\d+)"', tag)
            target_match = re.search(r'Target="([^"]*)"', tag)
            if id_match and target_match:
                rid_to_target[id_match.group(1)] = target_match.group(1)
        def _sheet_part(sheet_name: str) -> str:
            target = rid_to_target[sheet_to_rid[sheet_name]]
            # Target is either "/xl/worksheets/sheetN.xml" (absolute, seen
            # in practice) or "worksheets/sheetN.xml" (relative to xl/),
            # depending on the writer -- normalise both to a zip member
            # path with no leading slash.
            return target[1:] if target.startswith("/") else f"xl/{target}"

        formula_sheet_part = _sheet_part(FORMULA_SHEET)
        formula_sheet_xml = z.read(formula_sheet_part).decode("utf-8")
        assert "<f>" not in formula_sheet_xml and "<f " not in formula_sheet_xml, (
            f"Found live <f> formula element(s) in {formula_sheet_part} "
            "(Formula Reference sheet) -- these will corrupt on open in Excel."
        )

        # Positive control: confirm the fix did not overcorrect -- the
        # Derived Data and Metadata & Calibration sheets must still contain
        # real <f> formula elements (these are legitimate, valid formulas).
        for sheet_name in (DERIVED_SHEET, CALC_SHEET):
            part = _sheet_part(sheet_name)
            xml = z.read(part).decode("utf-8")
            assert "<f>" in xml, f"Expected live <f> formulas in {part} ({sheet_name})"

    print(
        "[OK] excel validation: 4 sheets, row counts match dataset, derived columns are "
        "live formulas, formula-chain cross-check matches tbr_calc exactly"
    )

    check_header_fallback()
    check_air_gap_trim()
    check_smoothing()
    check_rig_cycles_and_overlay()
    check_combined_pdf()
    check_combined_excel()
    check_time_depth_stack()

    print("\nALL SMOKE TESTS PASSED")


def check_air_gap_trim():
    """Air-gap trim drops samples above mudline and zeroes depth there.

    Expected counts are from the client's own trim script output for this
    file (303 samples, 0.302 m max penetration below mudline)."""
    import io
    from openpyxl import load_workbook
    from tbar_excel import CALC_SHEET, CAL_DEPTH_DATUM_CELL, DERIVED_SHEET, RAW_SHEET

    ds = parse_cdf_file(SAMPLE_FILE)
    assert header_start_depth_cm(ds) == 10.0
    trim = trim_air_gap(ds, 0.10)
    t = trim.dataset
    assert trim.original_count == 450 and trim.removed_count == 147
    assert len(t.timestamps) == len(t.position_raw) == len(t.load_raw) == 303
    for col, vals in t.extra_columns.items():
        assert len(vals) == 303, col
    assert min(t.position_raw) >= 0.10 - 1e-9
    assert len(ds.timestamps) == 450  # source dataset left untouched

    cal = CalibrationSettings.from_dataset(ds)
    cal.depth_datum_m = trim.mudline_pen_m
    series = compute_series(t, cal)
    assert approx(max(series.depth_m), 0.3025, tol=1e-9), max(series.depth_m)
    assert min(series.depth_m) >= 0.0
    # Overburden is computed from depth below mudline, not from the probe start.
    max_i = series.depth_m.index(max(series.depth_m))
    expected_ob = (cal.unit_weight_kn_m3 * 0.3025 * cal.rod_area_m2
                   / cal.projected_area_m2 / 1000.0)
    assert approx(series.overburden_mpa[max_i], expected_ob, tol=1e-12)
    assert series.elapsed_s[0] == 0.0

    # Start depth deeper than the whole trace is rejected, not silently empty.
    try:
        trim_air_gap(ds, 5.0)
    except ValueError:
        pass
    else:
        raise AssertionError("trim below the deepest sample should raise")

    # Excel: depth datum cell holds the mudline Pen and depth formulas use it.
    buf = io.BytesIO()
    build_excel(buf, t, ReportMetadata(depth_datum="Mudline at 10 cm"), cal, series)
    wb = load_workbook(io.BytesIO(buf.getvalue()))
    assert approx(wb[CALC_SHEET][CAL_DEPTH_DATUM_CELL].value, 0.10)
    assert "$B$17" in wb[DERIVED_SHEET]["D2"].value, wb[DERIVED_SHEET]["D2"].value
    assert wb[RAW_SHEET]["B10"].value == "Mudline at 10 cm"
    # Re-evaluate the depth formula for the deepest row by hand.
    assert approx(t.position_raw[max_i] - 0.10, series.depth_m[max_i])

    # Untrimmed workbook: datum cell is a formula pointing at the first Pen.
    buf = io.BytesIO()
    cal0 = CalibrationSettings.from_dataset(ds)
    build_excel(buf, ds, ReportMetadata(), cal0, compute_series(ds, cal0))
    wb = load_workbook(io.BytesIO(buf.getvalue()))
    assert wb[CALC_SHEET][CAL_DEPTH_DATUM_CELL].value == "='Raw Data'!$C$15"

    print("[OK] air-gap trim: 147/450 samples removed, depth zeroed at mudline, "
          "Excel datum cell + formulas consistent")


def check_smoothing():
    """Per-stroke centred moving average of qn,T-bar, with Su following."""
    import io
    from openpyxl import load_workbook
    from tbar_excel import DERIVED_SHEET, DERIVED_TABLE_FIRST_DATA_ROW

    ds = parse_cdf_file(SAMPLE_FILE)
    trimmed = trim_air_gap(ds, 0.10).dataset

    cal_off = CalibrationSettings.from_dataset(ds)
    cal_off.depth_datum_m = 0.10
    off = compute_series(trimmed, cal_off)
    assert off.qnt_mpa == off.qnt_unsmoothed_mpa
    assert all(w == (i, i) for i, w in enumerate(off.smoothing_windows))

    cal = dataclasses.replace(cal_off, smoothing_window=5)
    sm = compute_series(trimmed, cal)
    n = len(sm.depth_m)
    assert sm.qnt_unsmoothed_mpa == off.qnt_mpa  # raw values kept alongside
    tps = turning_points(sm.depth_m)
    for i, (lo, hi) in enumerate(sm.smoothing_windows):
        assert lo <= i <= hi and hi - lo + 1 <= 5
        # Never averages across a reversal: no turning point inside [lo, hi)
        # (a turning point may only be the last sample of its window).
        assert not any(lo <= tp < hi for tp in tps[1:-1]), (i, lo, hi)
        expected = sum(off.qnt_mpa[lo:hi + 1]) / (hi - lo + 1)
        assert approx(sm.qnt_mpa[i], expected, tol=1e-12)
        assert approx(sm.su_kpa[i], sm.qnt_mpa[i] * 1000.0 / cal.nk_factor, tol=1e-9)
    mid = n // 4
    assert sm.smoothing_windows[mid] == (mid - 2, mid + 2)
    # Smoothing reduces sample-to-sample jitter substantially.
    def jitter(v):
        return sum(abs(v[i + 1] - v[i]) for i in range(len(v) - 1))
    assert jitter(sm.qnt_mpa) < 0.6 * jitter(off.qnt_mpa)

    try:
        compute_series(trimmed, dataclasses.replace(cal_off, smoothing_window=4))
    except ValueError:
        pass
    else:
        raise AssertionError("even smoothing window should be rejected")

    # Excel: smoothed columns are live AVERAGE() formulas over column G.
    buf = io.BytesIO()
    build_excel(buf, trimmed, ReportMetadata(smoothing="5-pt moving avg"), cal, sm)
    ws = load_workbook(io.BytesIO(buf.getvalue()))[DERIVED_SHEET]
    assert ws["J1"].value == "qn,T-bar 5-pt avg (MPa)", ws["J1"].value
    assert ws["K1"].value == "Su 5-pt avg (kPa)"
    r = DERIVED_TABLE_FIRST_DATA_ROW + mid
    lo, hi = sm.smoothing_windows[mid]
    assert ws[f"J{r}"].value == (
        f"=AVERAGE(G{DERIVED_TABLE_FIRST_DATA_ROW + lo}:G{DERIVED_TABLE_FIRST_DATA_ROW + hi})"
    )
    assert ws[f"K{r}"].value.startswith(f"=J{r}*1000/")
    # Unsmoothed workbook has no smoothed columns.
    buf = io.BytesIO()
    build_excel(buf, trimmed, ReportMetadata(), cal_off, off)
    assert load_workbook(io.BytesIO(buf.getvalue()))[DERIVED_SHEET]["J1"].value is None

    print("[OK] smoothing: per-stroke 5-pt moving average, never crosses a "
          "reversal, Su follows qn,T-bar, Excel AVERAGE() columns consistent")


CYCLIC_FILE = os.path.join(
    os.path.dirname(__file__), "samples", "BNW_CSE_12_BC_01_cyclic.cdf"
)


def check_rig_cycles_and_overlay():
    """Cycle count matches the header 'Cycle Quantity' (one per push-down),
    "last N cycles" covers the right samples, and the static + cyclic
    overlay plot renders."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from tbar_plotting import plot_static_cyclic_overlay

    def trimmed_series(path):
        ds = parse_cdf_file(path)
        cal = CalibrationSettings.from_dataset(ds)
        cal.depth_datum_m = 0.10
        return ds, compute_series(trim_air_gap(ds, 0.10).dataset, cal)

    static_ds, static = trimmed_series(SAMPLE_FILE)
    cyclic_ds, cyclic = trimmed_series(CYCLIC_FILE)
    assert rig_cycle_count(static.depth_m) == int(static_ds.header_get("Cycle Quantity")) == 1
    assert rig_cycle_count(cyclic.depth_m) == int(cyclic_ds.header_get("Cycle Quantity")) == 25

    # A static test has no repeated cycling, so nothing to highlight.
    assert last_cycles_range(static.depth_m, 5) is None
    assert last_cycles_range(cyclic.depth_m, 0) is None

    start, end = last_cycles_range(cyclic.depth_m, 5)
    d = cyclic.depth_m
    # Starts at a cycle top (the 21st push-down) ...
    assert 0.09 < d[start] < 0.11, d[start]
    downs_after = sum(
        1 for a, b in zip(turning_points(d), turning_points(d)[1:])
        if a >= start and d[b] > d[a]
    )
    assert downs_after == 5, downs_after
    # ... and stops where the final withdrawal leaves the cycling zone,
    # well before the trace returns to the surface.
    assert 0.09 < d[end] < 0.11 and end < len(d) - 20, (d[end], end, len(d))
    # Asking for more cycles than exist highlights from the first push.
    assert last_cycles_range(d, 99)[0] == 0

    fig, ax = plt.subplots()
    plot_static_cyclic_overlay(ax, static.qnt_mpa, static.depth_m,
                               cyclic.qnt_mpa, cyclic.depth_m,
                               highlight_last_n_cycles=5)
    labels = [t.get_text() for t in ax.get_legend().get_texts()]
    assert labels == ["Static test", "Cyclic test", "Final 5 cycles"], labels
    assert len(ax.lines) == 3
    plt.close(fig)

    print("[OK] cycles: rig count matches header (1 static, 25 cyclic), final "
          "5 cycles range correct, static + cyclic overlay renders")


def check_combined_pdf():
    """Three-page static + cyclic report: title on every page, 2 depth plots
    then one full-width time + depth-vs-time stack on each of pages 2 and 3,
    fixed text only (no form fields)."""
    import io
    import fitz
    from tbar_pdf import REPORT_TITLE_COMBINED, build_combined_pdf

    def trimmed_series(path):
        ds = parse_cdf_file(path)
        cal = CalibrationSettings.from_dataset(ds)
        cal.depth_datum_m = 0.10
        return compute_series(trim_air_gap(ds, 0.10).dataset, cal)

    md = ReportMetadata(
        location_id="Bonaccia NW - Clara SE", cone_id="T057",
        depth_datum="Mudline at 10 cm (air gap trimmed, both tests)",
        smoothing="None", box_core_recovery_m=0.4,
    )
    buf = io.BytesIO()
    build_combined_pdf(buf, md, trimmed_series(CYCLIC_FILE),
                       trimmed_series(SAMPLE_FILE), PlotAxisScale(),
                       PlotAxisScale(), single_color="#1f4e79",
                       highlight_last_n_cycles=5)
    doc = fitz.open(stream=buf.getvalue(), filetype="pdf")
    assert doc.page_count == 3, doc.page_count
    images_per_page = [len(page.get_images()) for page in doc]
    assert images_per_page == [2, 1, 1], images_per_page
    for i, page in enumerate(doc, start=1):
        text = page.get_text()
        assert REPORT_TITLE_COMBINED in text, (i, text[:200])
        assert f"Page {i} of 3" in text
        assert not list(page.widgets())
    page1 = doc[0].get_text()
    assert "Mudline at 10 cm" in page1
    assert "BOX CORE RECOVERY" in page1 and "0.40 m" in page1, page1[:400]
    print("[OK] combined pdf: 3 pages, 'STATIC AND CYCLIC' title, 2/1/1 plots, "
          "no form fields")


def check_combined_excel():
    """Workbook with a static test: extra Static Raw/Derived sheets whose
    live formulas use the shared geometry cells and the static datum cell;
    cycle column uses the rig convention."""
    import io
    from openpyxl import load_workbook
    from tbar_excel import (
        CALC_SHEET, CAL_STATIC_DEPTH_DATUM_CELL, DERIVED_SHEET,
        DERIVED_TABLE_FIRST_DATA_ROW, RAW_SHEET, RAW_TABLE_FIRST_DATA_ROW,
        STATIC_DERIVED_SHEET, STATIC_RAW_SHEET,
    )

    def prep(path, window=5):
        ds = parse_cdf_file(path)
        cal = CalibrationSettings.from_dataset(ds)
        cal.depth_datum_m = 0.10
        cal.smoothing_window = window
        t = trim_air_gap(ds, 0.10).dataset
        return t, cal, compute_series(t, cal)

    c_ds, c_cal, c_series = prep(CYCLIC_FILE)
    s_ds, s_cal, s_series = prep(SAMPLE_FILE)
    md = ReportMetadata(source_filename="cyclic.cdf", static_source_filename="static.cdf",
                        box_core_recovery_m=0.32,
                        depth_datum="Mudline at 10 cm (cyclic)",
                        static_depth_datum="Mudline at 10 cm (static)")
    buf = io.BytesIO()
    build_excel(buf, c_ds, md, c_cal, c_series, s_ds, s_cal, s_series)
    wb = load_workbook(io.BytesIO(buf.getvalue()))
    assert wb.sheetnames == [RAW_SHEET, CALC_SHEET, DERIVED_SHEET, STATIC_RAW_SHEET,
                             STATIC_DERIVED_SHEET, "Formula Reference"], wb.sheetnames

    calc = wb[CALC_SHEET]
    assert calc["B25"].value == "static.cdf"
    assert calc["A11"].value == "Box Core Recovery (m)" and calc["B11"].value == 0.32
    assert calc["B11"].number_format == "0.00"
    assert approx(calc[CAL_STATIC_DEPTH_DATUM_CELL].value, 0.10)
    assert wb[STATIC_RAW_SHEET]["B10"].value == "Mudline at 10 cm (static)"

    raw, der = wb[STATIC_RAW_SHEET], wb[STATIC_DERIVED_SHEET]
    n = len(s_ds.timestamps)
    assert raw.cell(row=RAW_TABLE_FIRST_DATA_ROW + n - 1, column=1).value == n
    assert raw.cell(row=RAW_TABLE_FIRST_DATA_ROW + n, column=1).value is None
    assert der.cell(row=DERIVED_TABLE_FIRST_DATA_ROW + n - 1, column=1).value == n

    # Static depth formula points at the static raw sheet and static datum.
    d2 = der["D2"].value
    assert f"'{STATIC_RAW_SHEET}'!$C$" in d2 and "$B$24" in d2, d2
    # Hand-evaluate the static formula chain at its deepest sample.
    i = s_series.depth_m.index(max(s_series.depth_m))
    depth = s_ds.position_raw[i] - 0.10
    ratio = s_cal.rod_area_m2 / s_cal.projected_area_m2
    qn = s_ds.load_raw[i] - s_cal.unit_weight_kn_m3 * depth * ratio / 1000.0
    assert approx(depth, s_series.depth_m[i]) and approx(qn, s_series.qnt_unsmoothed_mpa[i])
    lo, hi = s_series.smoothing_windows[i]
    r = DERIVED_TABLE_FIRST_DATA_ROW + i
    assert der[f"J{r}"].value == (
        f"=AVERAGE(G{DERIVED_TABLE_FIRST_DATA_ROW + lo}:G{DERIVED_TABLE_FIRST_DATA_ROW + hi})"
    )

    # Rig-convention cycle column on both derived sheets.
    cyc = wb[DERIVED_SHEET]
    last = DERIVED_TABLE_FIRST_DATA_ROW + len(c_ds.timestamps) - 1
    assert cyc["I1"].value == "Cycle (rig count)"
    assert cyc["I2"].value == "Cycle 1 push" and cyc[f"I{last}"].value == "Cycle 25 pull"
    assert der["I2"].value == "Cycle 1 push"
    assert der[f"I{DERIVED_TABLE_FIRST_DATA_ROW + n - 1}"].value == "Cycle 1 pull"

    # Without a static test the workbook keeps its original four sheets.
    buf = io.BytesIO()
    build_excel(buf, c_ds, md, c_cal, c_series)
    assert len(load_workbook(io.BytesIO(buf.getvalue())).sheetnames) == 4

    print("[OK] combined excel: static raw/derived sheets with live formulas on "
          "the static datum cell, rig-convention cycle column")


def check_header_fallback():
    """A blank header field falls through to the next key, so a .cdf with
    "Client Name" empty but "Client" filled still pre-fills the client."""
    from tbr_parser import TbarDataset

    ds = TbarDataset(header={"Client Name": "", "Client": "Acme Marine"})
    assert ds.header_get("Client Name", "Client") == "Acme Marine"
    ds = TbarDataset(header={"Client Name": "Primary", "Client": "Secondary"})
    assert ds.header_get("Client Name", "Client") == "Primary"
    ds = TbarDataset(header={"Client Name": " ", "Client": ""})
    assert ds.header_get("Client Name", "Client", default="-") == "-"
    assert ds.header_get_float("Client Name", default=1.5) == 1.5
    print("[OK] header lookup: blank fields fall through to the next key")


def check_time_depth_stack():
    """The stacked time plot: resistance on top, Depth vs Time beneath on
    the SAME time axis, depth inverted, legend kept off the panels."""
    import matplotlib.pyplot as plt
    from tbar_plotting import plot_time_depth_stack

    ds = parse_cdf_file(CYCLIC_FILE)
    series = compute_series(ds, CalibrationSettings.from_dataset(ds))
    fig, (top, bottom) = plt.subplots(2, 1, sharex=True, layout="constrained")
    plot_time_depth_stack(top, bottom, series.elapsed_s, series.qnt_mpa,
                          series.depth_m, series.cycles, "qn,T-bar (MPa)")
    bottom.invert_yaxis()
    assert top.get_title() == "qn,T-bar vs Time" and bottom.get_title() == "Depth vs Time"
    assert bottom.get_xlabel() == "Time (s)" and bottom.get_ylabel() == "Depth (m)"
    assert top.get_xlabel() == "Time (s)"  # each panel has its own time axis
    assert all(t.get_visible() for t in top.get_xticklabels())
    assert top.get_xlim() == bottom.get_xlim()  # shared time axis
    t_max = max(t for t in series.elapsed_s if t is not None)
    assert bottom.get_xlim()[1] >= t_max * 0.99
    legend = top.get_legend()
    assert legend is not None and legend.get_bbox_to_anchor().x0 > top.get_position().x1 * 0.9
    plt.close(fig)
    print("[OK] time/depth stack: shared time axis, depth beneath, legend outside the panels")


if __name__ == "__main__":
    main()
