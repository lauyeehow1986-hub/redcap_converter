#!/usr/bin/env python3
"""Verification tests for canonical REDCap column ordering, blank-column & multi-event anchoring,
XML CodeList/checkbox reuse, preview_limit header invariance, checkbox unpivot round-trip,
custom event/instrument drag-and-drop order persistence in .json profiles, Python-vs-JS parity,
CLI flags, HTTP API, and MCP tools.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = _HERE if (_HERE / "redcap_flatten.py").exists() else (_HERE.parent / "scripts")
ASSETS_DIR = _HERE if (_HERE / "redcap_converter.html").exists() else (_HERE.parent / "assets")
HTML_PATH = ASSETS_DIR / "redcap_converter.html"
FLATTEN_SCRIPT = SCRIPTS_DIR / "redcap_flatten.py"
MCP_SCRIPT = SCRIPTS_DIR / "redcap_mcp_server.py"

sys.path.insert(0, str(SCRIPTS_DIR))
from redcap_dict_diff import parse_dictionary_any  # noqa: E402
from redcap_flatten import convert_redcap, inspect_redcap, unpivot_singleline  # noqa: E402
from redcap_gui_server import RedcapGuiApp, create_server  # noqa: E402
from redcap_xlsx import build_converter_xlsx  # noqa: E402

DUMMY_DATA_CSV = """record_id,redcap_event_name,redcap_repeat_instrument,redcap_repeat_instance,age,sex,demo_blank_note,demographics_complete,clin_dx,clin_blank_field,symptoms___1,symptoms___2,symptoms___3,clin_notes,clinical_details_complete,vital_hr,vital_bp_sys,vital_blank_spo2,vitals_complete,gene_panel,gene_variant,gene_blank_vaf,genetic_complete
REC-001,baseline_arm_1,,,58,1,,2,,,,,,,,,,,,,,,
REC-001,baseline_arm_1,clinical_details,1,,,,,1,,1,0,0,Initial consult,2,,,,,,,,
REC-001,baseline_arm_1,clinical_details,2,,,,,1,,0,1,0,Symptom check,2,,,,,,,,
REC-001,baseline_arm_1,vitals,1,,,,,,,,,,,,74,128,,2,,,,
REC-001,baseline_arm_1,vitals,2,,,,,,,,,,,,68,122,,2,,,,
REC-001,baseline_arm_1,genetic,1,,,,,,,,,,,,,,,,1,MYBPC3 c.1504C>T,,2
REC-001,followup_arm_1,vitals,1,,,,,,,,,,,,66,120,,2,,,,
REC-002,baseline_arm_1,,,64,2,,2,,,,,,,,,,,,,,,
REC-002,baseline_arm_1,clinical_details,1,,,,,2,,0,1,1,Mild dyspnea,2,,,,,,,,
REC-002,baseline_arm_1,vitals,1,,,,,,,,,,,,82,136,,2,,,,
REC-003,baseline_arm_1,,,49,1,,2,,,,,,,,,,,,,,,
REC-003,baseline_arm_1,vitals,1,,,,,,,,,,,,62,118,,2,,,,
REC-003,baseline_arm_1,vitals,2,,,,,,,,,,,,64,116,,2,,,,
REC-003,baseline_arm_1,vitals,10,,,,,,,,,,,,60,114,,2,,,,
REC-003,followup_arm_1,clinical_details,1,,,,,3,,0,0,1,Stable rhythm,2,,,,,,,,
"""

DUMMY_DICT_CSV = """"Variable / Field Name","Form Name","Section Header","Field Type","Field Label","Choices, Calculations, OR Slider Labels","Field Note","Text Validation Type OR Show Slider Number","Text Validation Min","Text Validation Max","Identifier?","Branching Logic (Show field only if...)","Required Field?","Custom Alignment","Question Number (surveys only)","Matrix Group Name","Matrix Ranking?","Field Annotation"
"record_id","demographics","","text","Record ID","","","","","","","" ,"","","","","",""
"age","demographics","","text","Age (years)","","","int","","","","","","","","","",""
"sex","demographics","","radio","Sex","1, Male | 2, Female","","","","","","","","","","","",""
"demo_blank_note","demographics","","text","Demographics Blank Note","","Intentionally blank across all rows","","","","","","","","","","",""
"clin_dx","clinical_details","","select","Primary Diagnosis","1, CAD | 2, HF | 3, Arrhythmia","","","","","","","","","","","",""
"clin_blank_field","clinical_details","","text","Clinical Details Blank Field","","Intentionally blank across all rows","","","","","","","","","","",""
"symptoms","clinical_details","","checkbox","Symptoms","1, Chest pain | 2, Dyspnea | 3, Palpitations","","","","","","","","","","","",""
"clin_notes","clinical_details","","notes","Clinical Notes","","","","","","","","","","","","",""
"vital_hr","vitals","","text","Heart Rate (bpm)","","","int","","","","","","","","","",""
"vital_bp_sys","vitals","","text","Systolic BP (mmHg)","","","int","","","","","","","","","",""
"vital_blank_spo2","vitals","","text","SpO2 (%) - Blank","","Intentionally blank across all rows","int","","","","","","","","","",""
"gene_panel","genetic","","select","Genetic Panel","1, Cardiomyopathy | 2, Arrhythmia | 3, FH","","","","","","","","","","","",""
"gene_variant","genetic","","text","Variant Detected","","","","","","","","","","","","",""
"gene_blank_vaf","genetic","","text","Variant Allele Fraction - Blank","","Intentionally blank across all rows","number","","","","","","","","","",""
"""

DUMMY_METADATA_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     xmlns:ds="http://www.w3.org/2000/09/xmldsig#"
     xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
     xmlns:redcap="https://projectredcap.org"
     xsi:schemaLocation="http://www.cdisc.org/ns/odm/v1.3 schema/odm/ODM1-3-1.xsd"
     ODMVersion="1.3.1"
     FileOID="000-00-0000"
     FileType="Snapshot"
     Description="Dummy REDCap Order Test Project"
     AsOfDateTime="2026-12-29T17:45:00"
     CreationDateTime="2026-12-29T17:45:00"
     SourceSystem="REDCap"
     SourceSystemVersion="14.5.0">
  <Study OID="Project.DummyOrderTest">
    <GlobalVariables>
      <StudyName>Dummy REDCap Order Test Project</StudyName>
      <StudyDescription>Minimal synthetic longitudinal project with repeating instruments (clinical_details, vitals, genetic) and blank columns to verify canonical column ordering.</StudyDescription>
      <ProtocolName>Dummy REDCap Order Test Project</ProtocolName>
      <redcap:RecordAutonumberingEnabled>1</redcap:RecordAutonumberingEnabled>
      <redcap:RepeatingInstrumentsAndEvents>
        <redcap:RepeatingInstruments>
          <redcap:RepeatingInstrument redcap:UniqueEventName="baseline_arm_1" redcap:RepeatInstrument="clinical_details" redcap:CustomLabel=""/>
          <redcap:RepeatingInstrument redcap:UniqueEventName="baseline_arm_1" redcap:RepeatInstrument="vitals" redcap:CustomLabel=""/>
          <redcap:RepeatingInstrument redcap:UniqueEventName="baseline_arm_1" redcap:RepeatInstrument="genetic" redcap:CustomLabel=""/>
          <redcap:RepeatingInstrument redcap:UniqueEventName="followup_arm_1" redcap:RepeatInstrument="clinical_details" redcap:CustomLabel=""/>
          <redcap:RepeatingInstrument redcap:UniqueEventName="followup_arm_1" redcap:RepeatInstrument="vitals" redcap:CustomLabel=""/>
        </redcap:RepeatingInstruments>
      </redcap:RepeatingInstrumentsAndEvents>
    </GlobalVariables>
    <MetaDataVersion OID="Metadata.DummyOrderTest" Name="Dummy REDCap Order Test Project" redcap:RecordIdField="record_id">
      <Protocol>
        <StudyEventRef StudyEventOID="Event.baseline_arm_1" OrderNumber="1" Mandatory="No"/>
        <StudyEventRef StudyEventOID="Event.followup_arm_1" OrderNumber="2" Mandatory="No"/>
      </Protocol>
      <StudyEventDef OID="Event.baseline_arm_1" Name="Baseline" Repeating="No" Type="Common" redcap:EventName="Baseline" redcap:UniqueEventName="baseline_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1" redcap:DayOffset="0" redcap:OffsetMin="0" redcap:OffsetMax="0">
        <FormRef FormOID="Form.demographics" OrderNumber="1" Mandatory="No" redcap:FormName="demographics"/>
        <FormRef FormOID="Form.clinical_details" OrderNumber="2" Mandatory="No" redcap:FormName="clinical_details"/>
        <FormRef FormOID="Form.vitals" OrderNumber="3" Mandatory="No" redcap:FormName="vitals"/>
        <FormRef FormOID="Form.genetic" OrderNumber="4" Mandatory="No" redcap:FormName="genetic"/>
      </StudyEventDef>
      <StudyEventDef OID="Event.followup_arm_1" Name="Follow-up" Repeating="No" Type="Common" redcap:EventName="Follow-up" redcap:UniqueEventName="followup_arm_1" redcap:ArmNum="1" redcap:ArmName="Arm 1" redcap:DayOffset="30" redcap:OffsetMin="0" redcap:OffsetMax="0">
        <FormRef FormOID="Form.clinical_details" OrderNumber="1" Mandatory="No" redcap:FormName="clinical_details"/>
        <FormRef FormOID="Form.vitals" OrderNumber="2" Mandatory="No" redcap:FormName="vitals"/>
      </StudyEventDef>
      <FormDef OID="Form.demographics" Name="Demographics" Repeating="No" redcap:FormName="demographics">
        <ItemGroupRef ItemGroupOID="demographics.record_id" Mandatory="No"/>
        <ItemGroupRef ItemGroupOID="demographics.demographics_complete" Mandatory="No"/>
      </FormDef>
      <FormDef OID="Form.clinical_details" Name="Clinical Details" Repeating="No" redcap:FormName="clinical_details">
        <ItemGroupRef ItemGroupOID="clinical_details.clin_dx" Mandatory="No"/>
        <ItemGroupRef ItemGroupOID="clinical_details.clinical_details_complete" Mandatory="No"/>
      </FormDef>
      <FormDef OID="Form.vitals" Name="Vitals" Repeating="No" redcap:FormName="vitals">
        <ItemGroupRef ItemGroupOID="vitals.vital_hr" Mandatory="No"/>
        <ItemGroupRef ItemGroupOID="vitals.vitals_complete" Mandatory="No"/>
      </FormDef>
      <FormDef OID="Form.genetic" Name="Genetic" Repeating="No" redcap:FormName="genetic">
        <ItemGroupRef ItemGroupOID="genetic.gene_panel" Mandatory="No"/>
        <ItemGroupRef ItemGroupOID="genetic.genetic_complete" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="demographics.record_id" Name="Demographics" Repeating="No">
        <ItemRef ItemOID="record_id" Mandatory="No" redcap:Variable="record_id"/>
        <ItemRef ItemOID="age" Mandatory="No" redcap:Variable="age"/>
        <ItemRef ItemOID="sex" Mandatory="No" redcap:Variable="sex"/>
        <ItemRef ItemOID="demo_blank_note" Mandatory="No" redcap:Variable="demo_blank_note"/>
      </ItemGroupDef>
      <ItemGroupDef OID="demographics.demographics_complete" Name="Form Status" Repeating="No">
        <ItemRef ItemOID="demographics_complete" Mandatory="No" redcap:Variable="demographics_complete"/>
      </ItemGroupDef>
      <ItemGroupDef OID="clinical_details.clin_dx" Name="Clinical Details" Repeating="No">
        <ItemRef ItemOID="clin_dx" Mandatory="No" redcap:Variable="clin_dx"/>
        <ItemRef ItemOID="clin_blank_field" Mandatory="No" redcap:Variable="clin_blank_field"/>
        <ItemRef ItemOID="symptoms___1" Mandatory="No" redcap:Variable="symptoms"/>
        <ItemRef ItemOID="symptoms___2" Mandatory="No" redcap:Variable="symptoms"/>
        <ItemRef ItemOID="symptoms___3" Mandatory="No" redcap:Variable="symptoms"/>
        <ItemRef ItemOID="clin_notes" Mandatory="No" redcap:Variable="clin_notes"/>
      </ItemGroupDef>
      <ItemGroupDef OID="clinical_details.clinical_details_complete" Name="Form Status" Repeating="No">
        <ItemRef ItemOID="clinical_details_complete" Mandatory="No" redcap:Variable="clinical_details_complete"/>
      </ItemGroupDef>
      <ItemGroupDef OID="vitals.vital_hr" Name="Vitals" Repeating="No">
        <ItemRef ItemOID="vital_hr" Mandatory="No" redcap:Variable="vital_hr"/>
        <ItemRef ItemOID="vital_bp_sys" Mandatory="No" redcap:Variable="vital_bp_sys"/>
        <ItemRef ItemOID="vital_blank_spo2" Mandatory="No" redcap:Variable="vital_blank_spo2"/>
      </ItemGroupDef>
      <ItemGroupDef OID="vitals.vitals_complete" Name="Form Status" Repeating="No">
        <ItemRef ItemOID="vitals_complete" Mandatory="No" redcap:Variable="vitals_complete"/>
      </ItemGroupDef>
      <ItemGroupDef OID="genetic.gene_panel" Name="Genetic" Repeating="No">
        <ItemRef ItemOID="gene_panel" Mandatory="No" redcap:Variable="gene_panel"/>
        <ItemRef ItemOID="gene_variant" Mandatory="No" redcap:Variable="gene_variant"/>
        <ItemRef ItemOID="gene_blank_vaf" Mandatory="No" redcap:Variable="gene_blank_vaf"/>
      </ItemGroupDef>
      <ItemGroupDef OID="genetic.genetic_complete" Name="Form Status" Repeating="No">
        <ItemRef ItemOID="genetic_complete" Mandatory="No" redcap:Variable="genetic_complete"/>
      </ItemGroupDef>
      <ItemDef OID="record_id" Name="record_id" DataType="text" Length="999" redcap:Variable="record_id" redcap:FieldType="text"><Question><TranslatedText>Record ID</TranslatedText></Question></ItemDef>
      <ItemDef OID="age" Name="age" DataType="integer" Length="3" redcap:Variable="age" redcap:FieldType="text" redcap:TextValidationType="int"><Question><TranslatedText>Age (years)</TranslatedText></Question></ItemDef>
      <ItemDef OID="sex" Name="sex" DataType="text" Length="1" redcap:Variable="sex" redcap:FieldType="radio"><Question><TranslatedText>Sex</TranslatedText></Question><CodeListRef CodeListOID="sex.choices"/></ItemDef>
      <ItemDef OID="demo_blank_note" Name="demo_blank_note" DataType="text" Length="999" redcap:Variable="demo_blank_note" redcap:FieldType="text"><Question><TranslatedText>Demographics Blank Note</TranslatedText></Question></ItemDef>
      <ItemDef OID="demographics_complete" Name="demographics_complete" DataType="text" Length="1" redcap:Variable="demographics_complete" redcap:FieldType="select"><Question><TranslatedText>Complete?</TranslatedText></Question><CodeListRef CodeListOID="demographics_complete.choices"/></ItemDef>
      <ItemDef OID="clin_dx" Name="clin_dx" DataType="text" Length="1" redcap:Variable="clin_dx" redcap:FieldType="select"><Question><TranslatedText>Primary Diagnosis</TranslatedText></Question><CodeListRef CodeListOID="clin_dx.choices"/></ItemDef>
      <ItemDef OID="clin_blank_field" Name="clin_blank_field" DataType="text" Length="999" redcap:Variable="clin_blank_field" redcap:FieldType="text"><Question><TranslatedText>Clinical Details Blank Field</TranslatedText></Question></ItemDef>
      <ItemDef OID="symptoms___1" Name="symptoms___1" DataType="boolean" Length="1" redcap:Variable="symptoms" redcap:FieldType="checkbox"><Question><TranslatedText>Symptoms (choice=Chest pain)</TranslatedText></Question><CodeListRef CodeListOID="symptoms.choices"/></ItemDef>
      <ItemDef OID="symptoms___2" Name="symptoms___2" DataType="boolean" Length="1" redcap:Variable="symptoms" redcap:FieldType="checkbox"><Question><TranslatedText>Symptoms (choice=Dyspnea)</TranslatedText></Question><CodeListRef CodeListOID="symptoms.choices"/></ItemDef>
      <ItemDef OID="symptoms___3" Name="symptoms___3" DataType="boolean" Length="1" redcap:Variable="symptoms" redcap:FieldType="checkbox"><Question><TranslatedText>Symptoms (choice=Palpitations)</TranslatedText></Question><CodeListRef CodeListOID="symptoms.choices"/></ItemDef>
      <ItemDef OID="clin_notes" Name="clin_notes" DataType="text" Length="999" redcap:Variable="clin_notes" redcap:FieldType="textarea"><Question><TranslatedText>Clinical Notes</TranslatedText></Question></ItemDef>
      <ItemDef OID="clinical_details_complete" Name="clinical_details_complete" DataType="text" Length="1" redcap:Variable="clinical_details_complete" redcap:FieldType="select"><Question><TranslatedText>Complete?</TranslatedText></Question><CodeListRef CodeListOID="clinical_details_complete.choices"/></ItemDef>
      <ItemDef OID="vital_hr" Name="vital_hr" DataType="integer" Length="3" redcap:Variable="vital_hr" redcap:FieldType="text" redcap:TextValidationType="int"><Question><TranslatedText>Heart Rate (bpm)</TranslatedText></Question></ItemDef>
      <ItemDef OID="vital_bp_sys" Name="vital_bp_sys" DataType="integer" Length="3" redcap:Variable="vital_bp_sys" redcap:FieldType="text" redcap:TextValidationType="int"><Question><TranslatedText>Systolic BP (mmHg)</TranslatedText></Question></ItemDef>
      <ItemDef OID="vital_blank_spo2" Name="vital_blank_spo2" DataType="integer" Length="3" redcap:Variable="vital_blank_spo2" redcap:FieldType="text" redcap:TextValidationType="int"><Question><TranslatedText>SpO2 (%) - Blank</TranslatedText></Question></ItemDef>
      <ItemDef OID="vitals_complete" Name="vitals_complete" DataType="text" Length="1" redcap:Variable="vitals_complete" redcap:FieldType="select"><Question><TranslatedText>Complete?</TranslatedText></Question><CodeListRef CodeListOID="vitals_complete.choices"/></ItemDef>
      <ItemDef OID="gene_panel" Name="gene_panel" DataType="text" Length="1" redcap:Variable="gene_panel" redcap:FieldType="select"><Question><TranslatedText>Genetic Panel</TranslatedText></Question><CodeListRef CodeListOID="gene_panel.choices"/></ItemDef>
      <ItemDef OID="gene_variant" Name="gene_variant" DataType="text" Length="999" redcap:Variable="gene_variant" redcap:FieldType="text"><Question><TranslatedText>Variant Detected</TranslatedText></Question></ItemDef>
      <ItemDef OID="gene_blank_vaf" Name="gene_blank_vaf" DataType="float" Length="10" redcap:Variable="gene_blank_vaf" redcap:FieldType="text" redcap:TextValidationType="float"><Question><TranslatedText>Variant Allele Fraction - Blank</TranslatedText></Question></ItemDef>
      <ItemDef OID="genetic_complete" Name="genetic_complete" DataType="text" Length="1" redcap:Variable="genetic_complete" redcap:FieldType="select"><Question><TranslatedText>Complete?</TranslatedText></Question><CodeListRef CodeListOID="genetic_complete.choices"/></ItemDef>
      <CodeList OID="sex.choices" Name="sex" DataType="text" redcap:Variable="sex"><CodeListItem CodedValue="1"><Decode><TranslatedText>Male</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Female</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="clin_dx.choices" Name="clin_dx" DataType="text" redcap:Variable="clin_dx"><CodeListItem CodedValue="1"><Decode><TranslatedText>CAD</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>HF</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="3"><Decode><TranslatedText>Arrhythmia</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="symptoms.choices" Name="symptoms" DataType="boolean" redcap:Variable="symptoms" redcap:Checkbox="1"><CodeListItem CodedValue="1"><Decode><TranslatedText>Chest pain</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Dyspnea</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="3"><Decode><TranslatedText>Palpitations</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="gene_panel.choices" Name="gene_panel" DataType="text" redcap:Variable="gene_panel"><CodeListItem CodedValue="1"><Decode><TranslatedText>Cardiomyopathy</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Arrhythmia</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="3"><Decode><TranslatedText>FH</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="demographics_complete.choices" Name="demographics_complete" DataType="text" redcap:Variable="demographics_complete"><CodeListItem CodedValue="0"><Decode><TranslatedText>Incomplete</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="1"><Decode><TranslatedText>Unverified</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Complete</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="clinical_details_complete.choices" Name="clinical_details_complete" DataType="text" redcap:Variable="clinical_details_complete"><CodeListItem CodedValue="0"><Decode><TranslatedText>Incomplete</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="1"><Decode><TranslatedText>Unverified</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Complete</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="vitals_complete.choices" Name="vitals_complete" DataType="text" redcap:Variable="vitals_complete"><CodeListItem CodedValue="0"><Decode><TranslatedText>Incomplete</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="1"><Decode><TranslatedText>Unverified</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Complete</TranslatedText></Decode></CodeListItem></CodeList>
      <CodeList OID="genetic_complete.choices" Name="genetic_complete" DataType="text" redcap:Variable="genetic_complete"><CodeListItem CodedValue="0"><Decode><TranslatedText>Incomplete</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="1"><Decode><TranslatedText>Unverified</TranslatedText></Decode></CodeListItem><CodeListItem CodedValue="2"><Decode><TranslatedText>Complete</TranslatedText></Decode></CodeListItem></CodeList>
    </MetaDataVersion>
  </Study>
</ODM>
"""


def _extract_js_engines(html_text: str) -> str:
    markers = [
        ("// REDCAP_CORE_ENGINE_START", "// REDCAP_CORE_ENGINE_END"),
        ("// REDCAP_DICT_DIFF_ENGINE_START", "// REDCAP_DICT_DIFF_ENGINE_END"),
    ]
    chunks = []
    for s_m, e_m in markers:
        s_idx = html_text.find(s_m)
        e_idx = html_text.find(e_m)
        assert s_idx != -1 and e_idx != -1 and e_idx > s_idx, f"Missing marker {s_m}"
        chunks.append(html_text[s_idx:e_idx])
    return "\n".join(chunks)


def _assert_section_order(cols: list[str], markers: list[str], label: str) -> None:
    positions = []
    for m in markers:
        matches = [i for i, c in enumerate(cols) if m in c]
        assert matches, f"[{label}] Missing marker '{m}' in {cols}"
        positions.append(matches[0])
    assert positions == sorted(positions), f"[{label}] Out of order {markers}: indices={positions} cols={cols}"


def _assert_blank_inside_form(cols: list[str], blank_col: str, prev_prefix: str, next_prefix: str, label: str) -> None:
    b_idx = cols.index(blank_col)
    prev_hits = [i for i, c in enumerate(cols) if c.startswith(prev_prefix)]
    next_hits = [i for i, c in enumerate(cols) if c.startswith(next_prefix)]
    assert prev_hits and next_hits, f"[{label}] Missing neighbors for {blank_col}: {cols}"
    assert max(p for p in prev_hits if p < b_idx) < b_idx < min(n for n in next_hits if n > b_idx), (
        f"[{label}] Blank column '{blank_col}' displaced out of form! idx={b_idx} cols={cols}"
    )


def test_canonical_ordering_all_sources(td: Path) -> None:
    data_p = td / "redcap_dummy_data.csv"
    dict_p = td / "redcap_dummy_dictionary.csv"
    xml_p = td / "redcap_dummy_metadata.xml"
    data_p.write_text(DUMMY_DATA_CSV, encoding="utf-8")
    dict_p.write_text(DUMMY_DICT_CSV, encoding="utf-8")
    xml_p.write_text(DUMMY_METADATA_XML, encoding="utf-8")

    # Offline safety check on redcap_converter.html
    html_text = HTML_PATH.read_text(encoding="utf-8")
    assert not re.findall(r"(?:https?://|//cdn\.|@import\s+url)", html_text, flags=re.IGNORECASE)
    assert 'id="column-order-help"' in html_text
    assert 'id="ordering-source-badge"' in html_text
    assert 'id="event-order-list"' in html_text
    assert 'id="instrument-order-list"' in html_text
    assert 'id="btn-reset-canonical-order"' in html_text

    # Check inspection ordering sources
    insp_xml = inspect_redcap(data_p, dictionary_path=xml_p)
    assert insp_xml["ordering_source"] == "metadata_xml"
    assert insp_xml["canonical_events"] == ["baseline_arm_1", "followup_arm_1"]
    assert insp_xml["canonical_instruments"] == ["demographics", "clinical_details", "vitals", "genetic"]

    insp_dict = inspect_redcap(data_p, dictionary_path=dict_p)
    assert insp_dict["ordering_source"] == "data_dictionary"
    assert insp_dict["canonical_instruments"] == ["demographics", "clinical_details", "vitals", "genetic"]

    insp_csv = inspect_redcap(data_p)
    assert insp_csv["ordering_source"] == "csv"
    assert insp_csv["repeat_instruments"] == ["clinical_details", "vitals", "genetic"]

    # 1. Verify exact section order demographics -> clinical_details -> vitals -> genetic across ALL 3 sources x 2 column orders
    for src_name, d_path in [("xml", xml_p), ("dict", dict_p), ("csv", None)]:
        for col_ord in ("field", "event"):
            res = convert_redcap(data_p, default_mode="wide", column_order=col_ord, dictionary_path=d_path, return_all_rows=True)
            assert res["output_rows"] == res["unique_records_total"] == 3
            cols = res["output_columns"]
            # Check exact canonical section order in baseline_arm_1 / field mode
            if col_ord == "event":
                _assert_section_order(
                    cols,
                    ["age", "clin_dx__baseline_arm_1_clinical_details_i1", "vital_hr__baseline_arm_1_vitals_i1", "gene_panel"],
                    f"{src_name}:{col_ord}",
                )
            else:
                _assert_section_order(cols, ["age", "clin_dx", "vital_hr", "gene_panel"], f"{src_name}:{col_ord}")

            # 2. All 4 blank columns remain anchored inside their owning form (NOT pushed to end!)
            _assert_blank_inside_form(cols, "demo_blank_note", "sex", "demographics_complete", f"{src_name}:{col_ord}")
            _assert_blank_inside_form(cols, "clin_blank_field", "clin_dx", "symptoms___1", f"{src_name}:{col_ord}")
            _assert_blank_inside_form(cols, "vital_blank_spo2", "vital_bp_sys", "vitals_complete", f"{src_name}:{col_ord}")
            _assert_blank_inside_form(cols, "gene_blank_vaf", "gene_variant", "genetic_complete", f"{src_name}:{col_ord}")

            # 3. vitals repeat instances sort numerically (i1, i2, i10)
            v_cols = [c for c in cols if c.startswith("vital_hr__baseline_arm_1_vitals_")]
            assert v_cols == [
                "vital_hr__baseline_arm_1_vitals_i1",
                "vital_hr__baseline_arm_1_vitals_i2",
                "vital_hr__baseline_arm_1_vitals_i10",
            ], f"[{src_name}:{col_ord}] Bad vitals sort: {v_cols}"

            # 4. preview_limit=1 produces EXACT same output column headers & resolved_modes as full export!
            prev = convert_redcap(data_p, default_mode="wide", column_order=col_ord, dictionary_path=d_path, preview_limit=1)
            assert prev["output_rows"] == 1
            assert prev["output_columns"] == res["output_columns"], f"[{src_name}:{col_ord}] preview headers diverged!"
            assert prev["resolved_modes"] == res["resolved_modes"]

    # 5. Multi-event collapsed field (vital_hr:mean) stays anchored inside vitals (NOT pushed to 999998 end!)
    res_coll = convert_redcap(
        data_p,
        default_mode="wide",
        field_modes={"vital_hr": "mean"},
        column_order="event",
        dictionary_path=xml_p,
    )
    assert res_coll["output_rows"] == res_coll["unique_records_total"] == 3
    _assert_blank_inside_form(
        res_coll["output_columns"],
        "vital_hr",
        "clinical_details_complete__baseline_arm_1_clinical_details_i",
        "vital_bp_sys__baseline_arm_1_vitals_i1",
        "multi_event_collapsed",
    )

    # 6. XML alone provides CodeList decoding & checkbox header labels (no CSV Dictionary needed!)
    res_xml_dec = convert_redcap(
        data_p,
        default_mode="wide",
        dictionary_path=xml_p,
        decode_labels=True,
        label_checkbox_headers=True,
        return_all_rows=True,
    )
    assert res_xml_dec["output_rows"] == res_xml_dec["unique_records_total"] == 3
    assert res_xml_dec["all_rows"][0]["sex"] == "Male"
    assert res_xml_dec["all_rows"][0]["clin_dx__baseline_arm_1_clinical_details_i1"] == "CAD"
    assert res_xml_dec["all_rows"][0]["gene_panel"] == "Cardiomyopathy"
    assert "symptoms___1_chest_pain__baseline_arm_1_clinical_details_i1" in res_xml_dec["output_columns"]
    assert "symptoms___2_dyspnea__baseline_arm_1_clinical_details_i1" in res_xml_dec["output_columns"]
    assert "symptoms___3_palpitations__baseline_arm_1_clinical_details_i1" in res_xml_dec["output_columns"]

    # 7. Round-trip Flatten -> Unpivot preserves symptoms___1, symptoms___2, symptoms___3 without truncation!
    wide_p = td / "dummy_wide.csv"
    res_full = convert_redcap(data_p, output_path=wide_p, default_mode="wide", column_order="event", dictionary_path=xml_p, return_all_rows=True)
    unp_p = td / "dummy_unpivoted.csv"
    unp = unpivot_singleline(
        wide_p,
        output_path=unp_p,
        known_events=["baseline_arm_1", "followup_arm_1"],
        known_instruments=["demographics", "clinical_details", "vitals", "genetic"],
        return_all_rows=True,
    )
    assert "symptoms___1" in unp["output_columns"]
    assert "symptoms___2" in unp["output_columns"]
    assert "symptoms___3" in unp["output_columns"]
    assert "symptoms" not in unp["output_columns"]
    rec1_cd1 = [r for r in unp["all_rows"] if r["record_id"] == "REC-001" and r["redcap_repeat_instrument"] == "clinical_details" and r["redcap_repeat_instance"] == "1"]
    assert len(rec1_cd1) == 1 and rec1_cd1[0]["symptoms___1"] == "1" and rec1_cd1[0]["symptoms___2"] == "0"
    rec1_cd2 = [r for r in unp["all_rows"] if r["record_id"] == "REC-001" and r["redcap_repeat_instrument"] == "clinical_details" and r["redcap_repeat_instance"] == "2"]
    assert len(rec1_cd2) == 1 and rec1_cd2[0]["symptoms___2"] == "1"

    # 8. Custom reordering: genetic before vitals + followup_arm_1 before baseline_arm_1, persisted in .json profile
    custom_ev = ["followup_arm_1", "baseline_arm_1"]
    custom_inst = ["demographics", "clinical_details", "genetic", "vitals"]
    prof_path = td / "custom_order.profile.json"
    prof_path.write_text(
        json.dumps({
            "default_mode": "wide",
            "column_order": "event",
            "event_order": custom_ev,
            "instrument_order": custom_inst,
        }),
        encoding="utf-8",
    )
    cli_custom_out = td / "cli_custom.csv"
    subprocess.run(
        [sys.executable, str(FLATTEN_SCRIPT), str(data_p), "-o", str(cli_custom_out), "--dictionary", str(xml_p), "--profile", str(prof_path)],
        check=True,
        capture_output=True,
    )
    res_custom = convert_redcap(
        data_p,
        default_mode="wide",
        column_order="event",
        dictionary_path=xml_p,
        event_order=custom_ev,
        instrument_order=custom_inst,
    )
    assert res_custom["ordering_source"] == "custom"
    assert res_custom["output_rows"] == res_custom["unique_records_total"] == 3
    ccols = res_custom["output_columns"]
    # followup_arm_1 comes BEFORE baseline_arm_1, and within baseline_arm_1 genetic comes BEFORE vitals (with i10 inside vitals)
    _assert_section_order(
        ccols,
        [
            "clin_dx__followup_arm_1_clinical_details_i1",
            "vital_hr__followup_arm_1_vitals_i1",
            "age",
            "clin_dx__baseline_arm_1_clinical_details_i1",
            "gene_panel",
            "vital_hr__baseline_arm_1_vitals_i1",
            "vital_hr__baseline_arm_1_vitals_i2",
            "vital_hr__baseline_arm_1_vitals_i10",
        ],
        "custom_order",
    )

    # Dynamic new instrument & event appended without dropping columns when reloading older custom profile
    extra_data_p = td / "extra_data.csv"
    extra_data_p.write_text(
        DUMMY_DATA_CSV.strip()
        + "\nREC-003,end_of_study_arm_1,imaging,1,,,,,,,,,,,,,,,,,,,\n",
        encoding="utf-8",
    )
    # Add column header for imaging_mod
    extra_lines = extra_data_p.read_text(encoding="utf-8").splitlines()
    extra_lines[0] += ",imaging_mod"
    for i in range(1, len(extra_lines) - 1):
        extra_lines[i] += ","
    extra_lines[-1] += ",MRI"
    extra_data_p.write_text("\n".join(extra_lines) + "\n", encoding="utf-8")

    res_ext = convert_redcap(
        extra_data_p,
        default_mode="wide",
        column_order="event",
        dictionary_path=xml_p,
        event_order=custom_ev,
        instrument_order=custom_inst,
    )
    assert res_ext["output_rows"] == res_ext["unique_records_total"] == 3
    assert "imaging_mod" in res_ext["output_columns"]
    assert res_ext["resolved_event_order"] == ["followup_arm_1", "baseline_arm_1", "end_of_study_arm_1"]
    assert res_ext["resolved_instrument_order"] == ["demographics", "clinical_details", "genetic", "vitals", "imaging"]

    # Older .json profile WITHOUT event_order / instrument_order falls back cleanly to canonical order
    old_prof_p = td / "legacy.profile.json"
    old_prof_p.write_text(json.dumps({"default_mode": "wide", "column_order": "event"}), encoding="utf-8")
    cli_old_out = td / "cli_old.csv"
    subprocess.run(
        [sys.executable, str(FLATTEN_SCRIPT), str(data_p), "-o", str(cli_old_out), "--dictionary", str(xml_p), "--profile", str(old_prof_p)],
        check=True,
        capture_output=True,
    )
    res_reset = convert_redcap(data_p, default_mode="wide", column_order="event", dictionary_path=xml_p)
    assert res_reset["ordering_source"] == "metadata_xml"
    _assert_section_order(
        res_reset["output_columns"],
        ["age", "clin_dx__baseline_arm_1_clinical_details_i1", "vital_hr__baseline_arm_1_vitals_i1", "gene_panel"],
        "reset_canonical",
    )

    # 9. Full Python-vs-JS parity across XML, Dict, CSV, preview_limit=1, custom order, and unpivot!
    engines_js = _extract_js_engines(html_text)
    js_path = td / "canon_parity.mjs"
    js_path.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const [pData, pDict, pXml, pWide] = process.argv.slice(2);
const dataTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pData));
const dictTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pDict));
const xmlTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pXml));
const wideTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pWide));

const sDict = globalThis.RedcapDictDiff.parseDictionaryAnyText(dictTxt, "Dict", "redcap_dummy_dictionary.csv");
const sXml = globalThis.RedcapDictDiff.parseDictionaryAnyText(xmlTxt, "XML", "redcap_dummy_metadata.xml");

const inspXml = globalThis.RedcapEngine.inspectRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", dictionary_schema: sXml });
const xmlField = globalThis.RedcapEngine.convertRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", default_mode: "wide", column_order: "field", dictionary_schema: sXml });
const xmlEvent = globalThis.RedcapEngine.convertRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", default_mode: "wide", column_order: "event", dictionary_schema: sXml });
const xmlPrev1 = globalThis.RedcapEngine.convertRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", default_mode: "wide", column_order: "event", dictionary_schema: sXml, preview_limit: 1 });
const xmlDec = globalThis.RedcapEngine.convertRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", default_mode: "wide", dictionary_schema: sXml, decode_labels: true, label_checkbox_headers: true });
const dictEvent = globalThis.RedcapEngine.convertRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", default_mode: "wide", column_order: "event", dictionary_schema: sDict });
const csvEvent = globalThis.RedcapEngine.convertRedcapText(dataTxt, { filename: "redcap_dummy_data.csv", default_mode: "wide", column_order: "event" });
const customEvent = globalThis.RedcapEngine.convertRedcapText(dataTxt, {
  filename: "redcap_dummy_data.csv",
  default_mode: "wide",
  column_order: "event",
  dictionary_schema: sXml,
  event_order: ["followup_arm_1", "baseline_arm_1"],
  instrument_order: ["demographics", "clinical_details", "genetic", "vitals"],
});
const unp = globalThis.RedcapEngine.unpivotSinglelineText(wideTxt, {
  filename: "dummy_wide.csv",
  known_events: ["baseline_arm_1", "followup_arm_1"],
  known_instruments: ["demographics", "clinical_details", "vitals", "genetic"],
});

process.stdout.write(JSON.stringify({ inspXml, xmlField, xmlEvent, xmlPrev1, xmlDec, dictEvent, csvEvent, customEvent, unp }));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(js_path), str(data_p), str(dict_p), str(xml_p), str(wide_p)], capture_output=True, text=True, encoding="utf-8", check=True)
    js = json.loads(proc.stdout)

    assert js["inspXml"]["ordering_source"] == "metadata_xml"
    assert js["inspXml"]["canonical_events"] == insp_xml["canonical_events"]
    assert js["inspXml"]["canonical_instruments"] == insp_xml["canonical_instruments"]
    assert js["xmlField"]["output_columns"] == convert_redcap(data_p, default_mode="wide", column_order="field", dictionary_path=xml_p)["output_columns"]
    assert js["xmlEvent"]["output_columns"] == res_full["output_columns"]
    assert js["xmlPrev1"]["output_columns"] == js["xmlEvent"]["output_columns"]
    assert js["xmlDec"]["output_columns"] == res_xml_dec["output_columns"]
    assert js["xmlDec"]["all_rows"] == res_xml_dec["all_rows"]
    assert js["dictEvent"]["output_columns"] == convert_redcap(data_p, default_mode="wide", column_order="event", dictionary_path=dict_p)["output_columns"]
    assert js["csvEvent"]["output_columns"] == convert_redcap(data_p, default_mode="wide", column_order="event")["output_columns"]
    assert js["customEvent"]["output_columns"] == res_custom["output_columns"]
    assert js["customEvent"]["ordering_source"] == "custom"
    assert js["unp"]["output_columns"] == unp["output_columns"]
    assert js["unp"]["all_rows"] == unp["all_rows"]

    # 10. HTTP & MCP sync check for event_order / instrument_order
    app = RedcapGuiApp(HTML_PATH)
    try:
        st, _h, body = app.handle_post(
            "/api/preview",
            {"X-Redcap-Token": app.token},
            json.dumps({
                "input_path": str(data_p),
                "dictionary_path": str(xml_p),
                "default_mode": "wide",
                "column_order": "event",
                "preview_limit": 1,
                "event_order": custom_ev,
                "instrument_order": custom_inst,
            }).encode("utf-8"),
        )
        assert st == 200
        j = json.loads(body)
        assert j["output_columns"] == res_custom["output_columns"]
        assert j["ordering_source"] == "custom"
    finally:
        app.cleanup()

    mcp_out = td / "mcp_custom.csv"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "convert_redcap_to_singleline",
                "arguments": {
                    "input_path": str(data_p),
                    "output_path": str(mcp_out),
                    "dictionary_path": str(xml_p),
                    "column_order": "event",
                    "event_order": custom_ev,
                    "instrument_order": custom_inst,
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
    mresps = [json.loads(line) for line in mproc.stdout.strip().splitlines()]
    assert mresps[1]["result"]["isError"] is False
    mpay = json.loads(mresps[1]["result"]["content"][0]["text"])
    assert mpay["output_columns"] == res_custom["output_columns"]
    assert mpay["output_rows"] == mpay["unique_records_total"] == 3


def _extract_all_js_engines_with_xlsx(html_text: str) -> str:
    markers = [
        ("// REDCAP_CORE_ENGINE_START", "// REDCAP_CORE_ENGINE_END"),
        ("// REDCAP_DICT_DIFF_ENGINE_START", "// REDCAP_DICT_DIFF_ENGINE_END"),
        ("// REDCAP_XLSX_ENGINE_START", "// REDCAP_XLSX_ENGINE_END"),
    ]
    chunks = []
    for s_m, e_m in markers:
        s_idx = html_text.find(s_m)
        e_idx = html_text.find(e_m)
        assert s_idx != -1 and e_idx != -1 and e_idx > s_idx, f"Missing marker {s_m}"
        chunks.append(html_text[s_idx:e_idx])
    return "\n".join(chunks)


def _read_xlsx_sheet1_headers(raw_bytes: bytes) -> list[str]:
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        assert zf.testzip() is None
        for nm in zf.namelist():
            if nm.endswith(".xml") or nm.endswith(".rels"):
                ET.fromstring(zf.read(nm))
        ws = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        row1 = ws.find(f".//{{{ns_main}}}row[@r='1']")
        assert row1 is not None
        headers = []
        for cel in row1.findall(f"{{{ns_main}}}c"):
            if cel.attrib.get("t") == "inlineStr":
                t_el = cel.find(f"{{{ns_main}}}is/{{{ns_main}}}t")
                headers.append((t_el.text or "") if t_el is not None else "")
            else:
                v_el = cel.find(f"{{{ns_main}}}v")
                headers.append((v_el.text or "") if v_el is not None else "")
        return headers


def test_stress_csv_and_xml(td: Path) -> None:
    html_text = HTML_PATH.read_text(encoding="utf-8")

    # 5. HTML JS syntax check on ALL <script> blocks + strict offline audit
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html_text, flags=re.DOTALL)
    assert len(scripts) >= 7
    for s_idx, body in enumerate(scripts):
        proc = subprocess.run(["node", "--check"], input=body, text=True, capture_output=True)
        assert proc.returncode == 0, f"JS syntax error in <script> #{s_idx}: {proc.stderr}"
    assert not re.findall(r"(?:https?://|//cdn\.|@import\s+url)", html_text, flags=re.IGNORECASE)

    # Setup base paths
    clean_csv = td / "clean_dummy.csv"
    xml_p = td / "clean_dummy.xml"
    clean_csv.write_text(DUMMY_DATA_CSV, encoding="utf-8")
    xml_p.write_text(DUMMY_METADATA_XML, encoding="utf-8")

    # 1. Scrambled CSV rows (followup_arm_1 + genetic FIRST) AND scrambled CSV columns (genetic before vitals)
    with open(clean_csv, "r", encoding="utf-8", newline="") as fh:
        raw_rows = list(csv.reader(fh))
    hdr = raw_rows[0]
    body_rows = raw_rows[1:]
    scrambled_hdr = [
        "record_id", "redcap_event_name", "redcap_repeat_instrument", "redcap_repeat_instance",
        "gene_blank_vaf", "gene_panel", "gene_variant", "genetic_complete",
        "vital_blank_spo2", "vital_hr", "vital_bp_sys", "vitals_complete",
        "clin_notes", "symptoms___3", "symptoms___1", "symptoms___2", "clin_blank_field", "clin_dx", "clinical_details_complete",
        "demo_blank_note", "sex", "age", "demographics_complete",
    ]
    col_pos = {c: i for i, c in enumerate(hdr)}
    # Force followup_arm_1 and genetic rows to the very top, then shuffle remaining
    rng = random.Random(42)
    shuffled_body = list(body_rows)
    rng.shuffle(shuffled_body)
    shuffled_body.sort(key=lambda r: 0 if r[1] == "followup_arm_1" else (1 if r[2] == "genetic" else 2))
    scrambled_csv = td / "scrambled_dummy.csv"
    with open(scrambled_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(scrambled_hdr)
        for r in shuffled_body:
            w.writerow([r[col_pos[c]] for c in scrambled_hdr])

    clean_field = convert_redcap(clean_csv, default_mode="wide", column_order="field", dictionary_path=xml_p)
    clean_event = convert_redcap(clean_csv, default_mode="wide", column_order="event", dictionary_path=xml_p)
    scr_field = convert_redcap(scrambled_csv, default_mode="wide", column_order="field", dictionary_path=xml_p)
    scr_event = convert_redcap(scrambled_csv, default_mode="wide", column_order="event", dictionary_path=xml_p)
    assert scr_field["output_columns"] == clean_field["output_columns"], "Scrambled field mode failed canonical restore"
    assert scr_event["output_columns"] == clean_event["output_columns"], "Scrambled event mode failed canonical restore"
    assert scr_event["output_rows"] == scr_event["unique_records_total"] == 3

    # 2. Large-scale 1,000-record (~15,000-row) longitudinal stress with late i25 only on REC-1000
    large_csv = td / "large_1000rec.csv"
    with open(large_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(hdr)
        for i in range(1, 1001):
            rid = f"REC-{i:04d}"
            w.writerow([rid, "baseline_arm_1", "", "", str(30 + (i % 50)), str(1 + (i % 2)), "", "2"] + [""] * 15)
            w.writerow([rid, "baseline_arm_1", "clinical_details", "1", "", "", "", "", str(1 + (i % 3)), "", "1" if i % 2 else "0", "0", "1", f"note_{i}_1", "2"] + [""] * 8)
            w.writerow([rid, "baseline_arm_1", "clinical_details", "2", "", "", "", "", str(1 + (i % 3)), "", "0", "1", "0", f"note_{i}_2", "2"] + [""] * 8)
            w.writerow([rid, "baseline_arm_1", "vitals", "1"] + [""] * 11 + [str(60 + (i % 25)), str(110 + (i % 30)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "2"] + [""] * 11 + [str(62 + (i % 25)), str(112 + (i % 30)), "", "2"] + [""] * 4)
            if i == 1000:
                for inst_n in ("10", "15", "25"):
                    w.writerow([rid, "baseline_arm_1", "vitals", inst_n] + [""] * 11 + ["65", "118", "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "genetic", "1"] + [""] * 15 + [str(1 + (i % 3)), f"VAR_{i}", "", "2"])
            w.writerow([rid, "followup_arm_1", "vitals", "1"] + [""] * 11 + [str(64 + (i % 20)), str(115 + (i % 20)), "", "2"] + [""] * 4)
            if i % 2 == 0:
                w.writerow([rid, "followup_arm_1", "clinical_details", "1", "", "", "", "", "2", "", "1", "1", "0", f"fu_{i}", "2"] + [""] * 8)
            # Duplicate additional rows for ~14,500-15,000+ total rows
            w.writerow([rid, "baseline_arm_1", "vitals", "3"] + [""] * 11 + [str(63 + (i % 20)), str(114 + (i % 20)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "4"] + [""] * 11 + [str(66 + (i % 20)), str(116 + (i % 20)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "5"] + [""] * 11 + [str(67 + (i % 20)), str(117 + (i % 20)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "6"] + [""] * 11 + [str(68 + (i % 20)), str(118 + (i % 20)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "7"] + [""] * 11 + [str(69 + (i % 20)), str(119 + (i % 20)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "8"] + [""] * 11 + [str(70 + (i % 20)), str(120 + (i % 20)), "", "2"] + [""] * 4)
            w.writerow([rid, "baseline_arm_1", "vitals", "9"] + [""] * 11 + [str(71 + (i % 20)), str(121 + (i % 20)), "", "2"] + [""] * 4)

    t0 = time.perf_counter()
    py_large = convert_redcap(large_csv, default_mode="wide", column_order="event", dictionary_path=xml_p)
    py_ms = (time.perf_counter() - t0) * 1000.0
    py_large_prev1 = convert_redcap(large_csv, default_mode="wide", column_order="event", dictionary_path=xml_p, preview_limit=1)
    assert py_large["input_rows"] >= 14000
    assert py_large["output_rows"] == py_large["unique_records_total"] == 1000
    assert py_large_prev1["output_rows"] == 1
    assert py_large_prev1["output_columns"] == py_large["output_columns"]
    v_large = [c for c in py_large["output_columns"] if c.startswith("vital_hr__baseline_arm_1_vitals_")]
    assert v_large == [f"vital_hr__baseline_arm_1_vitals_i{k}" for k in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 25)], v_large
    _assert_blank_inside_form(py_large["output_columns"], "demo_blank_note", "sex", "demographics_complete", "large")
    _assert_blank_inside_form(py_large["output_columns"], "clin_blank_field", "clin_dx", "symptoms___1", "large")
    _assert_blank_inside_form(py_large["output_columns"], "vital_blank_spo2", "vital_bp_sys", "vitals_complete", "large")
    _assert_blank_inside_form(py_large["output_columns"], "gene_blank_vaf", "gene_variant", "genetic_complete", "large")

    # 3. Adversarial XML (UTF-8 BOM, CRLF, comments, reversed OrderNumber, entities) + completely blank entire instrument (genetic)
    adv_xml = td / "adversarial_order.xml"
    adv_xml_body = (
        "\ufeff"
        + DUMMY_METADATA_XML
        .replace(
            '<StudyEventRef StudyEventOID="Event.baseline_arm_1" OrderNumber="1" Mandatory="No"/>\n        <StudyEventRef StudyEventOID="Event.followup_arm_1" OrderNumber="2" Mandatory="No"/>',
            '<!-- Out-of-order Protocol StudyEventRef -->\n        <StudyEventRef StudyEventOID="Event.followup_arm_1" OrderNumber="2" Mandatory="No"/>\n        <StudyEventRef StudyEventOID="Event.baseline_arm_1" OrderNumber="1" Mandatory="No"/>',
        )
        .replace(
            '<FormRef FormOID="Form.demographics" OrderNumber="1" Mandatory="No" redcap:FormName="demographics"/>\n        <FormRef FormOID="Form.clinical_details" OrderNumber="2" Mandatory="No" redcap:FormName="clinical_details"/>\n        <FormRef FormOID="Form.vitals" OrderNumber="3" Mandatory="No" redcap:FormName="vitals"/>\n        <FormRef FormOID="Form.genetic" OrderNumber="4" Mandatory="No" redcap:FormName="genetic"/>',
            '<!-- Out-of-order FormRef -->\n        <FormRef FormOID="Form.genetic" OrderNumber="4" Mandatory="No" redcap:FormName="genetic"/>\n        <FormRef FormOID="Form.vitals" OrderNumber="3" Mandatory="No" redcap:FormName="vitals"/>\n        <FormRef FormOID="Form.demographics" OrderNumber="1" Mandatory="No" redcap:FormName="demographics"/>\n        <FormRef FormOID="Form.clinical_details" OrderNumber="2" Mandatory="No" redcap:FormName="clinical_details"/>',
        )
        .replace("Chest pain", "Chest pain &amp; pressure &lt;acute&gt;")
        .replace("\n", "\r\n")
    )
    adv_xml.write_bytes(adv_xml_body.encode("utf-8"))
    adv_schema = parse_dictionary_any(adv_xml, label="Adv XML")
    assert [e["unique_event_name"] for e in adv_schema["project_metadata"]["events"]] == ["baseline_arm_1", "followup_arm_1"]
    assert adv_schema["project_metadata"]["event_form_mappings"]["baseline_arm_1"] == ["demographics", "clinical_details", "vitals", "genetic"]

    # CSV where entire `genetic` instrument has 0 populated rows!
    no_gene_csv = td / "no_genetic.csv"
    with open(no_gene_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(hdr)
        for r in body_rows:
            if r[2] == "genetic":
                continue
            w.writerow(r)
    res_nogene = convert_redcap(no_gene_csv, default_mode="wide", column_order="event", dictionary_path=adv_xml)
    assert res_nogene["output_rows"] == res_nogene["unique_records_total"] == 3
    _assert_section_order(
        res_nogene["output_columns"],
        [
            "vital_hr__baseline_arm_1_vitals_i1",
            "gene_panel",
            "gene_variant",
            "gene_blank_vaf",
            "genetic_complete",
            "clin_dx__followup_arm_1_clinical_details_i1",
        ],
        "blank_entire_instrument",
    )

    # Mixed modes + decode_labels + label_checkbox_headers + XLSX OpenXML header verification
    res_mixed = convert_redcap(
        clean_csv,
        default_mode="wide",
        field_modes={"vital_hr": "mean", "clin_notes": "join"},
        column_order="event",
        tag_instance=True,
        dictionary_path=xml_p,
        decode_labels=True,
        label_checkbox_headers=True,
        return_all_rows=True,
    )
    assert res_mixed["output_rows"] == res_mixed["unique_records_total"] == 3
    py_xlsx_headers = _read_xlsx_sheet1_headers(build_converter_xlsx(res_mixed, dict_schema=parse_dictionary_any(xml_p)))
    assert py_xlsx_headers == res_mixed["output_columns"]

    # 4. Adversarial Checkbox Unpivot stress (static checkbox + multi-slot checkbox + multi-underscore instrument)
    adv_wide_csv = td / "adv_wide.csv"
    adv_wide_rows = [
        ["record_id", "static_flag___1", "symptoms___1__baseline_arm_1_clinical_details_i1", "symptoms___2__baseline_arm_1_clinical_details_i1", "symptoms___3__baseline_arm_1_clinical_details_i10"],
        ["REC-001", "1", "1", "0", "1"],
        ["REC-002", "0", "0", "1", "0"],
    ]
    with open(adv_wide_csv, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(adv_wide_rows)
    py_adv_unp = unpivot_singleline(
        adv_wide_csv,
        known_events=["baseline_arm_1"],
        known_instruments=["clinical_details"],
        return_all_rows=True,
    )
    assert {"static_flag___1", "symptoms___1", "symptoms___2", "symptoms___3"}.issubset(set(py_adv_unp["output_columns"]))
    assert "symptoms" not in py_adv_unp["output_columns"]

    # Mirror ALL stress checks in JS via Node.js
    engines_js = _extract_all_js_engines_with_xlsx(html_text)
    js_stress = td / "stress_parity.mjs"
    js_stress.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const [pScr, pLarge, pAdvXml, pNoGene, pClean, pXml, pAdvWide] = process.argv.slice(2);
const sXml = globalThis.RedcapDictDiff.parseDictionaryAnyText(globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pXml)), "XML", "clean.xml");
const sAdvXml = globalThis.RedcapDictDiff.parseDictionaryAnyText(globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pAdvXml)), "Adv", "adv.xml");

const scrTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pScr));
const scrField = globalThis.RedcapEngine.convertRedcapText(scrTxt, { filename: "scr.csv", default_mode: "wide", column_order: "field", dictionary_schema: sXml });
const scrEvent = globalThis.RedcapEngine.convertRedcapText(scrTxt, { filename: "scr.csv", default_mode: "wide", column_order: "event", dictionary_schema: sXml });

const largeTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pLarge));
const t0 = performance.now();
const jsLarge = globalThis.RedcapEngine.convertRedcapText(largeTxt, { filename: "large.csv", default_mode: "wide", column_order: "event", dictionary_schema: sXml });
const jsMs = performance.now() - t0;
const jsLargePrev1 = globalThis.RedcapEngine.convertRedcapText(largeTxt, { filename: "large.csv", default_mode: "wide", column_order: "event", dictionary_schema: sXml, preview_limit: 1 });

const noGeneTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pNoGene));
const jsNoGene = globalThis.RedcapEngine.convertRedcapText(noGeneTxt, { filename: "nogene.csv", default_mode: "wide", column_order: "event", dictionary_schema: sAdvXml });

const cleanTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pClean));
const jsMixed = globalThis.RedcapEngine.convertRedcapText(cleanTxt, {
  filename: "clean.csv",
  default_mode: "wide",
  field_modes: { vital_hr: "mean", clin_notes: "join" },
  column_order: "event",
  tag_instance: true,
  dictionary_schema: sXml,
  decode_labels: true,
  label_checkbox_headers: true,
});
const jsXlsxB64 = Buffer.from(globalThis.RedcapXlsx.buildConverterXlsx(jsMixed, sXml)).toString("base64");

const advWideTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pAdvWide));
const jsAdvUnp = globalThis.RedcapEngine.unpivotSinglelineText(advWideTxt, {
  filename: "adv_wide.csv",
  known_events: ["baseline_arm_1"],
  known_instruments: ["clinical_details"],
});

process.stdout.write(JSON.stringify({
  scrFieldCols: scrField.output_columns,
  scrEventCols: scrEvent.output_columns,
  advEvents: sAdvXml.project_metadata.events.map((e) => e.unique_event_name),
  advBaseForms: sAdvXml.project_metadata.event_form_mappings.baseline_arm_1,
  jsLargeCols: jsLarge.output_columns,
  jsLargeRows: jsLarge.output_rows,
  jsLargeTotal: jsLarge.unique_records_total,
  jsLargePrev1Cols: jsLargePrev1.output_columns,
  jsMs: Math.round(jsMs),
  jsNoGeneCols: jsNoGene.output_columns,
  jsMixedCols: jsMixed.output_columns,
  jsXlsxB64,
  jsAdvUnpCols: jsAdvUnp.output_columns,
  jsAdvUnpRows: jsAdvUnp.all_rows,
}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(js_stress), str(scrambled_csv), str(large_csv), str(adv_xml), str(no_gene_csv), str(clean_csv), str(xml_p), str(adv_wide_csv)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js = json.loads(proc.stdout)
    assert js["scrFieldCols"] == scr_field["output_columns"]
    assert js["scrEventCols"] == scr_event["output_columns"]
    assert js["advEvents"] == ["baseline_arm_1", "followup_arm_1"]
    assert js["advBaseForms"] == ["demographics", "clinical_details", "vitals", "genetic"]
    assert js["jsLargeRows"] == js["jsLargeTotal"] == 1000
    assert js["jsLargeCols"] == py_large["output_columns"]
    assert js["jsLargePrev1Cols"] == py_large["output_columns"]
    assert js["jsNoGeneCols"] == res_nogene["output_columns"]
    assert js["jsMixedCols"] == res_mixed["output_columns"]
    assert _read_xlsx_sheet1_headers(base64.b64decode(js["jsXlsxB64"])) == res_mixed["output_columns"]
    assert js["jsAdvUnpCols"] == py_adv_unp["output_columns"]
    assert js["jsAdvUnpRows"] == py_adv_unp["all_rows"]

    print(
        f"STRESS_METRICS: rows={py_large['input_rows']} records={py_large['unique_records_total']} "
        f"cols={py_large['output_column_count']} py_ms={round(py_ms)} js_ms={js['jsMs']}"
    )


def test_unseen_realworld_regressions(td: Path) -> None:
    """Regression tests for real-world edge cases discovered on unseen open-source REDCap exports."""
    # 1. XML CodeList redcap:CheckboxChoices + TextValidationType="float" -> "number"
    xml_cb = td / "real_cb_float.xml"
    xml_cb.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" xmlns:redcap="https://projectredcap.org" ODMVersion="1.3.1">
  <Study OID="Project.RealCb">
    <GlobalVariables><StudyName>Real CB &amp; Float</StudyName></GlobalVariables>
    <MetaDataVersion OID="Metadata.RealCb" Name="Real CB &amp; Float" redcap:RecordIdField="record_id">
      <FormDef OID="Form.intake" Name="Intake" Repeating="No" redcap:FormName="intake">
        <ItemGroupRef ItemGroupOID="intake.record_id" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="intake.record_id" Name="Intake" Repeating="No">
        <ItemRef ItemOID="record_id" Mandatory="No" redcap:Variable="record_id"/>
        <ItemRef ItemOID="height" Mandatory="No" redcap:Variable="height"/>
        <ItemRef ItemOID="race___1" Mandatory="No" redcap:Variable="race"/>
        <ItemRef ItemOID="race___2" Mandatory="No" redcap:Variable="race"/>
      </ItemGroupDef>
      <ItemDef OID="record_id" Name="record_id" DataType="text" redcap:Variable="record_id" redcap:FieldType="text">
        <Question><TranslatedText>Record ID</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="height" Name="height" DataType="float" redcap:Variable="height" redcap:FieldType="text" redcap:TextValidationType="float">
        <Question><TranslatedText>Height (cm)</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="race___1" Name="race___1" DataType="boolean" redcap:Variable="race" redcap:FieldType="checkbox">
        <Question><TranslatedText>Race</TranslatedText></Question>
        <CodeListRef CodeListOID="race___1.choices"/>
      </ItemDef>
      <ItemDef OID="race___2" Name="race___2" DataType="boolean" redcap:Variable="race" redcap:FieldType="checkbox">
        <Question><TranslatedText>Race</TranslatedText></Question>
        <CodeListRef CodeListOID="race___2.choices"/>
      </ItemDef>
      <CodeList OID="race___1.choices" Name="race___1" DataType="boolean" redcap:Variable="race" redcap:CheckboxChoices="1, Alpha|2, Beta">
        <CodeListItem CodedValue="1"><Decode><TranslatedText>Checked</TranslatedText></Decode></CodeListItem>
        <CodeListItem CodedValue="0"><Decode><TranslatedText>Unchecked</TranslatedText></Decode></CodeListItem>
      </CodeList>
      <CodeList OID="race___2.choices" Name="race___2" DataType="boolean" redcap:Variable="race" redcap:CheckboxChoices="1, Alpha|2, Beta">
        <CodeListItem CodedValue="1"><Decode><TranslatedText>Checked</TranslatedText></Decode></CodeListItem>
        <CodeListItem CodedValue="0"><Decode><TranslatedText>Unchecked</TranslatedText></Decode></CodeListItem>
      </CodeList>
    </MetaDataVersion>
  </Study>
</ODM>""",
        encoding="utf-8",
    )
    py_schema = parse_dictionary_any(xml_cb)
    fmap = {f["variable_field_name"]: f for f in py_schema["fields"]}
    assert fmap["height"]["text_validation_type_or_show_slider_number"] == "number"
    assert fmap["race"]["choices_calculations_or_slider_labels"] == "1, Alpha | 2, Beta"

    # 2. Leading blank header "" (e.g. R write.csv()) + trailing blank line "\n\n"
    r_csv = td / "r_export_blank_lead.csv"
    r_csv.write_text(
        '"","record_id","height","race___1","race___2"\n'
        '"1","AAAA","170.5","1","0"\n'
        '"2","BBBB","165.0","0","1"\n'
        '\n',
        encoding="utf-8",
    )
    py_ins = inspect_redcap(r_csv, dictionary_schema=py_schema)
    assert py_ins["id_col"] == "record_id"
    assert py_ins["total_rows"] == 2
    assert py_ins["unique_records"] == 2

    py_conv = convert_redcap(
        r_csv,
        dictionary_schema=py_schema,
        label_checkbox_headers=True,
        return_all_rows=True,
    )
    assert py_conv["output_rows"] == py_conv["unique_records_total"] == 2
    assert py_conv["output_columns"] == ["record_id", "height", "race___1_alpha", "race___2_beta"]
    assert [r["record_id"] for r in py_conv["all_rows"]] == ["AAAA", "BBBB"]

    # Validate Python-side on leading-blank CSV
    from redcap_validate import validate_redcap_data  # noqa: E402
    py_val = validate_redcap_data(r_csv, py_schema)
    assert py_val["summary"]["critical"] == 0
    assert py_val["summary"]["high"] == 0

    # JS parity check
    html_raw = HTML_PATH.read_text(encoding="utf-8")
    engines_js = _extract_js_engines(html_raw)
    v_start = html_raw.find("// REDCAP_VALIDATE_ENGINE_START")
    v_end = html_raw.find("// REDCAP_VALIDATE_ENGINE_END")
    assert v_start != -1 and v_end != -1 and v_end > v_start
    engines_js = engines_js + "\n" + html_raw[v_start:v_end]
    js_reg = td / "reg_parity.mjs"
    js_reg.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const [xmlPath, csvPath] = process.argv.slice(2);
const xmlTxt = fs.readFileSync(xmlPath, "utf-8");
const csvTxt = fs.readFileSync(csvPath, "utf-8");
const schema = globalThis.RedcapDictDiff.parseDictionaryAnyText(xmlTxt, "real", "real_cb_float.xml");
const ins = globalThis.RedcapEngine.inspectRedcapText(csvTxt, { filename: "r_export.csv", dictionary_schema: schema });
const conv = globalThis.RedcapEngine.convertRedcapText(csvTxt, {
  filename: "r_export.csv",
  dictionary_schema: schema,
  label_checkbox_headers: true,
  return_all_rows: true,
});
const val = globalThis.RedcapValidate.validateRedcapData(csvTxt, schema, { filename: "r_export.csv" });
process.stdout.write(JSON.stringify({ schema, ins, conv, val }));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(js_reg), str(xml_cb), str(r_csv)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js_out = json.loads(proc.stdout)
    jfmap = {f["variable_field_name"]: f for f in js_out["schema"]["fields"]}
    assert jfmap["height"]["text_validation_type_or_show_slider_number"] == "number"
    assert jfmap["race"]["choices_calculations_or_slider_labels"] == "1, Alpha | 2, Beta"
    assert js_out["ins"]["id_col"] == "record_id"
    assert js_out["ins"]["total_rows"] == 2
    assert js_out["ins"]["unique_records"] == 2
    assert js_out["conv"]["output_rows"] == 2
    assert js_out["conv"]["output_columns"] == py_conv["output_columns"]
    assert [r["record_id"] for r in js_out["conv"]["all_rows"]] == ["AAAA", "BBBB"]
    assert js_out["val"]["summary"] == py_val["summary"]


def test_duplicate_complete_and_labeled_stress(td: Path) -> None:
    """Comprehensive tests & 1,000-record stress test for duplicate 'Complete?' and labeled REDCap headers."""
    xml_p = td / "lbl_meta.xml"
    dict_p = td / "lbl_dict.csv"
    xml_p.write_text(DUMMY_METADATA_XML, encoding="utf-8")
    dict_p.write_text(DUMMY_DICT_CSV, encoding="utf-8")

    # Test A: Labeled 4-section longitudinal + repeating CSV with 4 identical "Complete?" headers
    labeled_csv = (
        "Record ID,Event Name,Repeat Instrument,Repeat Instance,"
        "Age (years),Sex,Complete?,"
        "Primary Diagnosis,Symptoms (choice=Chest pain),Symptoms (choice=Dyspnea),Complete?,"
        "Heart Rate (bpm),Systolic BP (mmHg),Complete?,"
        "Genetic Panel,Variant Detected,Complete?\n"
        "REC-001,Baseline,,,58,Male,Complete,,,,,,,,,,\n"
        "REC-001,Baseline,Clinical Details,1,,,,CAD,Checked,Unchecked,Complete,,,,,,\n"
        "REC-001,Baseline,Clinical Details,2,,,,HF,Unchecked,Checked,Unverified,,,,,,\n"
        "REC-001,Baseline,Vitals,1,,,,,,,,74,128,Complete,,,\n"
        "REC-001,Baseline,Vitals,2,,,,,,,,68,122,Incomplete,,,\n"
        "REC-001,Baseline,Genetic,1,,,,,,,,,,,Cardiomyopathy,MYBPC3,Complete\n"
        "REC-001,Follow-up,Vitals,1,,,,,,,,66,120,Complete,,,\n"
        "REC-002,Baseline,,,64,Female,Complete,,,,,,,,,,\n"
        "REC-002,Baseline,Clinical Details,1,,,,Arrhythmia,Checked,Checked,Complete,,,,,,\n"
        "REC-002,Baseline,Vitals,1,,,,,,,,82,136,Complete,,,\n"
    )
    lbl_p = td / "labeled_4sec.csv"
    lbl_p.write_text(labeled_csv, encoding="utf-8")

    expected_xml_event = [
        "Record ID",
        "Age (years)", "Sex", "Complete? (Demographics)",
        "Primary Diagnosis__Baseline_Clinical_Details_i1",
        "Symptoms (choice=Chest pain)__Baseline_Clinical_Details_i1",
        "Symptoms (choice=Dyspnea)__Baseline_Clinical_Details_i1",
        "Complete? (Clinical Details)__Baseline_Clinical_Details_i1",
        "Primary Diagnosis__Baseline_Clinical_Details_i2",
        "Symptoms (choice=Chest pain)__Baseline_Clinical_Details_i2",
        "Symptoms (choice=Dyspnea)__Baseline_Clinical_Details_i2",
        "Complete? (Clinical Details)__Baseline_Clinical_Details_i2",
        "Heart Rate (bpm)__Baseline_Vitals_i1", "Systolic BP (mmHg)__Baseline_Vitals_i1", "Complete? (Vitals)__Baseline_Vitals_i1",
        "Heart Rate (bpm)__Baseline_Vitals_i2", "Systolic BP (mmHg)__Baseline_Vitals_i2", "Complete? (Vitals)__Baseline_Vitals_i2",
        "Genetic Panel", "Variant Detected", "Complete? (Genetic)",
        "Heart Rate (bpm)__Follow_up_Vitals_i1", "Systolic BP (mmHg)__Follow_up_Vitals_i1", "Complete? (Vitals)__Follow_up_Vitals_i1",
    ]
    py_results: dict[str, dict] = {}
    for src, dpath in [("csv", None), ("dict", dict_p), ("xml", xml_p)]:
        for col_ord in ("field", "event"):
            res = convert_redcap(
                lbl_p,
                default_mode="wide",
                column_order=col_ord,
                dictionary_path=dpath,
                return_all_rows=True,
            )
            assert res["output_rows"] == res["unique_records_total"] == 2
            prev = convert_redcap(
                lbl_p,
                default_mode="wide",
                column_order=col_ord,
                dictionary_path=dpath,
                preview_limit=1,
            )
            assert prev["output_columns"] == res["output_columns"]
            assert len(res.get("disambiguated_headers", [])) == 4
            py_results[f"{src}:{col_ord}"] = res

            r0 = res["all_rows"][0]
            demo_comp = "Complete? (1)" if src == "csv" else ("Complete? (demographics)" if src == "dict" else "Complete? (Demographics)")
            assert r0[demo_comp] == "Complete"
            assert r0["Complete? (Clinical Details)__Baseline_Clinical_Details_i1"] == "Complete"
            assert r0["Complete? (Clinical Details)__Baseline_Clinical_Details_i2"] == "Unverified"
            assert r0["Complete? (Vitals)__Baseline_Vitals_i1"] == "Complete"
            assert r0["Complete? (Vitals)__Baseline_Vitals_i2"] == "Incomplete"
            assert r0["Complete? (Vitals)__Follow_up_Vitals_i1"] == "Complete"
            assert r0["Complete? (Genetic)"] == "Complete"

    assert py_results["xml:event"]["output_columns"] == expected_xml_event
    assert py_results["csv:event"]["output_columns"][3] == "Complete? (1)"
    assert py_results["dict:event"]["output_columns"][3] == "Complete? (demographics)"

    # Custom instrument_order (genetic before vitals) moves Complete? (Genetic) with Genetic!
    res_custom = convert_redcap(
        lbl_p,
        default_mode="wide",
        column_order="event",
        dictionary_path=xml_p,
        instrument_order=["demographics", "clinical_details", "genetic", "vitals"],
    )
    cc = res_custom["output_columns"]
    assert cc.index("Complete? (Genetic)") < cc.index("Heart Rate (bpm)__Baseline_Vitals_i1")
    assert cc.index("Genetic Panel") < cc.index("Complete? (Genetic)") < cc.index("Heart Rate (bpm)__Baseline_Vitals_i1")

    # Test B: Adversarial duplicate headers + blank Complete? + 12 repeating instances + Notes/Other/Survey Timestamp
    adv_lines = [
        "Record ID,Event Name,Repeat Instrument,Repeat Instance,Survey Timestamp,Age,Complete?,Survey Timestamp,Notes,Complete?,HR,Notes,Other,Other,Complete?,Blank Field,Complete?"
    ]
    adv_lines.append("R1,Baseline,,,2026-01-01 09:00,50,Complete,2026-01-01 09:10,StaticNote,Incomplete,,,,,,,")
    adv_lines.append("R1,Follow-up,,,2026-02-01 09:00,,Incomplete,,,,,,,,,,")
    for inst in range(1, 13):
        st = "Complete" if inst % 3 == 0 else ("Unverified" if inst % 2 == 0 else "Incomplete")
        adv_lines.append(f"R1,Baseline,Vitals,{inst},,,,,,,{60 + inst},VNote{inst},O1-{inst},O2-{inst},{st},,")
    adv_p = td / "adv_dup.csv"
    adv_p.write_text("\n".join(adv_lines) + "\n", encoding="utf-8")

    adv_res = convert_redcap(adv_p, default_mode="wide", column_order="event", return_all_rows=True)
    assert adv_res["output_rows"] == 1
    acols = adv_res["output_columns"]
    # Ensure ALL output column names are unique
    assert len(acols) == len(set(acols)), f"Duplicate output columns detected: {acols}"
    # Verify natural numeric sort i1..i12 for Vitals Complete?
    v_comp_cols = [c for c in acols if c.startswith("Complete? (Vitals)__Baseline_Vitals_")]
    assert v_comp_cols == [f"Complete? (Vitals)__Baseline_Vitals_i{i}" for i in range(1, 13)]
    ar0 = adv_res["all_rows"][0]
    assert ar0["Complete? (Vitals)__Baseline_Vitals_i1"] == "Incomplete"
    assert ar0["Complete? (Vitals)__Baseline_Vitals_i2"] == "Unverified"
    assert ar0["Complete? (Vitals)__Baseline_Vitals_i3"] == "Complete"
    assert ar0["Complete? (Vitals)__Baseline_Vitals_i12"] == "Complete"
    # Verify same-form duplicate "Other" stayed distinct and intact
    other_cols_i10 = [c for c in acols if c.startswith("Other (Vitals") and c.endswith("_i10")]
    assert len(other_cols_i10) == 2
    assert {ar0[c] for c in other_cols_i10} == {"O1-10", "O2-10"}
    # Round-trip Flatten -> Unpivot & XLSX integrity on Test A
    lbl_wide_csv = td / "lbl_wide.csv"
    convert_redcap(lbl_p, output_path=lbl_wide_csv, default_mode="wide", column_order="event", dictionary_path=xml_p)
    py_unp = unpivot_singleline(lbl_wide_csv, return_all_rows=True)
    assert py_unp["output_rows"] >= 6
    xlsx_bytes = build_converter_xlsx(py_results["xml:event"])
    _read_xlsx_sheet1_headers(xlsx_bytes)

    # Test C: 1,000-record / 10,000-row labeled scale stress test with 4 identical "Complete?" headers
    scale_lines = [labeled_csv.splitlines()[0]]
    template_rows = labeled_csv.splitlines()[1:8]  # 7 rows per record (REC-001)
    for n in range(1, 1001):
        rid = f"LBL-{n:04d}"
        for tr in template_rows:
            scale_lines.append(rid + tr[len("REC-001"):])
    scale_p = td / "labeled_scale_1000.csv"
    scale_p.write_text("\n".join(scale_lines) + "\n", encoding="utf-8")
    t0 = time.perf_counter()
    py_scale = convert_redcap(scale_p, default_mode="wide", column_order="event", dictionary_path=xml_p, return_all_rows=True)
    py_scale_ms = round((time.perf_counter() - t0) * 1000)
    assert py_scale["output_rows"] == py_scale["unique_records_total"] == 1000
    assert py_scale["output_columns"] == expected_xml_event
    assert py_scale["all_rows"][999]["Complete? (Vitals)__Baseline_Vitals_i2"] == "Incomplete"

    # Python-vs-JS parity across Test A, Test B, unpivot, and Test C
    engines_js = _extract_js_engines(HTML_PATH.read_text(encoding="utf-8"))
    js_dup = td / "dup_complete_parity.mjs"
    js_dup.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const [lblPath, xmlPath, dictPath, advPath, lblWidePath, scalePath] = process.argv.slice(2);
const lblTxt = fs.readFileSync(lblPath, "utf-8");
const xmlSchema = globalThis.RedcapDictDiff.parseDictionaryAnyText(fs.readFileSync(xmlPath, "utf-8"), "xml", "m.xml");
const dictSchema = globalThis.RedcapDictDiff.parseDictionaryAnyText(fs.readFileSync(dictPath, "utf-8"), "dict", "d.csv");
const advTxt = fs.readFileSync(advPath, "utf-8");
const lblWideTxt = fs.readFileSync(lblWidePath, "utf-8");
const scaleTxt = fs.readFileSync(scalePath, "utf-8");

const out = {};
for (const [src, sch] of [["csv", null], ["dict", dictSchema], ["xml", xmlSchema]]) {
  for (const colOrd of ["field", "event"]) {
    const r = globalThis.RedcapEngine.convertRedcapText(lblTxt, {
      filename: "labeled.csv",
      default_mode: "wide",
      column_order: colOrd,
      dictionary_schema: sch,
      return_all_rows: true,
    });
    out[src + ":" + colOrd] = { cols: r.output_columns, rows: r.all_rows, disamb: r.disambiguated_headers || [] };
  }
}
const rCustom = globalThis.RedcapEngine.convertRedcapText(lblTxt, {
  filename: "labeled.csv",
  default_mode: "wide",
  column_order: "event",
  dictionary_schema: xmlSchema,
  instrument_order: ["demographics", "clinical_details", "genetic", "vitals"],
});
const rAdv = globalThis.RedcapEngine.convertRedcapText(advTxt, {
  filename: "adv.csv",
  default_mode: "wide",
  column_order: "event",
  return_all_rows: true,
});
const rUnp = globalThis.RedcapEngine.unpivotSinglelineText(lblWideTxt, { filename: "lbl_wide.csv", return_all_rows: true });
const t0 = Date.now();
const rScale = globalThis.RedcapEngine.convertRedcapText(scaleTxt, {
  filename: "scale.csv",
  default_mode: "wide",
  column_order: "event",
  dictionary_schema: xmlSchema,
  return_all_rows: true,
});
const jsScaleMs = Date.now() - t0;

process.stdout.write(JSON.stringify({
  out,
  customCols: rCustom.output_columns,
  advCols: rAdv.output_columns,
  advRow0: rAdv.all_rows[0],
  unpRows: rUnp.output_rows,
  unpCols: rUnp.output_columns,
  scaleRows: rScale.output_rows,
  scaleCols: rScale.output_columns,
  scaleLastRow: rScale.all_rows[999],
  jsScaleMs,
}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(js_dup), str(lbl_p), str(xml_p), str(dict_p), str(adv_p), str(lbl_wide_csv), str(scale_p)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js_d = json.loads(proc.stdout)
    for k, py_r in py_results.items():
        assert js_d["out"][k]["cols"] == py_r["output_columns"], f"JS cols mismatch on {k}"
        assert js_d["out"][k]["rows"] == py_r["all_rows"], f"JS rows mismatch on {k}"
        assert js_d["out"][k]["disamb"] == py_r["disambiguated_headers"], f"JS disamb mismatch on {k}"
    assert js_d["customCols"] == res_custom["output_columns"]
    assert js_d["advCols"] == adv_res["output_columns"]
    assert js_d["advRow0"] == adv_res["all_rows"][0]
    assert js_d["unpCols"] == py_unp["output_columns"]
    assert js_d["unpRows"] == py_unp["output_rows"]
    assert js_d["scaleRows"] == 1000
    assert js_d["scaleCols"] == expected_xml_event
    assert js_d["scaleLastRow"] == py_scale["all_rows"][999]
    print(f"LABELED_COMPLETE_STRESS: rows=7000 records=1000 cols={len(expected_xml_event)} py_ms={py_scale_ms} js_ms={js_d['jsScaleMs']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-live-socket", action="store_true")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        test_canonical_ordering_all_sources(td)
        test_stress_csv_and_xml(td)
        test_unseen_realworld_regressions(td)
        test_duplicate_complete_and_labeled_stress(td)
        if args.require_live_socket:
            data_p = td / "redcap_dummy_data.csv"
            xml_p = td / "redcap_dummy_metadata.xml"
            data_p.write_text(DUMMY_DATA_CSV, encoding="utf-8")
            xml_p.write_text(DUMMY_METADATA_XML, encoding="utf-8")
            server, live_app, url = create_server(port=0, html_path=HTML_PATH)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                req = urllib.request.Request(
                    url + "api/preview",
                    data=json.dumps({
                        "input_path": str(data_p),
                        "dictionary_path": str(xml_p),
                        "default_mode": "wide",
                        "column_order": "event",
                        "preview_limit": 1,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Redcap-Token": live_app.token},
                    method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    live_res = json.loads(resp.read().decode("utf-8"))
                assert live_res["ordering_source"] == "metadata_xml"
                assert live_res["unique_records_total"] == 3
            finally:
                server.shutdown()
                server.server_close()
                live_app.cleanup()
                th.join(timeout=2)

    print("ALL CANONICAL ORDERING TESTS PASSED (XML/Dict/CSV + blank anchoring + preview parity + checkbox unpivot + custom order profiles + Python-vs-JS parity + HTTP + MCP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
