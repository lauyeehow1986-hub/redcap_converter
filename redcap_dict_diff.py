#!/usr/bin/env python3
"""Zero-dependency cross-database REDCap Data Dictionary diff engine and report generator.

Compares any two REDCap Data Dictionary CSV/TSV files (UI 18-column or API snake_case
exportMetadata formats, including legacy 15-17 column exports and Windows-1252 Excel CSVs).
Classifies differences into 4 severity tiers (critical, high, medium, low), detects
probable renamed variables, audits broken cross-field references (branching logic,
calculations, piping, checkboxes, dynamic action tags), and generates self-contained
HTML audit reports and audit-ready CSV deltas.

Requires only Python 3 standard library - no pip install, no PowerShell, no admin rights.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import html as _html
import io
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from redcap_flatten import _detect_delimiter, _open_text  # noqa: E402

CANONICAL_COLUMNS = [
    "variable_field_name",
    "form_name",
    "section_header",
    "field_type",
    "field_label",
    "choices_calculations_or_slider_labels",
    "field_note",
    "text_validation_type_or_show_slider_number",
    "text_validation_min",
    "text_validation_max",
    "identifier",
    "branching_logic",
    "required_field",
    "custom_alignment",
    "question_number",
    "matrix_group_name",
    "matrix_ranking",
    "field_annotation",
]

HEADER_SYNONYMS: dict[str, str] = {
    "variable_field_name": "variable_field_name",
    "field_name": "variable_field_name",
    "variable_name": "variable_field_name",
    "form_name": "form_name",
    "instrument_name": "form_name",
    "section_header": "section_header",
    "field_type": "field_type",
    "field_label": "field_label",
    "choices_calculations_or_slider_labels": "choices_calculations_or_slider_labels",
    "select_choices_or_calculations": "choices_calculations_or_slider_labels",
    "choices_calculations": "choices_calculations_or_slider_labels",
    "choices": "choices_calculations_or_slider_labels",
    "field_note": "field_note",
    "text_validation_type_or_show_slider_number": "text_validation_type_or_show_slider_number",
    "text_validation_or_show_slider_number": "text_validation_type_or_show_slider_number",
    "text_validation_type": "text_validation_type_or_show_slider_number",
    "text_validation_min": "text_validation_min",
    "text_validation_max": "text_validation_max",
    "identifier": "identifier",
    "branching_logic": "branching_logic",
    "branching_logic_show_field_only_if": "branching_logic",
    "required_field": "required_field",
    "custom_alignment": "custom_alignment",
    "question_number": "question_number",
    "question_number_surveys_only": "question_number",
    "matrix_group_name": "matrix_group_name",
    "matrix_ranking": "matrix_ranking",
    "field_annotation": "field_annotation",
    "action_tags": "field_annotation",
}

CHOICE_TYPES = {"radio", "dropdown", "checkbox"}
SAFE_TYPE_SWAPS = {
    ("radio", "dropdown"),
    ("dropdown", "radio"),
    ("text", "notes"),
    ("notes", "text"),
}
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}

SMART_VARIABLES = {
    "event-name",
    "event-label",
    "event-number",
    "previous-event-name",
    "previous-event-label",
    "next-event-name",
    "next-event-label",
    "first-event-name",
    "first-event-label",
    "last-event-name",
    "last-event-label",
    "arm-number",
    "arm-label",
    "current-instance",
    "previous-instance",
    "next-instance",
    "first-instance",
    "last-instance",
    "new-instance",
    "event-instance",
    "user-name",
    "user-fullname",
    "user-email",
    "user-dag-name",
    "user-dag-id",
    "user-dag-label",
    "user-role-id",
    "user-role-name",
    "user-role-label",
    "record-name",
    "record-dag-name",
    "record-dag-id",
    "record-dag-label",
    "is-form",
    "is-survey",
    "form-url",
    "form-link",
    "survey-url",
    "survey-link",
    "survey-queue-url",
    "survey-queue-link",
    "survey-time-completed",
    "survey-date-completed",
    "survey-duration",
    "survey-duration-completed",
    "survey-return-code",
    "redcap-base-url",
    "redcap-version",
    "redcap-version-url",
    "project-id",
    "project-title",
    "instrument-name",
    "instrument-label",
    "aggregate-min",
    "aggregate-max",
    "aggregate-mean",
    "aggregate-median",
    "aggregate-sum",
    "aggregate-count",
    "aggregate-stdev",
    "aggregate-unique",
    "calendar-url",
    "calendar-link",
    "today",
    "now",
    "now-time",
    "now-mdy",
    "now-dmy",
    "today-mdy",
    "today-dmy",
}

DYNAMIC_ACTION_TAGS = {"@CALCTEXT", "@CALCDATE", "@IF", "@DEFAULT", "@SETVALUE"}

DIFF_CSV_COLUMNS = [
    "severity",
    "change_type",
    "variable_name",
    "form_a",
    "form_b",
    "attribute",
    "old_value",
    "new_value",
    "choice_code",
    "related_variable",
    "impact_summary",
]

_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VAR_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _normalize_header(raw: str) -> str:
    cleaned = raw.lstrip("\ufeff").strip().lower()
    return re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")


def _norm_nl(val: str) -> str:
    return val.replace("\r\n", "\n").replace("\r", "\n")


def _round3(val: float) -> float:
    return math.floor(val * 1000.0 + 0.5 + 1e-12) / 1000.0


def _detect_delimiter_text(text: str, filename: str = "") -> str:
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        return dialect.delimiter
    except csv.Error:
        return "\t" if filename.lower().endswith(".tsv") else ","


def normalize_html_ws(text: str) -> str:
    """Strip HTML tags to spaces and collapse whitespace for formatting-tolerant comparison."""
    stripped = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", stripped).strip()


def parse_choices(raw: str) -> list[dict[str, Any]]:
    """Parse REDCap pipe-delimited 'code, label | ...' string into structured choice objects."""
    if not raw or not raw.strip():
        return []
    items: list[dict[str, Any]] = []
    for seg in raw.split("|"):
        s = seg.strip()
        if not s:
            continue
        if "," in s:
            code, label = s.split(",", 1)
            items.append({"code": code.strip(), "label": label.strip(), "index": len(items)})
        else:
            items.append({"code": s, "label": "", "index": len(items)})
    return items


def _is_ascii_alpha(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def _is_ascii_alnum(ch: str) -> bool:
    return _is_ascii_alpha(ch) or ("0" <= ch <= "9")


def parse_action_tags(annotation: str) -> tuple[dict[str, str], str]:
    """Parse REDCap @ACTION-TAGS and remaining free-text annotations deterministically."""
    text = annotation or ""
    n = len(text)
    i = 0
    tags: dict[str, str] = {}
    notes: list[str] = []

    while i < n:
        ch = text[i]
        is_tag_start = (
            ch == "@"
            and (i == 0 or not (_is_ascii_alnum(text[i - 1]) or text[i - 1] == "_"))
            and i + 1 < n
            and _is_ascii_alpha(text[i + 1])
        )
        if not is_tag_start:
            notes.append(ch)
            i += 1
            continue

        j = i + 1
        while j < n and (_is_ascii_alnum(text[j]) or text[j] in "_-"):
            j += 1
        tag_name = text[i:j].upper()

        val = ""
        if j < n and text[j] in ("=", "("):
            k = j
            if text[k] == "=":
                k += 1
                while k < n and text[k] in " \t":
                    k += 1
                if k < n and text[k] in ("'", '"', "("):
                    opener = text[k]
                    closer = ")" if opener == "(" else opener
                    depth = 1 if opener == "(" else 0
                    in_q = opener if opener in ("'", '"') else ""
                    k += 1
                    while k < n:
                        c = text[k]
                        if opener in ("'", '"'):
                            if c == "\\" and k + 1 < n:
                                k += 2
                                continue
                            if c == closer:
                                k += 1
                                break
                            k += 1
                        else:
                            if in_q:
                                if c == "\\" and k + 1 < n:
                                    k += 2
                                    continue
                                if c == in_q:
                                    in_q = ""
                            else:
                                if c in ("'", '"'):
                                    in_q = c
                                elif c == "(":
                                    depth += 1
                                elif c == ")":
                                    depth -= 1
                                    if depth == 0:
                                        k += 1
                                        break
                            k += 1
                else:
                    while k < n and not text[k].isspace():
                        k += 1
                val = text[j:k].strip()
                j = k
            else:
                depth = 0
                in_q = ""
                k = j
                while k < n:
                    c = text[k]
                    if in_q:
                        if c == "\\" and k + 1 < n:
                            k += 2
                            continue
                        if c == in_q:
                            in_q = ""
                    else:
                        if c in ("'", '"'):
                            in_q = c
                        elif c == "(":
                            depth += 1
                        elif c == ")":
                            depth -= 1
                            if depth == 0:
                                k += 1
                                break
                    k += 1
                val = text[j:k].strip()
                j = k

        tags[tag_name] = val
        i = j

    free_note = re.sub(r"\s+", " ", "".join(notes)).strip()
    return tags, free_note


def token_jaccard(a: str, b: str) -> float:
    ta = set(re.findall(r"[a-z0-9]+", normalize_html_ws(a).lower()))
    tb = set(re.findall(r"[a-z0-9]+", normalize_html_ws(b).lower()))
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def char_bigram_dice(a: str, b: str) -> float:
    sa = re.sub(r"[^a-z0-9]+", "", normalize_html_ws(a).lower())
    sb = re.sub(r"[^a-z0-9]+", "", normalize_html_ws(b).lower())
    if not sa and not sb:
        return 1.0
    if len(sa) < 2 or len(sb) < 2:
        return 1.0 if sa == sb else 0.0
    ca = Counter(sa[i : i + 2] for i in range(len(sa) - 1))
    cb = Counter(sb[i : i + 2] for i in range(len(sb) - 1))
    overlap = sum((ca & cb).values())
    total = (len(sa) - 1) + (len(sb) - 1)
    return (2.0 * overlap / total) if total else 0.0


def lcs_set(seq_a: list[str], seq_b: list[str]) -> set[str]:
    """Return elements belonging to a Longest Common Subsequence of seq_a and seq_b."""
    m, n = len(seq_a), len(seq_b)
    if m == 0 or n == 0:
        return set()
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        ai = seq_a[i]
        row_i = dp[i]
        row_next = dp[i + 1]
        for j in range(n - 1, -1, -1):
            if ai == seq_b[j]:
                row_i[j] = 1 + row_next[j + 1]
            else:
                row_i[j] = row_next[j] if row_next[j] >= row_i[j + 1] else row_i[j + 1]
    keep: set[str] = set()
    i = 0
    j = 0
    while i < m and j < n:
        if seq_a[i] == seq_b[j]:
            keep.add(seq_a[i])
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return keep


def parse_dictionary_csv(
    source: str | Path,
    label: str | None = None,
    is_text: bool = False,
) -> dict[str, Any]:
    """Parse a REDCap Data Dictionary CSV/TSV file or string into a normalized DictionarySchema."""
    if is_text:
        raw_text = str(source)
        if raw_text.startswith("\ufeff"):
            raw_text = raw_text[1:]
        delim = _detect_delimiter_text(raw_text, label or "")
        reader = csv.reader(io.StringIO(raw_text, newline=""), delimiter=delim)
        raw_table = list(reader)
        filename = label or "dictionary.csv"
    else:
        p = Path(source)
        if not p.is_file():
            raise FileNotFoundError(f"Dictionary file not found: {p}")
        delim = _detect_delimiter(p)
        with _open_text(p) as fh:
            raw_table = list(csv.reader(fh, delimiter=delim))
        filename = p.name

    if not raw_table:
        raise ValueError(f"Data dictionary '{filename}' is empty.")

    raw_headers = raw_table[0]
    norm_headers = [_normalize_header(h) for h in raw_headers]
    col_map: dict[str, int] = {}
    for idx, nh in enumerate(norm_headers):
        canon = HEADER_SYNONYMS.get(nh)
        if canon and canon not in col_map:
            col_map[canon] = idx

    required = ("variable_field_name", "form_name", "field_type")
    missing_req = [r for r in required if r not in col_map]
    if missing_req:
        raise ValueError(
            f"'{filename}' is missing required REDCap dictionary columns: {missing_req}. "
            f"Detected normalized headers: {norm_headers}"
        )

    warnings: list[str] = []
    fields: list[dict[str, Any]] = []
    seen_vars: set[str] = set()
    forms: list[str] = []
    forms_seen: set[str] = set()
    form_counters: dict[str, int] = {}

    for row_idx, row in enumerate(raw_table[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue

        rec: dict[str, Any] = {}
        for canon in CANONICAL_COLUMNS:
            cidx = col_map.get(canon)
            val = row[cidx] if (cidx is not None and cidx < len(row)) else ""
            rec[canon] = _norm_nl(val)

        var_name = rec["variable_field_name"].strip()
        if not var_name:
            warnings.append(f"Row {row_idx} skipped: blank variable_field_name.")
            continue

        rec["variable_field_name"] = var_name
        rec["form_name"] = rec["form_name"].strip()
        rec["field_type"] = rec["field_type"].strip().lower()

        if var_name in seen_vars:
            warnings.append(f"Duplicate variable_field_name '{var_name}' at row {row_idx} (kept first).")
            continue
        seen_vars.add(var_name)

        fname = rec["form_name"]
        if fname and fname not in forms_seen:
            forms_seen.add(fname)
            forms.append(fname)
        form_idx = form_counters.get(fname, 0) + 1
        form_counters[fname] = form_idx

        choices: list[dict[str, Any]] = []
        if rec["field_type"] in CHOICE_TYPES:
            choices = parse_choices(rec["choices_calculations_or_slider_labels"])
            seen_codes: set[str] = set()
            for ch in choices:
                if ch["code"] in seen_codes:
                    warnings.append(
                        f"Duplicate choice code '{ch['code']}' in field '{var_name}' ({label or filename})."
                    )
                seen_codes.add(ch["code"])

        tags, note_free = parse_action_tags(rec["field_annotation"])

        rec["row_index"] = len(fields) + 1
        rec["form_index"] = form_idx
        rec["choices"] = choices
        rec["action_tags"] = tags
        rec["annotation_note"] = note_free
        fields.append(rec)

    if not fields:
        raise ValueError(f"No valid field definitions found in '{filename}'.")

    display_label = (label or "").strip() or filename
    return {
        "schema_format": "redcap_csv_dictionary_v1",
        "label": display_label,
        "filename": filename,
        "detected_columns": [c for c in CANONICAL_COLUMNS if c in col_map],
        "field_count": len(fields),
        "form_count": len(forms),
        "record_id_field": fields[0]["variable_field_name"],
        "forms": forms,
        "fields": fields,
        "warnings": warnings,
        "project_metadata": None,
    }


def _xml_local(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    if ":" in tag:
        return tag.split(":", 1)[1]
    return tag


def _xml_attr(elem: Any, name: str) -> str:
    if elem is None:
        return ""
    attrib = elem.attrib
    if name in attrib:
        return _norm_nl(str(attrib[name]))
    for k, v in attrib.items():
        if _xml_local(k) == name:
            return _norm_nl(str(v))
    return ""


def _xml_text(elem: Any) -> str:
    if elem is None:
        return ""
    return _norm_nl("".join(elem.itertext())).strip()


def _bool_flag(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "y")


def parse_dictionary_xml(
    source: str | Path,
    label: str | None = None,
    is_text: bool = False,
) -> dict[str, Any]:
    """Parse a REDCap Metadata-Only CDISC ODM 1.3.1 XML file or string into normalized DictionarySchema v2."""
    if is_text:
        raw_text = str(source)
        filename = label or "project_metadata.xml"
    else:
        p = Path(source)
        if not p.is_file():
            raise FileNotFoundError(f"Dictionary XML file not found: {p}")
        with _open_text(p) as fh:
            raw_text = fh.read()
        filename = p.name

    if raw_text.startswith("\ufeff"):
        raw_text = raw_text[1:]

    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", raw_text, flags=re.IGNORECASE):
        raise ValueError("XML DOCTYPE/ENTITY declarations are rejected for security.")

    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML in '{filename}': {exc}") from exc

    study_el = None
    for ch in root:
        if _xml_local(ch.tag) == "Study":
            study_el = ch
            break
    if study_el is None:
        raise ValueError(f"'{filename}' does not appear to be a CDISC ODM XML file (missing <Study>).")

    gv_el = None
    mdv_el = None
    for ch in study_el:
        loc = _xml_local(ch.tag)
        if loc == "GlobalVariables" and gv_el is None:
            gv_el = ch
        elif loc == "MetaDataVersion":
            mdv_el = ch

    if mdv_el is None:
        raise ValueError(f"'{filename}' is missing <MetaDataVersion> inside <Study>.")

    warnings: list[str] = []
    study_name = ""
    is_longitudinal = False
    has_repeating = False
    record_autonumbering = False
    secondary_unique_field = ""
    custom_record_label = ""
    missing_data_codes_raw = ""
    repeating_events: list[dict[str, str]] = []
    repeating_instruments: list[dict[str, str]] = []
    surveys: dict[str, dict[str, Any]] = {}
    alerts: list[dict[str, Any]] = []
    data_quality_rules: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    languages: list[str] = []

    if gv_el is not None:
        for child in gv_el:
            loc = _xml_local(child.tag)
            txt = _xml_text(child)
            if loc == "StudyName":
                study_name = txt
            elif loc == "IsLongitudinal":
                is_longitudinal = _bool_flag(txt)
            elif loc == "HasRepeatingInstrumentsOrEvents":
                has_repeating = _bool_flag(txt)
            elif loc == "RecordAutonumberingEnabled":
                record_autonumbering = _bool_flag(txt)
            elif loc == "SecondaryUniqueField":
                secondary_unique_field = txt
            elif loc == "CustomRecordLabel":
                custom_record_label = txt
            elif loc == "MissingDataCodes":
                missing_data_codes_raw = txt
            elif loc == "RepeatingInstrumentsAndEvents":
                for sub in child.iter():
                    sloc = _xml_local(sub.tag)
                    if sloc == "RepeatingEvent":
                        uev = (_xml_attr(sub, "UniqueEventName") or _xml_attr(sub, "unique_event_name")).strip()
                        clbl = (_xml_attr(sub, "CustomLabel") or _xml_attr(sub, "custom_label")).strip()
                        if uev:
                            repeating_events.append({"unique_event_name": uev, "custom_label": clbl})
                    elif sloc == "RepeatingInstrument":
                        uev = (_xml_attr(sub, "UniqueEventName") or _xml_attr(sub, "unique_event_name")).strip()
                        rinst = (
                            _xml_attr(sub, "RepeatInstrument")
                            or _xml_attr(sub, "FormName")
                            or _xml_attr(sub, "form_name")
                        ).strip()
                        clbl = (_xml_attr(sub, "CustomLabel") or _xml_attr(sub, "custom_label")).strip()
                        if rinst:
                            repeating_instruments.append(
                                {"unique_event_name": uev, "form_name": rinst, "custom_label": clbl}
                            )
            elif loc == "SurveysGroup":
                for sub in child.iter():
                    if _xml_local(sub.tag) == "Surveys":
                        sform = (_xml_attr(sub, "form_name") or _xml_attr(sub, "FormName")).strip()
                        if sform:
                            stitle = (_xml_attr(sub, "title") or _xml_attr(sub, "Title")).strip()
                            sen = _xml_attr(sub, "survey_enabled")
                            surveys[sform] = {
                                "form_name": sform,
                                "title": stitle,
                                "survey_enabled": True if sen == "" else _bool_flag(sen),
                            }
            elif loc == "AlertsGroup":
                for sub in child.iter():
                    if _xml_local(sub.tag) in ("Alerts", "Alert"):
                        atitle = (_xml_attr(sub, "alert_title") or _xml_attr(sub, "title")).strip()
                        acond = (_xml_attr(sub, "alert_condition") or _xml_attr(sub, "condition")).strip()
                        asubj = (_xml_attr(sub, "email_subject") or _xml_attr(sub, "subject")).strip()
                        aen = _xml_attr(sub, "alert_enabled")
                        if atitle or acond or asubj:
                            alerts.append(
                                {
                                    "alert_title": atitle or f"alert_{len(alerts) + 1}",
                                    "alert_condition": acond,
                                    "email_subject": asubj,
                                    "alert_enabled": True if aen == "" else _bool_flag(aen),
                                }
                            )
            elif loc == "DataQualityRulesGroup":
                for sub in child.iter():
                    if _xml_local(sub.tag) in ("DataQualityRules", "Rule"):
                        rname = (_xml_attr(sub, "rule_name") or _xml_attr(sub, "name")).strip()
                        rlogic = (_xml_attr(sub, "rule_logic") or _xml_attr(sub, "logic")).strip()
                        rrt = _xml_attr(sub, "real_time_execution")
                        if rname or rlogic:
                            data_quality_rules.append(
                                {
                                    "rule_name": rname or f"rule_{len(data_quality_rules) + 1}",
                                    "rule_logic": rlogic,
                                    "real_time_execution": _bool_flag(rrt) if rrt else False,
                                }
                            )
            elif loc == "ReportsGroup":
                for sub in child.iter():
                    if _xml_local(sub.tag) in ("Reports", "Report"):
                        rtitle = (_xml_attr(sub, "title") or _xml_attr(sub, "report_title")).strip()
                        rlim = (_xml_attr(sub, "limiter_logic") or _xml_attr(sub, "limiter")).strip()
                        if rtitle:
                            reports.append({"title": rtitle, "limiter_logic": rlim})
            elif loc == "MultiLanguageManagement":
                for sub in child.iter():
                    if _xml_local(sub.tag) in ("Languages", "Language"):
                        lname = (_xml_attr(sub, "name") or _xml_attr(sub, "language") or _xml_text(sub)).strip()
                        if lname and lname not in languages:
                            languages.append(lname)

    # MetaDataVersion sub-elements
    form_defs: list[Any] = []
    study_event_defs: list[Any] = []
    item_group_defs: dict[str, Any] = {}
    item_defs: list[Any] = []
    codelists: dict[str, list[tuple[str, str]]] = {}
    codelist_cb_choices: dict[str, str] = {}
    protocol_event_order: dict[str, int] = {}

    for child in mdv_el:
        loc = _xml_local(child.tag)
        if loc == "Protocol":
            for p_idx, pref in enumerate(child):
                if _xml_local(pref.tag) == "StudyEventRef":
                    se_oid = _xml_attr(pref, "StudyEventOID").strip()
                    ord_s = _xml_attr(pref, "OrderNumber").strip()
                    if se_oid:
                        protocol_event_order[se_oid] = int(ord_s) if ord_s.isdigit() else (100000 + p_idx)
        elif loc == "StudyEventDef":
            study_event_defs.append(child)
        elif loc == "FormDef":
            form_defs.append(child)
        elif loc == "ItemGroupDef":
            ig_oid = _xml_attr(child, "OID").strip()
            if ig_oid:
                item_group_defs[ig_oid] = child
        elif loc == "ItemDef":
            item_defs.append(child)
        elif loc == "CodeList":
            cl_oid = _xml_attr(child, "OID").strip()
            if cl_oid:
                cb_attr = _xml_attr(child, "CheckboxChoices").strip()
                if cb_attr:
                    codelist_cb_choices[cl_oid] = " | ".join(
                        p.strip() for p in cb_attr.split("|") if p.strip()
                    )
                cl_items: list[tuple[str, str]] = []
                for cli in child:
                    if _xml_local(cli.tag) == "CodeListItem":
                        cval = _xml_attr(cli, "CodedValue").strip()
                        clabel = ""
                        for sub in cli:
                            if _xml_local(sub.tag) == "Decode":
                                for tt in sub:
                                    if _xml_local(tt.tag) == "TranslatedText":
                                        clabel = _xml_text(tt)
                                        break
                                break
                        cl_items.append((cval, clabel))
                codelists[cl_oid] = cl_items

    form_oid_to_name: dict[str, str] = {}
    form_labels: dict[str, str] = {}
    forms_declared: list[str] = []
    forms_declared_seen: set[str] = set()
    ig_oid_to_form: dict[str, str] = {}
    ordered_item_oids: list[str] = []
    item_oid_to_form: dict[str, str] = {}

    for fd in form_defs:
        f_oid = _xml_attr(fd, "OID").strip()
        f_name = (_xml_attr(fd, "FormName") or _xml_attr(fd, "Name") or f_oid).strip()
        f_label = (_xml_attr(fd, "Name") or f_name).strip()
        if f_oid:
            form_oid_to_name[f_oid] = f_name
        if f_name and f_name not in form_labels:
            form_labels[f_name] = f_label
        if f_name and f_name not in forms_declared_seen:
            forms_declared_seen.add(f_name)
            forms_declared.append(f_name)
        for sub in fd:
            if _xml_local(sub.tag) == "ItemGroupRef":
                ig_oid = _xml_attr(sub, "ItemGroupOID").strip()
                if ig_oid:
                    if ig_oid not in ig_oid_to_form:
                        ig_oid_to_form[ig_oid] = f_name
                    ig_el = item_group_defs.get(ig_oid)
                    if ig_el is not None:
                        for iref in ig_el:
                            if _xml_local(iref.tag) == "ItemRef":
                                i_oid = _xml_attr(iref, "ItemOID").strip()
                                if i_oid:
                                    if i_oid not in item_oid_to_form:
                                        item_oid_to_form[i_oid] = f_name
                                    ordered_item_oids.append(i_oid)

    # Also capture ItemGroupDefs not linked from a FormDef
    for ig_oid, ig_el in item_group_defs.items():
        f_name = (_xml_attr(ig_el, "FormName") or ig_oid_to_form.get(ig_oid, "")).strip()
        for iref in ig_el:
            if _xml_local(iref.tag) == "ItemRef":
                i_oid = _xml_attr(iref, "ItemOID").strip()
                if i_oid:
                    if f_name and i_oid not in item_oid_to_form:
                        item_oid_to_form[i_oid] = f_name
                    if i_oid not in ordered_item_oids:
                        ordered_item_oids.append(i_oid)

    if protocol_event_order:
        study_event_defs_sorted = [
            sed
            for _, sed in sorted(
                enumerate(study_event_defs),
                key=lambda pair: (protocol_event_order.get(_xml_attr(pair[1], "OID").strip(), 999999), pair[0]),
            )
        ]
    else:
        study_event_defs_sorted = study_event_defs

    events: list[dict[str, Any]] = []
    arms_map: dict[str, str] = {}
    arms: list[dict[str, str]] = []
    event_form_mappings: dict[str, list[str]] = {}
    for sed in study_event_defs_sorted:
        e_oid = _xml_attr(sed, "OID").strip()
        uev = (_xml_attr(sed, "UniqueEventName") or _xml_attr(sed, "Name") or e_oid).strip()
        ename = (_xml_attr(sed, "EventName") or _xml_attr(sed, "Name") or uev).strip()
        arm_num = (_xml_attr(sed, "ArmNum") or "1").strip()
        arm_name = (_xml_attr(sed, "ArmName") or f"Arm {arm_num}").strip()
        if arm_num not in arms_map:
            arms_map[arm_num] = arm_name
            arms.append({"arm_num": arm_num, "arm_name": arm_name})
        raw_form_refs: list[tuple[int, int, Any]] = []
        for fref_idx, sub in enumerate(sed):
            if _xml_local(sub.tag) == "FormRef":
                ord_s = _xml_attr(sub, "OrderNumber").strip()
                raw_form_refs.append((int(ord_s) if ord_s.isdigit() else 999999, fref_idx, sub))
        raw_form_refs.sort(key=lambda t: (t[0], t[1]))
        mapped_forms: list[str] = []
        mapped_seen: set[str] = set()
        for _, _, sub in raw_form_refs:
            f_oid = _xml_attr(sub, "FormOID").strip()
            fname = (form_oid_to_name.get(f_oid) or _xml_attr(sub, "FormName").strip() or f_oid).strip()
            if fname and fname not in mapped_seen:
                mapped_seen.add(fname)
                mapped_forms.append(fname)
        events.append(
            {
                "unique_event_name": uev,
                "event_name": ename,
                "arm_num": arm_num,
                "arm_name": arm_name,
                "day_offset": _xml_attr(sed, "DayOffset").strip(),
                "offset_min": _xml_attr(sed, "OffsetMin").strip(),
                "offset_max": _xml_attr(sed, "OffsetMax").strip(),
                "forms": mapped_forms,
            }
        )
        event_form_mappings[uev] = mapped_forms

    if len(events) > 1 or len(arms) > 1:
        is_longitudinal = True
    if repeating_events or repeating_instruments:
        has_repeating = True

    order_rank = {oid: idx for idx, oid in enumerate(ordered_item_oids)}
    if order_rank:
        indexed_items = list(enumerate(item_defs))
        indexed_items.sort(key=lambda pair: (order_rank.get(_xml_attr(pair[1], "OID").strip(), 99999999), pair[0]))
        item_defs_sorted = [pair[1] for pair in indexed_items]
    else:
        item_defs_sorted = item_defs

    fields: list[dict[str, Any]] = []
    fields_by_var: dict[str, dict[str, Any]] = {}
    forms: list[str] = []
    forms_seen: set[str] = set()
    form_counters: dict[str, int] = {}

    for it in item_defs_sorted:
        oid = _xml_attr(it, "OID").strip()
        var_name = (_xml_attr(it, "Variable") or _xml_attr(it, "Name") or oid).strip()
        if not var_name:
            continue
        frm = (_xml_attr(it, "FormName") or item_oid_to_form.get(oid, "")).strip()
        ftype = _xml_attr(it, "FieldType").strip().lower()
        if not ftype:
            ftype = "text"
        elif ftype == "select":
            ftype = "dropdown"
        elif ftype == "textarea":
            ftype = "notes"

        # Skip synthetic REDCap <form>_complete status fields
        if frm and var_name == f"{frm}_complete" and (oid == f"{frm}_complete" or ftype in ("", "radio", "dropdown", "select")):
            continue

        # Question / Field Label
        field_label = ""
        cl_oid = ""
        vmin = ""
        vmax = ""
        for sub in it:
            sloc = _xml_local(sub.tag)
            if sloc == "Question":
                for tt in sub:
                    if _xml_local(tt.tag) == "TranslatedText":
                        field_label = _xml_text(tt)
                        break
            elif sloc == "CodeListRef" and not cl_oid:
                cl_oid = _xml_attr(sub, "CodeListOID").strip()
            elif sloc == "RangeCheck":
                comp = _xml_attr(sub, "Comparator").strip().upper()
                cval = ""
                for cv in sub:
                    if _xml_local(cv.tag) == "CheckValue":
                        cval = _xml_text(cv)
                        break
                if comp in ("GE", "GT") and cval and not vmin:
                    vmin = cval
                elif comp in ("LE", "LT") and cval and not vmax:
                    vmax = cval

        # Checkbox multi-ItemDef deduplication
        if var_name in fields_by_var:
            existing = fields_by_var[var_name]
            if existing["field_type"] == "checkbox" and ftype == "checkbox":
                if not existing["choices"] and "___" in oid:
                    cb_code = oid.split("___", 1)[1].strip()
                    existing["choices"].append({"code": cb_code, "label": field_label, "index": len(existing["choices"])})
                    existing["choices_calculations_or_slider_labels"] = " | ".join(
                        f"{c['code']}, {c['label']}" if c["label"] else c["code"] for c in existing["choices"]
                    )
                continue
            warnings.append(f"Duplicate variable '{var_name}' in XML '{filename}' (kept first).")
            continue

        # Choices / Calc / Slider
        choices_raw = ""
        if ftype in ("calc", "sql"):
            choices_raw = _xml_attr(it, "Calculation").strip()
        elif ftype == "slider":
            choices_raw = _xml_attr(it, "SliderLabels").strip()
        elif ftype == "checkbox":
            cb_attr = codelist_cb_choices.get(cl_oid, "") or _xml_attr(it, "CheckboxChoices").strip()
            if cb_attr:
                choices_raw = " | ".join(p.strip() for p in cb_attr.split("|") if p.strip())
            elif cl_oid and cl_oid in codelists:
                choices_raw = " | ".join(f"{c}, {lbl}" if lbl else c for c, lbl in codelists[cl_oid])
            elif "___" in oid:
                cb_code = oid.split("___", 1)[1].strip()
                choices_raw = f"{cb_code}, {field_label}" if field_label else cb_code
        elif ftype in ("radio", "dropdown"):
            if cl_oid and cl_oid in codelists:
                choices_raw = " | ".join(f"{c}, {lbl}" if lbl else c for c, lbl in codelists[cl_oid])
            else:
                choices_raw = (_xml_attr(it, "SelectChoices") or _xml_attr(it, "CheckboxChoices")).strip()

        vtype = _xml_attr(it, "TextValidationType").strip()
        if vtype.lower() == "int":
            vtype = "integer"
        elif vtype.lower() == "float":
            vtype = "number"
        if ftype == "slider" and not vtype:
            if _bool_flag(_xml_attr(it, "ShowSliderNumber")):
                vtype = "y"
        elif ftype == "dropdown" and not vtype:
            if _bool_flag(_xml_attr(it, "Autocomplete")):
                vtype = "autocomplete"

        id_flag = "y" if _bool_flag(_xml_attr(it, "Identifier")) else ""
        req_flag = "y" if _bool_flag(_xml_attr(it, "RequiredField")) else ""
        annotation_raw = _xml_attr(it, "FieldAnnotation").strip()

        if frm and frm not in forms_seen:
            forms_seen.add(frm)
            forms.append(frm)
        form_idx = form_counters.get(frm, 0) + 1
        form_counters[frm] = form_idx

        choices = parse_choices(choices_raw) if ftype in CHOICE_TYPES else []
        if ftype in CHOICE_TYPES:
            seen_codes: set[str] = set()
            for ch in choices:
                if ch["code"] in seen_codes:
                    warnings.append(f"Duplicate choice code '{ch['code']}' in field '{var_name}' ({label or filename}).")
                seen_codes.add(ch["code"])

        tags, note_free = parse_action_tags(annotation_raw)

        rec: dict[str, Any] = {
            "variable_field_name": var_name,
            "form_name": frm,
            "section_header": _xml_attr(it, "SectionHeader"),
            "field_type": ftype,
            "field_label": field_label,
            "choices_calculations_or_slider_labels": choices_raw,
            "field_note": _xml_attr(it, "FieldNote"),
            "text_validation_type_or_show_slider_number": vtype,
            "text_validation_min": vmin,
            "text_validation_max": vmax,
            "identifier": id_flag,
            "branching_logic": _xml_attr(it, "BranchingLogic"),
            "required_field": req_flag,
            "custom_alignment": _xml_attr(it, "CustomAlignment"),
            "question_number": _xml_attr(it, "QuestionNumber"),
            "matrix_group_name": _xml_attr(it, "MatrixGroupName"),
            "matrix_ranking": "y" if _bool_flag(_xml_attr(it, "MatrixRanking")) else _xml_attr(it, "MatrixRanking").strip(),
            "field_annotation": annotation_raw,
            "row_index": len(fields) + 1,
            "form_index": form_idx,
            "choices": choices,
            "action_tags": tags,
            "annotation_note": note_free,
        }
        fields.append(rec)
        fields_by_var[var_name] = rec

    for frm in forms_declared:
        if frm not in forms_seen:
            forms_seen.add(frm)
            forms.append(frm)

    if not fields:
        raise ValueError(f"No valid field definitions found in XML '{filename}'.")

    display_label = (label or "").strip() or filename
    return {
        "schema_format": "redcap_odm_xml_v1",
        "label": display_label,
        "filename": filename,
        "detected_columns": list(CANONICAL_COLUMNS),
        "field_count": len(fields),
        "form_count": len(forms),
        "record_id_field": fields[0]["variable_field_name"],
        "forms": forms,
        "fields": fields,
        "warnings": warnings,
        "project_metadata": {
            "study_name": study_name,
            "is_longitudinal": is_longitudinal,
            "has_repeating": has_repeating,
            "record_autonumbering": record_autonumbering,
            "secondary_unique_field": secondary_unique_field,
            "custom_record_label": custom_record_label,
            "arms": arms,
            "events": events,
            "event_form_mappings": event_form_mappings,
            "form_labels": form_labels,
            "repeating_events": repeating_events,
            "repeating_instruments": repeating_instruments,
            "missing_data_codes": parse_choices(missing_data_codes_raw),
            "surveys": surveys,
            "alerts": alerts,
            "data_quality_rules": data_quality_rules,
            "reports": reports,
            "languages": languages,
        },
    }


def parse_dictionary_any(
    source: str | Path,
    label: str | None = None,
    is_text: bool = False,
) -> dict[str, Any]:
    """Auto-detect CSV/TSV Data Dictionary vs CDISC ODM XML Metadata file/text and parse."""
    if is_text:
        txt = str(source).lstrip("\ufeff").lstrip()
        if txt.startswith("<") or (label and str(label).lower().endswith(".xml")):
            return parse_dictionary_xml(source, label=label, is_text=True)
        return parse_dictionary_csv(source, label=label, is_text=True)

    p = Path(source)
    if p.suffix.lower() == ".xml":
        return parse_dictionary_xml(p, label=label, is_text=False)
    if not p.is_file():
        raise FileNotFoundError(f"Dictionary file not found: {p}")
    with _open_text(p) as fh:
        head = fh.read(512).lstrip("\ufeff").lstrip()
    if head.startswith("<"):
        return parse_dictionary_xml(p, label=label, is_text=False)
    return parse_dictionary_csv(p, label=label, is_text=False)


def _match_probable_renames(
    removed_fields: list[dict[str, Any]],
    added_fields: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    candidates: list[tuple[float, str, str, dict[str, Any], dict[str, Any], list[str]]] = []
    for fa in removed_fields:
        va = fa["variable_field_name"]
        ta = fa["field_type"]
        ca = fa["choices"]
        ca_labels = " ".join(c["label"] for c in ca)
        for fb in added_fields:
            vb = fb["variable_field_name"]
            tb = fb["field_type"]
            cb = fb["choices"]
            cb_labels = " ".join(c["label"] for c in cb)

            if ta == tb:
                type_score = 0.25
                type_reason = f"same field_type ({tb})"
            elif (ta, tb) in SAFE_TYPE_SWAPS:
                type_score = 0.15
                type_reason = f"compatible field_type ({ta} -> {tb})"
            else:
                type_score = 0.0
                type_reason = ""

            label_sim = token_jaccard(fa["field_label"], fb["field_label"])
            both_choice = ta in CHOICE_TYPES and tb in CHOICE_TYPES
            if both_choice:
                choice_sim = token_jaccard(ca_labels, cb_labels)
                choice_score = 0.20 * choice_sim
            else:
                choice_sim = 1.0 if (not fa["choices_calculations_or_slider_labels"].strip() and not fb["choices_calculations_or_slider_labels"].strip()) else 0.0
                choice_score = 0.20 if choice_sim == 1.0 else 0.0

            form_score = 0.10 if (fa["form_name"] and fa["form_name"] == fb["form_name"]) else 0.0
            name_sim = max(
                token_jaccard(va.replace("_", " "), vb.replace("_", " ")),
                char_bigram_dice(va, vb),
            )
            name_score = 0.05 * name_sim

            total = type_score + 0.40 * label_sim + choice_score + form_score + name_score
            if total < 0.60:
                continue
            if not (label_sim >= 0.45 or (both_choice and choice_sim >= 0.70 and len(ca) > 0 and len(cb) > 0)):
                continue

            reasons: list[str] = []
            if type_reason:
                reasons.append(type_reason)
            if label_sim >= 0.45:
                reasons.append(f"label similarity {int(label_sim * 100)}%")
            if both_choice and choice_sim >= 0.50:
                reasons.append(f"choice similarity {int(choice_sim * 100)}%")
            if form_score > 0:
                reasons.append(f"same form ({fb['form_name']})")
            if name_sim >= 0.30:
                reasons.append("similar variable name")

            candidates.append((total, va, vb, fa, fb, reasons))

    candidates.sort(key=lambda item: (-round(item[0], 6), item[1], item[2]))
    used_old: set[str] = set()
    used_new: set[str] = set()
    renames: list[dict[str, Any]] = []
    for score, va, vb, fa, fb, reasons in candidates:
        if va in used_old or vb in used_new:
            continue
        used_old.add(va)
        used_new.add(vb)
        renames.append(
            {
                "old_variable": va,
                "new_variable": vb,
                "form_a": fa["form_name"],
                "form_b": fb["form_name"],
                "field_type_a": fa["field_type"],
                "field_type_b": fb["field_type"],
                "score": _round3(score),
                "reasons": reasons,
            }
        )
    return renames


def _parse_bound(val: str) -> tuple[str, float | str] | None:
    s = val.strip()
    if not s:
        return None
    if _NUM_RE.match(s):
        try:
            num = float(s)
            if math.isfinite(num):
                return ("num", num)
        except ValueError:
            pass
    if _DATE_ISO_RE.match(s):
        return ("date", s)
    return ("str", s)


def _compare_bound(attr: str, va: str, vb: str) -> tuple[str, str, str]:
    """Compare text_validation_min or text_validation_max, returning (severity, change_type, summary)."""
    is_min = attr == "text_validation_min"
    pa = _parse_bound(va)
    pb = _parse_bound(vb)
    if pa is None and pb is not None:
        return ("critical", "validation_bounds_tightened", f"Added validation {'minimum' if is_min else 'maximum'} bound '{vb}'")
    if pa is not None and pb is None:
        return ("medium", "validation_bounds_relaxed", f"Removed validation {'minimum' if is_min else 'maximum'} bound '{va}'")
    if pa is not None and pb is not None and pa[0] == pb[0] and pa[0] in ("num", "date"):
        a_val, b_val = pa[1], pb[1]
        if a_val == b_val:
            return ("low", "validation_bounds_formatting", f"Reformatted bound text ('{va}' -> '{vb}')")
        tightened = (b_val > a_val) if is_min else (b_val < a_val)  # type: ignore[operator]
        if tightened:
            return ("critical", "validation_bounds_tightened", f"Tightened validation {'min' if is_min else 'max'} from '{va}' to '{vb}'")
        return ("medium", "validation_bounds_relaxed", f"Relaxed validation {'min' if is_min else 'max'} from '{va}' to '{vb}'")
    return ("high", "validation_bounds_changed", f"Changed {attr} from '{va}' to '{vb}'")


def _val_category(vtype: str) -> str:
    v = vtype.strip().lower()
    if not v:
        return ""
    if v.startswith("datetime"):
        return "datetime"
    if v.startswith("date"):
        return "date"
    if v.startswith("time"):
        return "time"
    if v == "integer" or v.startswith("number"):
        return "numeric"
    return v


def _extract_action_tag_logic_strings(field: dict[str, Any]) -> list[tuple[str, str]]:
    """Return [(source_attribute, text_to_scan)] for dynamic action tags containing REDCap references."""
    out: list[tuple[str, str]] = []
    for tag, payload in field["action_tags"].items():
        if tag in DYNAMIC_ACTION_TAGS and payload:
            out.append((f"field_annotation ({tag})", payload))
    return out


def _scan_broken_references(
    schema_a: dict[str, Any],
    schema_b: dict[str, Any],
) -> list[dict[str, Any]]:
    fields_a_map = {f["variable_field_name"]: f for f in schema_a["fields"]}
    fields_b_map = {f["variable_field_name"]: f for f in schema_b["fields"]}
    valid_complete = {f"{frm}_complete" for frm in schema_b["forms"] if frm}

    code_sets_b: dict[str, set[str]] = {}
    for vname, fb in fields_b_map.items():
        if fb["field_type"] == "checkbox":
            code_sets_b[vname] = {c["code"] for c in fb["choices"]}

    seen_refs: set[tuple[str, str, str]] = set()
    broken: list[dict[str, Any]] = []

    def _record_broken(
        src_field: dict[str, Any],
        src_attr: str,
        raw_ref: str,
        target_var: str,
        missing_code: str,
        reason: str,
    ) -> None:
        key = (src_field["variable_field_name"], src_attr, raw_ref)
        if key in seen_refs:
            return
        seen_refs.add(key)
        status = "newly_broken" if target_var in fields_a_map else "missing_in_target"
        broken.append(
            {
                "source_variable": src_field["variable_field_name"],
                "source_form": src_field["form_name"],
                "source_attribute": src_attr,
                "target_reference": raw_ref,
                "target_variable": target_var,
                "missing_choice_code": missing_code,
                "status": status,
                "reason": reason,
            }
        )

    bracket_re = re.compile(r"\[([^\[\]]+)\]")
    embed_re = re.compile(r"\{([a-z][a-z0-9_]*)(?::[^}; \r\n]+)?\}")

    for fb in schema_b["fields"]:
        contexts: list[tuple[str, str, bool]] = []
        if fb["branching_logic"].strip():
            contexts.append(("branching_logic", fb["branching_logic"], True))
        if fb["field_type"] in ("calc", "sql") and fb["choices_calculations_or_slider_labels"].strip():
            contexts.append(("choices_calculations_or_slider_labels", fb["choices_calculations_or_slider_labels"], True))
        for attr_tag, payload in _extract_action_tag_logic_strings(fb):
            contexts.append((attr_tag, payload, True))
        for text_attr in ("field_label", "section_header", "field_note"):
            if fb[text_attr].strip():
                contexts.append((text_attr, fb[text_attr], False))

        for src_attr, txt, is_strict_logic in contexts:
            for m in bracket_re.finditer(txt):
                end_pos = m.end()
                rest = txt[end_pos:]
                if rest.lstrip().startswith("["):
                    continue

                inner = m.group(1).strip()
                if not inner:
                    continue

                raw_ref = f"[{inner}]"
                cb_match = re.match(r"^([A-Za-z0-9_]+)\(([^()]+)\)(?::[A-Za-z0-9_-]+)?$", inner)
                if cb_match:
                    var_name = cb_match.group(1).strip()
                    cb_code = cb_match.group(2).strip()
                    if not _VAR_TOKEN_RE.match(var_name):
                        continue
                    if var_name in valid_complete:
                        continue
                    if var_name not in fields_b_map:
                        _record_broken(
                            fb,
                            src_attr,
                            raw_ref,
                            var_name,
                            cb_code,
                            f"References missing checkbox variable '{var_name}'",
                        )
                    else:
                        target_f = fields_b_map[var_name]
                        if target_f["field_type"] != "checkbox":
                            _record_broken(
                                fb,
                                src_attr,
                                raw_ref,
                                var_name,
                                cb_code,
                                f"Checkbox syntax '({cb_code})' points to '{var_name}' whose type is '{target_f['field_type']}'",
                            )
                        elif cb_code not in code_sets_b.get(var_name, set()):
                            _record_broken(
                                fb,
                                src_attr,
                                raw_ref,
                                var_name,
                                cb_code,
                                f"Checkbox choice code '{cb_code}' no longer exists on '{var_name}'",
                            )
                    continue

                base = inner.split(":", 1)[0].strip()
                base_lower = base.lower()
                if base_lower in SMART_VARIABLES or "-" in base:
                    continue
                if not _VAR_TOKEN_RE.match(base):
                    continue
                if base.isdigit():
                    continue
                if base in valid_complete:
                    continue

                if not is_strict_logic:
                    is_piping_candidate = (
                        base in fields_a_map
                        or ":" in inner
                        or ("_" in base and not base.startswith("_"))
                    )
                    if not is_piping_candidate:
                        continue

                if base not in fields_b_map:
                    _record_broken(
                        fb,
                        src_attr,
                        raw_ref,
                        base,
                        "",
                        f"References variable '{base}' which does not exist in target dictionary",
                    )

            for em in embed_re.finditer(txt):
                var_name = em.group(1).strip()
                if var_name in valid_complete or var_name in SMART_VARIABLES:
                    continue
                if var_name not in fields_b_map:
                    _record_broken(
                        fb,
                        src_attr,
                        em.group(0),
                        var_name,
                        "",
                        f"Embedded field reference '{em.group(0)}' does not exist in target dictionary",
                    )

    broken.sort(key=lambda b: (b["source_form"], b["source_variable"], b["source_attribute"], b["target_reference"]))
    return broken


def _diff_project_metadata(
    schema_a: dict[str, Any],
    schema_b: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    pm_a = schema_a.get("project_metadata")
    pm_b = schema_b.get("project_metadata")
    counts = {"events_added": 0, "events_removed": 0, "repeating_changes_count": 0}
    if not pm_a or not pm_b:
        return [], counts

    pchanges: list[dict[str, Any]] = []

    def add_pc(
        severity: str,
        change_type: str,
        scope: str,
        target_name: str,
        old_val: str,
        new_val: str,
        impact: str,
        form_a: str = "",
        form_b: str = "",
    ) -> None:
        pchanges.append(
            {
                "severity": severity,
                "change_type": change_type,
                "scope": scope,
                "target_name": target_name,
                "form_a": form_a,
                "form_b": form_b,
                "old_value": old_val,
                "new_value": new_val,
                "impact_summary": impact,
            }
        )

    # Project settings
    if pm_a["is_longitudinal"] != pm_b["is_longitudinal"]:
        add_pc(
            "critical",
            "project_longitudinal_changed",
            "project_setting",
            "is_longitudinal",
            "longitudinal" if pm_a["is_longitudinal"] else "classic",
            "longitudinal" if pm_b["is_longitudinal"] else "classic",
            "Longitudinal vs. Classic project mode changed; alters event keys and export grain.",
        )
    if pm_a["secondary_unique_field"] != pm_b["secondary_unique_field"]:
        add_pc(
            "high",
            "project_setting_changed",
            "project_setting",
            "secondary_unique_field",
            pm_a["secondary_unique_field"],
            pm_b["secondary_unique_field"],
            "Secondary unique identifier field changed across databases.",
        )
    if pm_a["record_autonumbering"] != pm_b["record_autonumbering"]:
        add_pc(
            "low",
            "project_setting_changed",
            "project_setting",
            "record_autonumbering",
            str(pm_a["record_autonumbering"]).lower(),
            str(pm_b["record_autonumbering"]).lower(),
            "Record auto-numbering setting changed.",
        )
    if pm_a["custom_record_label"] != pm_b["custom_record_label"]:
        add_pc(
            "low",
            "project_setting_changed",
            "project_setting",
            "custom_record_label",
            pm_a["custom_record_label"],
            pm_b["custom_record_label"],
            "Custom record label piping template changed.",
        )

    # Missing Data Codes
    mdc_a = {c["code"]: c["label"] for c in pm_a.get("missing_data_codes", [])}
    mdc_b = {c["code"]: c["label"] for c in pm_b.get("missing_data_codes", [])}
    other_mdc_norm = {c: normalize_html_ws(lbl).lower() for c, lbl in mdc_a.items()}
    for code, la in mdc_a.items():
        if code not in mdc_b:
            add_pc(
                "critical",
                "missing_code_removed",
                "missing_data_codes",
                code,
                f"{code}, {la}",
                "",
                f"Missing data code '{code}' ('{la}') removed; historical exports carrying '{code}' may fail validation.",
            )
        elif la != mdc_b[code]:
            lb = mdc_b[code]
            lb_norm = normalize_html_ws(lb).lower()
            swapped = any(oc != code and ol == lb_norm for oc, ol in other_mdc_norm.items())
            sim = max(token_jaccard(la, lb), char_bigram_dice(la, lb))
            if swapped or sim < 0.45:
                add_pc(
                    "critical",
                    "missing_code_recoded",
                    "missing_data_codes",
                    code,
                    f"{code}, {la}",
                    f"{code}, {lb}",
                    f"Missing data code '{code}' changed meaning ('{la}' -> '{lb}').",
                )
            else:
                add_pc(
                    "medium",
                    "missing_code_label_edited",
                    "missing_data_codes",
                    code,
                    f"{code}, {la}",
                    f"{code}, {lb}",
                    f"Missing data code '{code}' label updated ('{la}' -> '{lb}').",
                )
    for code, lb in mdc_b.items():
        if code not in mdc_a:
            add_pc(
                "medium",
                "missing_code_added",
                "missing_data_codes",
                code,
                "",
                f"{code}, {lb}",
                f"Added missing data code '{code}, {lb}'.",
            )

    # Arms
    arms_a = {a["arm_num"]: a["arm_name"] for a in pm_a.get("arms", [])}
    arms_b = {a["arm_num"]: a["arm_name"] for a in pm_b.get("arms", [])}
    for anum, aname in arms_a.items():
        if anum not in arms_b:
            add_pc("critical", "arm_removed", "arm", f"arm_{anum}", aname, "", f"Study Arm {anum} ('{aname}') removed.")
        elif aname != arms_b[anum]:
            add_pc("low", "arm_renamed", "arm", f"arm_{anum}", aname, arms_b[anum], f"Arm {anum} renamed.")
    for anum, aname in arms_b.items():
        if anum not in arms_a:
            add_pc("medium", "arm_added", "arm", f"arm_{anum}", "", aname, f"Study Arm {anum} ('{aname}') added.")

    # Events & Event-Form designations
    ev_a = {e["unique_event_name"]: e for e in pm_a.get("events", [])}
    ev_b = {e["unique_event_name"]: e for e in pm_b.get("events", [])}
    for uev, ea in ev_a.items():
        if uev not in ev_b:
            counts["events_removed"] += 1
            add_pc(
                "critical",
                "event_removed",
                "event",
                uev,
                f"{ea['event_name']} (Arm {ea['arm_num']})",
                "",
                f"Unique event '{uev}' exists in baseline but is absent in target.",
            )
    for uev, eb in ev_b.items():
        if uev not in ev_a:
            counts["events_added"] += 1
            add_pc(
                "medium",
                "event_added",
                "event",
                uev,
                "",
                f"{eb['event_name']} (Arm {eb['arm_num']})",
                f"Added unique event '{uev}' in target database.",
            )
        else:
            ea = ev_a[uev]
            if ea["arm_num"] != eb["arm_num"]:
                add_pc(
                    "critical",
                    "event_arm_changed",
                    "event",
                    uev,
                    f"Arm {ea['arm_num']}",
                    f"Arm {eb['arm_num']}",
                    f"Event '{uev}' moved from Arm {ea['arm_num']} to Arm {eb['arm_num']}.",
                )
            meta_a = f"{ea['event_name']} [offset={ea['day_offset']},-{ea['offset_min']}/+{ea['offset_max']}]"
            meta_b = f"{eb['event_name']} [offset={eb['day_offset']},-{eb['offset_min']}/+{eb['offset_max']}]"
            if meta_a != meta_b:
                add_pc("low", "event_metadata_changed", "event", uev, meta_a, meta_b, f"Event '{uev}' name or scheduling offset changed.")

            fa_list = ea.get("forms", [])
            fb_list = eb.get("forms", [])
            fa_set = set(fa_list)
            fb_set = set(fb_list)
            for frm in fa_list:
                if frm not in fb_set:
                    add_pc(
                        "critical",
                        "event_form_removed",
                        "event_form_mapping",
                        f"{uev} -> {frm}",
                        frm,
                        "",
                        f"Form '{frm}' is no longer designated for event '{uev}'; existing event records for '{frm}' cannot import.",
                        form_a=frm,
                    )
            for frm in fb_list:
                if frm not in fa_set:
                    add_pc(
                        "medium",
                        "event_form_added",
                        "event_form_mapping",
                        f"{uev} -> {frm}",
                        "",
                        frm,
                        f"Form '{frm}' newly designated for event '{uev}'.",
                        form_b=frm,
                    )

    # Repeating Events
    rep_ev_a = {r["unique_event_name"]: r["custom_label"] for r in pm_a.get("repeating_events", [])}
    rep_ev_b = {r["unique_event_name"]: r["custom_label"] for r in pm_b.get("repeating_events", [])}
    for uev, clbl in rep_ev_a.items():
        if uev not in rep_ev_b:
            counts["repeating_changes_count"] += 1
            add_pc(
                "critical",
                "repeating_config_removed",
                "repeating_event",
                uev,
                clbl or "enabled",
                "",
                f"Repeating event configuration removed from '{uev}'; multi-instance event rows will be rejected or collapsed.",
            )
        elif clbl != rep_ev_b[uev]:
            counts["repeating_changes_count"] += 1
            add_pc("low", "repeating_label_changed", "repeating_event", uev, clbl, rep_ev_b[uev], f"Repeating event custom label changed on '{uev}'.")
    for uev, clbl in rep_ev_b.items():
        if uev not in rep_ev_a:
            counts["repeating_changes_count"] += 1
            add_pc(
                "high",
                "repeating_config_added",
                "repeating_event",
                uev,
                "",
                clbl or "enabled",
                f"Event '{uev}' configured as repeating in target database.",
            )

    # Repeating Instruments
    rep_in_a = {(r["unique_event_name"], r["form_name"]): r["custom_label"] for r in pm_a.get("repeating_instruments", [])}
    rep_in_b = {(r["unique_event_name"], r["form_name"]): r["custom_label"] for r in pm_b.get("repeating_instruments", [])}
    for (uev, frm), clbl in rep_in_a.items():
        tname = f"{uev} / {frm}" if uev else frm
        if (uev, frm) not in rep_in_b:
            counts["repeating_changes_count"] += 1
            add_pc(
                "critical",
                "repeating_config_removed",
                "repeating_instrument",
                tname,
                clbl or "enabled",
                "",
                f"Repeating instrument designation removed from '{tname}'; multi-instance rows cannot be stored cleanly.",
                form_a=frm,
            )
        elif clbl != rep_in_b[(uev, frm)]:
            counts["repeating_changes_count"] += 1
            add_pc(
                "low",
                "repeating_label_changed",
                "repeating_instrument",
                tname,
                clbl,
                rep_in_b[(uev, frm)],
                f"Repeating instrument custom label changed for '{tname}'.",
                form_a=frm,
                form_b=frm,
            )
    for (uev, frm), clbl in rep_in_b.items():
        if (uev, frm) not in rep_in_a:
            tname = f"{uev} / {frm}" if uev else frm
            counts["repeating_changes_count"] += 1
            add_pc(
                "high",
                "repeating_config_added",
                "repeating_instrument",
                tname,
                "",
                clbl or "enabled",
                f"Instrument '{tname}' enabled as repeating in target database.",
                form_b=frm,
            )

    # Surveys
    surv_a = pm_a.get("surveys", {})
    surv_b = pm_b.get("surveys", {})
    for frm in sorted(set(surv_a) | set(surv_b)):
        sa = surv_a.get(frm)
        sb = surv_b.get(frm)
        en_a = bool(sa and sa.get("survey_enabled"))
        en_b = bool(sb and sb.get("survey_enabled"))
        if en_a != en_b:
            add_pc(
                "high",
                "survey_status_changed",
                "survey",
                frm,
                "enabled" if en_a else "disabled",
                "enabled" if en_b else "disabled",
                f"Survey status on form '{frm}' {'enabled' if en_b else 'disabled'}.",
                form_a=frm if sa else "",
                form_b=frm if sb else "",
            )
        elif en_a and en_b and sa.get("title", "") != sb.get("title", ""):
            add_pc(
                "low",
                "survey_setting_changed",
                "survey",
                frm,
                sa.get("title", ""),
                sb.get("title", ""),
                f"Survey title updated on form '{frm}'.",
                form_a=frm,
                form_b=frm,
            )

    # Alerts
    al_a = {a["alert_title"]: a for a in pm_a.get("alerts", [])}
    al_b = {a["alert_title"]: a for a in pm_b.get("alerts", [])}
    for title in sorted(set(al_a) | set(al_b)):
        if title not in al_b:
            add_pc("high", "alert_removed", "alert", title, al_a[title]["alert_condition"] or "enabled", "", f"Alert '{title}' removed.")
        elif title not in al_a:
            add_pc("medium", "alert_added", "alert", title, "", al_b[title]["alert_condition"] or "enabled", f"Alert '{title}' added.")
        else:
            aa, ab = al_a[title], al_b[title]
            sig_a = f"cond={aa['alert_condition']} | subj={aa['email_subject']} | en={aa['alert_enabled']}"
            sig_b = f"cond={ab['alert_condition']} | subj={ab['email_subject']} | en={ab['alert_enabled']}"
            if sig_a != sig_b:
                add_pc("high", "alert_changed", "alert", title, sig_a, sig_b, f"Alert '{title}' trigger, subject, or enabled state modified.")

    # Data Quality Rules
    dq_a = {r["rule_name"]: r for r in pm_a.get("data_quality_rules", [])}
    dq_b = {r["rule_name"]: r for r in pm_b.get("data_quality_rules", [])}
    for rname in sorted(set(dq_a) | set(dq_b)):
        if rname not in dq_b:
            add_pc("high", "dq_rule_removed", "data_quality_rule", rname, dq_a[rname]["rule_logic"], "", f"Data Quality rule '{rname}' removed.")
        elif rname not in dq_a:
            add_pc("medium", "dq_rule_added", "data_quality_rule", rname, "", dq_b[rname]["rule_logic"], f"Data Quality rule '{rname}' added.")
        else:
            ra, rb = dq_a[rname], dq_b[rname]
            sig_a = f"{ra['rule_logic']} [rt={ra['real_time_execution']}]"
            sig_b = f"{rb['rule_logic']} [rt={rb['real_time_execution']}]"
            if sig_a != sig_b:
                add_pc("high", "dq_rule_changed", "data_quality_rule", rname, sig_a, sig_b, f"Data Quality rule '{rname}' logic or real-time setting modified.")

    # Reports
    rep_a = {r["title"]: r for r in pm_a.get("reports", [])}
    rep_b = {r["title"]: r for r in pm_b.get("reports", [])}
    for rtitle in sorted(set(rep_a) | set(rep_b)):
        if rtitle not in rep_b:
            add_pc("low", "report_removed", "report", rtitle, rep_a[rtitle]["limiter_logic"], "", f"Report '{rtitle}' removed.")
        elif rtitle not in rep_a:
            add_pc("low", "report_added", "report", rtitle, "", rep_b[rtitle]["limiter_logic"], f"Report '{rtitle}' added.")
        elif rep_a[rtitle]["limiter_logic"] != rep_b[rtitle]["limiter_logic"]:
            add_pc("low", "report_changed", "report", rtitle, rep_a[rtitle]["limiter_logic"], rep_b[rtitle]["limiter_logic"], f"Report '{rtitle}' filter logic changed.")

    # Multi-Language Management (MLM) Languages
    langs_a = set(pm_a.get("languages", []))
    langs_b = set(pm_b.get("languages", []))
    for lang in sorted(langs_a - langs_b):
        add_pc("high", "mlm_language_removed", "language", lang, lang, "", f"MLM language '{lang}' removed.")
    for lang in sorted(langs_b - langs_a):
        add_pc("medium", "mlm_language_added", "language", lang, "", lang, f"MLM language '{lang}' added.")

    pchanges.sort(key=lambda p: (SEVERITY_RANK[p["severity"]], p["scope"], p["target_name"], p["change_type"]))
    return pchanges, counts


def diff_dictionaries(
    schema_a: dict[str, Any],
    schema_b: dict[str, Any],
    ignore_whitespace_html: bool = False,
    ignore_same_form_reorder: bool = False,
) -> dict[str, Any]:
    """Compare two normalized DictionarySchema dicts and return a complete DiffResult."""
    fields_a_map = {f["variable_field_name"]: f for f in schema_a["fields"]}
    fields_b_map = {f["variable_field_name"]: f for f in schema_b["fields"]}

    removed_vars = [f["variable_field_name"] for f in schema_a["fields"] if f["variable_field_name"] not in fields_b_map]
    added_vars = [f["variable_field_name"] for f in schema_b["fields"] if f["variable_field_name"] not in fields_a_map]
    common_vars = [f["variable_field_name"] for f in schema_b["fields"] if f["variable_field_name"] in fields_a_map]

    removed_fields = [fields_a_map[v] for v in removed_vars]
    added_fields = [fields_b_map[v] for v in added_vars]

    probable_renames = _match_probable_renames(removed_fields, added_fields)
    rename_by_old = {r["old_variable"]: r for r in probable_renames}
    rename_by_new = {r["new_variable"]: r for r in probable_renames}

    changes: list[dict[str, Any]] = []

    def add_change(
        severity: str,
        change_type: str,
        variable_name: str,
        form_a: str,
        form_b: str,
        attribute: str,
        old_value: str,
        new_value: str,
        impact_summary: str,
        choice_code: str = "",
        related_variable: str = "",
    ) -> None:
        changes.append(
            {
                "severity": severity,
                "change_type": change_type,
                "variable_name": variable_name,
                "form_a": form_a,
                "form_b": form_b,
                "attribute": attribute,
                "old_value": old_value,
                "new_value": new_value,
                "choice_code": choice_code,
                "related_variable": related_variable,
                "impact_summary": impact_summary,
            }
        )

    # 1. Record ID check
    rec_a = schema_a["record_id_field"]
    rec_b = schema_b["record_id_field"]
    if rec_a != rec_b:
        add_change(
            "critical",
            "record_id_changed",
            rec_b,
            schema_a["fields"][0]["form_name"],
            schema_b["fields"][0]["form_name"],
            "variable_field_name",
            rec_a,
            rec_b,
            f"Primary record ID variable changed from '{rec_a}' to '{rec_b}'; cross-database record linkage will fail unless mapped.",
            related_variable=rec_a,
        )

    # 2. Form-level changes
    forms_a_set = set(schema_a["forms"])
    forms_b_set = set(schema_b["forms"])
    forms_removed = [frm for frm in schema_a["forms"] if frm not in forms_b_set]
    forms_added = [frm for frm in schema_b["forms"] if frm not in forms_a_set]

    for frm in forms_removed:
        cnt = sum(1 for f in schema_a["fields"] if f["form_name"] == frm)
        add_change(
            "high",
            "form_removed",
            "",
            frm,
            "",
            "form_name",
            frm,
            "",
            f"Form '{frm}' ({cnt} fields) present in {schema_a['label']} is absent in {schema_b['label']}.",
        )
    for frm in forms_added:
        cnt = sum(1 for f in schema_b["fields"] if f["form_name"] == frm)
        add_change(
            "medium",
            "form_added",
            "",
            "",
            frm,
            "form_name",
            "",
            frm,
            f"New form '{frm}' ({cnt} fields) exists only in {schema_b['label']}.",
        )

    # 3. Removed & Added fields
    for fa in removed_fields:
        va = fa["variable_field_name"]
        ren = rename_by_old.get(va)
        rel = ren["new_variable"] if ren else ""
        summary = (
            f"Deleted from {schema_b['label']} — probable rename to '{rel}' ({int(ren['score'] * 100)}% match)."
            if ren
            else f"Variable '{va}' ({fa['field_type']}) exists in {schema_a['label']} but is missing from {schema_b['label']}."
        )
        add_change(
            "critical",
            "field_removed",
            va,
            fa["form_name"],
            "",
            "variable_field_name",
            f"{fa['field_type']}: {normalize_html_ws(fa['field_label'])[:120]}",
            "",
            summary,
            related_variable=rel,
        )

    for fb in added_fields:
        vb = fb["variable_field_name"]
        ren = rename_by_new.get(vb)
        rel = ren["old_variable"] if ren else ""
        summary = (
            f"Added in {schema_b['label']} — probable rename from '{rel}' ({int(ren['score'] * 100)}% match)."
            if ren
            else f"New variable '{vb}' ({fb['field_type']}) added in {schema_b['label']}."
        )
        add_change(
            "medium",
            "field_added",
            vb,
            "",
            fb["form_name"],
            "variable_field_name",
            "",
            f"{fb['field_type']}: {normalize_html_ws(fb['field_label'])[:120]}",
            summary,
            related_variable=rel,
        )

    # 4. Attribute diffs for common fields
    modified_vars: set[str] = set()
    for vname in common_vars:
        fa = fields_a_map[vname]
        fb = fields_b_map[vname]
        frm_a = fa["form_name"]
        frm_b = fb["form_name"]
        before_len = len(changes)

        # 4a. Form move
        if frm_a != frm_b:
            add_change(
                "high",
                "field_moved_form",
                vname,
                frm_a,
                frm_b,
                "form_name",
                frm_a,
                frm_b,
                f"Field moved from form '{frm_a}' to '{frm_b}'; check event designations and repeating instruments.",
            )

        # 4b. Field type
        ta, tb = fa["field_type"], fb["field_type"]
        if ta != tb:
            if (ta, tb) in SAFE_TYPE_SWAPS:
                add_change(
                    "medium",
                    "field_type_changed_safe",
                    vname,
                    frm_a,
                    frm_b,
                    "field_type",
                    ta,
                    tb,
                    f"Compatible field type change ({ta} -> {tb}); underlying storage format is preserved.",
                )
            else:
                add_change(
                    "critical",
                    "field_type_changed_breaking",
                    vname,
                    frm_a,
                    frm_b,
                    "field_type",
                    ta,
                    tb,
                    f"Breaking field type change ({ta} -> {tb}); existing data cannot be cleanly imported/merged across databases.",
                )

        # 4c. Choices / Calc / Slider
        raw_ca = fa["choices_calculations_or_slider_labels"]
        raw_cb = fb["choices_calculations_or_slider_labels"]
        if ta in CHOICE_TYPES and tb in CHOICE_TYPES:
            ca_list = fa["choices"]
            cb_list = fb["choices"]
            ca_map: dict[str, dict[str, Any]] = {}
            for item in ca_list:
                if item["code"] not in ca_map:
                    ca_map[item["code"]] = item
            cb_map: dict[str, dict[str, Any]] = {}
            for item in cb_list:
                if item["code"] not in cb_map:
                    cb_map[item["code"]] = item

            other_labels_norm = {
                c["code"]: normalize_html_ws(c["label"]).lower() for c in ca_list
            }
            has_checkbox = ta == "checkbox" or tb == "checkbox"

            for item_a in ca_list:
                code = item_a["code"]
                if code not in cb_map:
                    extra = f" Deleting checkbox option permanently drops '{vname}___{code}' data." if has_checkbox else ""
                    add_change(
                        "critical",
                        "choice_code_removed",
                        vname,
                        frm_a,
                        frm_b,
                        "choices_calculations_or_slider_labels",
                        f"{code}, {item_a['label']}",
                        "",
                        f"Choice code '{code}' ('{item_a['label']}') removed.{extra}",
                        choice_code=code,
                    )
                else:
                    la = item_a["label"]
                    lb = cb_map[code]["label"]
                    if la != lb:
                        if normalize_html_ws(la).lower() == normalize_html_ws(lb).lower():
                            if not ignore_whitespace_html:
                                add_change(
                                    "low",
                                    "choice_label_formatting",
                                    vname,
                                    frm_a,
                                    frm_b,
                                    "choices_calculations_or_slider_labels",
                                    f"{code}, {la}",
                                    f"{code}, {lb}",
                                    f"Whitespace/HTML formatting change on choice code '{code}'.",
                                    choice_code=code,
                                )
                        else:
                            lb_norm = normalize_html_ws(lb).lower()
                            swapped = any(
                                oc != code and ol == lb_norm for oc, ol in other_labels_norm.items()
                            )
                            sim = max(token_jaccard(la, lb), char_bigram_dice(la, lb))
                            if swapped or sim < 0.45:
                                add_change(
                                    "critical",
                                    "choice_code_recoded",
                                    vname,
                                    frm_a,
                                    frm_b,
                                    "choices_calculations_or_slider_labels",
                                    f"{code}, {la}",
                                    f"{code}, {lb}",
                                    f"Choice code '{code}' changed meaning ('{la}' -> '{lb}'); causes silent data corruption if raw values are merged.",
                                    choice_code=code,
                                )
                            else:
                                add_change(
                                    "medium",
                                    "choice_label_edited",
                                    vname,
                                    frm_a,
                                    frm_b,
                                    "choices_calculations_or_slider_labels",
                                    f"{code}, {la}",
                                    f"{code}, {lb}",
                                    f"Choice code '{code}' label updated ('{la}' -> '{lb}') with same underlying code.",
                                    choice_code=code,
                                )

            for item_b in cb_list:
                code = item_b["code"]
                if code not in ca_map:
                    add_change(
                        "medium",
                        "choice_code_added",
                        vname,
                        frm_a,
                        frm_b,
                        "choices_calculations_or_slider_labels",
                        "",
                        f"{code}, {item_b['label']}",
                        f"New choice option '{code}, {item_b['label']}' added.",
                        choice_code=code,
                    )

            codes_a_order = [c["code"] for c in ca_list]
            codes_b_order = [c["code"] for c in cb_list]
            if (
                set(codes_a_order) == set(codes_b_order)
                and codes_a_order != codes_b_order
                and all(ca_map[c]["label"] == cb_map[c]["label"] for c in ca_map)
            ):
                add_change(
                    "low",
                    "choice_order_changed",
                    vname,
                    frm_a,
                    frm_b,
                    "choices_calculations_or_slider_labels",
                    " | ".join(codes_a_order),
                    " | ".join(codes_b_order),
                    "Choice display sequence changed while preserving all codes and labels.",
                )
        else:
            if raw_ca.strip() != raw_cb.strip():
                if ta in ("calc", "sql") or tb in ("calc", "sql"):
                    add_change(
                        "high",
                        "calculation_changed",
                        vname,
                        frm_a,
                        frm_b,
                        "choices_calculations_or_slider_labels",
                        raw_ca.strip(),
                        raw_cb.strip(),
                        f"{'SQL query' if 'sql' in (ta, tb) else 'Calculated formula'} modified.",
                    )
                elif ta == "slider" or tb == "slider":
                    add_change(
                        "low",
                        "slider_labels_changed",
                        vname,
                        frm_a,
                        frm_b,
                        "choices_calculations_or_slider_labels",
                        raw_ca.strip(),
                        raw_cb.strip(),
                        "Slider anchor labels changed.",
                    )
                else:
                    add_change(
                        "medium",
                        "choices_or_calc_changed",
                        vname,
                        frm_a,
                        frm_b,
                        "choices_calculations_or_slider_labels",
                        raw_ca.strip(),
                        raw_cb.strip(),
                        "Choices/calculations column value changed alongside field type change.",
                    )

        # 4d. PHI Identifier flag
        id_a = fa["identifier"].strip().lower() == "y"
        id_b = fb["identifier"].strip().lower() == "y"
        if id_a != id_b:
            add_change(
                "critical",
                "identifier_phi_changed",
                vname,
                frm_a,
                frm_b,
                "identifier",
                "y" if id_a else "",
                "y" if id_b else "",
                f"PHI Identifier flag {'enabled' if id_b else 'removed'}; impacts de-identified exports and HIPAA/PDPA compliance.",
            )

        # 4e. Validation type / slider display / dropdown autocomplete
        va_val = fa["text_validation_type_or_show_slider_number"].strip()
        vb_val = fb["text_validation_type_or_show_slider_number"].strip()
        if va_val != vb_val:
            if tb == "slider" or (tb == "dropdown" and {va_val.lower(), vb_val.lower()} <= {"", "autocomplete"}):
                add_change(
                    "low",
                    "validation_ui_option_changed",
                    vname,
                    frm_a,
                    frm_b,
                    "text_validation_type_or_show_slider_number",
                    va_val,
                    vb_val,
                    "UI option (slider number display or dropdown autocomplete) changed.",
                )
            elif _val_category(va_val) in ("date", "datetime", "time") and _val_category(va_val) == _val_category(vb_val):
                add_change(
                    "critical",
                    "validation_format_mismatch",
                    vname,
                    frm_a,
                    frm_b,
                    "text_validation_type_or_show_slider_number",
                    va_val,
                    vb_val,
                    f"Date/time format mismatch ('{va_val}' vs '{vb_val}'); breaks cross-database parsing and imports.",
                )
            elif vb_val == "" or (va_val.lower() == "integer" and vb_val.lower().startswith("number")):
                add_change(
                    "medium",
                    "validation_relaxed",
                    vname,
                    frm_a,
                    frm_b,
                    "text_validation_type_or_show_slider_number",
                    va_val,
                    vb_val,
                    f"Text validation relaxed from '{va_val}' to '{vb_val or 'none'}'.",
                )
            else:
                add_change(
                    "critical",
                    "validation_tightened_or_incompatible",
                    vname,
                    frm_a,
                    frm_b,
                    "text_validation_type_or_show_slider_number",
                    va_val,
                    vb_val,
                    f"Text validation changed from '{va_val or 'none'}' to '{vb_val}'; existing values may fail validation.",
                )

        # 4f. Validation min & max bounds
        for bound_attr in ("text_validation_min", "text_validation_max"):
            ba = fa[bound_attr].strip()
            bb = fb[bound_attr].strip()
            if ba != bb:
                sev, ctype, bsum = _compare_bound(bound_attr, ba, bb)
                add_change(sev, ctype, vname, frm_a, frm_b, bound_attr, ba, bb, bsum)

        # 4g. Branching logic
        bla = fa["branching_logic"].strip()
        blb = fb["branching_logic"].strip()
        bl_differs = (
            re.sub(r"\s+", " ", bla) != re.sub(r"\s+", " ", blb)
            if ignore_whitespace_html
            else bla != blb
        )
        if bl_differs:
            add_change(
                "high",
                "branching_logic_changed",
                vname,
                frm_a,
                frm_b,
                "branching_logic",
                bla,
                blb,
                "Branching logic expression modified; affects field visibility and data completeness.",
            )

        # 4h. Required field
        req_a = fa["required_field"].strip().lower() == "y"
        req_b = fb["required_field"].strip().lower() == "y"
        if req_a != req_b:
            add_change(
                "high",
                "required_changed",
                vname,
                frm_a,
                frm_b,
                "required_field",
                "y" if req_a else "",
                "y" if req_b else "",
                f"Required flag {'enabled' if req_b else 'removed'}.",
            )

        # 4i. Field annotation & action tags
        if fa["action_tags"] != fb["action_tags"]:
            tags_a = fa["action_tags"]
            tags_b = fb["action_tags"]
            all_tag_names = sorted(set(tags_a) | set(tags_b))
            tag_notes: list[str] = []
            for tname in all_tag_names:
                if tname not in tags_a:
                    tag_notes.append(f"+{tname}{tags_b[tname]}")
                elif tname not in tags_b:
                    tag_notes.append(f"-{tname}{tags_a[tname]}")
                elif tags_a[tname] != tags_b[tname]:
                    tag_notes.append(f"~{tname}: {tags_a[tname]} -> {tags_b[tname]}")
            add_change(
                "high",
                "action_tags_changed",
                vname,
                frm_a,
                frm_b,
                "field_annotation",
                fa["field_annotation"].strip(),
                fb["field_annotation"].strip(),
                f"Action tag changes: {'; '.join(tag_notes)}",
            )
        elif fa["annotation_note"] != fb["annotation_note"] and not ignore_whitespace_html:
            add_change(
                "low",
                "annotation_note_changed",
                vname,
                frm_a,
                frm_b,
                "field_annotation",
                fa["annotation_note"],
                fb["annotation_note"],
                "Non-@ action tag annotation comment modified.",
            )

        # 4j. Matrix group & ranking
        for mat_attr in ("matrix_group_name", "matrix_ranking"):
            ma = fa[mat_attr].strip()
            mb = fb[mat_attr].strip()
            if ma != mb:
                add_change(
                    "high",
                    "matrix_changed",
                    vname,
                    frm_a,
                    frm_b,
                    mat_attr,
                    ma,
                    mb,
                    f"Matrix property '{mat_attr}' changed from '{ma or '(none)'}' to '{mb or '(none)'}'.",
                )

        # 4k. Cosmetic metadata text (field_label, section_header, field_note)
        for text_attr in ("field_label", "section_header", "field_note"):
            ta_txt = fa[text_attr].strip()
            tb_txt = fb[text_attr].strip()
            if ignore_whitespace_html:
                changed_txt = normalize_html_ws(ta_txt) != normalize_html_ws(tb_txt)
            else:
                changed_txt = ta_txt != tb_txt
            if changed_txt:
                add_change(
                    "low",
                    "metadata_text_changed",
                    vname,
                    frm_a,
                    frm_b,
                    text_attr,
                    ta_txt,
                    tb_txt,
                    f"Updated {text_attr.replace('_', ' ')} text.",
                )

        # 4l. Layout attributes (question_number, custom_alignment)
        for lay_attr in ("question_number", "custom_alignment"):
            la_val = fa[lay_attr].strip()
            lb_val = fb[lay_attr].strip()
            if la_val != lb_val:
                add_change(
                    "low",
                    "metadata_layout_changed",
                    vname,
                    frm_a,
                    frm_b,
                    lay_attr,
                    la_val,
                    lb_val,
                    f"Updated layout setting '{lay_attr}'.",
                )

        if len(changes) > before_len:
            modified_vars.add(vname)

    # 5. Same-form field reordering (LCS)
    if not ignore_same_form_reorder:
        shared_set = set(common_vars)
        for frm in schema_b["forms"]:
            if frm not in forms_a_set:
                continue
            seq_a = [
                f["variable_field_name"]
                for f in schema_a["fields"]
                if f["form_name"] == frm
                and f["variable_field_name"] in shared_set
                and fields_b_map[f["variable_field_name"]]["form_name"] == frm
            ]
            seq_b = [
                f["variable_field_name"]
                for f in schema_b["fields"]
                if f["form_name"] == frm
                and f["variable_field_name"] in shared_set
                and fields_a_map[f["variable_field_name"]]["form_name"] == frm
            ]
            if seq_a != seq_b:
                keep = lcs_set(seq_a, seq_b)
                pos_a = {v: idx + 1 for idx, v in enumerate(seq_a)}
                pos_b = {v: idx + 1 for idx, v in enumerate(seq_b)}
                for vname in seq_b:
                    if vname not in keep:
                        modified_vars.add(vname)
                        add_change(
                            "low",
                            "field_reordered",
                            vname,
                            frm,
                            frm,
                            "row_order",
                            f"pos {pos_a[vname]}",
                            f"pos {pos_b[vname]}",
                            f"Field reordered within form '{frm}' (relative position {pos_a[vname]} -> {pos_b[vname]}).",
                        )

    # 6. Broken Cross-Reference Audit on Target Dictionary B
    broken_references = _scan_broken_references(schema_a, schema_b)
    for br in broken_references:
        vname = br["source_variable"]
        if vname in fields_a_map:
            modified_vars.add(vname)
        frm_a = fields_a_map[vname]["form_name"] if vname in fields_a_map else ""
        add_change(
            "critical",
            "broken_reference",
            vname,
            frm_a,
            br["source_form"],
            br["source_attribute"],
            "",
            br["target_reference"],
            br["reason"],
            choice_code=br["missing_choice_code"],
            related_variable=br["target_variable"],
        )

    # 7. Matrix Group Sibling Consistency Audit on Target Schema B
    matrix_groups: dict[str, list[dict[str, Any]]] = {}
    for fb in schema_b["fields"]:
        mg = fb.get("matrix_group_name", "").strip()
        if mg:
            matrix_groups.setdefault(mg, []).append(fb)
    for mg in sorted(matrix_groups):
        gfields = matrix_groups[mg]
        if len(gfields) < 2:
            continue
        sigs: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        for gf in gfields:
            sigs.append((gf["field_type"], tuple((c["code"], c["label"]) for c in gf.get("choices", []))))
        base_sig = sigs[0]
        for idx in range(1, len(gfields)):
            if sigs[idx] != base_sig:
                gf = gfields[idx]
                add_change(
                    "high",
                    "matrix_inconsistency",
                    gf["variable_field_name"],
                    gf["form_name"],
                    gf["form_name"],
                    "matrix_group_name",
                    f"{base_sig[0]} ({len(base_sig[1])} opts)",
                    f"{sigs[idx][0]} ({len(sigs[idx][1])} opts)",
                    f"Matrix group '{mg}' has inconsistent field_type or choices on '{gf['variable_field_name']}' compared to '{gfields[0]['variable_field_name']}'.",
                    related_variable=gfields[0]["variable_field_name"],
                )

    # 8. Project-Level Metadata Diff (when both sides are ODM XML)
    project_changes, proj_counts = _diff_project_metadata(schema_a, schema_b)
    for pc in project_changes:
        add_change(
            pc["severity"],
            pc["change_type"],
            pc["target_name"],
            pc["form_a"],
            pc["form_b"],
            f"project:{pc['scope']}",
            pc["old_value"],
            pc["new_value"],
            pc["impact_summary"],
        )

    # Deterministic final sort
    changes.sort(
        key=lambda c: (
            SEVERITY_RANK[c["severity"]],
            c["form_b"] or c["form_a"],
            c["variable_name"],
            c["change_type"],
            c["attribute"],
            c["choice_code"],
            c["old_value"],
            c["new_value"],
        )
    )

    # Form Summary
    all_forms_ordered: list[str] = list(schema_b["forms"])
    for frm in schema_a["forms"]:
        if frm not in forms_b_set:
            all_forms_ordered.append(frm)

    form_summary: list[dict[str, Any]] = []
    forms_modified_count = 0
    for frm in all_forms_ordered:
        fa_cnt = sum(1 for f in schema_a["fields"] if f["form_name"] == frm)
        fb_cnt = sum(1 for f in schema_b["fields"] if f["form_name"] == frm)
        f_added = sum(1 for f in added_fields if f["form_name"] == frm)
        f_removed = sum(1 for f in removed_fields if f["form_name"] == frm)
        f_mod = sum(
            1
            for v in modified_vars
            if fields_b_map[v]["form_name"] == frm or fields_a_map[v]["form_name"] == frm
        )
        crit_cnt = sum(
            1
            for c in changes
            if c["severity"] == "critical" and (c["form_b"] == frm or (not c["form_b"] and c["form_a"] == frm))
        )
        high_cnt = sum(
            1
            for c in changes
            if c["severity"] == "high" and (c["form_b"] == frm or (not c["form_b"] and c["form_a"] == frm))
        )
        if frm not in forms_a_set:
            f_status = "added"
        elif frm not in forms_b_set:
            f_status = "removed"
        elif f_added or f_removed or f_mod or crit_cnt or high_cnt:
            f_status = "modified"
            forms_modified_count += 1
        else:
            f_status = "unchanged"
        form_summary.append(
            {
                "form_name": frm,
                "status": f_status,
                "fields_a": fa_cnt,
                "fields_b": fb_cnt,
                "added": f_added,
                "removed": f_removed,
                "modified": f_mod,
                "critical_count": crit_cnt,
                "high_count": high_cnt,
            }
        )

    sev_counts = Counter(c["severity"] for c in changes)
    unchanged_count = len(common_vars) - len(modified_vars)

    has_pm_a = bool(schema_a.get("project_metadata"))
    has_pm_b = bool(schema_b.get("project_metadata"))
    if has_pm_a and has_pm_b:
        comparison_mode = "xml_vs_xml"
    elif has_pm_a != has_pm_b:
        comparison_mode = "csv_vs_xml"
    else:
        comparison_mode = "csv_vs_csv"

    summary = {
        "critical": sev_counts.get("critical", 0),
        "high": sev_counts.get("high", 0),
        "medium": sev_counts.get("medium", 0),
        "low": sev_counts.get("low", 0),
        "total_changes": len(changes),
        "fields_added": len(added_vars),
        "fields_removed": len(removed_vars),
        "fields_modified": len(modified_vars),
        "fields_unchanged": unchanged_count,
        "forms_added": len(forms_added),
        "forms_removed": len(forms_removed),
        "forms_modified": forms_modified_count,
        "probable_rename_count": len(probable_renames),
        "broken_reference_count": len(broken_references),
        "project_changes_count": len(project_changes),
        "events_added": proj_counts["events_added"],
        "events_removed": proj_counts["events_removed"],
        "repeating_changes_count": proj_counts["repeating_changes_count"],
    }

    combined_warnings = [
        f"[{schema_a['label']}] {w}" for w in schema_a.get("warnings", [])
    ] + [
        f"[{schema_b['label']}] {w}" for w in schema_b.get("warnings", [])
    ]

    return {
        "meta": {
            "label_a": schema_a["label"],
            "filename_a": schema_a["filename"],
            "field_count_a": schema_a["field_count"],
            "form_count_a": schema_a["form_count"],
            "record_id_a": rec_a,
            "schema_format_a": schema_a["schema_format"],
            "label_b": schema_b["label"],
            "filename_b": schema_b["filename"],
            "field_count_b": schema_b["field_count"],
            "form_count_b": schema_b["form_count"],
            "record_id_b": rec_b,
            "schema_format_b": schema_b["schema_format"],
            "comparison_mode": comparison_mode,
            "ignore_whitespace_html": ignore_whitespace_html,
            "ignore_same_form_reorder": ignore_same_form_reorder,
            "schema_format": schema_b["schema_format"],
        },
        "summary": summary,
        "form_summary": form_summary,
        "project_changes": project_changes,
        "probable_renames": probable_renames,
        "broken_references": broken_references,
        "changes": changes,
        "warnings": combined_warnings,
    }


def _csv_escape(val: str) -> str:
    s = "" if val is None else str(val)
    if any(ch in s for ch in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


def render_diff_csv(diff_result: dict[str, Any]) -> str:
    """Serialize DiffResult changes to UTF-8 with BOM CSV matching DIFF_CSV_COLUMNS."""
    lines = [",".join(_csv_escape(col) for col in DIFF_CSV_COLUMNS)]
    for ch in diff_result.get("changes", []):
        lines.append(",".join(_csv_escape(str(ch.get(col, ""))) for col in DIFF_CSV_COLUMNS))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def _esc(val: Any) -> str:
    return _html.escape("" if val is None else str(val), quote=True)


def render_diff_html(diff_result: dict[str, Any], generated_at: str | None = None) -> str:
    """Generate a zero-external-dependency, print-ready interactive HTML Audit Report."""
    meta = diff_result["meta"]
    summary = diff_result["summary"]
    renames = diff_result.get("probable_renames", [])
    broken = diff_result.get("broken_references", [])
    pchanges = diff_result.get("project_changes", [])
    forms = diff_result.get("form_summary", [])
    changes = diff_result.get("changes", [])
    warnings = diff_result.get("warnings", [])
    ts = generated_at or _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    pchange_rows = []
    for pc in pchanges:
        pchange_rows.append(
            f"<tr><td><span class='badge sev-{_esc(pc['severity'])}'>{_esc(pc['severity'].upper())}</span></td>"
            f"<td class='mono'>{_esc(pc['scope'])}</td>"
            f"<td class='mono'>{_esc(pc['change_type'])}</td>"
            f"<td class='mono'>{_esc(pc['target_name'])}</td>"
            f"<td class='val-cell'>{_esc(pc['old_value'])}</td>"
            f"<td class='val-cell'>{_esc(pc['new_value'])}</td>"
            f"<td>{_esc(pc['impact_summary'])}</td></tr>"
        )

    project_section = (
        f"<section class='card'><h2>Project-Level Metadata &amp; Topology Changes ({len(pchanges)})</h2>"
        f"<table><thead><tr><th>Severity</th><th>Scope</th><th>Change Type</th><th>Target</th><th>Baseline (A)</th><th>Target (B)</th><th>Impact Summary</th></tr></thead>"
        f"<tbody>{''.join(pchange_rows)}</tbody></table></section>"
        if pchanges
        else ""
    )

    cmp_mode = meta.get("comparison_mode", "csv_vs_csv")
    if cmp_mode == "xml_vs_xml":
        scope_cls = "note note-ok"
        scope_html = (
            "<strong>Full CDISC ODM XML Project Audit:</strong> Compares all field definitions plus project-level "
            "<em>Arms &amp; Events</em>, <em>Event-Form Designations</em>, <em>Repeating Instruments &amp; Events</em>, "
            "<em>Surveys</em>, and <em>Missing Data Codes</em>."
        )
    elif cmp_mode == "csv_vs_xml":
        scope_cls = "note note-info"
        scope_html = (
            "<strong>Cross-Format Audit (CSV vs. ODM XML):</strong> All fields, forms, validations, choices, and logic are compared cleanly "
            "(synthetic <code>&lt;form&gt;_complete</code> XML status items excluded). Only one file carried XML project topology, so Events, Repeating Instruments, and Missing Data Codes could not be paired."
        )
    else:
        scope_cls = "note"
        scope_html = (
            "<strong>Cross-Database Scope Notice:</strong> A standard 18-column REDCap Data Dictionary CSV compares fields, forms, choices, validations, branching logic, calculations, PHI flags, matrices, and action tags. "
            "Project-level longitudinal <em>Arms &amp; Events</em>, <em>Instrument-Event Designations</em>, <em>Repeating Instrument Settings</em>, and <em>Missing Data Codes</em> require comparing REDCap Metadata-Only XML files."
        )

    ren_rows = []
    for r in renames:
        ren_rows.append(
            f"<tr><td class='mono'>{_esc(r['old_variable'])}</td>"
            f"<td class='mono'>{_esc(r['new_variable'])}</td>"
            f"<td>{_esc(r['form_a'])} &rarr; {_esc(r['form_b'])}</td>"
            f"<td>{_esc(r['field_type_a'])} &rarr; {_esc(r['field_type_b'])}</td>"
            f"<td><strong>{int(round(r['score'] * 100))}%</strong></td>"
            f"<td>{_esc(', '.join(r.get('reasons', [])))}</td></tr>"
        )

    broken_rows = []
    for br in broken:
        badge_cls = "sev-critical" if br["status"] == "newly_broken" else "sev-high"
        broken_rows.append(
            f"<tr><td class='mono'>{_esc(br['source_variable'])}</td>"
            f"<td>{_esc(br['source_form'])}</td>"
            f"<td class='mono'>{_esc(br['source_attribute'])}</td>"
            f"<td class='mono'>{_esc(br['target_reference'])}</td>"
            f"<td><span class='badge {badge_cls}'>{_esc(br['status'])}</span></td>"
            f"<td>{_esc(br['reason'])}</td></tr>"
        )

    form_rows = []
    for frm in forms:
        form_rows.append(
            f"<tr><td class='mono'>{_esc(frm['form_name'])}</td>"
            f"<td><span class='badge st-{_esc(frm['status'])}'>{_esc(frm['status'])}</span></td>"
            f"<td>{frm['fields_a']} &rarr; {frm['fields_b']}</td>"
            f"<td>+{frm['added']} / -{frm['removed']} / ~{frm['modified']}</td>"
            f"<td>{frm['critical_count']}</td>"
            f"<td>{frm['high_count']}</td></tr>"
        )

    change_rows = []
    for ch in changes:
        sev = ch["severity"]
        form_txt = (
            _esc(ch["form_b"])
            if ch["form_a"] == ch["form_b"]
            else f"{_esc(ch['form_a'] or '-')} &rarr; {_esc(ch['form_b'] or '-')}"
        )
        var_cell = f"<span class='mono'>{_esc(ch['variable_name'] or '(form)')}</span>"
        if ch.get("related_variable"):
            var_cell += f"<div class='sub'>related: <span class='mono'>{_esc(ch['related_variable'])}</span></div>"
        if ch.get("choice_code"):
            var_cell += f"<div class='sub'>code: <span class='mono'>{_esc(ch['choice_code'])}</span></div>"
        change_rows.append(
            f"<tr data-sev='{_esc(sev)}'>"
            f"<td><span class='badge sev-{_esc(sev)}'>{_esc(sev.upper())}</span></td>"
            f"<td class='mono'>{_esc(ch['change_type'])}</td>"
            f"<td>{var_cell}</td>"
            f"<td>{form_txt}</td>"
            f"<td class='mono'>{_esc(ch['attribute'])}</td>"
            f"<td class='val-cell'>{_esc(ch['old_value'])}</td>"
            f"<td class='val-cell'>{_esc(ch['new_value'])}</td>"
            f"<td>{_esc(ch['impact_summary'])}</td>"
            f"</tr>"
        )

    renames_section = (
        f"<section class='card'><h2>Probable Renamed Fields ({len(renames)})</h2>"
        f"<table><thead><tr><th>Old Variable</th><th>New Variable</th><th>Form</th><th>Type</th><th>Match</th><th>Evidence</th></tr></thead>"
        f"<tbody>{''.join(ren_rows)}</tbody></table></section>"
        if renames
        else ""
    )

    broken_section = (
        f"<section class='card'><h2>Broken Cross-References in Target ({len(broken)})</h2>"
        f"<table><thead><tr><th>Source Field</th><th>Form</th><th>Where</th><th>Reference</th><th>Status</th><th>Details</th></tr></thead>"
        f"<tbody>{''.join(broken_rows)}</tbody></table></section>"
        if broken
        else ""
    )

    warn_section = (
        "<section class='card warn-box'><h2>Parser Warnings</h2><ul>"
        + "".join(f"<li>{_esc(w)}</li>" for w in warnings)
        + "</ul></section>"
        if warnings
        else ""
    )

    no_changes_row = "<tr><td colspan='8' class='empty'>No schema differences detected under the active comparison options.</td></tr>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>REDCap Data Dictionary Diff Report: {_esc(meta['label_a'])} vs {_esc(meta['label_b'])}</title>
<style>
  :root {{ --bg:#f8fafc; --card:#fff; --border:#d8e1ec; --text:#0f172a; --muted:#475569; --mono:ui-monospace,Menlo,Consolas,monospace; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; background:var(--bg); color:var(--text); font-size:13.5px; line-height:1.45; }}
  .wrap {{ max-width:1280px; margin:0 auto; padding:20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px 18px; margin-bottom:16px; }}
  h1 {{ margin:0 0 4px; font-size:20px; }}
  h2 {{ margin:0 0 10px; font-size:15.5px; }}
  .meta {{ color:var(--muted); font-size:12.5px; }}
  .note {{ background:#fffbeb; border:1px solid #fde68a; color:#92400e; padding:10px 12px; border-radius:8px; font-size:12.5px; margin-top:10px; }}
  .note-ok {{ background:#ecfdf5; border-color:#99f6e4; color:#115e59; }}
  .note-info {{ background:#eff6ff; border-color:#bfdbfe; color:#1e3a8a; }}
  .warn-box {{ background:#fef2f2; border-color:#fecaca; color:#991b1b; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr)); gap:10px; margin:12px 0 4px; }}
  .kpi {{ border:1px solid var(--border); border-radius:8px; padding:10px 12px; background:#fff; }}
  .kpi-lbl {{ font-size:11px; text-transform:uppercase; color:var(--muted); font-weight:700; }}
  .kpi-val {{ font-size:22px; font-weight:700; margin-top:2px; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; text-transform:uppercase; }}
  .sev-critical {{ background:#fef2f2; color:#b91c1c; border:1px solid #fecaca; }}
  .sev-high {{ background:#fff7ed; color:#c2410c; border:1px solid #fed7aa; }}
  .sev-medium {{ background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; }}
  .sev-low {{ background:#f1f5f9; color:#475569; border:1px solid #cbd5e1; }}
  .st-added {{ background:#ecfdf5; color:#0f766e; }}
  .st-removed {{ background:#fef2f2; color:#b91c1c; }}
  .st-modified {{ background:#fff7ed; color:#c2410c; }}
  .st-unchanged {{ background:#f1f5f9; color:#475569; }}
  .toolbar {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:10px; }}
  .pill {{ border:1px solid var(--border); background:#fff; padding:5px 11px; border-radius:999px; cursor:pointer; font-size:12px; font-weight:600; }}
  .pill.active {{ background:#1d4ed8; color:#fff; border-color:#1d4ed8; }}
  input[type="text"] {{ padding:6px 10px; border:1px solid var(--border); border-radius:7px; min-width:240px; flex:1; }}
  .btn {{ border:1px solid var(--border); background:#fff; padding:6px 11px; border-radius:7px; cursor:pointer; font-weight:600; font-size:12.5px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
  th, td {{ border-bottom:1px solid var(--border); padding:7px 8px; text-align:left; vertical-align:top; }}
  th {{ background:#f1f5f9; font-size:11.5px; text-transform:uppercase; color:var(--muted); }}
  .mono {{ font-family:var(--mono); font-size:12px; }}
  .val-cell {{ max-width:220px; word-break:break-word; white-space:pre-wrap; font-family:var(--mono); font-size:11.5px; }}
  .sub {{ font-size:11px; color:var(--muted); margin-top:2px; }}
  .empty {{ text-align:center; padding:18px; color:var(--muted); }}
  .hidden {{ display:none; }}
  @media print {{
    body {{ background:#fff; }}
    .toolbar, .no-print {{ display:none !important; }}
    .card {{ break-inside:avoid-page; box-shadow:none; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <section class="card">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
      <div>
        <h1>REDCap Data Dictionary Audit Report</h1>
        <div class="meta">
          <strong>Baseline (A):</strong> {_esc(meta['label_a'])} ({_esc(meta['filename_a'])}, {meta['field_count_a']} fields, {meta['form_count_a']} forms, ID: <span class="mono">{_esc(meta['record_id_a'])}</span>)<br>
          <strong>Target (B):</strong> {_esc(meta['label_b'])} ({_esc(meta['filename_b'])}, {meta['field_count_b']} fields, {meta['form_count_b']} forms, ID: <span class="mono">{_esc(meta['record_id_b'])}</span>)<br>
          <strong>Generated:</strong> {_esc(ts)} (100% offline local audit)
        </div>
      </div>
      <button class="btn no-print" type="button" onclick="window.print()">Print / Save PDF</button>
    </div>
    <div class="{scope_cls}">
      {scope_html}
    </div>
    <div class="kpis">
      <div class="kpi"><div class="kpi-lbl">Critical</div><div class="kpi-val" style="color:#b91c1c;">{summary['critical']}</div></div>
      <div class="kpi"><div class="kpi-lbl">High</div><div class="kpi-val" style="color:#c2410c;">{summary['high']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Medium</div><div class="kpi-val" style="color:#1d4ed8;">{summary['medium']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Low</div><div class="kpi-val" style="color:#475569;">{summary['low']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Fields + / - / ~</div><div class="kpi-val">+{summary['fields_added']} / -{summary['fields_removed']} / ~{summary['fields_modified']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Probable Renames</div><div class="kpi-val">{summary['probable_rename_count']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Broken Refs</div><div class="kpi-val">{summary['broken_reference_count']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Project Changes</div><div class="kpi-val">{summary.get('project_changes_count', 0)}</div></div>
    </div>
  </section>
  {warn_section}
  {project_section}
  {renames_section}
  {broken_section}
  <section class="card">
    <h2>Form Summary ({len(forms)})</h2>
    <table>
      <thead><tr><th>Form Name</th><th>Status</th><th>Fields (A &rarr; B)</th><th>+ / - / ~</th><th>Critical</th><th>High</th></tr></thead>
      <tbody>{''.join(form_rows)}</tbody>
    </table>
  </section>
  <section class="card">
    <h2>Field-by-Field Changes ({summary['total_changes']})</h2>
    <div class="toolbar no-print">
      <button class="pill active" data-filter="all" type="button">All ({summary['total_changes']})</button>
      <button class="pill" data-filter="critical" type="button">Critical ({summary['critical']})</button>
      <button class="pill" data-filter="high" type="button">High ({summary['high']})</button>
      <button class="pill" data-filter="medium" type="button">Medium ({summary['medium']})</button>
      <button class="pill" data-filter="low" type="button">Low ({summary['low']})</button>
      <input id="rpt-search" type="text" placeholder="Filter by variable, form, attribute, or impact...">
    </div>
    <table>
      <thead><tr><th>Severity</th><th>Change Type</th><th>Variable</th><th>Form</th><th>Attribute</th><th>Baseline (A)</th><th>Target (B)</th><th>Impact Summary</th></tr></thead>
      <tbody id="rpt-tbody">{''.join(change_rows) if change_rows else no_changes_row}</tbody>
    </table>
  </section>
</div>
<script>
(function(){{
  var activeSev = "all";
  var pills = document.querySelectorAll(".pill[data-filter]");
  var searchEl = document.getElementById("rpt-search");
  var rows = document.querySelectorAll("#rpt-tbody tr[data-sev]");
  function apply(){{
    var q = (searchEl ? searchEl.value : "").trim().toLowerCase();
    for (var i = 0; i < rows.length; i++){{
      var r = rows[i];
      var okSev = activeSev === "all" || r.getAttribute("data-sev") === activeSev;
      var okQ = !q || r.textContent.toLowerCase().indexOf(q) !== -1;
      r.classList.toggle("hidden", !(okSev && okQ));
    }}
  }}
  for (var i = 0; i < pills.length; i++){{
    pills[i].addEventListener("click", function(){{
      for (var j = 0; j < pills.length; j++) pills[j].classList.remove("active");
      this.classList.add("active");
      activeSev = this.getAttribute("data-filter");
      apply();
    }});
  }}
  if (searchEl) searchEl.addEventListener("input", apply);
}})();
</script>
</body>
</html>
"""


def diff_multisite_dictionaries(
    master_schema: dict[str, Any],
    site_schemas: list[dict[str, Any]],
    ignore_whitespace_html: bool = False,
    ignore_same_form_reorder: bool = False,
) -> dict[str, Any]:
    """Compare 1 Master dictionary against N Site dictionaries into a side-by-side Matrix Diff."""
    if not site_schemas:
        raise ValueError("Provide at least one site dictionary to compare against Master.")

    master_vars = [f["variable_field_name"] for f in master_schema["fields"]]
    master_map = {f["variable_field_name"]: f for f in master_schema["fields"]}
    master_set = set(master_vars)

    site_diffs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    site_summaries: list[dict[str, Any]] = []
    extra_vars_set: set[str] = set()

    for site_s in site_schemas:
        d = diff_dictionaries(
            master_schema,
            site_s,
            ignore_whitespace_html=ignore_whitespace_html,
            ignore_same_form_reorder=ignore_same_form_reorder,
        )
        site_diffs.append((site_s, d))
        bad_master_vars: set[str] = set()
        for c in d["changes"]:
            if c["severity"] in ("critical", "high") and c["variable_name"] in master_set:
                bad_master_vars.add(c["variable_name"])
        conc = (
            math.floor((100.0 * (len(master_vars) - len(bad_master_vars)) / len(master_vars)) * 10.0 + 0.5 + 1e-12) / 10.0
            if master_vars
            else 100.0
        )
        s = d["summary"]
        site_summaries.append(
            {
                "site_label": site_s["label"],
                "filename": site_s["filename"],
                "schema_format": site_s["schema_format"],
                "field_count": site_s["field_count"],
                "critical": s["critical"],
                "high": s["high"],
                "medium": s["medium"],
                "low": s["low"],
                "total_changes": s["total_changes"],
                "concordance_pct": conc,
            }
        )
        for sf in site_s["fields"]:
            sv = sf["variable_field_name"]
            if sv not in master_set:
                extra_vars_set.add(sv)

    all_vars = master_vars + sorted(extra_vars_set)
    # Build lookup per site: variable_name -> (worst_sev, summary_list)
    per_site_var_info: dict[str, dict[str, dict[str, Any]]] = {}
    for site_s, d in site_diffs:
        slbl = site_s["label"]
        site_map: dict[str, dict[str, Any]] = {}
        site_field_set = {f["variable_field_name"] for f in site_s["fields"]}
        for ch in d["changes"]:
            vn = ch["variable_name"]
            if not vn:
                continue
            cur = site_map.get(vn)
            if cur is None:
                site_map[vn] = {"status": ch["severity"], "change_types": [ch["change_type"]]}
            else:
                if SEVERITY_RANK[ch["severity"]] < SEVERITY_RANK.get(cur["status"], 99):
                    cur["status"] = ch["severity"]
                if ch["change_type"] not in cur["change_types"]:
                    cur["change_types"].append(ch["change_type"])
        for vn in all_vars:
            if vn not in site_map:
                if vn in master_set and vn in site_field_set:
                    site_map[vn] = {"status": "match", "change_types": []}
                elif vn in master_set and vn not in site_field_set:
                    site_map[vn] = {"status": "missing", "change_types": ["field_removed"]}
                else:
                    site_map[vn] = {"status": "absent", "change_types": []}
            elif vn not in master_set and vn in site_field_set:
                site_map[vn]["status"] = "extra"
        per_site_var_info[slbl] = site_map

    variable_matrix: list[dict[str, Any]] = []
    for vn in all_vars:
        mf = master_map.get(vn)
        row_sites: dict[str, dict[str, str]] = {}
        for ss in site_summaries:
            slbl = ss["site_label"]
            info = per_site_var_info[slbl][vn]
            row_sites[slbl] = {
                "status": info["status"],
                "summary": ", ".join(info["change_types"]) if info["change_types"] else info["status"],
            }
        variable_matrix.append(
            {
                "variable_name": vn,
                "master_form": mf["form_name"] if mf else "",
                "master_type": mf["field_type"] if mf else "",
                "in_master": mf is not None,
                "sites": row_sites,
            }
        )

    return {
        "meta": {
            "master_label": master_schema["label"],
            "master_filename": master_schema["filename"],
            "master_field_count": master_schema["field_count"],
            "site_count": len(site_schemas),
            "site_labels": [s["label"] for s in site_schemas],
        },
        "site_summaries": site_summaries,
        "variable_matrix": variable_matrix,
    }


def render_multisite_csv(matrix_res: dict[str, Any]) -> str:
    """Serialize Multi-Site Matrix Diff to UTF-8-BOM CSV."""
    labels = matrix_res["meta"]["site_labels"]
    headers = ["variable_name", "master_form", "master_type", "in_master"]
    for lbl in labels:
        headers.extend([f"{lbl}__status", f"{lbl}__summary"])
    lines = [",".join(_csv_escape(h) for h in headers)]
    for row in matrix_res.get("variable_matrix", []):
        vals = [row["variable_name"], row["master_form"], row["master_type"], "true" if row["in_master"] else "false"]
        for lbl in labels:
            st = row["sites"].get(lbl, {"status": "", "summary": ""})
            vals.extend([st["status"], st["summary"]])
        lines.append(",".join(_csv_escape(v) for v in vals))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def render_multisite_html(matrix_res: dict[str, Any], generated_at: str | None = None) -> str:
    """Generate a zero-external-dependency color-coded Multi-Site Matrix Diff HTML report."""
    meta = matrix_res["meta"]
    sites = matrix_res["site_summaries"]
    rows = matrix_res["variable_matrix"]
    ts = generated_at or _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    site_cards = "".join(
        f"<tr><td><strong>{_esc(s['site_label'])}</strong><div class='sub mono'>{_esc(s['filename'])}</div></td>"
        f"<td class='mono'>{_esc(s['schema_format'])}</td>"
        f"<td>{s['field_count']}</td>"
        f"<td><strong>{s['concordance_pct']}%</strong></td>"
        f"<td><span class='badge sev-critical'>{s['critical']}</span></td>"
        f"<td><span class='badge sev-high'>{s['high']}</span></td>"
        f"<td><span class='badge sev-medium'>{s['medium']}</span></td>"
        f"<td><span class='badge sev-low'>{s['low']}</span></td></tr>"
        for s in sites
    )

    site_ths = "".join(f"<th>{_esc(lbl)}</th>" for lbl in meta["site_labels"])
    matrix_trs = []
    for r in rows:
        cells = []
        for lbl in meta["site_labels"]:
            st = r["sites"][lbl]
            status = st["status"]
            cells.append(f"<td class='st-{_esc(status)}' title='{_esc(st['summary'])}'><span class='badge cell-{_esc(status)}'>{_esc(status)}</span></td>")
        matrix_trs.append(
            f"<tr><td class='mono'>{_esc(r['variable_name'])}</td>"
            f"<td class='mono'>{_esc(r['master_form'] or '-')}</td>"
            f"<td class='mono'>{_esc(r['master_type'] or '-')}</td>{''.join(cells)}</tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>REDCap Multi-Site Matrix Diff: {_esc(meta['master_label'])}</title>
<style>
  :root {{ --bg:#f8fafc; --card:#fff; --border:#d8e1ec; --text:#0f172a; --muted:#475569; --mono:ui-monospace,Menlo,Consolas,monospace; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; background:var(--bg); color:var(--text); font-size:13.5px; line-height:1.45; }}
  .wrap {{ max-width:1280px; margin:0 auto; padding:20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px 18px; margin-bottom:16px; overflow:auto; }}
  h1 {{ margin:0 0 4px; font-size:20px; }}
  h2 {{ margin:0 0 10px; font-size:15.5px; }}
  .meta {{ color:var(--muted); font-size:12.5px; }}
  .sub {{ color:var(--muted); font-size:11px; }}
  .mono {{ font-family:var(--mono); font-size:12px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
  th, td {{ border-bottom:1px solid var(--border); padding:6px 8px; text-align:left; vertical-align:middle; }}
  th {{ background:#f1f5f9; font-size:11.5px; text-transform:uppercase; color:var(--muted); }}
  .badge {{ display:inline-block; padding:2px 7px; border-radius:999px; font-size:10.5px; font-weight:700; text-transform:uppercase; }}
  .sev-critical, .cell-critical, .cell-missing {{ background:#fef2f2; color:#b91c1c; border:1px solid #fecaca; }}
  .sev-high, .cell-high {{ background:#fff7ed; color:#c2410c; border:1px solid #fed7aa; }}
  .sev-medium, .cell-medium, .cell-extra {{ background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; }}
  .sev-low, .cell-low {{ background:#f1f5f9; color:#475569; border:1px solid #cbd5e1; }}
  .cell-match {{ background:#ecfdf5; color:#0f766e; border:1px solid #99f6e4; }}
  .cell-absent {{ background:#f8fafc; color:#94a3b8; border:1px solid #e2e8f0; }}
  .btn {{ border:1px solid var(--border); background:#fff; padding:6px 11px; border-radius:7px; cursor:pointer; font-weight:600; font-size:12.5px; }}
  @media print {{ .no-print {{ display:none !important; }} body {{ background:#fff; }} }}
</style>
</head>
<body>
<div class="wrap">
  <section class="card">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
      <div>
        <h1>REDCap Multi-Site Dictionary Matrix Report</h1>
        <div class="meta"><strong>Master Template:</strong> {_esc(meta['master_label'])} ({_esc(meta['master_filename'])}, {meta['master_field_count']} fields) | <strong>Sites:</strong> {meta['site_count']} | <strong>Generated:</strong> {_esc(ts)}</div>
      </div>
      <button class="btn no-print" type="button" onclick="window.print()">Print / Save PDF</button>
    </div>
  </section>
  <section class="card">
    <h2>Site Concordance Summary</h2>
    <table><thead><tr><th>Site</th><th>Format</th><th>Fields</th><th>Master Concordance</th><th>Critical</th><th>High</th><th>Medium</th><th>Low</th></tr></thead><tbody>{site_cards}</tbody></table>
  </section>
  <section class="card">
    <h2>Variable Drift Matrix ({len(rows)} variables)</h2>
    <table><thead><tr><th>Variable</th><th>Master Form</th><th>Type</th>{site_ths}</tr></thead><tbody>{''.join(matrix_trs)}</tbody></table>
  </section>
</div>
</body>
</html>
"""


def diff_dictionary_files(
    path_a: str | Path,
    path_b: str | Path,
    label_a: str | None = None,
    label_b: str | None = None,
    ignore_whitespace_html: bool = False,
    ignore_same_form_reorder: bool = False,
    html_out: str | Path | None = None,
    csv_out: str | Path | None = None,
) -> dict[str, Any]:
    """Load two REDCap data dictionary files (CSV/TSV or CDISC ODM XML), diff them, and optionally write HTML & CSV reports."""
    schema_a = parse_dictionary_any(path_a, label=label_a)
    schema_b = parse_dictionary_any(path_b, label=label_b)
    result = diff_dictionaries(
        schema_a,
        schema_b,
        ignore_whitespace_html=ignore_whitespace_html,
        ignore_same_form_reorder=ignore_same_form_reorder,
    )
    if html_out:
        hp = Path(html_out)
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(render_diff_html(result), encoding="utf-8")
        result["meta"]["html_report_path"] = str(hp.resolve())
    if csv_out:
        cp = Path(csv_out)
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(render_diff_csv(result), encoding="utf-8", newline="")
        result["meta"]["csv_report_path"] = str(cp.resolve())
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Compare two REDCap Data Dictionaries across databases and generate audit reports."
    )
    ap.add_argument("dict_a", help="Path to Baseline / Database A Data Dictionary CSV/TSV")
    ap.add_argument("dict_b", help="Path to Target / Database B Data Dictionary CSV/TSV")
    ap.add_argument("--label-a", help="Display label for Database A (default: filename)")
    ap.add_argument("--label-b", help="Display label for Database B (default: filename)")
    ap.add_argument("--html-out", help="Optional path to write standalone HTML Audit Report")
    ap.add_argument("--csv-out", help="Optional path to write flat Audit Diff CSV")
    ap.add_argument("--ignore-whitespace-html", action="store_true", help="Ignore HTML/whitespace-only text diffs")
    ap.add_argument("--ignore-same-form-reorder", action="store_true", help="Ignore field reordering inside the same form")
    ap.add_argument("--json", action="store_true", help="Print full JSON diff result to stdout")
    args = ap.parse_args(argv)

    result = diff_dictionary_files(
        args.dict_a,
        args.dict_b,
        label_a=args.label_a,
        label_b=args.label_b,
        ignore_whitespace_html=args.ignore_whitespace_html,
        ignore_same_form_reorder=args.ignore_same_form_reorder,
        html_out=args.html_out,
        csv_out=args.csv_out,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        s = result["summary"]
        m = result["meta"]
        print(f"REDCap Data Dictionary Diff: {m['label_a']} ({m['field_count_a']} fields) vs {m['label_b']} ({m['field_count_b']} fields)")
        print(
            f"Summary: total={s['total_changes']} | critical={s['critical']} high={s['high']} "
            f"medium={s['medium']} low={s['low']} | renames={s['probable_rename_count']} broken_refs={s['broken_reference_count']}"
        )
        if args.html_out:
            print(f"HTML report written: {m.get('html_report_path', args.html_out)}")
        if args.csv_out:
            print(f"CSV diff written: {m.get('csv_report_path', args.csv_out)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
