#!/usr/bin/env python3
"""Zero-dependency Cross-Database REDCap Data Remapping & Migration Generator.

Consumes a pair of REDCap Data Dictionaries (CSV/TSV or CDISC ODM XML) and their
DiffResult to produce a deterministic MigrationPlan, an audit CSV crosswalk, an
executable standalone Python migration script, and an in-memory/on-disk CSV
remapping pass that aligns DB A data exports to DB B's target schema.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from redcap_dict_diff import (  # noqa: E402
    CHOICE_TYPES,
    _csv_escape,
    _detect_delimiter_text,
    _norm_nl,
    diff_dictionaries,
    normalize_html_ws,
    parse_dictionary_any,
)
from redcap_flatten import _detect_delimiter, _open_text  # noqa: E402

DATE_ORDER_BY_VALIDATION: dict[str, tuple[str, str]] = {
    "date_ymd": ("ymd", "date"),
    "date_mdy": ("mdy", "date"),
    "date_dmy": ("dmy", "date"),
    "datetime_ymd": ("ymd", "datetime"),
    "datetime_mdy": ("mdy", "datetime"),
    "datetime_dmy": ("dmy", "datetime"),
    "datetime_seconds_ymd": ("ymd", "datetime_seconds"),
    "datetime_seconds_mdy": ("mdy", "datetime_seconds"),
    "datetime_seconds_dmy": ("dmy", "datetime_seconds"),
}

CROSSWALK_CSV_COLUMNS = [
    "rule_type",
    "source_variable",
    "target_variable",
    "old_value",
    "new_value",
    "status",
    "notes",
]


def convert_date_value(val: str, from_fmt: str, to_fmt: str) -> str:
    """Convert REDCap date/datetime string between YMD/MDY/DMY validation formats."""
    s = (val or "").strip()
    if not s or from_fmt == to_fmt:
        return val
    src_info = DATE_ORDER_BY_VALIDATION.get(from_fmt.strip().lower())
    dst_info = DATE_ORDER_BY_VALIDATION.get(to_fmt.strip().lower())
    if not src_info or not dst_info:
        return val

    src_order, _ = src_info
    dst_order, dst_kind = dst_info

    m = re.match(r"^(\d{1,4})[-/](\d{1,2})[-/](\d{1,4})(?:[T ](\d{1,2}:\d{2}(?::\d{2})?))?$", s)
    if not m:
        return val

    p1, p2, p3, time_part = m.group(1), m.group(2), m.group(3), m.group(4) or ""
    try:
        if src_order == "ymd":
            if len(p1) != 4:
                return val
            y, mo, d = int(p1), int(p2), int(p3)
        elif src_order == "mdy":
            if len(p3) != 4:
                return val
            mo, d, y = int(p1), int(p2), int(p3)
        else:  # dmy
            if len(p3) != 4:
                return val
            d, mo, y = int(p1), int(p2), int(p3)
        _dt.date(y, mo, d)
    except ValueError:
        return val

    if dst_order == "ymd":
        date_out = f"{y:04d}-{mo:02d}-{d:02d}"
    elif dst_order == "mdy":
        date_out = f"{mo:02d}-{d:02d}-{y:04d}"
    else:
        date_out = f"{d:02d}-{mo:02d}-{y:04d}"

    if time_part:
        if dst_kind == "datetime" and len(time_part) == 8:
            time_part = time_part[:5]
        elif dst_kind == "datetime_seconds" and len(time_part) == 5:
            time_part = time_part + ":00"
        return f"{date_out} {time_part}"
    return date_out


def build_migration_plan(
    schema_a: dict[str, Any],
    schema_b: dict[str, Any],
    diff_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic Cross-Database MigrationPlan from two parsed DictionarySchemas."""
    diff = diff_result or diff_dictionaries(schema_a, schema_b)
    fields_a_map = {f["variable_field_name"]: f for f in schema_a["fields"]}
    fields_b_map = {f["variable_field_name"]: f for f in schema_b["fields"]}

    rec_a = schema_a["record_id_field"]
    rec_b = schema_b["record_id_field"]
    record_id_rename = {"old": rec_a, "new": rec_b} if rec_a != rec_b else None

    column_renames: list[dict[str, Any]] = []
    rename_old_set: set[str] = set()
    pair_candidates: list[tuple[str, str, bool]] = []

    for ren in diff.get("probable_renames", []):
        ova = ren["old_variable"]
        nvb = ren["new_variable"]
        rename_old_set.add(ova)
        fa = fields_a_map[ova]
        fb = fields_b_map[nvb]
        is_cb = fa["field_type"] == "checkbox" or fb["field_type"] == "checkbox"
        column_renames.append(
            {
                "old_variable": ova,
                "new_variable": nvb,
                "field_type_a": fa["field_type"],
                "field_type_b": fb["field_type"],
                "score": ren["score"],
                "is_checkbox": is_cb,
            }
        )
        pair_candidates.append((ova, nvb, True))

    for fb in schema_b["fields"]:
        v = fb["variable_field_name"]
        if v in fields_a_map:
            pair_candidates.append((v, v, False))

    drop_variables: list[str] = [
        f["variable_field_name"]
        for f in schema_a["fields"]
        if f["variable_field_name"] not in fields_b_map and f["variable_field_name"] not in rename_old_set
    ]

    choice_recodes: list[dict[str, Any]] = []
    drop_checkbox_columns: list[dict[str, str]] = []
    date_conversions: list[dict[str, str]] = []
    manual_review: list[dict[str, str]] = []

    for va, vb, is_renamed in pair_candidates:
        fa = fields_a_map[va]
        fb = fields_b_map[vb]
        ta, tb = fa["field_type"], fb["field_type"]

        # Choice recoding / deleted choice checks
        if ta in CHOICE_TYPES and tb in CHOICE_TYPES:
            ca = fa.get("choices", [])
            cb = fb.get("choices", [])
            cb_by_code = {c["code"]: c["label"] for c in cb}
            label_to_codes_b: dict[str, list[str]] = {}
            for c in cb:
                lnorm = normalize_html_ws(c["label"]).lower()
                if lnorm:
                    label_to_codes_b.setdefault(lnorm, []).append(c["code"])

            code_map: dict[str, str] = {}
            unmapped_codes: list[dict[str, str]] = []
            for item_a in ca:
                ca_code = item_a["code"]
                ca_lbl = item_a["label"]
                ca_norm = normalize_html_ws(ca_lbl).lower()
                if ca_code in cb_by_code and normalize_html_ws(cb_by_code[ca_code]).lower() == ca_norm:
                    continue
                matches = label_to_codes_b.get(ca_norm, []) if ca_norm else []
                if len(matches) == 1 and matches[0] != ca_code:
                    code_map[ca_code] = matches[0]
                elif ca_code not in cb_by_code:
                    unmapped_codes.append({"code": ca_code, "label": ca_lbl})
                    if ta == "checkbox" or tb == "checkbox":
                        drop_checkbox_columns.append(
                            {
                                "source_column": f"{va}___{ca_code}",
                                "target_column": f"{vb}___{ca_code}",
                                "variable": vb,
                                "code": ca_code,
                                "label": ca_lbl,
                            }
                        )
                    else:
                        manual_review.append(
                            {
                                "severity": "critical",
                                "rule_type": "unmapped_choice_code",
                                "variable": vb,
                                "details": f"Choice '{ca_code}, {ca_lbl}' from {va} has no match in {vb}.",
                            }
                        )
                else:
                    # Code exists in both with different non-matching label -> needs human signoff
                    unmapped_codes.append({"code": ca_code, "label": ca_lbl})
                    manual_review.append(
                        {
                            "severity": "critical",
                            "rule_type": "ambiguous_choice_recode",
                            "variable": vb,
                            "details": f"Choice code '{ca_code}' changed label '{ca_lbl}' -> '{cb_by_code[ca_code]}' without unique target code swap.",
                        }
                    )

            if code_map or unmapped_codes:
                choice_recodes.append(
                    {
                        "variable_a": va,
                        "variable_b": vb,
                        "field_type": tb,
                        "renamed": is_renamed,
                        "code_map": code_map,
                        "unmapped_codes": unmapped_codes,
                    }
                )

        # Date format mismatches
        va_vt = fa["text_validation_type_or_show_slider_number"].strip().lower()
        vb_vt = fb["text_validation_type_or_show_slider_number"].strip().lower()
        if va_vt in DATE_ORDER_BY_VALIDATION and vb_vt in DATE_ORDER_BY_VALIDATION and va_vt != vb_vt:
            date_conversions.append(
                {
                    "variable_a": va,
                    "variable_b": vb,
                    "from_format": va_vt,
                    "to_format": vb_vt,
                }
            )

    # Missing Data Code recodes (XML vs XML)
    missing_code_recodes: dict[str, str] = {}
    pm_a = schema_a.get("project_metadata")
    pm_b = schema_b.get("project_metadata")
    if pm_a and pm_b:
        mdc_a = pm_a.get("missing_data_codes", [])
        mdc_b = pm_b.get("missing_data_codes", [])
        mdc_b_by_code = {c["code"]: c["label"] for c in mdc_b}
        lbl_to_mdc_b: dict[str, list[str]] = {}
        for c in mdc_b:
            ln = normalize_html_ws(c["label"]).lower()
            if ln:
                lbl_to_mdc_b.setdefault(ln, []).append(c["code"])
        for c in mdc_a:
            ca_code = c["code"]
            ca_norm = normalize_html_ws(c["label"]).lower()
            if ca_code in mdc_b_by_code and normalize_html_ws(mdc_b_by_code[ca_code]).lower() == ca_norm:
                continue
            matches = lbl_to_mdc_b.get(ca_norm, []) if ca_norm else []
            if len(matches) == 1 and matches[0] != ca_code:
                missing_code_recodes[ca_code] = matches[0]

    for ch in diff.get("changes", []):
        ct = ch["change_type"]
        if ct in (
            "field_type_changed_breaking",
            "event_removed",
            "event_form_removed",
            "repeating_config_removed",
            "validation_tightened_or_incompatible",
            "broken_reference",
        ):
            manual_review.append(
                {
                    "severity": ch["severity"],
                    "rule_type": ct,
                    "variable": ch["variable_name"],
                    "details": ch["impact_summary"],
                }
            )

    return {
        "meta": {
            "label_a": schema_a["label"],
            "label_b": schema_b["label"],
            "filename_a": schema_a["filename"],
            "filename_b": schema_b["filename"],
        },
        "record_id_rename": record_id_rename,
        "column_renames": column_renames,
        "drop_variables": drop_variables,
        "drop_checkbox_columns": drop_checkbox_columns,
        "choice_recodes": choice_recodes,
        "date_conversions": date_conversions,
        "missing_code_recodes": missing_code_recodes,
        "manual_review": manual_review,
    }


def apply_migration_crosswalk(
    source: str | Path,
    plan: dict[str, Any],
    output_path: str | Path | None = None,
    is_text: bool = False,
    filename: str | None = None,
) -> dict[str, Any]:
    """Apply a MigrationPlan crosswalk to a DB A data CSV/TSV export."""
    if is_text:
        raw_text = str(source)
        if raw_text.startswith("\ufeff"):
            raw_text = raw_text[1:]
        delim = _detect_delimiter_text(raw_text, filename or "")
        rows_raw = list(csv.reader(io.StringIO(raw_text, newline=""), delimiter=delim))
        src_name = filename or "data_a.csv"
    else:
        p = Path(source)
        if not p.is_file():
            raise FileNotFoundError(f"Data file not found: {p}")
        delim = _detect_delimiter(p)
        with _open_text(p) as fh:
            rows_raw = list(csv.reader(fh, delimiter=delim))
        src_name = p.name

    if not rows_raw:
        raise ValueError(f"Data file '{src_name}' is empty.")

    orig_headers = [h.strip() for h in rows_raw[0]]
    col_ren_map = {r["old_variable"]: r for r in plan.get("column_renames", [])}
    rec_ren = plan.get("record_id_rename")

    # Map original index -> working column name after record_id & probable variable renames
    renamed_headers: list[str] = []
    cols_renamed_count = 0
    for idx, h in enumerate(orig_headers):
        new_h = h
        if idx == 0 and rec_ren and h == rec_ren["old"]:
            new_h = rec_ren["new"]
            cols_renamed_count += 1
        elif h in col_ren_map:
            new_h = col_ren_map[h]["new_variable"]
            cols_renamed_count += 1
        elif "___" in h:
            prefix, suffix = h.split("___", 1)
            if prefix in col_ren_map:
                new_h = f"{col_ren_map[prefix]['new_variable']}___{suffix}"
                cols_renamed_count += 1
        renamed_headers.append(new_h)

    drop_var_set = set(plan.get("drop_variables", []))
    drop_cb_set = {d["target_column"] for d in plan.get("drop_checkbox_columns", [])}
    drop_cb_set.update(d["source_column"] for d in plan.get("drop_checkbox_columns", []))

    # Checkbox recodes: map working column var___old_code -> var___new_code
    cb_col_map: dict[str, str] = {}
    scalar_choice_recodes: dict[str, dict[str, str]] = {}
    for cr in plan.get("choice_recodes", []):
        vb = cr["variable_b"]
        cmap = cr.get("code_map", {})
        if not cmap:
            continue
        if cr["field_type"] == "checkbox":
            for old_c, new_c in cmap.items():
                cb_col_map[f"{vb}___{old_c}"] = f"{vb}___{new_c}"
        else:
            scalar_choice_recodes[vb] = cmap

    date_conv_map = {d["variable_b"]: d for d in plan.get("date_conversions", [])}
    missing_recodes = plan.get("missing_code_recodes", {})

    # Determine final kept columns & checkbox column renames
    kept_indices: list[tuple[int, str]] = []
    dropped_count = 0
    seen_out_headers: dict[str, int] = {}
    out_headers: list[str] = []

    for idx, wh in enumerate(renamed_headers):
        base_cb = wh.split("___", 1)[0] if "___" in wh else ""
        if wh in drop_var_set or (base_cb and base_cb in drop_var_set) or wh in drop_cb_set:
            dropped_count += 1
            continue
        final_h = cb_col_map.get(wh, wh)
        if final_h != wh and wh in cb_col_map:
            cols_renamed_count += 1
        if final_h not in seen_out_headers:
            seen_out_headers[final_h] = len(out_headers)
            out_headers.append(final_h)
        kept_indices.append((idx, final_h))

    cells_recoded = 0
    dates_converted = 0
    out_rows: list[dict[str, str]] = []

    for row_vals in rows_raw[1:]:
        if not any(v.strip() for v in row_vals):
            continue
        out_row = {h: "" for h in out_headers}
        for idx, final_h in kept_indices:
            val = _norm_nl(row_vals[idx]) if idx < len(row_vals) else ""
            trimmed = val.strip()

            if trimmed and trimmed in missing_recodes:
                val = missing_recodes[trimmed]
                trimmed = val.strip()
                cells_recoded += 1

            if final_h in scalar_choice_recodes and trimmed in scalar_choice_recodes[final_h]:
                val = scalar_choice_recodes[final_h][trimmed]
                cells_recoded += 1
            elif final_h in date_conv_map and trimmed:
                dc = date_conv_map[final_h]
                converted = convert_date_value(trimmed, dc["from_format"], dc["to_format"])
                if converted != trimmed:
                    dates_converted += 1
                val = converted

            if final_h in cb_col_map.values():
                # Checkbox merge: preserve "1" if either pre-merged or mapped column is checked
                if out_row[final_h] == "1" or val.strip() == "1":
                    out_row[final_h] = "1"
                elif out_row[final_h] == "":
                    out_row[final_h] = val
            else:
                out_row[final_h] = val
        out_rows.append(out_row)

    lines = [",".join(_csv_escape(h) for h in out_headers)]
    for row in out_rows:
        lines.append(",".join(_csv_escape(row.get(h, "")) for h in out_headers))
    csv_text = "\ufeff" + "\r\n".join(lines) + "\r\n"

    resolved_out = None
    if output_path:
        op = Path(output_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(csv_text, encoding="utf-8", newline="")
        resolved_out = str(op.resolve())

    return {
        "headers": out_headers,
        "rows": out_rows,
        "csv_text": csv_text,
        "stats": {
            "rows_processed": len(out_rows),
            "columns_renamed": cols_renamed_count,
            "columns_dropped": dropped_count,
            "cells_recoded": cells_recoded,
            "dates_converted": dates_converted,
        },
        "output_file": resolved_out,
    }


def render_crosswalk_csv(plan: dict[str, Any]) -> str:
    """Serialize MigrationPlan rules into a flat UTF-8-BOM CSV crosswalk."""
    rows: list[list[str]] = []
    rec = plan.get("record_id_rename")
    if rec:
        rows.append(["record_id_rename", rec["old"], rec["new"], "", "", "auto", "Rename primary record ID column"])
    for r in plan.get("column_renames", []):
        rows.append([
            "column_rename",
            r["old_variable"],
            r["new_variable"],
            r["field_type_a"],
            r["field_type_b"],
            "auto",
            f"Probable rename match score {int(round(r['score'] * 100))}%",
        ])
    for cr in plan.get("choice_recodes", []):
        for old_c, new_c in cr.get("code_map", {}).items():
            rows.append([
                "choice_recode",
                cr["variable_a"],
                cr["variable_b"],
                old_c,
                new_c,
                "auto",
                f"Remap {cr['field_type']} option '{old_c}' -> '{new_c}'",
            ])
        for um in cr.get("unmapped_codes", []):
            rows.append([
                "choice_unmapped",
                cr["variable_a"],
                cr["variable_b"],
                um["code"],
                "",
                "manual_review",
                f"Option '{um['code']}, {um['label']}' could not be auto-mapped",
            ])
    for dc in plan.get("date_conversions", []):
        rows.append([
            "date_format_convert",
            dc["variable_a"],
            dc["variable_b"],
            dc["from_format"],
            dc["to_format"],
            "auto",
            f"Convert dates {dc['from_format']} -> {dc['to_format']}",
        ])
    for old_m, new_m in plan.get("missing_code_recodes", {}).items():
        rows.append([
            "missing_code_recode",
            "(all)",
            "(all)",
            old_m,
            new_m,
            "auto",
            f"Remap missing data code '{old_m}' -> '{new_m}'",
        ])
    for dv in plan.get("drop_variables", []):
        rows.append(["drop_variable", dv, "", "", "", "auto", "Removed in target dictionary"])
    for dcb in plan.get("drop_checkbox_columns", []):
        rows.append([
            "drop_checkbox_column",
            dcb["source_column"],
            dcb["target_column"],
            dcb["code"],
            "",
            "auto",
            f"Checkbox option '{dcb['code']} ({dcb['label']})' removed in target",
        ])
    for mr in plan.get("manual_review", []):
        rows.append([
            "manual_review",
            mr.get("variable", ""),
            "",
            mr.get("rule_type", ""),
            mr.get("severity", ""),
            "manual_review",
            mr.get("details", ""),
        ])

    lines = [",".join(_csv_escape(c) for c in CROSSWALK_CSV_COLUMNS)]
    for r in rows:
        lines.append(",".join(_csv_escape(v) for v in r))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def render_migration_script_py(plan: dict[str, Any]) -> str:
    """Generate a self-contained zero-dependency Python 3 migration script embedding the plan."""
    plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
    label_a = plan.get("meta", {}).get("label_a", "Baseline")
    label_b = plan.get("meta", {}).get("label_b", "Target")
    return f'''#!/usr/bin/env python3
"""Auto-generated zero-dependency REDCap Cross-Database Migration Script.
Source: {label_a} -> Target: {label_b}
Usage:  python migrate_redcap_data.py input_db_a.csv output_db_b.csv
"""

from __future__ import annotations

import csv
import datetime as _dt
import json
import re
import sys
from pathlib import Path

PLAN = json.loads({json.dumps(plan_json)})

DATE_ORDERS = {json.dumps(DATE_ORDER_BY_VALIDATION)}


def convert_date_value(val: str, from_fmt: str, to_fmt: str) -> str:
    s = (val or "").strip()
    if not s or from_fmt == to_fmt:
        return val
    src_info = DATE_ORDERS.get(from_fmt.lower())
    dst_info = DATE_ORDERS.get(to_fmt.lower())
    if not src_info or not dst_info:
        return val
    src_order, _ = src_info
    dst_order, dst_kind = dst_info
    m = re.match(r"^(\\d{{1,4}})[-/](\\d{{1,2}})[-/](\\d{{1,4}})(?:[T ](\\d{{1,2}}:\\d{{2}}(?::\\d{{2}})?))?$", s)
    if not m:
        return val
    p1, p2, p3, time_part = m.group(1), m.group(2), m.group(3), m.group(4) or ""
    try:
        if src_order == "ymd":
            if len(p1) != 4:
                return val
            y, mo, d = int(p1), int(p2), int(p3)
        elif src_order == "mdy":
            if len(p3) != 4:
                return val
            mo, d, y = int(p1), int(p2), int(p3)
        else:
            if len(p3) != 4:
                return val
            d, mo, y = int(p1), int(p2), int(p3)
        _dt.date(y, mo, d)
    except ValueError:
        return val
    date_out = f"{{y:04d}}-{{mo:02d}}-{{d:02d}}" if dst_order == "ymd" else (
        f"{{mo:02d}}-{{d:02d}}-{{y:04d}}" if dst_order == "mdy" else f"{{d:02d}}-{{mo:02d}}-{{y:04d}}"
    )
    if time_part:
        if dst_kind == "datetime" and len(time_part) == 8:
            time_part = time_part[:5]
        elif dst_kind == "datetime_seconds" and len(time_part) == 5:
            time_part = time_part + ":00"
        return f"{{date_out}} {{time_part}}"
    return date_out


def open_text(path: Path):
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            with open(path, "r", encoding=enc, newline="") as fh:
                while fh.read(65536):
                    pass
            return open(path, "r", encoding=enc, newline="")
        except UnicodeDecodeError:
            continue
    return open(path, "r", encoding="latin-1", newline="")


def migrate_file(in_path: Path, out_path: Path) -> None:
    with open_text(in_path) as fh:
        rows_raw = list(csv.reader(fh))
    if not rows_raw:
        raise ValueError("Input CSV is empty.")

    orig_headers = [h.strip() for h in rows_raw[0]]
    col_ren_map = {{r["old_variable"]: r for r in PLAN.get("column_renames", [])}}
    rec_ren = PLAN.get("record_id_rename")
    renamed = []
    for idx, h in enumerate(orig_headers):
        nh = h
        if idx == 0 and rec_ren and h == rec_ren["old"]:
            nh = rec_ren["new"]
        elif h in col_ren_map:
            nh = col_ren_map[h]["new_variable"]
        elif "___" in h:
            prefix, suffix = h.split("___", 1)
            if prefix in col_ren_map:
                nh = f"{{col_ren_map[prefix]['new_variable']}}___{{suffix}}"
        renamed.append(nh)

    drop_vars = set(PLAN.get("drop_variables", []))
    drop_cbs = {{d["target_column"] for d in PLAN.get("drop_checkbox_columns", [])}}
    drop_cbs.update(d["source_column"] for d in PLAN.get("drop_checkbox_columns", []))

    cb_col_map = {{}}
    scalar_recodes = {{}}
    for cr in PLAN.get("choice_recodes", []):
        vb = cr["variable_b"]
        cmap = cr.get("code_map", {{}})
        if not cmap:
            continue
        if cr["field_type"] == "checkbox":
            for oc, nc in cmap.items():
                cb_col_map[f"{{vb}}___{{oc}}"] = f"{{vb}}___{{nc}}"
        else:
            scalar_recodes[vb] = cmap

    date_convs = {{d["variable_b"]: d for d in PLAN.get("date_conversions", [])}}
    missing_recodes = PLAN.get("missing_code_recodes", {{}})

    kept = []
    out_headers = []
    seen = set()
    for idx, wh in enumerate(renamed):
        base_cb = wh.split("___", 1)[0] if "___" in wh else ""
        if wh in drop_vars or (base_cb and base_cb in drop_vars) or wh in drop_cbs:
            continue
        fh_name = cb_col_map.get(wh, wh)
        if fh_name not in seen:
            seen.add(fh_name)
            out_headers.append(fh_name)
        kept.append((idx, fh_name))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8-sig", newline="") as out_fh:
        w = csv.DictWriter(out_fh, fieldnames=out_headers)
        w.writeheader()
        for rvals in rows_raw[1:]:
            if not any(v.strip() for v in rvals):
                continue
            out_row = {{h: "" for h in out_headers}}
            for idx, fh_name in kept:
                val = rvals[idx] if idx < len(rvals) else ""
                tr = val.strip()
                if tr and tr in missing_recodes:
                    val = missing_recodes[tr]
                    tr = val.strip()
                if fh_name in scalar_recodes and tr in scalar_recodes[fh_name]:
                    val = scalar_recodes[fh_name][tr]
                elif fh_name in date_convs and tr:
                    dc = date_convs[fh_name]
                    val = convert_date_value(tr, dc["from_format"], dc["to_format"])
                if fh_name in cb_col_map.values():
                    if out_row[fh_name] == "1" or val.strip() == "1":
                        out_row[fh_name] = "1"
                    elif out_row[fh_name] == "":
                        out_row[fh_name] = val
                else:
                    out_row[fh_name] = val
            w.writerow(out_row)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python migrate_redcap_data.py <input_db_a.csv> <output_db_b.csv>", file=sys.stderr)
        sys.exit(2)
    migrate_file(Path(sys.argv[1]), Path(sys.argv[2]))
'''


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Generate and optionally apply a cross-database REDCap data migration crosswalk."
    )
    ap.add_argument("dict_a", help="Baseline / Database A Data Dictionary CSV/TSV or ODM XML")
    ap.add_argument("dict_b", help="Target / Database B Data Dictionary CSV/TSV or ODM XML")
    ap.add_argument("--label-a", help="Label for Database A")
    ap.add_argument("--label-b", help="Label for Database B")
    ap.add_argument("--script-out", help="Write standalone Python migration script (.py)")
    ap.add_argument("--crosswalk-out", help="Write audit crosswalk table (.csv)")
    ap.add_argument("--data-in", help="Optional Database A data CSV/TSV to transform immediately")
    ap.add_argument("--data-out", help="Output CSV path when --data-in is supplied")
    args = ap.parse_args(argv)

    sa = parse_dictionary_any(args.dict_a, label=args.label_a)
    sb = parse_dictionary_any(args.dict_b, label=args.label_b)
    plan = build_migration_plan(sa, sb)

    if args.script_out:
        sp = Path(args.script_out)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(render_migration_script_py(plan), encoding="utf-8", newline="")
        print(f"Migration script written: {sp.resolve()}")

    if args.crosswalk_out:
        cp = Path(args.crosswalk_out)
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(render_crosswalk_csv(plan), encoding="utf-8", newline="")
        print(f"Crosswalk CSV written: {cp.resolve()}")

    if args.data_in:
        out_p = args.data_out or str(Path(args.data_in).with_name(f"{Path(args.data_in).stem}_migrated.csv"))
        res = apply_migration_crosswalk(args.data_in, plan, output_path=out_p)
        print(f"Migrated data written: {res['output_file']} ({res['stats']})")

    if not any((args.script_out, args.crosswalk_out, args.data_in)):
        print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
