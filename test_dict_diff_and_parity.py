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
    diff_multisite_dictionaries,
    parse_dictionary_any,
    parse_dictionary_csv,
    parse_dictionary_xml,
    render_diff_csv,
    render_diff_html,
    render_multisite_csv,
    render_multisite_html,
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


def _build_xml_pair(td: Path) -> tuple[Path, Path]:
    xml_a = td / "site_a_odm.xml"
    xml_b = td / "site_b_odm.xml"

    xml_a.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" xmlns:redcap="https://projectredcap.org" ODMVersion="1.3.1" FileType="Snapshot">
  <Study OID="Study.A">
    <GlobalVariables>
      <StudyName>Registry Site A</StudyName>
      <redcap:IsLongitudinal>1</redcap:IsLongitudinal>
      <redcap:HasRepeatingInstrumentsOrEvents>1</redcap:HasRepeatingInstrumentsOrEvents>
      <redcap:RecordAutonumberingEnabled>1</redcap:RecordAutonumberingEnabled>
      <redcap:SecondaryUniqueField>mrn</redcap:SecondaryUniqueField>
      <redcap:CustomRecordLabel>[study_id] - [mrn]</redcap:CustomRecordLabel>
      <redcap:MissingDataCodes>UNK, Unknown | NA, Not Applicable</redcap:MissingDataCodes>
      <redcap:RepeatingInstrumentsAndEvents>
        <redcap:RepeatingEvent redcap:UniqueEventName="followup_arm_1" redcap:CustomLabel="[visit_dt]"/>
        <redcap:RepeatingInstruments>
          <redcap:RepeatingInstrument redcap:UniqueEventName="baseline_arm_1" redcap:RepeatInstrument="medications" redcap:CustomLabel="[med_name]"/>
        </redcap:RepeatingInstruments>
      </redcap:RepeatingInstrumentsAndEvents>
      <redcap:SurveysGroup>
        <redcap:Surveys form_name="demographics" title="Intake Survey A" survey_enabled="1"/>
      </redcap:SurveysGroup>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.A" Name="Site A">
      <StudyEventDef OID="Event.baseline_arm_1" Name="Baseline" redcap:EventName="Baseline" redcap:UniqueEventName="baseline_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1">
        <FormRef FormOID="Form.demographics"/>
        <FormRef FormOID="Form.medications"/>
      </StudyEventDef>
      <StudyEventDef OID="Event.followup_arm_1" Name="Follow-up" redcap:EventName="Follow-up" redcap:UniqueEventName="followup_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1">
        <FormRef FormOID="Form.medications"/>
      </StudyEventDef>
      <FormDef OID="Form.demographics" Name="Demographics" redcap:FormName="demographics">
        <ItemGroupRef ItemGroupOID="IG.demographics" Mandatory="No"/>
      </FormDef>
      <FormDef OID="Form.medications" Name="Medications" redcap:FormName="medications">
        <ItemGroupRef ItemGroupOID="IG.medications" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="IG.demographics" Name="demographics">
        <ItemRef ItemOID="study_id" Mandatory="No"/>
        <ItemRef ItemOID="mrn" Mandatory="No"/>
        <ItemRef ItemOID="sex" Mandatory="No"/>
        <ItemRef ItemOID="symp___1" Mandatory="No"/>
        <ItemRef ItemOID="symp___2" Mandatory="No"/>
        <ItemRef ItemOID="demographics_complete" Mandatory="No"/>
      </ItemGroupDef>
      <ItemGroupDef OID="IG.medications" Name="medications">
        <ItemRef ItemOID="med_name" Mandatory="No"/>
        <ItemRef ItemOID="visit_dt" Mandatory="No"/>
        <ItemRef ItemOID="medications_complete" Mandatory="No"/>
      </ItemGroupDef>
      <ItemDef OID="study_id" Name="study_id" DataType="text" redcap:Variable="study_id" redcap:FormName="demographics" redcap:FieldType="text" redcap:Identifier="y" redcap:RequiredField="y">
        <Question><TranslatedText>Study ID</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="mrn" Name="mrn" DataType="integer" redcap:Variable="mrn" redcap:FormName="demographics" redcap:FieldType="text" redcap:TextValidationType="int">
        <Question><TranslatedText>Medical Record Number</TranslatedText></Question>
        <RangeCheck SoftHard="Soft" Comparator="GE"><CheckValue>1000</CheckValue></RangeCheck>
        <RangeCheck SoftHard="Soft" Comparator="LE"><CheckValue>999999</CheckValue></RangeCheck>
      </ItemDef>
      <ItemDef OID="sex" Name="sex" DataType="text" redcap:Variable="sex" redcap:FormName="demographics" redcap:FieldType="radio">
        <Question><TranslatedText>&lt;b&gt;Biological&lt;/b&gt; Sex</TranslatedText></Question>
        <CodeListRef CodeListOID="sex.choices"/>
      </ItemDef>
      <ItemDef OID="symp___1" Name="symp___1" DataType="boolean" redcap:Variable="symp" redcap:FormName="demographics" redcap:FieldType="checkbox" redcap:CheckboxChoices="1, Fever | 2, Cough">
        <Question><TranslatedText>Symptoms</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="symp___2" Name="symp___2" DataType="boolean" redcap:Variable="symp" redcap:FormName="demographics" redcap:FieldType="checkbox" redcap:CheckboxChoices="1, Fever | 2, Cough">
        <Question><TranslatedText>Symptoms</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="demographics_complete" Name="demographics_complete" DataType="text" redcap:Variable="demographics_complete" redcap:FormName="demographics" redcap:FieldType="radio">
        <Question><TranslatedText>Complete?</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="med_name" Name="med_name" DataType="text" redcap:Variable="med_name" redcap:FormName="medications" redcap:FieldType="text" redcap:FieldAnnotation="@READONLY">
        <Question><TranslatedText>Medication Name</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="visit_dt" Name="visit_dt" DataType="date" redcap:Variable="visit_dt" redcap:FormName="medications" redcap:FieldType="text" redcap:TextValidationType="date_ymd">
        <Question><TranslatedText>Visit Date</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="medications_complete" Name="medications_complete" DataType="text" redcap:Variable="medications_complete" redcap:FormName="medications" redcap:FieldType="radio">
        <Question><TranslatedText>Complete?</TranslatedText></Question>
      </ItemDef>
      <CodeList OID="sex.choices" Name="sex" DataType="text">
        <CodeListItem CodedValue="1"><Decode><TranslatedText>Female</TranslatedText></Decode></CodeListItem>
        <CodeListItem CodedValue="2"><Decode><TranslatedText>Male</TranslatedText></Decode></CodeListItem>
      </CodeList>
    </MetaDataVersion>
  </Study>
</ODM>
""",
        encoding="utf-8",
    )

    xml_b.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" xmlns:redcap="https://projectredcap.org" ODMVersion="1.3.1" FileType="Snapshot">
  <Study OID="Study.B">
    <GlobalVariables>
      <StudyName>Registry Site B</StudyName>
      <redcap:IsLongitudinal>1</redcap:IsLongitudinal>
      <redcap:HasRepeatingInstrumentsOrEvents>1</redcap:HasRepeatingInstrumentsOrEvents>
      <redcap:RecordAutonumberingEnabled>0</redcap:RecordAutonumberingEnabled>
      <redcap:SecondaryUniqueField>study_id</redcap:SecondaryUniqueField>
      <redcap:CustomRecordLabel>[study_id] - [mrn]</redcap:CustomRecordLabel>
      <redcap:MissingDataCodes>UNK, Refused | 99, Missing</redcap:MissingDataCodes>
      <redcap:RepeatingInstrumentsAndEvents>
        <redcap:RepeatingInstruments>
          <redcap:RepeatingInstrument redcap:UniqueEventName="followup_arm_1" redcap:RepeatInstrument="medications" redcap:CustomLabel="[med_name] ([visit_dt])"/>
        </redcap:RepeatingInstruments>
      </redcap:RepeatingInstrumentsAndEvents>
      <redcap:SurveysGroup>
        <redcap:Surveys form_name="demographics" title="Intake Survey A" survey_enabled="0"/>
      </redcap:SurveysGroup>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.B" Name="Site B">
      <StudyEventDef OID="Event.baseline_arm_1" Name="Baseline" redcap:EventName="Baseline" redcap:UniqueEventName="baseline_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1">
        <FormRef FormOID="Form.demographics"/>
      </StudyEventDef>
      <StudyEventDef OID="Event.followup_arm_1" Name="Follow-up" redcap:EventName="Follow-up Visit" redcap:UniqueEventName="followup_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1">
        <FormRef FormOID="Form.medications"/>
      </StudyEventDef>
      <FormDef OID="Form.demographics" Name="Demographics" redcap:FormName="demographics"/>
      <FormDef OID="Form.medications" Name="Medications" redcap:FormName="medications"/>
      <ItemDef OID="study_id" Name="study_id" DataType="text" redcap:Variable="study_id" redcap:FormName="demographics" redcap:FieldType="text" redcap:Identifier="y" redcap:RequiredField="y">
        <Question><TranslatedText>Study ID</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="mrn" Name="mrn" DataType="integer" redcap:Variable="mrn" redcap:FormName="demographics" redcap:FieldType="text" redcap:TextValidationType="integer">
        <Question><TranslatedText>Medical Record Number</TranslatedText></Question>
        <RangeCheck SoftHard="Soft" Comparator="GE"><CheckValue>2000</CheckValue></RangeCheck>
        <RangeCheck SoftHard="Soft" Comparator="LE"><CheckValue>999999</CheckValue></RangeCheck>
      </ItemDef>
      <ItemDef OID="sex" Name="sex" DataType="text" redcap:Variable="sex" redcap:FormName="demographics" redcap:FieldType="dropdown">
        <Question><TranslatedText>&lt;b&gt;Biological&lt;/b&gt; Sex</TranslatedText></Question>
        <CodeListRef CodeListOID="sex.choices"/>
      </ItemDef>
      <ItemDef OID="symp___1" Name="symp___1" DataType="boolean" redcap:Variable="symp" redcap:FormName="demographics" redcap:FieldType="checkbox" redcap:CheckboxChoices="1, Fever">
        <Question><TranslatedText>Symptoms</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="demographics_complete" Name="demographics_complete" DataType="text" redcap:Variable="demographics_complete" redcap:FormName="demographics" redcap:FieldType="radio">
        <Question><TranslatedText>Complete?</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="med_name" Name="med_name" DataType="text" redcap:Variable="med_name" redcap:FormName="medications" redcap:FieldType="text" redcap:BranchingLogic="[symp(2)] = '1' and [deleted_old_var] != ''" redcap:FieldAnnotation="@READONLY @HIDDEN">
        <Question><TranslatedText>Medication Name</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="visit_dt" Name="visit_dt" DataType="date" redcap:Variable="visit_dt" redcap:FormName="medications" redcap:FieldType="text" redcap:TextValidationType="date_dmy">
        <Question><TranslatedText>Visit Date</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="medications_complete" Name="medications_complete" DataType="text" redcap:Variable="medications_complete" redcap:FormName="medications" redcap:FieldType="radio">
        <Question><TranslatedText>Complete?</TranslatedText></Question>
      </ItemDef>
      <CodeList OID="sex.choices" Name="sex" DataType="text">
        <CodeListItem CodedValue="1"><Decode><TranslatedText>Male</TranslatedText></Decode></CodeListItem>
        <CodeListItem CodedValue="2"><Decode><TranslatedText>Female</TranslatedText></Decode></CodeListItem>
      </CodeList>
    </MetaDataVersion>
  </Study>
</ODM>
""",
        encoding="utf-8",
    )
    return xml_a, xml_b


def test_xml_and_cross_format_rules(xml_a: Path, xml_b: Path, td: Path) -> None:
    sa = parse_dictionary_any(xml_a, label="Site A XML")
    assert sa["schema_format"] == "redcap_odm_xml_v1"
    assert sa["field_count"] == 6, f"Expected 6 deduplicated fields (skipping _complete & symp___2 dup), got {sa['field_count']}"
    assert all(not f["variable_field_name"].endswith("_complete") for f in sa["fields"])

    res = diff_dictionary_files(xml_a, xml_b, label_a="Site A XML", label_b="Site B XML")
    assert res["meta"]["comparison_mode"] == "xml_vs_xml"
    pchanges = res["project_changes"]
    pc_types = {p["change_type"] for p in pchanges}
    assert "missing_code_recoded" in pc_types
    assert "missing_code_removed" in pc_types
    assert "missing_code_added" in pc_types
    assert "event_form_removed" in pc_types
    assert "repeating_config_removed" in pc_types
    assert "repeating_config_added" in pc_types
    assert "survey_status_changed" in pc_types
    assert any(c["variable_name"] == "mrn" and c["change_type"] == "validation_bounds_tightened" for c in res["changes"])
    assert any(c["variable_name"] == "visit_dt" and c["change_type"] == "validation_format_mismatch" for c in res["changes"])
    assert any(b["target_reference"] == "[symp(2)]" for b in res["broken_references"])
    assert res["summary"]["project_changes_count"] == len(pchanges)

    # Cross-format CSV vs XML: matching fields against identical CSV yields zero false _complete noise
    matching_csv = td / "site_a_csv.csv"
    rows = []
    for f in sa["fields"]:
        rows.append([f.get(col, "") for col in ("variable_field_name", "form_name", "section_header", "field_type", "field_label", "choices_calculations_or_slider_labels", "field_note", "text_validation_type_or_show_slider_number", "text_validation_min", "text_validation_max", "identifier", "branching_logic", "required_field", "custom_alignment", "question_number", "matrix_group_name", "matrix_ranking", "field_annotation")])
    _write_csv(matching_csv, UI_HEADERS, rows, encoding="utf-8")
    cross_same = diff_dictionary_files(matching_csv, xml_a, label_a="CSV A", label_b="XML A")
    assert cross_same["meta"]["comparison_mode"] == "csv_vs_xml"
    assert cross_same["summary"]["total_changes"] == 0, cross_same["changes"]

    # DOCTYPE / ENTITY security guard in Python
    xxe_payload = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY bar "baz">]><ODM><Study><MetaDataVersion/></Study></ODM>'
    try:
        parse_dictionary_xml(xxe_payload, label="xxe.xml", is_text=True)
        raise AssertionError("Expected ValueError for DOCTYPE XML")
    except ValueError as exc:
        assert "DOCTYPE" in str(exc) or "ENTITY" in str(exc)

    # Offline safety on XML HTML report
    html_rep = render_diff_html(res)
    bad_refs = re.findall(r"""(?:https?://|//cdn\.|@import\s+url)""", html_rep, flags=re.IGNORECASE)
    assert not bad_refs, f"External URLs found in XML HTML report: {bad_refs}"


def test_python_vs_js_parity(dict_a: Path, dict_b: Path, cp_a: Path, cp_b: Path, xml_a: Path, xml_b: Path, td: Path) -> None:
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
        {
            "name": "odm_xml_vs_xml",
            "path_a": str(xml_a),
            "path_b": str(xml_b),
            "label_a": "Site A XML",
            "label_b": "Site B XML",
            "filename_a": xml_a.name,
            "filename_b": xml_b.name,
            "ignore_whitespace_html": False,
            "ignore_same_form_reorder": False,
        },
        {
            "name": "cross_csv_vs_xml",
            "path_a": str(td / "site_a_csv.csv"),
            "path_b": str(xml_b),
            "label_a": "CSV A",
            "label_b": "XML B",
            "filename_a": "site_a_csv.csv",
            "filename_b": xml_b.name,
            "ignore_whitespace_html": False,
            "ignore_same_form_reorder": False,
        },
    ]

    # Use parseDictionaryAnyText in JS harness
    harness_path = td / "dict_diff_parity_v2.mjs"
    scenarios_path = td / "dict_diff_scenarios_v2.json"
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
  const schemaA = globalThis.RedcapDictDiff.parseDictionaryAnyText(textA, sc.label_a, sc.filename_a);
  const schemaB = globalThis.RedcapDictDiff.parseDictionaryAnyText(textB, sc.label_b, sc.filename_b);
  const diff = globalThis.RedcapDictDiff.diffDictionaries(schemaA, schemaB, {
    ignore_whitespace_html: Boolean(sc.ignore_whitespace_html),
    ignore_same_form_reorder: Boolean(sc.ignore_same_form_reorder),
  });
  const csvText = globalThis.RedcapDictDiff.renderDiffCsv(diff);
  const htmlText = globalThis.RedcapDictDiff.renderDiffHtml(diff, "2026-12-15 15:00");
  results.push({ schemaA, schemaB, diff, csvText, htmlText });
}
let doctypeBlocked = false;
try {
  globalThis.RedcapDictDiff.parseDictionaryXmlText('<!DOCTYPE foo><ODM><Study><MetaDataVersion/></Study></ODM>', 'bad.xml', 'bad.xml');
} catch (_e) {
  doctypeBlocked = true;
}
process.stdout.write(JSON.stringify({ results, doctypeBlocked }));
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
    parsed_out = json.loads(proc.stdout)
    assert parsed_out["doctypeBlocked"] is True, "JS XML parser failed to reject DOCTYPE"

    for sc, js_res in zip(scenarios, parsed_out["results"]):
        py_diff = diff_dictionary_files(
            sc["path_a"],
            sc["path_b"],
            label_a=sc["label_a"],
            label_b=sc["label_b"],
            ignore_whitespace_html=sc["ignore_whitespace_html"],
            ignore_same_form_reorder=sc["ignore_same_form_reorder"],
        )
        js_diff = js_res["diff"]
        for key in ("meta", "summary", "form_summary", "project_changes", "probable_renames", "broken_references", "changes", "warnings"):
            assert py_diff[key] == js_diff[key], f"[{sc['name']}] Python vs JS mismatch on '{key}':\nPY={py_diff[key]}\nJS={js_diff[key]}"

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


def test_http_xml_upload(xml_a: Path, xml_b: Path) -> None:
    app = RedcapGuiApp(HTML_PATH)
    try:
        st, _h, body = app.handle_post(
            "/api/dict/upload",
            {"X-Redcap-Token": app.token, "X-Filename": xml_a.name},
            xml_a.read_bytes(),
        )
        assert st == 200
        up_a = json.loads(body)
        assert up_a["schema_format"] == "redcap_odm_xml_v1"
        assert up_a["event_count"] == 2
        assert up_a["field_count"] == 6

        st, _h, body = app.handle_post(
            "/api/dict/upload",
            {"X-Redcap-Token": app.token, "X-Filename": xml_b.name},
            xml_b.read_bytes(),
        )
        assert st == 200
        up_b = json.loads(body)

        st, _h, body = app.handle_post(
            "/api/dict/diff",
            {"X-Redcap-Token": app.token},
            json.dumps({"file_key_a": up_a["file_key"], "file_key_b": up_b["file_key"]}).encode("utf-8"),
        )
        assert st == 200
        res = json.loads(body)
        assert res["meta"]["comparison_mode"] == "xml_vs_xml"
        assert res["summary"]["project_changes_count"] > 0
    finally:
        app.cleanup()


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
    mcp_xml_html = td / "mcp_xml_report.html"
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
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "diff_redcap_dictionaries",
                "arguments": {
                    "dict_a_path": str(td / "site_a_odm.xml"),
                    "dict_b_path": str(td / "site_b_odm.xml"),
                    "label_a": "MCP XML A",
                    "label_b": "MCP XML B",
                    "html_output_path": str(mcp_xml_html),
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
    assert len(resps) == 3
    assert resps[1]["result"]["isError"] is False
    mcp_payload = json.loads(resps[1]["result"]["content"][0]["text"])
    assert mcp_payload["meta"]["label_a"] == "MCP DB A"
    assert mcp_payload["summary"]["probable_rename_count"] >= 1
    assert mcp_html.is_file() and mcp_csv.is_file()
    mcp_xml_payload = json.loads(resps[2]["result"]["content"][0]["text"])
    assert mcp_xml_payload["meta"]["comparison_mode"] == "xml_vs_xml"
    assert mcp_xml_payload["summary"]["project_changes_count"] > 0
    assert mcp_xml_html.is_file()


def test_milestone4_deeper_xml_and_multisite(td: Path) -> None:
    xml_m1 = td / "m4_a.xml"
    xml_m2 = td / "m4_b.xml"
    xml_m1.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="urn:cdisc:odm:v1.3" xmlns:redcap="urn:redcap:odm:metadata" ODMVersion="1.3.1">
  <Study OID="Study.M1">
    <GlobalVariables>
      <StudyName>M4 A</StudyName>
      <redcap:AlertsGroup>
        <redcap:Alerts alert_title="SAE Alert" alert_condition="[sae]='1'" email_subject="SAE!" alert_enabled="1"/>
      </redcap:AlertsGroup>
      <redcap:DataQualityRulesGroup>
        <redcap:DataQualityRules rule_name="Age Check" rule_logic="[age] &gt; 120" real_time_execution="1"/>
      </redcap:DataQualityRulesGroup>
      <redcap:ReportsGroup>
        <redcap:Reports title="Enrolled List" limiter_logic="[enrolled]='1'"/>
      </redcap:ReportsGroup>
      <redcap:MultiLanguageManagement>
        <redcap:Languages name="English"/>
        <redcap:Languages name="Spanish"/>
      </redcap:MultiLanguageManagement>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.M1" Name="M1">
      <FormDef OID="Form.core" Name="Core" redcap:FormName="core"/>
      <CodeList OID="CL.q1"><CodeListItem CodedValue="1"><Decode><TranslatedText>Yes</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="0"><Decode><TranslatedText>No</TranslatedText></Decode></CodeListItem></CodeList>
      <ItemDef OID="study_id" Name="study_id" redcap:Variable="study_id" redcap:FormName="core" redcap:FieldType="text"><Question><TranslatedText>ID</TranslatedText></Question></ItemDef>
      <ItemDef OID="m_q1" Name="m_q1" redcap:Variable="m_q1" redcap:FormName="core" redcap:FieldType="radio" redcap:MatrixGroupName="mg_pain"><Question><TranslatedText>Q1</TranslatedText></Question><CodeListRef CodeListOID="CL.q1"/></ItemDef>
      <ItemDef OID="m_q2" Name="m_q2" redcap:Variable="m_q2" redcap:FormName="core" redcap:FieldType="radio" redcap:MatrixGroupName="mg_pain"><Question><TranslatedText>Q2</TranslatedText></Question><CodeListRef CodeListOID="CL.q1"/></ItemDef>
    </MetaDataVersion>
  </Study>
</ODM>
""",
        encoding="utf-8",
    )
    xml_m2.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="urn:cdisc:odm:v1.3" xmlns:redcap="urn:redcap:odm:metadata" ODMVersion="1.3.1">
  <Study OID="Study.M2">
    <GlobalVariables>
      <StudyName>M4 B</StudyName>
      <redcap:AlertsGroup>
        <redcap:Alerts alert_title="SAE Alert" alert_condition="[sae]='1' and [serious]='1'" email_subject="Urgent SAE" alert_enabled="1"/>
        <redcap:Alerts alert_title="Followup Due" alert_condition="[day] &gt;= 30" email_subject="Followup" alert_enabled="1"/>
      </redcap:AlertsGroup>
      <redcap:DataQualityRulesGroup>
        <redcap:DataQualityRules rule_name="Age Check" rule_logic="[age] &gt; 100" real_time_execution="0"/>
      </redcap:DataQualityRulesGroup>
      <redcap:ReportsGroup>
        <redcap:Reports title="Enrolled List" limiter_logic="[enrolled]='1' and [consented]='1'"/>
      </redcap:ReportsGroup>
      <redcap:MultiLanguageManagement>
        <redcap:Languages name="English"/>
        <redcap:Languages name="Mandarin"/>
      </redcap:MultiLanguageManagement>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.M2" Name="M2">
      <FormDef OID="Form.core" Name="Core" redcap:FormName="core"/>
      <CodeList OID="CL.q1"><CodeListItem CodedValue="1"><Decode><TranslatedText>Yes</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="0"><Decode><TranslatedText>No</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="CL.q2b"><CodeListItem CodedValue="1"><Decode><TranslatedText>Yes</TranslatedText></Decode></CodeListItem></CodeList>
      <ItemDef OID="study_id" Name="study_id" redcap:Variable="study_id" redcap:FormName="core" redcap:FieldType="text"><Question><TranslatedText>ID</TranslatedText></Question></ItemDef>
      <ItemDef OID="m_q1" Name="m_q1" redcap:Variable="m_q1" redcap:FormName="core" redcap:FieldType="radio" redcap:MatrixGroupName="mg_pain"><Question><TranslatedText>Q1</TranslatedText></Question><CodeListRef CodeListOID="CL.q1"/></ItemDef>
      <ItemDef OID="m_q2" Name="m_q2" redcap:Variable="m_q2" redcap:FormName="core" redcap:FieldType="radio" redcap:MatrixGroupName="mg_pain"><Question><TranslatedText>Q2</TranslatedText></Question><CodeListRef CodeListOID="CL.q2b"/></ItemDef>
    </MetaDataVersion>
  </Study>
</ODM>
""",
        encoding="utf-8",
    )

    sa = parse_dictionary_xml(xml_m1, label="M4 A")
    sb = parse_dictionary_xml(xml_m2, label="M4 B")
    d = diff_dictionaries(sa, sb)
    ctypes = {c["change_type"] for c in d["changes"]}
    assert {
        "alert_changed",
        "alert_added",
        "dq_rule_changed",
        "report_changed",
        "mlm_language_removed",
        "mlm_language_added",
        "matrix_inconsistency",
    }.issubset(ctypes), f"Missing Milestone 4 diff change types: {ctypes}"

    # Multi-Site Matrix (1 Master vs 2 Sites)
    master_p = td / "ms_master.csv"
    site1_p = td / "ms_site1.csv"
    site2_p = td / "ms_site2.csv"
    _write_csv(
        master_p,
        UI_HEADERS,
        [
            ["study_id", "demo", "", "text", "ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
            ["age", "demo", "", "text", "Age", "", "", "integer", "0", "120", "", "", "", "", "", "", "", ""],
            ["bp", "vitals", "", "text", "BP", "", "", "integer", "50", "250", "", "", "", "", "", "", "", ""],
        ],
    )
    _write_csv(
        site1_p,
        UI_HEADERS,
        [
            ["study_id", "demo", "", "text", "ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
            ["age", "demo", "", "text", "Age", "", "", "integer", "0", "120", "", "", "", "", "", "", "", ""],
            ["bp", "vitals", "", "text", "BP", "", "", "integer", "50", "250", "", "", "", "", "", "", "", ""],
        ],
    )
    _write_csv(
        site2_p,
        UI_HEADERS,
        [
            ["study_id", "demo", "", "text", "ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
            ["age", "demo", "", "text", "Age", "", "", "number", "0", "120", "", "", "", "", "", "", "", ""],
            ["extra_var", "vitals", "", "text", "Extra", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        ],
    )

    mx_py = diff_multisite_dictionaries(
        parse_dictionary_any(master_p, label="Master"),
        [parse_dictionary_any(site1_p, label="Site 1"), parse_dictionary_any(site2_p, label="Site 2")],
    )
    assert mx_py["site_summaries"][0]["concordance_pct"] == 100.0
    assert mx_py["site_summaries"][1]["concordance_pct"] < 100.0
    ms_csv_py = render_multisite_csv(mx_py)
    ms_html_py = render_multisite_html(mx_py, generated_at="2026-12-15 16:00")
    assert not re.findall(r"(?:https?://|//cdn\.|@import\s+url)", ms_html_py, flags=re.IGNORECASE)

    # Python vs JS parity for Milestone 4 XML diff & Multi-Site Matrix
    engines_js = _extract_js_engines(HTML_PATH.read_text(encoding="utf-8"))
    m4_js = td / "m4_parity.mjs"
    m4_js.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const args = process.argv.slice(2);
const xml1 = fs.readFileSync(args[0], "utf8");
const xml2 = fs.readFileSync(args[1], "utf8");
const s1 = globalThis.RedcapDictDiff.parseDictionaryXmlText(xml1, "M4 A", "m4_a.xml");
const s2 = globalThis.RedcapDictDiff.parseDictionaryXmlText(xml2, "M4 B", "m4_b.xml");
const diff = globalThis.RedcapDictDiff.diffDictionaries(s1, s2);
const m = globalThis.RedcapDictDiff.parseDictionaryAnyText(fs.readFileSync(args[2], "utf8"), "Master", "ms_master.csv");
const k1 = globalThis.RedcapDictDiff.parseDictionaryAnyText(fs.readFileSync(args[3], "utf8"), "Site 1", "ms_site1.csv");
const k2 = globalThis.RedcapDictDiff.parseDictionaryAnyText(fs.readFileSync(args[4], "utf8"), "Site 2", "ms_site2.csv");
const mx = globalThis.RedcapDictDiff.diffMultisiteDictionaries(m, [k1, k2]);
const mxCsv = globalThis.RedcapDictDiff.renderMultisiteCsv(mx);
const mxHtml = globalThis.RedcapDictDiff.renderMultisiteHtml(mx, "2026-12-15 16:00");
process.stdout.write(JSON.stringify({ diff, mx, mxCsv, mxHtml }));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(m4_js), str(xml_m1), str(xml_m2), str(master_p), str(site1_p), str(site2_p)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js_out = json.loads(proc.stdout)
    assert js_out["diff"]["summary"] == d["summary"]
    assert js_out["diff"]["changes"] == d["changes"]
    assert js_out["mx"]["site_summaries"] == mx_py["site_summaries"]
    assert js_out["mx"]["variable_matrix"] == mx_py["variable_matrix"]
    assert js_out["mxCsv"] == ms_csv_py
    assert not re.findall(r"(?:https?://|//cdn\.|@import\s+url)", js_out["mxHtml"], flags=re.IGNORECASE)

    # HTTP Multi-Site endpoints
    app = RedcapGuiApp(HTML_PATH)
    try:
        st, _h, body = app.handle_post(
            "/api/dict/multisite",
            {"X-Redcap-Token": app.token},
            json.dumps({
                "master_path": str(master_p),
                "master_label": "Master",
                "sites": [
                    {"input_path": str(site1_p), "label": "Site 1"},
                    {"input_path": str(site2_p), "label": "Site 2"},
                ],
            }).encode("utf-8"),
        )
        assert st == 200
        assert json.loads(body)["variable_matrix"] == mx_py["variable_matrix"]

        for fmt in ("html", "csv", "xlsx"):
            st_r, _hr, br = app.handle_post(
                "/api/dict/multisite/report",
                {"X-Redcap-Token": app.token},
                json.dumps({
                    "master_path": str(master_p),
                    "sites": [{"input_path": str(site1_p), "label": "Site 1"}],
                    "format": fmt,
                }).encode("utf-8"),
            )
            assert st_r == 200
            dl_id = json.loads(br)["download_id"]
            gst, _gh, graw = app.handle_get(f"/api/download/{dl_id}?token={app.token}")
            assert gst == 200 and len(graw) > 50
    finally:
        app.cleanup()

    # MCP diff_multisite_dictionaries
    mx_html_out = td / "mcp_mx.html"
    mx_xlsx_out = td / "mcp_mx.xlsx"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "diff_multisite_dictionaries",
                "arguments": {
                    "master_path": str(master_p),
                    "master_label": "Master",
                    "sites": [
                        {"path": str(site1_p), "label": "Site 1"},
                        {"path": str(site2_p), "label": "Site 2"},
                    ],
                    "html_output_path": str(mx_html_out),
                    "xlsx_output_path": str(mx_xlsx_out),
                },
            },
        },
    ]
    mproc = subprocess.run(
        [sys.executable, "-u", str(MCP_SCRIPT)],
        input="\n".join(json.dumps(r) for r in reqs) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    mresps = [json.loads(ln) for ln in mproc.stdout.strip().splitlines()]
    assert mresps[1]["result"]["isError"] is False
    mpay = json.loads(mresps[1]["result"]["content"][0]["text"])
    assert mpay["meta"]["site_count"] == 2
    assert mx_html_out.is_file() and mx_xlsx_out.is_file()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-live-socket", action="store_true")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        dict_a, dict_b, cp_a, cp_b = _build_rich_pair(td)
        xml_a, xml_b = _build_xml_pair(td)
        test_semantic_rules(dict_a, dict_b, cp_a, cp_b)
        test_xml_and_cross_format_rules(xml_a, xml_b, td)
        test_python_vs_js_parity(dict_a, dict_b, cp_a, cp_b, xml_a, xml_b, td)
        test_http_endpoints(dict_a, dict_b, require_live_socket=args.require_live_socket)
        test_http_xml_upload(xml_a, xml_b)
        test_cli_and_mcp(dict_a, dict_b, td)
        test_milestone4_deeper_xml_and_multisite(td)

    print("ALL DICT DIFF & PARITY TESTS PASSED (CSV + CDISC ODM XML + offline HTML/CSV + Python-vs-JS parity + HTTP + CLI + MCP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
