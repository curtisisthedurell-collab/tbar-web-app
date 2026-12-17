# Mini T-Bar Processing Tool — Web Edition

A browser-based **Mini T-Bar Processing Tool** for T-bar/CPT penetrometer
data:

1. Upload a `.cdf` export from the T-bar/CPT acquisition software (v2.51) —
   the cyclic test, or any single test — and optionally the matching
   **static test** `.cdf` as well. The `.cdf` contains pre-calibrated
   engineering-unit data (Pen in metres, Tip in MPa, etc.) computed by the
   acquisition software itself, so no raw sensor calibration is required.
2. Report metadata and calibration/geometry forms pre-fill from the file's
   header section and stay fully editable.
3. Live previews of (qn,T-bar or Su) vs Depth, Initial Push and Retraction
   Su, and (qn,T-bar or Su) vs Time with **Depth vs Time** beneath it on the
   same time axis, with per-axis auto/min/max scale controls. With a static test loaded, combined **qn,T-bar and Su vs Depth**
   plots show the static test (green), the cyclic test (blue) and its final
   N cycles (red).
4. Download the landscape **PDF lab report** and the auditable live-formula
   **Excel workbook** (see *Reports* below).

**Live app:** <https://minitbar.streamlit.app/> (passcode-gated), deployed
from the `main` branch of
<https://github.com/curtisisthedurell-collab/tbar-web-app>.

## Processing options (sidebar)

- **Air gap trim** — on by default when the file header has a
  `Sample Start Depth (cm)`. Drops every sample shallower than that start
  depth and zeroes depth there, so depth (and therefore the overburden
  correction) is measured **below mudline**. Each file uses its own header
  value, editable per file. Turn it off for a file that has already been
  trimmed and re-zeroed by another tool, or depth would be cut twice.
- **Smoothing** — optional centred moving average (odd window, default 5
  points) of qn,T-bar, with Su following. Each push and pull stroke is
  smoothed on its own, so the window never averages across a reversal.
- **Trace colour** — cycle-colour-coded, single colour, or *Highlight last N
  cycles* (default: last 5 in red).

**Cycle counting** follows the rig and the `.cdf` `Cycle Quantity` header:
one cycle per push-down stroke, so the initial penetration is cycle 1's push
and the final withdrawal is the last cycle's pull (25 cycles for the sample
cyclic test, 1 for the static test). "Last N cycles" means the rig's final N
cycles, with the final withdrawal cut where it leaves the cycling zone.

## Reports

| | Single test | Static + cyclic |
| --- | --- | --- |
| **PDF** | 2 pages, *Cyclic T-Bar Test Report*: resistance vs Depth + Initial Push and Retraction Su; resistance vs Time with Depth vs Time beneath (full width) | 3 pages, *Static and Cyclic T-Bar Test Report*: static + cyclic qn,T-bar and Su vs Depth; cyclic qn,T-bar vs Time with Depth vs Time beneath; cyclic Su vs Time with Depth vs Time beneath |
| **Excel** | Raw Data, Metadata & Calibration, Derived Data, Formula Reference | adds Static Raw Data and Static Derived Data |

The PDF title card records the **Depth Datum** (mudline / trim used), the
**Smoothing** applied and the **Box Core Recovery** typed by the processor, in metres (e.g. 0.40 m)
(also saved in the workbook). In the workbook every derived column is a live Excel
formula: depth references a Depth Datum cell (`B17`, plus `B24` for the
static test), smoothed columns are `AVERAGE()` formulas over each sample's
window, and the cycle column uses the rig convention ("Cycle 1 push",
"Cycle 1 pull", ...).

**Privacy model:** uploads are parsed entirely in memory; nothing is written
to the server disk and nothing persists between sessions. Access is gated by
a shared passcode (see below).

## Files

| File | Purpose |
| --- | --- |
| `web_app.py` | The Streamlit application (passcode gate, upload, forms, plots, downloads). |
| `rdf_parser.py` | Parses `.cdf` files — the input format this app uses — from a path (`parse_cdf_file`) or in-memory bytes (`parse_cdf_bytes`, used by the web upload). |
| `tbr_parser.py` | Shared `TbarDataset`/`SensorInfo` types used by both parsers, plus a legacy raw `.tbr` GEOTAC Sigma-1 / TBar-SI parser (`parse_tbr_file` / `parse_tbr_bytes`) kept for older raw-sensor exports — **not** used by the current `.cdf` upload flow in `web_app.py`. |
| `tbr_calc.py` | Engineering-unit processing: air-gap trim, depth zeroing, overburden correction, qn,T-bar, Su, moving-average smoothing, cycle detection and rig-convention cycle counting. |
| `tbar_plotting.py`, `tbar_pdf.py`, `tbar_excel.py` | Shared plotting helpers (cycle colours, static + cyclic overlay) and the PDF/Excel report builders (single-test and combined). |
| `requirements.txt` | Web-only dependencies (Streamlit, matplotlib, numpy, reportlab, openpyxl). |
| `test_web_smoke.py` | Web-specific smoke tests (byte-parse parity + stream-based exports) against real `.cdf` sample files. |
| `test_smoke.py` | Full engine regression suite (parser → calc → PDF/Excel export) against a real `.cdf` sample file. |
| `samples/` | Real `.cdf` sample files used by both test suites. |
| `.streamlit/config.toml` | Theme (accent matches the report's dark blue) + upload cap. |

## Run locally

```powershell
python -m venv C:\tbrwebvenv
C:\tbrwebvenv\Scripts\python.exe -m pip install -r requirements.txt
C:\tbrwebvenv\Scripts\python.exe -m streamlit run web_app.py
```

Run the last command from this project's folder. The app opens at
`http://localhost:8501`.

## Passcode gate

The first screen asks for a passcode when one is configured. It is read from:

1. `st.secrets["TBAR_PASSCODE"]` — production (see below), or locally via
   `.streamlit/secrets.toml`:
   ```toml
   TBAR_PASSCODE = "choose-a-shared-secret"
   ```
2. Fallback: the `TBAR_PASSCODE` environment variable.

**If neither is set the app runs OPEN with a visible warning banner** — that
keeps local development frictionless, but always set the secret before
sharing a deployed URL.

This is a shared-passcode gate (everyone uses the same secret), not
per-user accounts — appropriate for sharing lab data with a known group,
not for regulated/confidential material.

## Deploying to Streamlit Community Cloud (free)

Streamlit Community Cloud gives you a permanent public URL
(`https://<you>-tbar-web-app.streamlit.app`) straight from a GitHub repo.

### 1. Put the folder on GitHub (no git installation needed)

1. Go to <https://github.com/new> and create a new **public** repository,
   e.g. `tbar-web-app` (do **not** initialise with a README).
2. On the empty repo page click **"uploading an existing file"**.
3. Drag in the **contents** of this folder (`web_app.py`, all `tbr_*.py`
   and `rdf_parser.py`, both test files, `requirements.txt`, `.gitignore`,
   `.streamlit/`, `samples/`) — most browsers accept whole-folder drag &
   drop. Do not add `.streamlit/secrets.toml` even if you created one
   locally; it is gitignored and must stay private.
4. Click **Commit changes**.

### 2. Create the app

1. Go to <https://share.streamlit.io> and **Sign up / Sign in with GitHub**.
2. **Create app** → *Deploy a public app from GitHub* → pick your
   `tbar-web-app` repo, branch `main`, **Main file path: `web_app.py`**.
3. (Optional) Advanced settings → choose Python 3.12+ → Save.
4. Click **Deploy!** First boot takes a few minutes while dependencies
   install.

### 3. Set the passcode

In your app on share.streamlit.io: **⋮ menu → Settings → Secrets**, add:

```toml
TBAR_PASSCODE = "choose-a-shared-secret"
```

Save — the app restarts and now shows the passcode screen. Share the URL
and the passcode only with people who should have access. Changing the
secret revokes everyone immediately.

## Updating later

Commit changes on a branch, then merge into `main` and push. Streamlit
Cloud redeploys automatically on every push to `main`, so anything merged
there goes straight to the live app. (Editing a file in the GitHub web UI
also works.)

## Tests

`test_smoke.py` needs PyMuPDF for its PDF checks (`pip install pymupdf`; it
is test-only, so not in `requirements.txt`).

```powershell
C:\tbrwebvenv\Scripts\python.exe test_web_smoke.py   # web plumbing
C:\tbrwebvenv\Scripts\python.exe test_smoke.py       # full engine suite
```

Both print `... PASSED` on success. The engine suite hand-verifies depth /
overburden / qnT-bar / Su against known values (including that an Nk Factor
of 0 is rejected rather than silently substituted), and validates the PDF
and Excel outputs structurally (including the live-formula corruption
regression check). It also covers the air-gap trim (against the client's own
trimmed-file counts), smoothing, rig cycle counting, the static + cyclic
overlay, and the combined PDF and workbook.
