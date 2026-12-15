#!/usr/bin/env python3
"""Tests for Milestones 1, 2, and 3:
- Milestone 1: Cross-Database Data Remapping & Migration Generator (redcap_migrate + RedcapMigrate JS parity)
- Milestone 2: Dictionary-Assisted Single-Line Converter (decode labels, checkbox headers, PHI exclusion)
- Milestone 3: Pre-Flight Data vs. Target Dictionary Validator (redcap_validate + RedcapValidate JS parity)
Covers offline safety, generated Python migration script execution, CLI, HTTP endpoints, and stdio MCP tools.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = _HERE if (_HERE / "redcap_migrate.py").exists() else (_HERE.parent / "scripts")
ASSETS_DIR = _HERE if (_HERE / "redcap_converter.html").exists() else (_HERE.parent / "assets")
HTML_PATH = ASSETS_DIR / "redcap_converter.html"
MCP_SCRIPT = SCRIPTS_DIR / "redcap_mcp_server.py"
FLATTEN_SCRIPT = SCRIPTS_DIR / "redcap_flatten.py"
MIGRATE_SCRIPT = SCRIPTS_DIR / "redcap_migrate.py"
VALIDATE_SCRIPT = SCRIPTS_DIR / "redcap_validate.py"

sys.path.insert(0, str(SCRIPTS_DIR))
from redcap_dict_diff import parse_dictionary_any  # noqa: E402
from redcap_flatten import convert_redcap, inspect_redcap  # noqa: E402
from redcap_gui_server import RedcapGuiApp, create_server  # noqa: E402
from redcap_migrate import (  # noqa: E402
    apply_migration_crosswalk,
    build_migration_plan,
    convert_date_value,
    render_crosswalk_csv,
    render_migration_script_py,
)
from redcap_validate import (  # noqa: E402
    render_validation_csv,
    render_validation_html,
    validate_redcap_data,
    validate_redcap_files,
)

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
    "Question Number",
    "Matrix Group Name",
    "Matrix Ranking?",
    "Field Annotation",
]


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)


def _extract_js_engines(html_text: str) -> str:
    markers = [
        ("// REDCAP_CORE_ENGINE_START", "// REDCAP_CORE_ENGINE_END"),
        ("// REDCAP_DICT_DIFF_ENGINE_START", "// REDCAP_DICT_DIFF_ENGINE_END"),
        ("// REDCAP_MIGRATE_ENGINE_START", "// REDCAP_MIGRATE_ENGINE_END"),
        ("// REDCAP_VALIDATE_ENGINE_START", "// REDCAP_VALIDATE_ENGINE_END"),
    ]
    chunks = []
    for s_m, e_m in markers:
        s_idx = html_text.find(s_m)
        e_idx = html_text.find(e_m)
        assert s_idx != -1 and e_idx != -1 and e_idx > s_idx, f"Missing JS marker {s_m}"
        chunks.append(html_text[s_idx:e_idx])
    return "\n".join(chunks)


def _build_fixtures(td: Path) -> dict[str, Path]:
    dict_a = td / "dict_a.csv"
    dict_b = td / "dict_b.csv"
    data_a = td / "data_a.csv"
    bad_data = td / "bad_data.csv"

    _write_csv(
        dict_a,
        UI_HEADERS,
        [
            ["study_id", "demo", "", "text", "Study ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
            ["patient_name", "demo", "", "text", "Full Name", "", "", "", "", "", "y", "", "", "", "", "", "", ""],
            ["visit_dt", "demo", "", "text", "Visit Date", "", "", "date_mdy", "1900-01-01", "2026-12-31", "", "", "", "", "", "", "", ""],
            ["bp_systolic", "vitals", "", "text", "Systolic Blood Pressure", "", "", "integer", "50", "250", "", "", "y", "", "", "", "", ""],
            ["sex", "demo", "", "radio", "Biological Sex", "1, Female | 2, Male", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["symp", "vitals", "", "checkbox", "Symptoms", "1, Fever | 2, Cough | 99, Other", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["old_only", "vitals", "", "text", "Legacy Score", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        ],
    )

    _write_csv(
        dict_b,
        UI_HEADERS,
        [
            ["record_id", "demo", "", "text", "Record ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
            ["patient_name", "demo", "", "text", "Full Name", "", "", "", "", "", "y", "", "", "", "", "", "", ""],
            ["visit_dt", "demo", "", "text", "Visit Date", "", "", "date_ymd", "2000-01-01", "2026-12-31", "", "", "", "", "", "", "", ""],
            ["sbp_mmhg", "vitals", "", "text", "Systolic Blood Pressure", "", "", "integer", "60", "220", "", "", "y", "", "", "", "", ""],
            ["sex", "demo", "", "radio", "Biological Sex", "0, Female | 1, Male", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["symp", "vitals", "", "checkbox", "Symptoms", "1, Fever | 8, Cough", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["email_addr", "demo", "", "text", "Contact Email", "", "", "email", "", "", "", "[sex]='1'", "y", "", "", "", "", ""],
        ],
    )

    _write_csv(
        data_a,
        [
            "study_id",
            "redcap_repeat_instrument",
            "redcap_repeat_instance",
            "patient_name",
            "visit_dt",
            "bp_systolic",
            "sex",
            "symp___1",
            "symp___2",
            "symp___99",
            "old_only",
        ],
        [
            ["001", "", "", "Alice Doe", "03-25-2025", "118", "1", "1", "0", "0", "legacy1"],
            ["001", "vitals", "1", "", "", "122", "", "0", "1", "1", ""],
            ["002", "", "", "Bob Roe", "12-31-2024", "140", "2", "1", "1", "0", "legacy2"],
        ],
    )

    _write_csv(
        bad_data,
        ["wrong_id", "patient_name", "visit_dt", "sbp_mmhg", "sex", "symp___1", "email_addr", "mystery_col"],
        [
            ["101", "Jane PHI", "2026-02-30", "300", "9", "2", "not-an-email", "x"],
            ["102", "", "1995-05-01", "", "1", "1", "ok@site.org", ""],
            ["103", "", "1995-05-01", "120", "1", "1", "", ""],
        ],
    )

    xml_target = td / "target_odm.xml"
    xml_target.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="urn:cdisc:odm:v1.3" xmlns:redcap="urn:redcap:odm:metadata" ODMVersion="1.3.1">
  <Study OID="Study.Val">
    <GlobalVariables>
      <StudyName>Target XML</StudyName>
      <redcap:IsLongitudinal>1</redcap:IsLongitudinal>
      <redcap:HasRepeatingInstrumentsOrEvents>1</redcap:HasRepeatingInstrumentsOrEvents>
      <redcap:MissingDataCodes>UNK, Unknown</redcap:MissingDataCodes>
      <redcap:RepeatingInstrumentsAndEvents>
        <redcap:RepeatingInstruments>
          <redcap:RepeatingInstrument redcap:UniqueEventName="followup_arm_1" redcap:RepeatInstrument="labs"/>
        </redcap:RepeatingInstruments>
      </redcap:RepeatingInstrumentsAndEvents>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.Val" Name="Val">
      <StudyEventDef OID="Event.base" Name="Baseline" redcap:EventName="Baseline" redcap:UniqueEventName="baseline_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1">
        <FormRef FormOID="Form.demo"/>
      </StudyEventDef>
      <StudyEventDef OID="Event.fu" Name="Followup" redcap:EventName="Followup" redcap:UniqueEventName="followup_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1">
        <FormRef FormOID="Form.labs"/>
      </StudyEventDef>
      <FormDef OID="Form.demo" Name="Demo" redcap:FormName="demo"/>
      <FormDef OID="Form.labs" Name="Labs" redcap:FormName="labs"/>
      <ItemDef OID="record_id" Name="record_id" redcap:Variable="record_id" redcap:FormName="demo" redcap:FieldType="text" redcap:RequiredField="y"><Question><TranslatedText>Record ID</TranslatedText></Question></ItemDef>
      <ItemDef OID="age" Name="age" redcap:Variable="age" redcap:FormName="demo" redcap:FieldType="text" redcap:TextValidationType="integer"><Question><TranslatedText>Age</TranslatedText></Question></ItemDef>
      <ItemDef OID="lab_val" Name="lab_val" redcap:Variable="lab_val" redcap:FormName="labs" redcap:FieldType="text"><Question><TranslatedText>Lab</TranslatedText></Question></ItemDef>
    </MetaDataVersion>
  </Study>
</ODM>
""",
        encoding="utf-8",
    )
    xml_data = td / "xml_bad_data.csv"
    _write_csv(
        xml_data,
        ["record_id", "redcap_event_name", "redcap_repeat_instrument", "redcap_repeat_instance", "age", "lab_val"],
        [
            ["1", "baseline_arm_1", "demo", "1", "UNK", "9.5"],  # undesignated labs in baseline + demo not repeatable + UNK allowed
            ["2", "ghost_arm_1", "", "", "42", ""],  # unknown event
        ],
    )

    return {
        "dict_a": dict_a,
        "dict_b": dict_b,
        "data_a": data_a,
        "bad_data": bad_data,
        "xml_target": xml_target,
        "xml_data": xml_data,
    }


def test_milestone1_migration(fx: dict[str, Path], td: Path) -> None:
    assert convert_date_value("03-25-2025", "date_mdy", "date_ymd") == "2025-03-25"
    assert convert_date_value("2025-03-25 14:30:59", "datetime_seconds_ymd", "datetime_dmy") == "25-03-2025 14:30"
    assert convert_date_value("02-30-2025", "date_mdy", "date_ymd") == "02-30-2025"  # invalid calendar date untouched

    sa = parse_dictionary_any(fx["dict_a"], label="DB A")
    sb = parse_dictionary_any(fx["dict_b"], label="DB B")
    plan = build_migration_plan(sa, sb)
    assert plan["record_id_rename"] == {"old": "study_id", "new": "record_id"}
    assert any(r["old_variable"] == "bp_systolic" and r["new_variable"] == "sbp_mmhg" for r in plan["column_renames"])
    assert "old_only" in plan["drop_variables"]
    assert any(d["target_column"] == "symp___99" for d in plan["drop_checkbox_columns"])
    assert any(d["variable_b"] == "visit_dt" for d in plan["date_conversions"])

    mig_out = td / "migrated.csv"
    res = apply_migration_crosswalk(fx["data_a"], plan, output_path=mig_out)
    assert res["stats"]["rows_processed"] == 3
    assert res["stats"]["dates_converted"] == 2
    assert "record_id" in res["headers"] and "study_id" not in res["headers"]
    assert "sbp_mmhg" in res["headers"] and "bp_systolic" not in res["headers"]
    assert "old_only" not in res["headers"] and "symp___99" not in res["headers"]
    assert "symp___8" in res["headers"] and "symp___2" not in res["headers"]
    assert res["rows"][0]["sex"] == "0"  # 1 -> Female -> 0
    assert res["rows"][2]["sex"] == "1"  # 2 -> Male -> 1
    assert res["rows"][0]["visit_dt"] == "2025-03-25"

    cw_csv = render_crosswalk_csv(plan)
    assert cw_csv.startswith("\ufeff") and "sbp_mmhg" in cw_csv

    script_py = td / "migrate_redcap_data.py"
    script_py.write_text(render_migration_script_py(plan), encoding="utf-8")
    script_out = td / "script_migrated.csv"
    subprocess.run([sys.executable, str(script_py), str(fx["data_a"]), str(script_out)], check=True, capture_output=True)
    assert script_out.read_text(encoding="utf-8") == mig_out.read_text(encoding="utf-8")


def test_milestone2_dict_assisted_converter(fx: dict[str, Path], td: Path) -> None:
    insp = inspect_redcap(fx["data_a"], dictionary_path=fx["dict_a"])
    assert insp["dictionary_loaded"] is True
    assert set(insp["phi_fields"]) == {"patient_name"}

    out_csv = td / "conv_dict.csv"
    conv = convert_redcap(
        fx["data_a"],
        output_path=out_csv,
        default_mode="wide",
        dictionary_path=fx["dict_a"],
        decode_labels=True,
        label_checkbox_headers=True,
        exclude_identifiers=True,
        return_all_rows=True,
    )
    assert "patient_name" in conv["excluded_phi_fields"]
    assert "patient_name" not in conv["output_columns"]
    assert "symp___1_fever" in conv["output_columns"]
    assert conv["all_rows"][0]["sex"] == "Female"
    assert conv["all_rows"][1]["sex"] == "Male"

    # CLI test
    cli_out = td / "cli_conv.csv"
    subprocess.run(
        [
            sys.executable,
            str(FLATTEN_SCRIPT),
            str(fx["data_a"]),
            "-o",
            str(cli_out),
            "--dictionary",
            str(fx["dict_a"]),
            "--decode-labels",
            "--label-checkbox-headers",
            "--exclude-phi",
        ],
        check=True,
        capture_output=True,
    )
    assert cli_out.read_text(encoding="utf-8") == out_csv.read_text(encoding="utf-8")


def test_milestone3_validator(fx: dict[str, Path], td: Path) -> None:
    schema_b = parse_dictionary_any(fx["dict_b"], label="Target B")
    val = validate_redcap_data(fx["bad_data"], schema_b)
    rules = {i["rule_id"] for i in val["issues"]}
    assert {
        "missing_record_id_column",
        "unknown_column",
        "invalid_checkbox_value",
        "invalid_choice_code",
        "invalid_date_format",
        "out_of_range",
        "invalid_validation_type",
        "missing_required_value",
        "conditional_required_missing",
        "phi_populated",
    }.issubset(rules), f"Unexpected rules set: {rules}"
    assert val["summary"]["ready_for_import"] is False
    assert val["phi_audit"][0]["column"] == "patient_name"

    val_csv = render_validation_csv(val)
    val_html = render_validation_html(val, generated_at="2026-12-15 16:00")
    assert val_csv.startswith("\ufeff")
    assert not re.findall(r"(?:https?://|//cdn\.|@import\s+url)", val_html, flags=re.IGNORECASE)

    # XML topology validation
    xml_schema = parse_dictionary_any(fx["xml_target"], label="Target XML")
    xval = validate_redcap_data(fx["xml_data"], xml_schema)
    xrules = {i["rule_id"] for i in xval["issues"]}
    assert {"unknown_event", "undesignated_event_form", "invalid_repeat_config"}.issubset(xrules)

    # CLI test
    vhtml = td / "cli_val.html"
    vcsv = td / "cli_val.csv"
    subprocess.run(
        [sys.executable, str(VALIDATE_SCRIPT), str(fx["bad_data"]), str(fx["dict_b"]), "--html-out", str(vhtml), "--csv-out", str(vcsv)],
        check=True,
        capture_output=True,
    )
    assert vhtml.is_file() and vcsv.is_file()


def test_python_vs_js_parity(fx: dict[str, Path], td: Path) -> None:
    engines_js = _extract_js_engines(HTML_PATH.read_text(encoding="utf-8"))
    harness = td / "mv_parity.mjs"
    harness.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const [pDictA, pDictB, pDataA, pBadData, pXml, pXmlData] = process.argv.slice(2);
const daTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pDictA));
const dbTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pDictB));
const dataATxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pDataA));
const badTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pBadData));
const xmlTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pXml));
const xmlDataTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pXmlData));

const sA = globalThis.RedcapDictDiff.parseDictionaryAnyText(daTxt, "DB A", "dict_a.csv");
const sB = globalThis.RedcapDictDiff.parseDictionaryAnyText(dbTxt, "DB B", "dict_b.csv");
const plan = globalThis.RedcapMigrate.buildMigrationPlan(sA, sB);
const mig = globalThis.RedcapMigrate.applyMigrationCrosswalk(dataATxt, plan, { filename: "data_a.csv" });
const cwCsv = globalThis.RedcapMigrate.renderCrosswalkCsv(plan);
const pyScript = globalThis.RedcapMigrate.renderMigrationScriptPy(plan);

const inspDict = globalThis.RedcapEngine.inspectRedcapText(dataATxt, { filename: "data_a.csv", dictionary_schema: sA });
const convDict = globalThis.RedcapEngine.convertRedcapText(dataATxt, {
  filename: "data_a.csv",
  default_mode: "wide",
  dictionary_schema: sA,
  decode_labels: true,
  label_checkbox_headers: true,
  exclude_identifiers: true,
});

const val = globalThis.RedcapValidate.validateRedcapData(badTxt, sB, { filename: "bad_data.csv" });
const valCsv = globalThis.RedcapValidate.renderValidationCsv(val);
const valHtml = globalThis.RedcapValidate.renderValidationHtml(val, "2026-12-15 16:00");

const sXml = globalThis.RedcapDictDiff.parseDictionaryAnyText(xmlTxt, "Target XML", "target_odm.xml");
const xval = globalThis.RedcapValidate.validateRedcapData(xmlDataTxt, sXml, { filename: "xml_bad_data.csv" });

process.stdout.write(JSON.stringify({ plan, mig, cwCsv, pyScript, inspDict, convDict, val, valCsv, valHtml, xval }));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            "node",
            str(harness),
            str(fx["dict_a"]),
            str(fx["dict_b"]),
            str(fx["data_a"]),
            str(fx["bad_data"]),
            str(fx["xml_target"]),
            str(fx["xml_data"]),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js = json.loads(proc.stdout)

    sa = parse_dictionary_any(fx["dict_a"], label="DB A")
    sb = parse_dictionary_any(fx["dict_b"], label="DB B")
    plan_py = build_migration_plan(sa, sb)
    mig_py = apply_migration_crosswalk(fx["data_a"], plan_py)
    assert js["plan"] == plan_py
    assert js["mig"]["headers"] == mig_py["headers"]
    assert js["mig"]["rows"] == mig_py["rows"]
    assert js["mig"]["stats"] == mig_py["stats"]
    assert js["mig"]["csv_text"] == mig_py["csv_text"]
    assert js["cwCsv"] == render_crosswalk_csv(plan_py)

    insp_py = inspect_redcap(fx["data_a"], dictionary_schema=sa)
    assert js["inspDict"]["phi_fields"] == insp_py["phi_fields"]
    assert js["inspDict"]["fields"] == insp_py["fields"]

    conv_py = convert_redcap(
        fx["data_a"],
        default_mode="wide",
        dictionary_schema=sa,
        decode_labels=True,
        label_checkbox_headers=True,
        exclude_identifiers=True,
        return_all_rows=True,
    )
    assert js["convDict"]["output_columns"] == conv_py["output_columns"]
    assert js["convDict"]["excluded_phi_fields"] == conv_py["excluded_phi_fields"]
    assert js["convDict"]["all_rows"] == conv_py["all_rows"]

    val_py = validate_redcap_data(fx["bad_data"], sb)
    assert js["val"]["summary"] == val_py["summary"]
    assert js["val"]["phi_audit"] == val_py["phi_audit"]
    assert js["val"]["issues"] == val_py["issues"]
    assert js["valCsv"] == render_validation_csv(val_py)
    assert not re.findall(r"(?:https?://|//cdn\.|@import\s+url)", js["valHtml"], flags=re.IGNORECASE)

    xval_py = validate_redcap_data(fx["xml_data"], parse_dictionary_any(fx["xml_target"], label="Target XML"))
    assert js["xval"]["issues"] == xval_py["issues"]


def test_http_and_mcp(fx: dict[str, Path], td: Path, require_live_socket: bool) -> None:
    app = RedcapGuiApp(HTML_PATH)
    try:
        # Migration & Apply
        st, _h, body = app.handle_post(
            "/api/dict/migration",
            {"X-Redcap-Token": app.token},
            json.dumps({"input_path_a": str(fx["dict_a"]), "input_path_b": str(fx["dict_b"]), "format": "py"}).encode("utf-8"),
        )
        assert st == 200
        dl_py = json.loads(body)["download_id"]
        g_st, _gh, g_raw = app.handle_get(f"/api/download/{dl_py}?token={app.token}")
        assert g_st == 200 and b"migrate_file" in g_raw

        st2, _h2, body2 = app.handle_post(
            "/api/dict/apply_migration",
            {"X-Redcap-Token": app.token},
            json.dumps({
                "input_path_a": str(fx["dict_a"]),
                "input_path_b": str(fx["dict_b"]),
                "data_path": str(fx["data_a"]),
            }).encode("utf-8"),
        )
        assert st2 == 200
        j2 = json.loads(body2)
        assert j2["stats"]["dates_converted"] == 2
        g_st2, _gh2, g_raw2 = app.handle_get(f"/api/download/{j2['download_id']}?token={app.token}")
        assert g_st2 == 200 and b"sbp_mmhg" in g_raw2

        # Dict-assisted /api/inspect & /api/convert
        st3, _h3, body3 = app.handle_post(
            "/api/dict/upload",
            {"X-Redcap-Token": app.token, "X-Filename": "dict_a.csv"},
            fx["dict_a"].read_bytes(),
        )
        assert st3 == 200
        dfk = json.loads(body3)["file_key"]

        st4, _h4, body4 = app.handle_post(
            "/api/inspect",
            {"X-Redcap-Token": app.token},
            json.dumps({"input_path": str(fx["data_a"]), "dict_file_key": dfk}).encode("utf-8"),
        )
        assert st4 == 200 and json.loads(body4)["inspect"]["dictionary_loaded"] is True

        # Validator endpoints
        st5, _h5, body5 = app.handle_post(
            "/api/validate",
            {"X-Redcap-Token": app.token},
            json.dumps({"data_path": str(fx["bad_data"]), "dict_path": str(fx["dict_b"])}).encode("utf-8"),
        )
        assert st5 == 200 and json.loads(body5)["summary"]["ready_for_import"] is False

        for fmt in ("html", "csv", "xlsx"):
            st6, _h6, body6 = app.handle_post(
                "/api/validate/report",
                {"X-Redcap-Token": app.token},
                json.dumps({"data_path": str(fx["bad_data"]), "dict_path": str(fx["dict_b"]), "format": fmt}).encode("utf-8"),
            )
            assert st6 == 200
            vdl = json.loads(body6)["download_id"]
            gv, _gvh, gvr = app.handle_get(f"/api/download/{vdl}?token={app.token}")
            assert gv == 200 and len(gvr) > 50
    finally:
        app.cleanup()

    if require_live_socket:
        server, live_app, url = create_server(port=0, html_path=HTML_PATH)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                url + "api/validate",
                data=json.dumps({"data_path": str(fx["bad_data"]), "dict_path": str(fx["dict_b"])}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Redcap-Token": live_app.token},
                method="POST",
            )
            with opener.open(req, timeout=10) as resp:
                live_val = json.loads(resp.read().decode("utf-8"))
            assert live_val["summary"]["critical"] > 0
        finally:
            server.shutdown()
            server.server_close()
            live_app.cleanup()
            th.join(timeout=2)

    # Stdio MCP tools for Milestones 1, 2, 3
    mcp_mig_py = td / "mcp_migrate.py"
    mcp_cw = td / "mcp_cw.csv"
    mcp_mig_csv = td / "mcp_migrated.csv"
    mcp_conv_csv = td / "mcp_dict_conv.csv"
    mcp_val_html = td / "mcp_val.html"
    mcp_val_xlsx = td / "mcp_val.xlsx"

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "generate_migration_crosswalk",
                "arguments": {
                    "dict_a_path": str(fx["dict_a"]),
                    "dict_b_path": str(fx["dict_b"]),
                    "script_output_path": str(mcp_mig_py),
                    "crosswalk_csv_path": str(mcp_cw),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "apply_migration_crosswalk",
                "arguments": {
                    "dict_a_path": str(fx["dict_a"]),
                    "dict_b_path": str(fx["dict_b"]),
                    "data_input_path": str(fx["data_a"]),
                    "data_output_path": str(mcp_mig_csv),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "convert_redcap_to_singleline",
                "arguments": {
                    "input_path": str(fx["data_a"]),
                    "output_path": str(mcp_conv_csv),
                    "dictionary_path": str(fx["dict_a"]),
                    "decode_labels": True,
                    "label_checkbox_headers": True,
                    "exclude_identifiers": True,
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "validate_redcap_data",
                "arguments": {
                    "data_path": str(fx["bad_data"]),
                    "dict_path": str(fx["dict_b"]),
                    "html_output_path": str(mcp_val_html),
                    "xlsx_output_path": str(mcp_val_xlsx),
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
    assert len(resps) == 5
    assert all(r["result"]["isError"] is False for r in resps[1:])
    assert mcp_mig_py.is_file() and mcp_cw.is_file() and mcp_mig_csv.is_file()
    assert mcp_conv_csv.is_file() and mcp_val_html.is_file() and mcp_val_xlsx.is_file()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-live-socket", action="store_true")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        fx = _build_fixtures(td)
        test_milestone1_migration(fx, td)
        test_milestone2_dict_assisted_converter(fx, td)
        test_milestone3_validator(fx, td)
        test_python_vs_js_parity(fx, td)
        test_http_and_mcp(fx, td, require_live_socket=args.require_live_socket)

    print("ALL MIGRATE, DICT-CONVERTER & VALIDATOR TESTS PASSED (Milestones 1-3 + parity + HTTP + MCP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
