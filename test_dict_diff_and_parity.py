#!/usr/bin/env python3
"""Comprehensive tests for REDCap Data Dictionary Diff: semantic rules, offline safety,
Python-vs-JS parity, live loopback HTTP GUI endpoints, CLI, and stdio MCP integration."""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = _HERE if (_HERE / "redcap_dict_diff.py").exists() else (_HERE.parent / "scripts")
ASSETS_DIR = _HERE if (_HERE / "redcap_converter.html").exists() else (_HERE.parent / "assets")
HTML_PATH = ASSETS_DIR / "redcap_converter.html"
MCP_SCRIPT = SCRIPTS_DIR / "redcap_mcp_server.py"
CLI_SCRIPT = SCRIPTS_DIR / "redcap_dict_diff.py"

sys.path.insert(0, str(SCRIPTS_DIR))
from redcap_dict_diff import (  # noqa: E402
    DIFF_CSV_COLUMNS,
    diff_dictionaries,
    diff_dictionary_files,
    parse_dictionary_csv,
    render_diff_csv,
    render_diff_html,
)
from redcap_gui_server import RedcapGuiApp, create_server  # noqa: E402


UI_HEADERS = [
    "Variable / Field Name",
    "Form Name",
    "Section Header",
    "Field Type",
    "Field Label",
    "Choices, Calculations, OR Slider Labels",
    "Field Note",
    "Text Validation Type OR Show Slider Number",
    "Text Validation Min",
    "Text Validation Max",
    "Identifier?",
    "Branching Logic (Show field only if...)",
    "Required Field?",
    "Custom Alignment",
    "Question Number (surveys only)",
    "Matrix Group Name",
    "Matrix Ranking?",
    "Field Annotation",
]

API_HEADERS_16 = [
    "field_name",
    "form_name",
    "section_header",
    "field_type",
    "field_label",
    "select_choices_or_calculations",
    "field_note",
    "text_validation_type_or_show_slider_number",
    "text_validation_min",
    "text_validation_max",
    "identifier",
    "branching_logic",
    "required_field",
    "custom_alignment",
    "question_number",
    "field_annotation",
]


def _extract_js_engines(html_text: str) -> str:
    m_core = re.search(
        r"// REDCAP_CORE_ENGINE_START\s*(.*?)\s*// REDCAP_CORE_ENGINE_END",
        html_text,
        flags=re.DOTALL,
    )
    m_diff = re.search(
        r"// REDCAP_DICT_DIFF_ENGINE_START\s*(.*?)\s*// REDCAP_DICT_DIFF_ENGINE_END",
        html_text,
        flags=re.DOTALL,
    )
    assert m_core, "Could not find REDCAP_CORE_ENGINE_START/END in redcap_converter.html"
    assert m_diff, "Could not find REDCAP_DICT_DIFF_ENGINE_START/END in redcap_converter.html"
    return m_core.group(1) + "\n" + m_diff.group(1)


def _write_csv(path: Path, headers: list[str], rows: list[list[str]], encoding: str = "utf-8-sig") -> None:
    with open(path, "w", encoding=encoding, newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for r in rows:
            padded = r + [""] * (len(headers) - len(r))
            w.writerow(padded[: len(headers)])


def _build_rich_pair(td: Path) -> tuple[Path, Path, Path, Path]:
    dict_a = td / "hosp_a_ui.csv"
    dict_b = td / "hosp_b_api.csv"

    rows_a = [
        ["study_id", "demographics", "", "text", "Study ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
        ["pt_name", "demographics", "<h4>Patient</h4>", "text", "<b>Patient</b> Name", "", "Full legal name", "", "", "", "y", "", "y", "", "", "", "", "@HIDDEN"],
        ["dob", "demographics", "", "text", "Date of Birth", "", "", "date_mdy", "1900-01-01", "2026-12-31", "y", "", "", "", "", "", "", ""],
        ["sex", "demographics", "", "radio", "Biological Sex", "1, Female | 2, Male", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["smoker", "demographics", "", "radio", "Smoking Status", "1, Never | 2, Former | 3, Current", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["med_route", "demographics", "", "radio", "Medication Route", "1, Oral | 2, IV", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["age_num", "demographics", "", "text", "Age (years)", "", "", "integer", "18", "120", "", "", "", "", "", "", "", ""],
        ["bp_sys", "vitals", "", "text", "Systolic Blood Pressure (mmHg)", "", "", "integer", "50", "250", "", "", "", "", "", "vitals_grp", "", "@READONLY"],
        ["symp", "vitals", "", "checkbox", "Symptoms Present", "1, Fever | 2, Cough | 3, Fatigue", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["symp_spec", "vitals", "", "text", "Specify Cough Details", "", "Piping test [legacy_score]", "", "", "", "", "[baseline_arm_1][symp(2)] = '1' and [event-name] != ''", "", "", "", "", "", ""],
        ["bmi_calc", "vitals", "", "calc", "BMI Score", "[weight_kg] / ([height_m]*[height_m])", "", "", "", "", "", "", "", "", "", "", "", "@CALCTEXT([age_num] + 1)"],
        ["legacy_score", "legacy_form", "", "text", "Legacy Score", "", "", "", "", "", "", "", "", "", "", "", "", ""],
    ]

    # dict_b uses 16-col API snake_case headers and exercises all 4 severity tiers + edge cases
    rows_b = [
        ["record_id", "demographics", "", "text", "Study ID", "", "", "", "", "", "y", "", "y", "", "", ""],
        ["pt_name", "demographics", "<h4> Patient </h4>", "text", "<b>Patient</b>  Name", "", "Full legal name", "", "", "", "", "", "y", "", "", "@HIDDEN-SURVEY"],
        ["age_num", "demographics", "", "text", "Age (years)", "", "", "number", "21", "120", "", "", "", "", "", ""],
        ["dob", "demographics", "", "text", "Date of Birth", "", "", "date_dmy", "1900-01-01", "2026-12-31", "y", "", "", "", "", ""],
        ["sex", "demographics", "", "dropdown", "Biological Sex", "1, Male | 2, Female | 3, Non-binary", "", "", "", "", "", "", "", "", "", ""],
        ["smoker", "demographics", "", "radio", "Smoking Status", "2, Former | 1, Never | 3, Curent", "", "", "", "", "", "", "", "", "", ""],
        ["med_route", "demographics", "", "checkbox", "Medication Route", "1, Oral | 2, IV", "", "", "", "", "", "", "", "", "", ""],
        ["systolic_bp", "vitals", "", "text", "Systolic Blood Pressure (mmHg)", "", "", "integer", "50", "250", "", "", "", "", "", "@READONLY @HIDDEN"],
        ["symp", "baseline_exam", "", "checkbox", "Symptoms Present", "1, Fever | 3, Fatigue | 4, Dyspnea", "", "", "", "", "", "", "", "", "", ""],
        ["symp_spec", "baseline_exam", "", "text", "Specify Cough Details {missing_embed}", "", "Piping test [legacy_score]", "", "", "", "", "[baseline_arm_1][symp(2)] = '1' and [deleted_var] > 0 and [demographics_complete] = '2'", "", "", "", ""],
        ["bmi_calc", "vitals", "", "calc", "BMI Score", "[weight_kg] * 1.0 / ([height_m]*[height_m])", "", "", "", "", "", "", "", "", "", "@CALCTEXT([missing_calc_ref] + 1)"],
        ["followup_note", "followup_form", "", "notes", "Clinician Follow-up Note", "", "", "", "", "", "", "", "", "", "", ""],
    ]

    _write_csv(dict_a, UI_HEADERS, rows_a, encoding="utf-8-sig")
    _write_csv(dict_b, API_HEADERS_16, rows_b, encoding="utf-8")

    # Also build an Excel CP1252 pair with curly quotes & BOM/CRLF edge cases
    cp_a = td / "cp1252_a.csv"
    cp_b = td / "cp1252_b.csv"
    cp_rows_a = [
        ["id", "form1", "", "text", "\u201cBaseline\u201d \u00e9tude", "", "Note \u2013 alpha", "", "", "", "", "", "", "", "", "", "", ""]
    ]
    cp_rows_b = [
        ["id", "form1", "", "text", "\u201cTarget\u201d \u00e9tude", "", "Note \u2013 beta", "", "", "", "", "", "", "", "", "", "", "@DEFAULT='[today]' Check manual"]
    ]
    cp_a.write_bytes(
        (",".join(f'"{h}"' for h in UI_HEADERS) + "\r\n" + ",".join(f'"{c}"' for c in cp_rows_a[0]) + "\r\n").encode("cp1252")
    )
    cp_b.write_bytes(
        (",".join(f'"{h}"' for h in UI_HEADERS) + "\r\n" + ",".join(f'"{c}"' for c in cp_rows_b[0]) + "\r\n").encode("cp1252")
    )
    return dict_a, dict_b, cp_a, cp_b


def test_semantic_rules(dict_a: Path, dict_b: Path, cp_a: Path, cp_b: Path) -> None:
    res = diff_dictionary_files(dict_a, dict_b, label_a="Hospital A", label_b="Hospital B")
    s = res["summary"]
    changes = res["changes"]
    by_type = {}
    for c in changes:
        by_type.setdefault(c["change_type"], []).append(c)

    assert "record_id_changed" in by_type and by_type["record_id_changed"][0]["severity"] == "critical"
    assert any(c["variable_name"] == "sex" and c["choice_code"] == "1" for c in by_type["choice_code_recoded"])
    assert any(c["variable_name"] == "sex" and c["choice_code"] == "3" for c in by_type["choice_code_added"])
    assert any(c["variable_name"] == "sex" and c["change_type"] == "field_type_changed_safe" and c["severity"] == "medium" for c in changes)
    assert any(c["variable_name"] == "med_route" and c["change_type"] == "field_type_changed_breaking" and c["severity"] == "critical" for c in changes)
    assert any(c["variable_name"] == "smoker" and c["choice_code"] == "3" and c["change_type"] == "choice_label_edited" and c["severity"] == "medium" for c in changes)
    assert any(c["variable_name"] == "pt_name" and c["change_type"] == "identifier_phi_changed" and c["severity"] == "critical" for c in changes)
    assert any(c["variable_name"] == "dob" and c["change_type"] == "validation_format_mismatch" and c["severity"] == "critical" for c in changes)
    assert any(c["variable_name"] == "age_num" and c["change_type"] == "validation_relaxed" for c in changes)
    assert any(c["variable_name"] == "age_num" and c["change_type"] == "validation_bounds_tightened" and c["severity"] == "critical" for c in changes)
    assert any(c["variable_name"] == "symp" and c["change_type"] == "choice_code_removed" and c["choice_code"] == "2" and "symp___2" in c["impact_summary"] for c in changes)
    assert any(c["variable_name"] == "symp" and c["change_type"] == "field_moved_form" and c["severity"] == "high" for c in changes)
    assert any(c["variable_name"] == "pt_name" and c["change_type"] == "action_tags_changed" and c["severity"] == "high" for c in changes)
    assert any(c["change_type"] == "form_removed" and c["form_a"] == "legacy_form" for c in changes)
    assert any(c["change_type"] == "form_added" and c["form_b"] == "followup_form" for c in changes)

    # Probable rename bp_sys -> systolic_bp
    renames = res["probable_renames"]
    assert any(r["old_variable"] == "bp_sys" and r["new_variable"] == "systolic_bp" and r["score"] >= 0.7 for r in renames), renames

    # Reorder detection in demographics (age_num moved before dob)
    assert any(c["change_type"] == "field_reordered" and c["variable_name"] == "age_num" for c in changes), "Expected age_num reorder"

    # Suppress reorder and HTML/whitespace formatting
    res_quiet = diff_dictionary_files(
        dict_a,
        dict_b,
        label_a="Hospital A",
        label_b="Hospital B",
        ignore_whitespace_html=True,
        ignore_same_form_reorder=True,
    )
    assert not any(c["change_type"] == "field_reordered" for c in res_quiet["changes"])
    assert not any(c["variable_name"] == "pt_name" and c["attribute"] in ("field_label", "section_header") for c in res_quiet["changes"])

    # Broken cross-references & negative checks for Smart Variables / chained events / _complete
    broken = res["broken_references"]
    refs_found = {(b["source_variable"], b["target_reference"]) for b in broken}
    assert ("symp_spec", "[symp(2)]") in refs_found
    assert ("symp_spec", "[deleted_var]") in refs_found
    assert ("symp_spec", "{missing_embed}") in refs_found
    assert ("symp_spec", "[legacy_score]") in refs_found
    assert ("bmi_calc", "[missing_calc_ref]") in refs_found
    # False-positive guards
    assert all(b["target_variable"] not in ("baseline_arm_1", "event-name", "demographics_complete") for b in broken), broken
    assert s["broken_reference_count"] == len(broken)

    # Offline safety check on generated HTML report
    html_report = render_diff_html(res)
    bad_refs = re.findall(r"""(?:https?://|//cdn\.|@import\s+url)""", html_report, flags=re.IGNORECASE)
    assert not bad_refs, f"External URLs found in generated HTML report: {bad_refs}"

    # CSV structure check
    csv_text = render_diff_csv(res)
    assert csv_text.startswith("\ufeff")
    parsed_csv = list(csv.reader(csv_text.lstrip("\ufeff").splitlines()))
    assert parsed_csv[0] == DIFF_CSV_COLUMNS
    assert len(parsed_csv) - 1 == len(changes)

    # CP1252 test
    cp_res = diff_dictionary_files(cp_a, cp_b)
    assert any("\u201cBaseline\u201d \u00e9tude" in c["old_value"] for c in cp_res["changes"])
    assert any(c["change_type"] == "action_tags_changed" for c in cp_res["changes"])


def _run_js_diff_batch(engines_js: str, scenarios: list[dict], td: Path) -> list[dict]:
    harness_path = td / "dict_diff_parity.mjs"
    scenarios_path = td / "dict_diff_scenarios.json"
    scenarios_path.write_text(json.dumps(scenarios), encoding="utf-8")
    code = (
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const scenarios = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const results = [];
for (const sc of scenarios) {
  const bytesA = fs.readFileSync(sc.path_a);
  const bytesB = fs.readFileSync(sc.path_b);
  const textA = globalThis.RedcapEngine.decodeBytes(bytesA);
  const textB = globalThis.RedcapEngine.decodeBytes(bytesB);
  const schemaA = globalThis.RedcapDictDiff.parseDictionaryText(textA, sc.label_a, sc.filename_a);
  const schemaB = globalThis.RedcapDictDiff.parseDictionaryText(textB, sc.label_b, sc.filename_b);
  const diff = globalThis.RedcapDictDiff.diffDictionaries(schemaA, schemaB, {
    ignore_whitespace_html: Boolean(sc.ignore_whitespace_html),
    ignore_same_form_reorder: Boolean(sc.ignore_same_form_reorder),
  });
  const csvText = globalThis.RedcapDictDiff.renderDiffCsv(diff);
  const htmlText = globalThis.RedcapDictDiff.renderDiffHtml(diff, "2026-12-15 15:00");
  results.push({ schemaA, schemaB, diff, csvText, htmlText });
}
process.stdout.write(JSON.stringify(results));
"""
    )
    harness_path.write_text(code, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(harness_path), str(scenarios_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


def test_python_vs_js_parity(dict_a: Path, dict_b: Path, cp_a: Path, cp_b: Path, td: Path) -> None:
    html_text = HTML_PATH.read_text(encoding="utf-8")
    engines_js = _extract_js_engines(html_text)
    scenarios = [
        {
            "name": "rich_default",
            "path_a": str(dict_a),
            "path_b": str(dict_b),
            "label_a": "Hospital A",
            "label_b": "Hospital B",
            "filename_a": dict_a.name,
            "filename_b": dict_b.name,
            "ignore_whitespace_html": False,
            "ignore_same_form_reorder": False,
        },
        {
            "name": "rich_quiet_toggles",
            "path_a": str(dict_a),
            "path_b": str(dict_b),
            "label_a": "Hospital A",
            "label_b": "Hospital B",
            "filename_a": dict_a.name,
            "filename_b": dict_b.name,
            "ignore_whitespace_html": True,
            "ignore_same_form_reorder": True,
        },
        {
            "name": "cp1252_excel",
            "path_a": str(cp_a),
            "path_b": str(cp_b),
            "label_a": "CP A",
            "label_b": "CP B",
            "filename_a": cp_a.name,
            "filename_b": cp_b.name,
            "ignore_whitespace_html": False,
            "ignore_same_form_reorder": False,
        },
    ]

    js_results = _run_js_diff_batch(engines_js, scenarios, td)
    for sc, js_res in zip(scenarios, js_results):
        py_diff = diff_dictionary_files(
            sc["path_a"],
            sc["path_b"],
            label_a=sc["label_a"],
            label_b=sc["label_b"],
            ignore_whitespace_html=sc["ignore_whitespace_html"],
            ignore_same_form_reorder=sc["ignore_same_form_reorder"],
        )
        js_diff = js_res["diff"]
        for key in ("meta", "summary", "form_summary", "probable_renames", "broken_references", "changes", "warnings"):
            assert py_diff[key] == js_diff[key], f"[{sc['name']}] Python vs JS mismatch on '{key}'"

        py_csv = render_diff_csv(py_diff)
        assert py_csv == js_res["csvText"], f"[{sc['name']}] Diff CSV byte-for-byte mismatch between Python and JS"

        bad_js_refs = re.findall(r"""(?:https?://|//cdn\.|@import\s+url)""", js_res["htmlText"], flags=re.IGNORECASE)
        assert not bad_js_refs, f"[{sc['name']}] External URLs found in JS-rendered HTML report: {bad_js_refs}"


def test_http_endpoints(dict_a: Path, dict_b: Path, require_live_socket: bool) -> None:
    app = RedcapGuiApp(HTML_PATH)
    try:
        raw_a = dict_a.read_bytes()
        raw_b = dict_b.read_bytes()
        st, _h, body = app.handle_post(
            "/api/dict/upload",
            {"X-Redcap-Token": app.token, "X-Filename": dict_a.name},
            raw_a,
        )
        assert st == 200
        up_a = json.loads(body)
        assert up_a["field_count"] == 12

        st, _h, body = app.handle_post(
            "/api/dict/upload",
            {"X-Redcap-Token": app.token, "X-Filename": dict_b.name},
            raw_b,
        )
        assert st == 200
        up_b = json.loads(body)

        st, _h, body = app.handle_post(
            "/api/dict/diff",
            {"X-Redcap-Token": app.token},
            json.dumps(
                {
                    "file_key_a": up_a["file_key"],
                    "file_key_b": up_b["file_key"],
                    "label_a": "DB 1",
                    "label_b": "DB 2",
                }
            ).encode("utf-8"),
        )
        assert st == 200
        diff_res = json.loads(body)
        assert diff_res["summary"]["total_changes"] > 0

        for fmt, expected_ct in (("html", "text/html"), ("csv", "text/csv")):
            st, _h, body = app.handle_post(
                "/api/dict/report",
                {"X-Redcap-Token": app.token},
                json.dumps(
                    {
                        "file_key_a": up_a["file_key"],
                        "file_key_b": up_b["file_key"],
                        "format": fmt,
                    }
                ).encode("utf-8"),
            )
            assert st == 200
            rep_meta = json.loads(body)
            st_dl, dl_headers, dl_bytes = app.handle_get(
                f"/api/download/{rep_meta['download_id']}?token={app.token}"
            )
            assert st_dl == 200
            assert expected_ct in dl_headers["Content-Type"]
            assert len(dl_bytes) > 100
    finally:
        app.cleanup()

    try:
        server, live_app, url = create_server(port=0, html_path=HTML_PATH)
    except PermissionError:
        if require_live_socket:
            raise
        return

    import threading

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(
            url + "api/dict/diff",
            data=json.dumps(
                {
                    "input_path_a": str(dict_a),
                    "input_path_b": str(dict_b),
                    "label_a": "Site A",
                    "label_b": "Site B",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Redcap-Token": live_app.token},
            method="POST",
        )
        with opener.open(req, timeout=10) as resp:
            live_diff = json.loads(resp.read().decode("utf-8"))
        assert live_diff["meta"]["label_a"] == "Site A"
        assert live_diff["summary"]["broken_reference_count"] >= 4
    finally:
        server.shutdown()
        server.server_close()
        live_app.cleanup()
        th.join(timeout=2)


def test_cli_and_mcp(dict_a: Path, dict_b: Path, td: Path) -> None:
    cli_html = td / "cli_report.html"
    cli_csv = td / "cli_diff.csv"
    subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            str(dict_a),
            str(dict_b),
            "--label-a",
            "Site A",
            "--label-b",
            "Site B",
            "--html-out",
            str(cli_html),
            "--csv-out",
            str(cli_csv),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert cli_html.is_file() and "REDCap Data Dictionary Audit Report" in cli_html.read_text(encoding="utf-8")
    assert cli_csv.is_file() and cli_csv.read_text(encoding="utf-8").startswith("\ufeff")

    mcp_html = td / "mcp_report.html"
    mcp_csv = td / "mcp_diff.csv"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "diff_redcap_dictionaries",
                "arguments": {
                    "dict_a_path": str(dict_a),
                    "dict_b_path": str(dict_b),
                    "label_a": "MCP DB A",
                    "label_b": "MCP DB B",
                    "html_output_path": str(mcp_html),
                    "csv_output_path": str(mcp_csv),
                },
            },
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-u", str(MCP_SCRIPT)],
        input="\n".join(json.dumps(r) for r in reqs) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    resps = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(resps) == 2
    assert resps[1]["result"]["isError"] is False
    mcp_payload = json.loads(resps[1]["result"]["content"][0]["text"])
    assert mcp_payload["meta"]["label_a"] == "MCP DB A"
    assert mcp_payload["summary"]["probable_rename_count"] >= 1
    assert mcp_html.is_file() and mcp_csv.is_file()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-live-socket", action="store_true")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        dict_a, dict_b, cp_a, cp_b = _build_rich_pair(td)
        test_semantic_rules(dict_a, dict_b, cp_a, cp_b)
        test_python_vs_js_parity(dict_a, dict_b, cp_a, cp_b, td)
        test_http_endpoints(dict_a, dict_b, require_live_socket=args.require_live_socket)
        test_cli_and_mcp(dict_a, dict_b, td)

    print("ALL DICT DIFF & PARITY TESTS PASSED (semantic rules + offline HTML/CSV + Python-vs-JS parity + HTTP + CLI + MCP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
