#!/usr/bin/env python3
"""Zero-dependency Pre-Flight REDCap Data vs. Target Dictionary Validator.

Validates any REDCap data CSV/TSV export against a target Data Dictionary CSV/TSV
or CDISC ODM 1.3.1 XML snapshot before database import: choice codes, checkbox values,
calendar dates/datetimes/times, integer/number/email formats, min/max bounds,
conditional/required fields, PHI identifier exposure, and XML event/form/repeating topology.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import html as _html
import io
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from redcap_dict_diff import (  # noqa: E402
    SEVERITY_RANK,
    _csv_escape,
    _detect_delimiter_text,
    _norm_nl,
    parse_dictionary_any,
)
from redcap_flatten import (  # noqa: E402
    SYS_DAG_COLS,
    SYS_EVENT_COLS,
    SYS_INST_NAME_COLS,
    SYS_INST_NUM_COLS,
    SYS_SURVEY_COLS,
    _build_dict_lookup,
    _detect_delimiter,
    _disambiguate_headers,
    _find_col,
    _open_text,
)

ALL_SYS_ALIASES = SYS_EVENT_COLS | SYS_INST_NAME_COLS | SYS_INST_NUM_COLS | SYS_DAG_COLS | SYS_SURVEY_COLS

VALIDATION_CSV_COLUMNS = [
    "severity",
    "rule_id",
    "column",
    "variable_name",
    "form_name",
    "count",
    "sample_records",
    "sample_rows",
    "sample_values",
    "details",
]

_INT_RE = re.compile(r"^[+-]?\d+$")
_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")
_NUM_COMMA_RE = re.compile(r"^[+-]?(?:\d+,?\d*|,\d+)$")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _to_iso_date(val: str, fmt: str) -> str | None:
    """Validate REDCap date/datetime string according to fmt and return normalized YYYY-MM-DD (or None if invalid)."""
    s = val.strip()
    fl = fmt.strip().lower()

    if fl in ("time", "time_mm_ss", "time_hh_mm_ss"):
        parts = s.split(":")
        if fl == "time":
            if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
                return None
            hh, mm = int(parts[0]), int(parts[1])
            ss = int(parts[2]) if len(parts) == 3 else 0
            if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
                return s
            return None
        if fl == "time_mm_ss":
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                return None
            mm, ss = int(parts[0]), int(parts[1])
            return s if (0 <= mm <= 59 and 0 <= ss <= 59) else None
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            return None
        hh, mm, ss = int(parts[0]), int(parts[1]), int(parts[2])
        return s if (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59) else None

    m = re.match(r"^(\d{1,4})[-/](\d{1,2})[-/](\d{1,4})(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?$", s)
    if not m:
        return None
    p1, p2, p3 = m.group(1), m.group(2), m.group(3)
    hh_s, mm_s, ss_s = m.group(4), m.group(5), m.group(6)

    is_dt = fl.startswith("datetime")
    if is_dt and (hh_s is None or mm_s is None):
        return None
    if not is_dt and hh_s is not None:
        return None
    if hh_s is not None:
        hh, mm = int(hh_s), int(mm_s or "0")
        ss = int(ss_s or "0")
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            return None

    try:
        if fl.endswith("_ymd"):
            if len(p1) != 4:
                return None
            y, mo, d = int(p1), int(p2), int(p3)
        elif fl.endswith("_mdy"):
            if len(p3) != 4:
                return None
            mo, d, y = int(p1), int(p2), int(p3)
        elif fl.endswith("_dmy"):
            if len(p3) != 4:
                return None
            d, mo, y = int(p1), int(p2), int(p3)
        else:
            return None
        _dt.date(y, mo, d)
        return f"{y:04d}-{mo:02d}-{d:02d}"
    except ValueError:
        return None


def _is_date_or_time_val(vtype: str) -> bool:
    v = vtype.strip().lower()
    return v.startswith("date") or v.startswith("datetime") or v.startswith("time")


def validate_redcap_data(
    data_source: str | Path,
    schema: dict[str, Any],
    is_text: bool = False,
    filename: str | None = None,
    max_samples: int = 5,
) -> dict[str, Any]:
    """Validate a REDCap data CSV/TSV export against a normalized target DictionarySchema."""
    if is_text:
        raw_text = str(data_source)
        if raw_text.startswith("\ufeff"):
            raw_text = raw_text[1:]
        delim = _detect_delimiter_text(raw_text, filename or "")
        rows_raw = list(csv.reader(io.StringIO(raw_text, newline=""), delimiter=delim))
        src_name = filename or "data.csv"
    else:
        p = Path(data_source)
        if not p.is_file():
            raise FileNotFoundError(f"Data file not found: {p}")
        delim = _detect_delimiter(p)
        with _open_text(p) as fh:
            rows_raw = list(csv.reader(fh, delimiter=delim))
        src_name = p.name

    if not rows_raw or not any(h.strip() for h in rows_raw[0]):
        raise ValueError(f"Data file '{src_name}' has no header row.")

    raw_headers = [h.strip() for h in rows_raw[0]]
    raw_data_rows = [r for r in rows_raw[1:] if any(c.strip() for c in r)]
    headers, header_meta = _disambiguate_headers(raw_headers, raw_data_rows, _build_dict_lookup(schema))
    data_rows: list[dict[str, str]] = []
    for r in raw_data_rows:
        row_obj = {
            h: _norm_nl(r[idx] if idx < len(r) else "")
            for idx, h in enumerate(headers)
            if h
        }
        data_rows.append(row_obj)

    rec_col = next((h for h in headers if h), headers[0])
    event_col = _find_col(headers, SYS_EVENT_COLS)
    inst_name_col = _find_col(headers, SYS_INST_NAME_COLS)
    inst_num_col = _find_col(headers, SYS_INST_NUM_COLS)

    fields_map = {f["variable_field_name"]: f for f in schema["fields"]}
    valid_complete = {f"{frm}_complete" for frm in schema["forms"] if frm}
    valid_complete.update(header_meta["disambiguated_complete_cols"])
    cb_col_map: dict[str, dict[str, str]] = {}
    form_fields_map: dict[str, list[dict[str, Any]]] = {}
    for f in schema["fields"]:
        form_fields_map.setdefault(f["form_name"], []).append(f)
        if f["field_type"] == "checkbox":
            for c in f["choices"]:
                cb_col_map[f"{f['variable_field_name']}___{c['code']}"] = {
                    "variable": f["variable_field_name"],
                    "code": c["code"],
                    "form_name": f["form_name"],
                }

    pm = schema.get("project_metadata")
    missing_codes: set[str] = set()
    if pm:
        missing_codes = {c["code"] for c in pm.get("missing_data_codes", [])}

    issue_agg: dict[tuple[str, str, str], dict[str, Any]] = {}

    def record_issue(
        severity: str,
        rule_id: str,
        col: str,
        var_name: str,
        frm: str,
        detail_key: str,
        details: str,
        rec_id: str = "",
        row_num: int | None = None,
        sample_val: str = "",
    ) -> None:
        key = (rule_id, col, detail_key)
        entry = issue_agg.get(key)
        if entry is None:
            entry = {
                "severity": severity,
                "rule_id": rule_id,
                "column": col,
                "variable_name": var_name,
                "form_name": frm,
                "count": 0,
                "sample_records": [],
                "sample_rows": [],
                "sample_values": [],
                "details": details,
                "_seen_recs": set(),
                "_seen_vals": set(),
            }
            issue_agg[key] = entry
        entry["count"] += 1
        if rec_id and rec_id not in entry["_seen_recs"] and len(entry["sample_records"]) < max_samples:
            entry["_seen_recs"].add(rec_id)
            entry["sample_records"].append(rec_id)
        if row_num is not None and len(entry["sample_rows"]) < max_samples and row_num not in entry["sample_rows"]:
            entry["sample_rows"].append(row_num)
        if sample_val != "" and sample_val not in entry["_seen_vals"] and len(entry["sample_values"]) < max_samples:
            entry["_seen_vals"].add(sample_val)
            entry["sample_values"].append(sample_val)

    # 1. Record ID column check
    expected_rec = schema["record_id_field"]
    if expected_rec not in headers:
        record_issue(
            "critical",
            "missing_record_id_column",
            rec_col,
            expected_rec,
            schema["forms"][0] if schema["forms"] else "",
            expected_rec,
            f"Target dictionary expects record ID column '{expected_rec}', which is missing from '{src_name}' (column 1 is '{rec_col}').",
            sample_val=rec_col,
        )

    # 2. Unknown columns check
    known_data_cols: list[str] = []
    for h in headers:
        if not h:
            continue
        if h == rec_col or h.lower() in ALL_SYS_ALIASES or h in valid_complete:
            continue
        if h in fields_map or h in cb_col_map:
            known_data_cols.append(h)
        else:
            record_issue(
                "high",
                "unknown_column",
                h,
                h,
                "",
                h,
                f"Column '{h}' does not exist in target dictionary '{schema['label']}'.",
                sample_val=h,
            )

    # PHI tracking
    phi_counts: dict[str, int] = {}
    for f in schema["fields"]:
        if str(f.get("identifier", "")).strip().lower() == "y":
            vn = f["variable_field_name"]
            if vn in fields_map and vn in headers:
                phi_counts[vn] = 0
            elif f["field_type"] == "checkbox":
                for c in f["choices"]:
                    cb_col = f"{vn}___{c['code']}"
                    if cb_col in headers:
                        phi_counts[cb_col] = 0

    # Topology lookups for XML target
    xml_events_map = {e["unique_event_name"]: e for e in pm.get("events", [])} if pm else {}
    xml_rep_events = {r["unique_event_name"] for r in pm.get("repeating_events", [])} if pm else set()
    xml_rep_insts = {
        (r["unique_event_name"], r["form_name"]) for r in pm.get("repeating_instruments", [])
    } if pm else set()
    xml_rep_inst_forms = {
        r["form_name"] for r in pm.get("repeating_instruments", []) if r.get("form_name")
    } if pm else set()

    # Precompute scalar allowed sets
    choice_allowed: dict[str, set[str]] = {}
    for vn, f in fields_map.items():
        ft = f["field_type"]
        if ft in ("radio", "dropdown"):
            choice_allowed[vn] = {c["code"] for c in f["choices"]}
        elif ft in ("yesno", "truefalse"):
            choice_allowed[vn] = {"0", "1"}

    # 3. Row-by-row checks
    for row_idx, row in enumerate(data_rows, start=2):
        rid = row.get(rec_col, "").strip()
        ev = row.get(event_col, "").strip() if event_col else ""
        ri = row.get(inst_name_col, "").strip() if inst_name_col else ""
        rn = row.get(inst_num_col, "").strip() if inst_num_col else ""

        populated_forms: set[str] = set()

        for col in known_data_cols:
            raw_v = row.get(col, "")
            val = raw_v.strip()
            if val == "":
                continue

            if col in cb_col_map:
                cb = cb_col_map[col]
                populated_forms.add(cb["form_name"])
                if col in phi_counts and val == "1":
                    phi_counts[col] += 1
                if val not in ("0", "1"):
                    record_issue(
                        "critical",
                        "invalid_checkbox_value",
                        col,
                        cb["variable"],
                        cb["form_name"],
                        val,
                        f"Checkbox column '{col}' expects '0' or '1', got '{val}'.",
                        rec_id=rid,
                        row_num=row_idx,
                        sample_val=val,
                    )
                continue

            f = fields_map[col]
            frm = f["form_name"]
            ft = f["field_type"]
            populated_forms.add(frm)
            if col in phi_counts:
                phi_counts[col] += 1

            if val in missing_codes:
                continue

            # Choice codes
            if col in choice_allowed and val not in choice_allowed[col]:
                record_issue(
                    "critical",
                    "invalid_choice_code",
                    col,
                    col,
                    frm,
                    val,
                    f"Value '{val}' is not a valid choice code for '{col}' ({ft}: allowed {sorted(choice_allowed[col])}).",
                    rec_id=rid,
                    row_num=row_idx,
                    sample_val=val,
                )
                continue

            # Validation type & bounds
            vt = f["text_validation_type_or_show_slider_number"].strip().lower()
            vmin = f["text_validation_min"].strip()
            vmax = f["text_validation_max"].strip()

            if vt and _is_date_or_time_val(vt):
                iso_d = _to_iso_date(val, vt)
                if iso_d is None:
                    record_issue(
                        "critical",
                        "invalid_date_format",
                        col,
                        col,
                        frm,
                        vt,
                        f"Value '{val}' does not match expected '{vt}' format on '{col}'.",
                        rec_id=rid,
                        row_num=row_idx,
                        sample_val=val,
                    )
                elif not vt.startswith("time"):
                    if vmin and re.match(r"^\d{4}-\d{2}-\d{2}$", vmin) and iso_d < vmin:
                        record_issue(
                            "high",
                            "out_of_range",
                            col,
                            col,
                            frm,
                            "min",
                            f"Date '{val}' ({iso_d}) is below min bound '{vmin}' on '{col}'.",
                            rec_id=rid,
                            row_num=row_idx,
                            sample_val=val,
                        )
                    if vmax and re.match(r"^\d{4}-\d{2}-\d{2}$", vmax) and iso_d > vmax:
                        record_issue(
                            "high",
                            "out_of_range",
                            col,
                            col,
                            frm,
                            "max",
                            f"Date '{val}' ({iso_d}) exceeds max bound '{vmax}' on '{col}'.",
                            rec_id=rid,
                            row_num=row_idx,
                            sample_val=val,
                        )
            elif vt == "integer":
                if not _INT_RE.match(val):
                    record_issue(
                        "critical",
                        "invalid_validation_type",
                        col,
                        col,
                        frm,
                        vt,
                        f"Value '{val}' fails integer validation on '{col}'.",
                        rec_id=rid,
                        row_num=row_idx,
                        sample_val=val,
                    )
                else:
                    num = float(val)
                    if vmin and _NUM_RE.match(vmin) and num < float(vmin):
                        record_issue("high", "out_of_range", col, col, frm, "min", f"Value '{val}' is below min {vmin}.", rec_id=rid, row_num=row_idx, sample_val=val)
                    if vmax and _NUM_RE.match(vmax) and num > float(vmax):
                        record_issue("high", "out_of_range", col, col, frm, "max", f"Value '{val}' exceeds max {vmax}.", rec_id=rid, row_num=row_idx, sample_val=val)
            elif vt.startswith("number"):
                is_comma_dec = vt.endswith("_comma_decimal")
                num_rx = _NUM_COMMA_RE if is_comma_dec else _NUM_RE
                if not num_rx.match(val):
                    record_issue(
                        "critical",
                        "invalid_validation_type",
                        col,
                        col,
                        frm,
                        vt,
                        f"Value '{val}' fails numeric ({vt}) validation on '{col}'.",
                        rec_id=rid,
                        row_num=row_idx,
                        sample_val=val,
                    )
                else:
                    num = float(val.replace(",", ".")) if is_comma_dec else float(val)
                    vmin_n = vmin.replace(",", ".") if (is_comma_dec and vmin) else vmin
                    vmax_n = vmax.replace(",", ".") if (is_comma_dec and vmax) else vmax
                    if vmin_n and _NUM_RE.match(vmin_n) and num < float(vmin_n):
                        record_issue("high", "out_of_range", col, col, frm, "min", f"Value '{val}' is below min {vmin}.", rec_id=rid, row_num=row_idx, sample_val=val)
                    if vmax_n and _NUM_RE.match(vmax_n) and num > float(vmax_n):
                        record_issue("high", "out_of_range", col, col, frm, "max", f"Value '{val}' exceeds max {vmax}.", rec_id=rid, row_num=row_idx, sample_val=val)
            elif vt == "email" and not _EMAIL_RE.match(val):
                record_issue(
                    "critical",
                    "invalid_validation_type",
                    col,
                    col,
                    frm,
                    vt,
                    f"Value '{val}' is not a valid email address on '{col}'.",
                    rec_id=rid,
                    row_num=row_idx,
                    sample_val=val,
                )

        # Required field checks on active forms in this row
        forms_to_check = [ri] if (ri and ri in form_fields_map) else sorted(populated_forms)
        for frm in forms_to_check:
            for rf in form_fields_map.get(frm, []):
                if str(rf.get("required_field", "")).strip().lower() != "y":
                    continue
                rv = rf["variable_field_name"]
                if rf["field_type"] == "checkbox":
                    cb_present = [f"{rv}___{c['code']}" for c in rf["choices"] if f"{rv}___{c['code']}" in headers]
                    if not cb_present:
                        continue
                    has_checked = any(row.get(c, "").strip() == "1" for c in cb_present)
                    if has_checked:
                        continue
                else:
                    if rv not in headers or row.get(rv, "").strip() != "":
                        continue
                has_branching = bool(rf.get("branching_logic", "").strip())
                sev = "low" if has_branching else "medium"
                rule = "conditional_required_missing" if has_branching else "missing_required_value"
                record_issue(
                    sev,
                    rule,
                    rv,
                    rv,
                    frm,
                    rule,
                    f"Required field '{rv}' is blank on active form '{frm}'"
                    + (" (has branching logic)." if has_branching else "."),
                    rec_id=rid,
                    row_num=row_idx,
                )

        # XML topology checks
        if pm:
            if ev and xml_events_map and ev not in xml_events_map:
                record_issue(
                    "critical",
                    "unknown_event",
                    event_col or "redcap_event_name",
                    "",
                    "",
                    ev,
                    f"Event '{ev}' does not exist in target ODM XML.",
                    rec_id=rid,
                    row_num=row_idx,
                    sample_val=ev,
                )
            elif ev and ev in xml_events_map:
                designated = set(xml_events_map[ev].get("forms", []))
                for frm in sorted(populated_forms):
                    if frm not in designated:
                        record_issue(
                            "critical",
                            "undesignated_event_form",
                            event_col or "redcap_event_name",
                            "",
                            frm,
                            f"{ev}->{frm}",
                            f"Form '{frm}' has populated data in event '{ev}', where '{frm}' is NOT designated in target XML.",
                            rec_id=rid,
                            row_num=row_idx,
                            sample_val=ev,
                        )
            if rn:
                if ri:
                    is_ok_rep = (
                        (ev, ri) in xml_rep_insts
                        or ("", ri) in xml_rep_insts
                        or (not ev and not pm.get("is_longitudinal") and ri in xml_rep_inst_forms)
                    )
                    if not is_ok_rep:
                        record_issue(
                            "critical",
                            "invalid_repeat_config",
                            inst_name_col or "redcap_repeat_instrument",
                            "",
                            ri,
                            f"{ev}->{ri}",
                            f"Repeating instrument '{ri}' (instance {rn}) is not configured as repeating for event '{ev or '(classic)'}' in target XML.",
                            rec_id=rid,
                            row_num=row_idx,
                            sample_val=f"{ev}:{ri}#{rn}",
                        )
                elif ev and ev not in xml_rep_events:
                    record_issue(
                        "critical",
                        "invalid_repeat_config",
                        event_col or "redcap_event_name",
                        "",
                        "",
                        f"ev:{ev}",
                        f"Repeating event '{ev}' (instance {rn}) is not configured as a RepeatingEvent in target XML.",
                        rec_id=rid,
                        row_num=row_idx,
                        sample_val=f"{ev}#{rn}",
                    )

    # PHI Exposure summary
    phi_audit: list[dict[str, Any]] = []
    for col in sorted(phi_counts):
        cnt = phi_counts[col]
        if cnt > 0:
            vbase = col.split("___", 1)[0] if "___" in col else col
            frm = fields_map[vbase]["form_name"] if vbase in fields_map else ""
            phi_audit.append({"column": col, "variable_name": vbase, "form_name": frm, "non_empty_rows": cnt})
            record_issue(
                "high",
                "phi_populated",
                col,
                vbase,
                frm,
                "phi",
                f"Identifier/PHI column '{col}' contains {cnt} non-empty values; strip before sharing de-identified datasets.",
            )

    issues: list[dict[str, Any]] = []
    for item in issue_agg.values():
        item.pop("_seen_recs", None)
        item.pop("_seen_vals", None)
        issues.append(item)

    issues.sort(
        key=lambda x: (
            SEVERITY_RANK[x["severity"]],
            x["form_name"],
            x["column"],
            x["rule_id"],
            x["details"],
        )
    )

    sev_counts = Counter(i["severity"] for i in issues)
    total_occurrences = sum(i["count"] for i in issues)

    return {
        "meta": {
            "data_file": src_name,
            "target_label": schema["label"],
            "target_format": schema["schema_format"],
            "rows_checked": len(data_rows),
            "columns_checked": len(headers),
            "known_data_columns": len(known_data_cols),
        },
        "summary": {
            "critical": sev_counts.get("critical", 0),
            "high": sev_counts.get("high", 0),
            "medium": sev_counts.get("medium", 0),
            "low": sev_counts.get("low", 0),
            "total_issue_groups": len(issues),
            "total_occurrences": total_occurrences,
            "phi_populated_columns": len(phi_audit),
            "ready_for_import": sev_counts.get("critical", 0) == 0,
        },
        "phi_audit": phi_audit,
        "issues": issues,
    }


def render_validation_csv(val_result: dict[str, Any]) -> str:
    """Serialize validation issue groups to UTF-8 with BOM CSV."""
    lines = [",".join(_csv_escape(c) for c in VALIDATION_CSV_COLUMNS)]
    for iss in val_result.get("issues", []):
        row = [
            iss["severity"],
            iss["rule_id"],
            iss["column"],
            iss["variable_name"],
            iss["form_name"],
            str(iss["count"]),
            "; ".join(str(x) for x in iss.get("sample_records", [])),
            "; ".join(str(x) for x in iss.get("sample_rows", [])),
            "; ".join(str(x) for x in iss.get("sample_values", [])),
            iss["details"],
        ]
        lines.append(",".join(_csv_escape(v) for v in row))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def _esc(v: Any) -> str:
    return _html.escape("" if v is None else str(v), quote=True)


def render_validation_html(val_result: dict[str, Any], generated_at: str | None = None) -> str:
    """Generate a zero-external-dependency, printable Pre-Flight Data Validation HTML report."""
    meta = val_result["meta"]
    s = val_result["summary"]
    phi = val_result.get("phi_audit", [])
    issues = val_result.get("issues", [])
    ts = generated_at or _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    status_badge = (
        "<span class='badge sev-low' style='background:#ecfdf5;color:#0f766e;border-color:#99f6e4;'>READY (0 CRITICAL)</span>"
        if s["ready_for_import"]
        else f"<span class='badge sev-critical'>BLOCKED ({s['critical']} CRITICAL)</span>"
    )

    phi_sec = ""
    if phi:
        phi_rows = "".join(
            f"<tr><td class='mono'>{_esc(p['column'])}</td><td class='mono'>{_esc(p['form_name'])}</td><td>{p['non_empty_rows']}</td></tr>"
            for p in phi
        )
        phi_sec = (
            f"<section class='card'><h2>PHI Identifier Exposure Audit ({len(phi)} populated columns)</h2>"
            f"<table><thead><tr><th>Column</th><th>Form</th><th>Non-Empty Rows</th></tr></thead><tbody>{phi_rows}</tbody></table></section>"
        )

    issue_rows = "".join(
        f"<tr data-sev='{_esc(i['severity'])}'>"
        f"<td><span class='badge sev-{_esc(i['severity'])}'>{_esc(i['severity'].upper())}</span></td>"
        f"<td class='mono'>{_esc(i['rule_id'])}</td>"
        f"<td class='mono'>{_esc(i['column'])}</td>"
        f"<td>{_esc(i['form_name'])}</td>"
        f"<td>{i['count']}</td>"
        f"<td class='mono'>{_esc(', '.join(i.get('sample_records', [])))}</td>"
        f"<td class='mono'>{_esc(', '.join(i.get('sample_values', [])))}</td>"
        f"<td>{_esc(i['details'])}</td></tr>"
        for i in issues
    ) or "<tr><td colspan='8' class='empty'>All validation checks passed cleanly!</td></tr>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>REDCap Pre-Flight Data Validation Report: {_esc(meta['data_file'])}</title>
<style>
  :root {{ --bg:#f8fafc; --card:#fff; --border:#d8e1ec; --text:#0f172a; --muted:#475569; --mono:ui-monospace,Menlo,Consolas,monospace; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; background:var(--bg); color:var(--text); font-size:13.5px; line-height:1.45; }}
  .wrap {{ max-width:1280px; margin:0 auto; padding:20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px 18px; margin-bottom:16px; }}
  h1 {{ margin:0 0 4px; font-size:20px; }}
  h2 {{ margin:0 0 10px; font-size:15.5px; }}
  .meta {{ color:var(--muted); font-size:12.5px; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr)); gap:10px; margin:12px 0 4px; }}
  .kpi {{ border:1px solid var(--border); border-radius:8px; padding:10px 12px; background:#fff; }}
  .kpi-lbl {{ font-size:11px; text-transform:uppercase; color:var(--muted); font-weight:700; }}
  .kpi-val {{ font-size:22px; font-weight:700; margin-top:2px; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; text-transform:uppercase; }}
  .sev-critical {{ background:#fef2f2; color:#b91c1c; border:1px solid #fecaca; }}
  .sev-high {{ background:#fff7ed; color:#c2410c; border:1px solid #fed7aa; }}
  .sev-medium {{ background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; }}
  .sev-low {{ background:#f1f5f9; color:#475569; border:1px solid #cbd5e1; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
  th, td {{ border-bottom:1px solid var(--border); padding:7px 8px; text-align:left; vertical-align:top; }}
  th {{ background:#f1f5f9; font-size:11.5px; text-transform:uppercase; color:var(--muted); }}
  .mono {{ font-family:var(--mono); font-size:12px; word-break:break-word; }}
  .empty {{ text-align:center; padding:18px; color:var(--muted); }}
  .btn {{ border:1px solid var(--border); background:#fff; padding:6px 11px; border-radius:7px; cursor:pointer; font-weight:600; font-size:12.5px; }}
  @media print {{ .no-print {{ display:none !important; }} body {{ background:#fff; }} }}
</style>
</head>
<body>
<div class="wrap">
  <section class="card">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
      <div>
        <h1>REDCap Pre-Flight Data Validation Report {status_badge}</h1>
        <div class="meta">
          <strong>Data Export:</strong> {_esc(meta['data_file'])} ({meta['rows_checked']} rows, {meta['columns_checked']} columns)<br>
          <strong>Target Schema:</strong> {_esc(meta['target_label'])} ({_esc(meta['target_format'])})<br>
          <strong>Generated:</strong> {_esc(ts)} (100% offline local validation)
        </div>
      </div>
      <button class="btn no-print" type="button" onclick="window.print()">Print / Save PDF</button>
    </div>
    <div class="kpis">
      <div class="kpi"><div class="kpi-lbl">Critical</div><div class="kpi-val" style="color:#b91c1c;">{s['critical']}</div></div>
      <div class="kpi"><div class="kpi-lbl">High</div><div class="kpi-val" style="color:#c2410c;">{s['high']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Medium</div><div class="kpi-val" style="color:#1d4ed8;">{s['medium']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Low</div><div class="kpi-val" style="color:#475569;">{s['low']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Occurrences</div><div class="kpi-val">{s['total_occurrences']}</div></div>
      <div class="kpi"><div class="kpi-lbl">PHI Cols Populated</div><div class="kpi-val">{s['phi_populated_columns']}</div></div>
    </div>
  </section>
  {phi_sec}
  <section class="card">
    <h2>Validation Issues ({s['total_issue_groups']} groups, {s['total_occurrences']} total occurrences)</h2>
    <table>
      <thead><tr><th>Severity</th><th>Rule</th><th>Column</th><th>Form</th><th>Count</th><th>Sample Records</th><th>Sample Values</th><th>Details</th></tr></thead>
      <tbody>{issue_rows}</tbody>
    </table>
  </section>
</div>
</body>
</html>
"""


def validate_redcap_files(
    data_path: str | Path,
    dict_path: str | Path,
    dict_label: str | None = None,
    html_out: str | Path | None = None,
    csv_out: str | Path | None = None,
) -> dict[str, Any]:
    schema = parse_dictionary_any(dict_path, label=dict_label)
    res = validate_redcap_data(data_path, schema)
    if html_out:
        hp = Path(html_out)
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(render_validation_html(res), encoding="utf-8")
        res["meta"]["html_report_path"] = str(hp.resolve())
    if csv_out:
        cp = Path(csv_out)
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(render_validation_csv(res), encoding="utf-8", newline="")
        res["meta"]["csv_report_path"] = str(cp.resolve())
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pre-flight validate a REDCap data CSV/TSV against a target Dictionary CSV/XML.")
    ap.add_argument("data_csv", help="Path to REDCap data CSV/TSV export")
    ap.add_argument("target_dict", help="Path to Target REDCap Data Dictionary CSV/TSV or ODM XML")
    ap.add_argument("--label", help="Target dictionary display label")
    ap.add_argument("--html-out", help="Write HTML validation report")
    ap.add_argument("--csv-out", help="Write CSV validation report")
    ap.add_argument("--json", action="store_true", help="Print JSON result to stdout")
    args = ap.parse_args(argv)

    res = validate_redcap_files(
        args.data_csv,
        args.target_dict,
        dict_label=args.label,
        html_out=args.html_out,
        csv_out=args.csv_out,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        s = res["summary"]
        print(
            f"Validation: rows={res['meta']['rows_checked']} ready={s['ready_for_import']} | "
            f"critical={s['critical']} high={s['high']} medium={s['medium']} low={s['low']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
