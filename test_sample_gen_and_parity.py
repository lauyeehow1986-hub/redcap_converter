#!/usr/bin/env python3
"""Tests for Metadata XML / Data Dictionary -> Synthetic Sample CSV Generator & Converter Diagnostics.

Verifies offline safety, 100% Python-vs-JS byte-for-byte CSV parity (Mulberry32 PRNG),
raw & labeled ('Complete?') sample generation, stress edge cases (i10, blank cols, sparse
records, multiline quoted notes), validator pre-flight, CLI, live loopback HTTP endpoint
POST /api/generate_sample, and stdio MCP tool generate_sample_from_xml.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = _HERE if (_HERE / "redcap_sample_gen.py").exists() else (_HERE.parent / "scripts")
ASSETS_DIR = _HERE if (_HERE / "redcap_converter.html").exists() else (_HERE.parent / "assets")
HTML_PATH = ASSETS_DIR / "redcap_converter.html"
SAMPLE_GEN_SCRIPT = SCRIPTS_DIR / "redcap_sample_gen.py"
MCP_SCRIPT = SCRIPTS_DIR / "redcap_mcp_server.py"

sys.path.insert(0, str(SCRIPTS_DIR))
from redcap_dict_diff import parse_dictionary_any  # noqa: E402
from redcap_gui_server import create_server  # noqa: E402
from redcap_sample_gen import generate_sample_csv, run_converter_diagnostics  # noqa: E402
from test_canonical_ordering import DUMMY_DICT_CSV, DUMMY_METADATA_XML  # noqa: E402

RICH_SURVEY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" xmlns:redcap="https://projectredcap.org" ODMVersion="1.3.1">
  <Study OID="Project.RichSurvey">
    <GlobalVariables>
      <StudyName>Rich Survey &amp; Validations Test</StudyName>
      <redcap:SurveysGroup>
        <redcap:Surveys redcap:form_name="intake" redcap:title="Intake Survey" redcap:survey_enabled="1"/>
      </redcap:SurveysGroup>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="Rich Survey" redcap:RecordIdField="study_id">
      <FormDef OID="Form.intake" Name="Intake" Repeating="No" redcap:FormName="intake">
        <ItemGroupRef ItemGroupOID="ig.intake" Mandatory="No"/>
      </FormDef>
      <FormDef OID="Form.labs" Name="Lab Results" Repeating="No" redcap:FormName="labs">
        <ItemGroupRef ItemGroupOID="ig.labs" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="ig.intake" Name="Intake" Repeating="No">
        <ItemRef ItemOID="study_id" Mandatory="No" redcap:Variable="study_id"/>
        <ItemRef ItemOID="pt_email" Mandatory="No" redcap:Variable="pt_email"/>
        <ItemRef ItemOID="visit_ymd" Mandatory="No" redcap:Variable="visit_ymd"/>
        <ItemRef ItemOID="visit_mdy" Mandatory="No" redcap:Variable="visit_mdy"/>
        <ItemRef ItemOID="visit_dt" Mandatory="No" redcap:Variable="visit_dt"/>
        <ItemRef ItemOID="visit_time" Mandatory="No" redcap:Variable="visit_time"/>
        <ItemRef ItemOID="info_banner" Mandatory="No" redcap:Variable="info_banner"/>
        <ItemRef ItemOID="consent_yn" Mandatory="No" redcap:Variable="consent_yn"/>
        <ItemRef ItemOID="active_tf" Mandatory="No" redcap:Variable="active_tf"/>
        <ItemRef ItemOID="pain_slider" Mandatory="No" redcap:Variable="pain_slider"/>
        <ItemRef ItemOID="pt_notes" Mandatory="No" redcap:Variable="pt_notes"/>
        <ItemRef ItemOID="pt_mrn" Mandatory="No" redcap:Variable="pt_mrn"/>
      </ItemGroupDef>
      <ItemGroupDef OID="ig.labs" Name="Labs" Repeating="No">
        <ItemRef ItemOID="age_int" Mandatory="No" redcap:Variable="age_int"/>
        <ItemRef ItemOID="crp_num" Mandatory="No" redcap:Variable="crp_num"/>
        <ItemRef ItemOID="eu_num" Mandatory="No" redcap:Variable="eu_num"/>
        <ItemRef ItemOID="panel___1" Mandatory="No" redcap:Variable="panel"/>
        <ItemRef ItemOID="panel___2" Mandatory="No" redcap:Variable="panel"/>
      </ItemGroupDef>
      <ItemDef OID="study_id" Name="study_id" DataType="text" redcap:Variable="study_id" redcap:FieldType="text">
        <Question><TranslatedText>Study ID</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="pt_email" Name="pt_email" DataType="text" redcap:Variable="pt_email" redcap:FieldType="text" redcap:TextValidationType="email" redcap:RequiredField="y">
        <Question><TranslatedText>Contact Email</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="visit_ymd" Name="visit_ymd" DataType="date" redcap:Variable="visit_ymd" redcap:FieldType="text" redcap:TextValidationType="date_ymd">
        <Question><TranslatedText>Visit Date (YMD)</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="visit_mdy" Name="visit_mdy" DataType="date" redcap:Variable="visit_mdy" redcap:FieldType="text" redcap:TextValidationType="date_mdy">
        <Question><TranslatedText>Visit Date (MDY)</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="visit_dt" Name="visit_dt" DataType="datetime" redcap:Variable="visit_dt" redcap:FieldType="text" redcap:TextValidationType="datetime_ymd">
        <Question><TranslatedText>Visit Datetime</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="visit_time" Name="visit_time" DataType="time" redcap:Variable="visit_time" redcap:FieldType="text" redcap:TextValidationType="time">
        <Question><TranslatedText>Visit Time</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="info_banner" Name="info_banner" DataType="text" redcap:Variable="info_banner" redcap:FieldType="descriptive">
        <Question><TranslatedText>Descriptive text skipped</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="consent_yn" Name="consent_yn" DataType="boolean" redcap:Variable="consent_yn" redcap:FieldType="yesno">
        <Question><TranslatedText>Consented?</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="active_tf" Name="active_tf" DataType="boolean" redcap:Variable="active_tf" redcap:FieldType="truefalse">
        <Question><TranslatedText>Active?</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="pain_slider" Name="pain_slider" DataType="integer" redcap:Variable="pain_slider" redcap:FieldType="slider" redcap:SliderLabels="Low | High">
        <Question><TranslatedText>Pain Score</TranslatedText></Question>
        <RangeCheck Comparator="GE"><CheckValue>0</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE"><CheckValue>10</CheckValue></RangeCheck>
      </ItemDef>
      <ItemDef OID="pt_notes" Name="pt_notes" DataType="text" redcap:Variable="pt_notes" redcap:FieldType="notes">
        <Question><TranslatedText>Clinical Notes</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="pt_mrn" Name="pt_mrn" DataType="text" redcap:Variable="pt_mrn" redcap:FieldType="text" redcap:Identifier="y">
        <Question><TranslatedText>Patient MRN</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="age_int" Name="age_int" DataType="integer" redcap:Variable="age_int" redcap:FieldType="text" redcap:TextValidationType="int">
        <Question><TranslatedText>Age</TranslatedText></Question>
        <RangeCheck Comparator="GE"><CheckValue>18</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE"><CheckValue>90</CheckValue></RangeCheck>
      </ItemDef>
      <ItemDef OID="crp_num" Name="crp_num" DataType="float" redcap:Variable="crp_num" redcap:FieldType="text" redcap:TextValidationType="float">
        <Question><TranslatedText>CRP</TranslatedText></Question>
        <RangeCheck Comparator="GE"><CheckValue>0.1</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE"><CheckValue>250.0</CheckValue></RangeCheck>
      </ItemDef>
      <ItemDef OID="eu_num" Name="eu_num" DataType="text" redcap:Variable="eu_num" redcap:FieldType="text" redcap:TextValidationType="number_2dp_comma_decimal">
        <Question><TranslatedText>EU Decimal</TranslatedText></Question>
        <RangeCheck Comparator="GE"><CheckValue>1.0</CheckValue></RangeCheck>
        <RangeCheck Comparator="LE"><CheckValue>99.5</CheckValue></RangeCheck>
      </ItemDef>
      <ItemDef OID="panel___1" Name="panel___1" DataType="boolean" redcap:Variable="panel" redcap:FieldType="checkbox">
        <Question><TranslatedText>Lab Panel</TranslatedText></Question>
        <CodeListRef CodeListOID="panel.choices"/>
      </ItemDef>
      <ItemDef OID="panel___2" Name="panel___2" DataType="boolean" redcap:Variable="panel" redcap:FieldType="checkbox">
        <Question><TranslatedText>Lab Panel</TranslatedText></Question>
        <CodeListRef CodeListOID="panel.choices"/>
      </ItemDef>
      <CodeList OID="panel.choices" Name="panel" DataType="boolean" redcap:Variable="panel" redcap:CheckboxChoices="1, CBC|2, BMP">
        <CodeListItem CodedValue="1"><Decode><TranslatedText>Checked</TranslatedText></Decode></CodeListItem>
        <CodeListItem CodedValue="0"><Decode><TranslatedText>Unchecked</TranslatedText></Decode></CodeListItem>
      </CodeList>
    </MetaDataVersion>
  </Study>
</ODM>
"""


def _extract_js_engines(html_text: str) -> str:
    markers = [
        ("// REDCAP_CORE_ENGINE_START", "// REDCAP_CORE_ENGINE_END"),
        ("// REDCAP_DICT_DIFF_ENGINE_START", "// REDCAP_DICT_DIFF_ENGINE_END"),
        ("// REDCAP_VALIDATE_ENGINE_START", "// REDCAP_VALIDATE_ENGINE_END"),
        ("// REDCAP_SAMPLE_GEN_START", "// REDCAP_SAMPLE_GEN_END"),
    ]
    chunks = []
    for s_m, e_m in markers:
        s_idx = html_text.find(s_m)
        e_idx = html_text.find(e_m)
        assert s_idx != -1 and e_idx != -1 and e_idx > s_idx, f"Missing JS marker {s_m}"
        chunks.append(html_text[s_idx:e_idx])
    return "\n".join(chunks)


def test_offline_and_ui_presence() -> None:
    html_text = HTML_PATH.read_text(encoding="utf-8")
    bad = re.findall(r"(?:https?://|//cdn\.|@import\s+url)", html_text, flags=re.IGNORECASE)
    assert not bad, f"Unexpected external URLs in redcap_converter.html: {bad}"
    for elem_id in (
        "btn-toggle-xml-gen",
        "xml-sample-gen-panel",
        "xml-gen-file",
        "xml-gen-records",
        "xml-gen-format",
        "xml-gen-max-repeat",
        "xml-gen-seed",
        "xml-gen-stress",
        "xml-gen-dag",
        "btn-xml-gen-load",
        "btn-xml-gen-download",
        "btn-xml-gen-diag",
        "xml-gen-diag-output",
    ):
        assert f'id="{elem_id}"' in html_text, f"Missing UI element id={elem_id}"


def test_python_vs_js_parity(td: Path) -> None:
    xml_long = td / "long.xml"
    xml_rich = td / "rich.xml"
    dict_csv = td / "dict.csv"
    xml_long.write_text(DUMMY_METADATA_XML, encoding="utf-8")
    xml_rich.write_text(RICH_SURVEY_XML, encoding="utf-8")
    dict_csv.write_text(DUMMY_DICT_CSV, encoding="utf-8")

    xml_classic_rep = td / "classic_rep.xml"
    xml_classic_rep.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" xmlns:redcap="https://projectredcap.org" ODMVersion="1.3.1">
  <Study OID="Project.ClassicRep">
    <GlobalVariables>
      <StudyName>Classic Repeating Test</StudyName>
      <redcap:RepeatingInstrumentsAndEvents>
        <redcap:RepeatingInstruments>
          <redcap:RepeatingInstrument redcap:UniqueEventName="event_1_arm_1" redcap:RepeatInstrument="labs" redcap:CustomLabel=""/>
        </redcap:RepeatingInstruments>
      </redcap:RepeatingInstrumentsAndEvents>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="ClassicRep" redcap:RecordIdField="record_id">
      <FormDef OID="Form.demo" Name="Demographics" Repeating="No" redcap:FormName="demo">
        <ItemGroupRef ItemGroupOID="ig.demo" Mandatory="No"/>
      </FormDef>
      <FormDef OID="Form.labs" Name="Labs" Repeating="No" redcap:FormName="labs">
        <ItemGroupRef ItemGroupOID="ig.labs" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="ig.demo" Name="Demo" Repeating="No">
        <ItemRef ItemOID="record_id" Mandatory="No" redcap:Variable="record_id"/>
      </ItemGroupDef>
      <ItemGroupDef OID="ig.labs" Name="Labs" Repeating="No">
        <ItemRef ItemOID="lab_val" Mandatory="No" redcap:Variable="lab_val"/>
      </ItemGroupDef>
      <ItemDef OID="record_id" Name="record_id" DataType="text" redcap:Variable="record_id" redcap:FieldType="text">
        <Question><TranslatedText>Record ID</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="lab_val" Name="lab_val" DataType="text" redcap:Variable="lab_val" redcap:FieldType="text" redcap:TextValidationType="number_1dp_comma_decimal">
        <Question><TranslatedText>Lab Value</TranslatedText></Question>
      </ItemDef>
    </MetaDataVersion>
  </Study>
</ODM>""",
        encoding="utf-8",
    )
    cases = [
        ("long_raw_stress", xml_long, {"num_records": 5, "export_format": "raw", "max_repeat": 3, "include_stress_cases": True, "seed": 42, "include_dag": True}),
        ("long_lbl_stress", xml_long, {"num_records": 5, "export_format": "labeled", "max_repeat": 3, "include_stress_cases": True, "seed": 42, "include_dag": False}),
        ("long_raw_clean", xml_long, {"num_records": 4, "export_format": "raw", "max_repeat": 2, "include_stress_cases": False, "seed": 99, "include_dag": False}),
        ("rich_raw", xml_rich, {"num_records": 4, "export_format": "raw", "max_repeat": 2, "include_stress_cases": True, "seed": 7, "include_dag": False}),
        ("rich_lbl", xml_rich, {"num_records": 4, "export_format": "labeled", "max_repeat": 2, "include_stress_cases": True, "seed": 7, "include_dag": True}),
        ("classic_rep_raw", xml_classic_rep, {"num_records": 4, "export_format": "raw", "max_repeat": 3, "include_stress_cases": True, "seed": 5, "include_dag": False}),
        ("dict_raw", dict_csv, {"num_records": 3, "export_format": "raw", "max_repeat": 2, "include_stress_cases": True, "seed": 13, "include_dag": False}),
    ]

    py_out = {}
    js_jobs = []
    for cid, path, opts in cases:
        schema = parse_dictionary_any(path)
        s = generate_sample_csv(schema, **opts)
        d = run_converter_diagnostics(schema, **opts)
        assert d["summary"]["fail"] == 0, f"{cid}: Python diagnostics failed: {d['checks']}"
        assert s["num_records"] == opts["num_records"]
        assert "info_banner" not in s["csv_text"].splitlines()[0]  # descriptive skipped
        if cid == "rich_raw":
            assert "[SYNTHETIC_ID_" in s["csv_text"]
            assert "@example.test" in s["csv_text"]
            assert "redcap_survey_identifier" in s["csv_text"].splitlines()[0]
            assert "intake_timestamp" in s["csv_text"].splitlines()[0]
            vp = next(c for c in d["checks"] if c["id"] == "validator_preflight")
            assert "critical=0" in vp["detail"], f"Unexpected critical issue on rich_raw: {vp}"
        if cid == "classic_rep_raw":
            vp = next(c for c in d["checks"] if c["id"] == "validator_preflight")
            assert vp["status"] == "pass" and "critical=0, high=0" in vp["detail"], f"False positive on classic repeating XML: {vp}"
        if cid == "long_lbl_stress":
            assert "Complete?" in s["csv_text"].splitlines()[0]
            assert s["has_i10_stress"] is True
        py_out[cid] = (s["csv_text"], d["summary"], [(c["id"], c["status"]) for c in d["checks"]])
        js_jobs.append({"id": cid, "path": str(path), "filename": path.name, "opts": opts})

    js_script = td / "sample_gen_parity.mjs"
    js_script.write_text(
        'import fs from "node:fs";\n'
        + _extract_js_engines(HTML_PATH.read_text(encoding="utf-8"))
        + "\n"
        + """
const jobs = JSON.parse(fs.readFileSync(process.argv[2], "utf-8"));
const out = {};
for (const j of jobs) {
  const txt = fs.readFileSync(j.path, "utf-8");
  const sch = globalThis.RedcapDictDiff.parseDictionaryAnyText(txt, j.filename, j.filename);
  const s = globalThis.RedcapSampleGen.generateSampleCsv(sch, j.opts);
  const d = globalThis.RedcapSampleGen.runConverterDiagnostics(sch, j.opts);
  out[j.id] = {
    csv: s.csv_text,
    summary: d.summary,
    checks: d.checks.map((c) => [c.id, c.status]),
  };
}
process.stdout.write(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    req_p = td / "jobs.json"
    req_p.write_text(json.dumps(js_jobs), encoding="utf-8")
    proc = subprocess.run(
        ["node", str(js_script), str(req_p)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js_out = json.loads(proc.stdout)
    for cid, (py_csv, py_sum, py_checks) in py_out.items():
        jr = js_out[cid]
        assert jr["csv"] == py_csv, f"{cid}: Byte-for-byte CSV mismatch!\nPY:\n{py_csv[:400]}\nJS:\n{jr['csv'][:400]}"
        assert jr["summary"] == py_sum, f"{cid}: diagnostics summary mismatch py={py_sum} js={jr['summary']}"
        assert jr["checks"] == [list(x) for x in py_checks], f"{cid}: diagnostics checks mismatch"


def test_cli_http_and_mcp(td: Path, require_live_socket: bool) -> None:
    xml_p = td / "meta.xml"
    out_csv = td / "cli_out.csv"
    xml_p.write_text(DUMMY_METADATA_XML, encoding="utf-8")

    # 1. CLI
    proc = subprocess.run(
        [sys.executable, str(SAMPLE_GEN_SCRIPT), str(xml_p), "-o", str(out_csv), "--records", "4", "--format", "labeled"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    cli_meta = json.loads(proc.stdout)
    assert out_csv.is_file() and cli_meta["num_records"] == 4 and cli_meta["export_format"] == "labeled"

    proc_diag = subprocess.run(
        [sys.executable, str(SAMPLE_GEN_SCRIPT), str(xml_p), "--records", "5", "--format", "raw", "--diagnostics"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    diag_meta = json.loads(proc_diag.stdout)
    assert diag_meta["summary"]["fail"] == 0

    # 2. Live loopback HTTP POST /api/generate_sample
    if require_live_socket:
        server, live_app, url = create_server(port=0, html_path=HTML_PATH)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                url + "api/generate_sample",
                data=json.dumps({
                    "dictionary_path": str(xml_p),
                    "num_records": 5,
                    "export_format": "labeled",
                    "load_into_converter": True,
                    "run_diagnostics": True,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Redcap-Token": live_app.token},
                method="POST",
            )
            with opener.open(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            assert data["sample"]["num_records"] == 5
            assert data["file_key"] and data["inspect"]["unique_records"] == 5
            assert data["diagnostics"]["summary"]["fail"] == 0
        finally:
            server.shutdown()
            server.server_close()
            live_app.cleanup()
            th.join(timeout=2)

    # 3. Stdio MCP tool generate_sample_from_xml
    mcp_out = td / "mcp_sample.csv"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "generate_sample_from_xml",
                "arguments": {
                    "dictionary_path": str(xml_p),
                    "output_path": str(mcp_out),
                    "num_records": 4,
                    "export_format": "labeled",
                    "run_diagnostics": True,
                },
            },
        },
    ]
    mcp_proc = subprocess.run(
        [sys.executable, str(MCP_SCRIPT)],
        input="\n".join(json.dumps(r) for r in reqs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    lines = [json.loads(ln) for ln in mcp_proc.stdout.splitlines() if ln.strip()]
    tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
    assert "generate_sample_from_xml" in tool_names
    res_body = json.loads(lines[2]["result"]["content"][0]["text"])
    assert not lines[2]["result"]["isError"]
    assert mcp_out.is_file()
    assert res_body["diagnostics"]["summary"]["fail"] == 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-live-socket", action="store_true")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        test_offline_and_ui_presence()
        test_python_vs_js_parity(td)
        test_cli_http_and_mcp(td, args.require_live_socket)
    print("ALL SAMPLE GEN & DIAGNOSTICS TESTS PASSED (offline + Py=JS byte parity + raw/labeled/stress + CLI + HTTP + MCP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
