# REDCap Single-Line Converter (Portable Hybrid GUI, CLI & MCP)

Flatten any multi-line REDCap CSV/TSV export (classic or longitudinal, raw or labeled headers, repeating instruments and repeating events) into a single row per record while selectively picking fields and per-field collapse strategies.

- **100% Local & Offline (PHI-Safe):** No network calls, no external CDNs, no telemetry. All data stays on your machine.
- **Zero External Dependencies:** Pure Python 3 standard library + self-contained HTML/JS. No `pip install`, no `tkinter`, no PowerShell, and no administrator privileges required.

### Live Web App (GitHub Pages)
- **Open directly in your browser:** https://lauyeehow1986-hub.github.io/redcap_converter/
- Runs **100% client-side in your browser** (zero server uploads — PHI never leaves your computer) and includes a built-in **Try Sample CSV** button to test immediately.

---

## Quick Start

### 1. Visual Hybrid GUI (Recommended for Non-CLI Users)
- **Option A — Hybrid Launcher (Windows):** Double-click `launch_gui.bat` (or drag any REDCap CSV/TSV onto it).
  - Automatically detects installed Python 3 or portable `.\py\python.exe` (including Python's official Windows embeddable zip, which omits `tkinter`) and opens the local loopback (`127.0.0.1`) GUI in your default browser backed by `redcap_flatten.py`.
  - If Python is not installed at all, `launch_gui.bat` automatically falls back to opening `redcap_converter.html` directly in your browser.
- **Option B — Zero-Install Single-File Mode:** Double-click or share `redcap_converter.html` directly in Edge or Chrome. Runs 100% offline in-browser with no Python or batch files required.

**GUI Features:**
- Drag-and-drop CSV/TSV inspection (and direct local path input in Python mode for 100 MB+ exports)
- Search by field name or `*` wildcard, filter by field type (`STATIC`, `REP-INST`, `REP-EVT`, `LONG`), instrument, or event
- Shift+Click range selection, one-click `prefix___*` checkbox group buttons, and per-field or bulk collapse mode overrides
- **Output Column Grouping:** Group wide columns **By Field** (`field__ev1, field__ev2, ...`) or **By REDCap Event / Instance** (`--column-order event`: all Event 1 fields first, then Event 2 on a single row)
- Live 5 / 10 / 20-record single-line preview table and row-integrity verification (`output_rows == unique_records_total`)
- Save/load `.profile.json` configurations interoperable with the CLI and Antigravity MCP server
- **Cross-Database Data Dictionary Diff Tab:** Compare any two REDCap Data Dictionary CSV/TSVs **or Metadata-Only XML (CDISC ODM 1.3.1)** snapshots across different servers or REDCap versions (`csv_vs_csv`, `xml_vs_xml`, or `csv_vs_xml`). Supports UI 18-column CSV, API `exportMetadata` snake_case CSV, and CDISC ODM XML with `xmlns:redcap` extensions (additionally auditing Arms, Events, Event-Form designations, Repeating Instruments/Events, Surveys, and Missing Data Codes). Classifies changes into 4 severity tiers (`critical`, `high`, `medium`, `low`), detects choice recoding, probable renamed fields, and broken branching/calculation/piping/checkbox references, and exports standalone HTML & CSV Audit Reports (`Try Sample CSVs` & `Try Sample XMLs` included).

### 2. Interactive Command Prompt & CLI
- Double-click `run_converter.bat` or drag any REDCap CSV onto `run_converter.bat` to open the interactive CMD field picker (`1-4, 7:join, 9:wide`).
- Or run headless with flags / saved profiles, or diff two data dictionaries:
  ```cmd
  run_converter.bat export.csv --profile study.profile.json
  run_converter.bat export.csv -f "age,med_name:join,med_dose_mg:sum,symp___*" -o out_singleline.csv
  run_converter.bat export.csv -m wide --column-order event -o out_by_event.csv
  python redcap_dict_diff.py dict_a.csv dict_b.csv --label-a "DB A" --label-b "DB B" --html-out report.html --csv-out diff.csv
  ```

### 3. Antigravity IDE Skill & MCP Server
- Register `start_mcp.bat` using `mcp_config.snippet.json` in `%USERPROFILE%\.gemini\config\mcp_config.json`.
- Exposes 5 zero-dependency stdio JSON-RPC 2.0 MCP tools: `inspect_redcap_csv`, `preview_singleline`, `convert_redcap_to_singleline`, `manage_conversion_profile`, and `diff_redcap_dictionaries`.
- See `SKILL.md` and `ANTIGRAVITY_NEON_PROMPT.md` for workflow setup.

---

## Supported Collapse Modes

| Mode | Behavior |
| :--- | :--- |
| `wide` | Expands multi-line values into naturally sorted columns (`field__event_inst_i1`, `..._i2`, ..., `..._i10`) |
| `auto` | Keeps single-entry fields as one column and pivots multi-line fields wide |
| `join` | Combines all non-empty values in chronological/instance order separated by `--sep` (default `; `) |
| `unique` | Combines distinct non-empty values into one cell |
| `first` / `last` | Keeps earliest or latest non-empty value |
| `count` | Counts non-empty values per record |
| `min` / `max` / `sum` / `mean` | Numeric summary aggregations (non-numeric tokens safely ignored) |

---

## No Python Installed & No Admin Rights?
- **For the Visual GUI:** Just double-click `redcap_converter.html` directly (no Python needed).
- **For CLI / Large-File Python Engine:** Download the official Python 3 Windows **embeddable package (64-bit zip)** from python.org and unzip it into a `py\` subfolder next to `launch_gui.bat` and `run_converter.bat` (`py\python.exe`).

---

## Verification Tests

Run the included end-to-end tests (Python 3 stdlib + Node.js required for JS parity tests):

```cmd
python test_redcap_flatten.py
python test_gui_and_parity.py
python test_dict_diff_and_parity.py
```
