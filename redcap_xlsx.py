#!/usr/bin/env python3
"""Zero-dependency Python 3 stdlib Excel (.xlsx) Multi-Sheet Workbook Builder.

Generates standards-compliant Office Open XML (.xlsx) workbooks using zipfile + minimal
OpenXML parts: bold frozen header row, auto-filter, adaptive column widths, numeric-safe
cells (preserving leading-zero IDs as strings), and multi-sheet workbook support.
"""

from __future__ import annotations

import html as _html
import io
import math
import re
import zipfile
from typing import Any

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_NUM_CELL_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)(?:\.\d+)?$")


def _col_letter(idx_1: int) -> str:
    """Convert 1-based column index to Excel column letter (1->A, 27->AA)."""
    out = []
    n = idx_1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _sanitize_sheet_names(sheets: list[dict[str, Any]]) -> list[str]:
    used: set[str] = set()
    names: list[str] = []
    for idx, sh in enumerate(sheets, start=1):
        raw = re.sub(r"[\[\]:*?/\\]", "_", str(sh.get("name") or f"Sheet{idx}")).strip() or f"Sheet{idx}"
        base = raw[:31]
        cand = base
        suffix_num = 2
        while cand.lower() in used:
            tag = f"_{suffix_num}"
            cand = base[: 31 - len(tag)] + tag
            suffix_num += 1
        used.add(cand.lower())
        names.append(cand)
    return names


def _xml_clean(val: Any) -> str:
    s = "" if val is None else str(val)
    return _ILLEGAL_XML_RE.sub("", s)


def _xml_esc(s: str) -> str:
    return _html.escape(s, quote=True)


def _is_excel_number(s: str) -> bool:
    if not s or len(s) > 15:
        return False
    if not _NUM_CELL_RE.match(s):
        return False
    try:
        v = float(s)
        return math.isfinite(v)
    except ValueError:
        return False


def _build_worksheet_xml(headers: list[str], rows: list[list[Any]]) -> bytes:
    ncols = max(1, len(headers))
    col_widths = [max(10, len(_xml_clean(h)) + 3) for h in headers] if headers else [14]

    row_xml_parts: list[str] = []

    if headers:
        cells = []
        for c_idx, h in enumerate(headers, start=1):
            ref = f"{_col_letter(c_idx)}1"
            txt = _xml_clean(h)
            cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t xml:space="preserve">{_xml_esc(txt)}</t></is></c>')
        row_xml_parts.append(f'<row r="1">{"".join(cells)}</row>')
        start_row = 2
    else:
        start_row = 1

    for r_offset, row in enumerate(rows):
        r_num = start_row + r_offset
        cells = []
        for c_idx in range(1, max(len(headers), len(row)) + 1):
            raw_v = row[c_idx - 1] if (c_idx - 1) < len(row) else ""
            ref = f"{_col_letter(c_idx)}{r_num}"
            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and math.isfinite(float(raw_v)):
                s_val = str(raw_v)
                if (c_idx - 1) < len(col_widths):
                    col_widths[c_idx - 1] = min(48, max(col_widths[c_idx - 1], len(s_val) + 2))
                cells.append(f'<c r="{ref}"><v>{s_val}</v></c>')
            else:
                txt = _xml_clean(raw_v)
                if (c_idx - 1) < len(col_widths):
                    col_widths[c_idx - 1] = min(48, max(col_widths[c_idx - 1], min(len(txt), 44) + 2))
                if _is_excel_number(txt):
                    cells.append(f'<c r="{ref}"><v>{txt}</v></c>')
                elif txt:
                    cells.append(
                        f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_xml_esc(txt)}</t></is></c>'
                    )
                else:
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t></t></is></c>')
        row_xml_parts.append(f'<row r="{r_num}">{"".join(cells)}</row>')

    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(col_widths, start=1)
    )
    last_row = max(1, (1 if headers else 0) + len(rows))
    last_col = _col_letter(ncols)
    autofilter_xml = f'<autoFilter ref="A1:{last_col}{last_row}"/>' if headers else ""
    freeze_xml = (
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        if headers
        else '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
    )

    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{freeze_xml}"
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        f"{autofilter_xml}"
        "</worksheet>"
    )
    return xml_str.encode("utf-8")


def build_xlsx_bytes(sheets: list[dict[str, Any]]) -> bytes:
    """Build a multi-sheet .xlsx workbook as bytes using Python 3 stdlib zipfile only."""
    if not sheets:
        raise ValueError("Cannot build an Excel workbook with zero sheets.")

    sheet_names = _sanitize_sheet_names(sheets)
    buf = io.BytesIO()

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FF1E293B"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    ).encode("utf-8")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    sheet_ct_overrides = []
    sheet_rels = []
    sheet_tags = []
    for idx, sname in enumerate(sheet_names, start=1):
        sheet_ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        sheet_rels.append(
            f'<Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        sheet_tags.append(f'<sheet name="{_xml_esc(sname)}" sheetId="{idx}" r:id="rId{idx}"/>')

    styles_rid = len(sheet_names) + 1
    sheet_rels.append(
        f'<Relationship Id="rId{styles_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f'{"".join(sheet_ct_overrides)}'
        "</Types>"
    ).encode("utf-8")

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(sheet_tags)}</sheets>'
        "</workbook>"
    ).encode("utf-8")

    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(sheet_rels)}'
        "</Relationships>"
    ).encode("utf-8")

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        for idx, sh in enumerate(sheets, start=1):
            ws_xml = _build_worksheet_xml(list(sh.get("headers") or []), list(sh.get("rows") or []))
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)

    return buf.getvalue()


def build_converter_xlsx(conv_res: dict[str, Any], dict_schema: dict[str, Any] | None = None) -> bytes:
    """Build multi-sheet Excel workbook for Single-Line Conversion (or Unpivot) output."""
    cols = list(conv_res.get("output_columns") or [])
    rows_raw = list(conv_res.get("all_rows") or conv_res.get("preview_rows") or [])
    data_rows = [[r.get(c, "") for c in cols] for r in rows_raw]

    sum_rows = [
        ["input_file", conv_res.get("input_file", "")],
        ["input_rows", conv_res.get("input_rows", 0)],
        ["output_rows", conv_res.get("output_rows", 0)],
        ["unique_records_total", conv_res.get("unique_records_total", 0)],
        ["output_column_count", conv_res.get("output_column_count", 0)],
        ["column_order", conv_res.get("column_order", "")],
    ]
    for fname, mode in (conv_res.get("resolved_modes") or {}).items():
        sum_rows.append([f"mode:{fname}", mode])

    sheets: list[dict[str, Any]] = [
        {"name": "SingleLine_Data", "headers": cols, "rows": data_rows},
        {"name": "Summary", "headers": ["Metric", "Value"], "rows": sum_rows},
    ]
    if dict_schema:
        dcols = ["variable_field_name", "form_name", "field_type", "field_label", "identifier", "required_field"]
        drows = [[f.get(c, "") for c in dcols] for f in dict_schema.get("fields", [])]
        sheets.append({"name": "Dictionary", "headers": dcols, "rows": drows})
    return build_xlsx_bytes(sheets)


def build_diff_xlsx(diff_res: dict[str, Any]) -> bytes:
    """Build 6-sheet Excel workbook for a 2-way REDCap Data Dictionary Diff."""
    m = diff_res.get("meta", {})
    s = diff_res.get("summary", {})
    sum_rows = [
        ["label_a", m.get("label_a", "")],
        ["filename_a", m.get("filename_a", "")],
        ["field_count_a", m.get("field_count_a", 0)],
        ["label_b", m.get("label_b", "")],
        ["filename_b", m.get("filename_b", "")],
        ["field_count_b", m.get("field_count_b", 0)],
        ["comparison_mode", m.get("comparison_mode", "")],
        ["critical", s.get("critical", 0)],
        ["high", s.get("high", 0)],
        ["medium", s.get("medium", 0)],
        ["low", s.get("low", 0)],
        ["total_changes", s.get("total_changes", 0)],
        ["probable_rename_count", s.get("probable_rename_count", 0)],
        ["broken_reference_count", s.get("broken_reference_count", 0)],
        ["project_changes_count", s.get("project_changes_count", 0)],
    ]
    chg_cols = [
        "severity", "change_type", "variable_name", "form_a", "form_b",
        "attribute", "old_value", "new_value", "choice_code", "related_variable", "impact_summary",
    ]
    chg_rows = [[c.get(k, "") for k in chg_cols] for c in diff_res.get("changes", [])]

    pm_cols = ["severity", "scope", "change_type", "target_name", "form_a", "form_b", "old_value", "new_value", "impact_summary"]
    pm_rows = [[p.get(k, "") for k in pm_cols] for p in diff_res.get("project_changes", [])]

    ren_cols = ["old_variable", "new_variable", "form_a", "form_b", "field_type_a", "field_type_b", "score", "reasons"]
    ren_rows = [
        [r.get("old_variable", ""), r.get("new_variable", ""), r.get("form_a", ""), r.get("form_b", ""), r.get("field_type_a", ""), r.get("field_type_b", ""), r.get("score", 0), ", ".join(r.get("reasons", []))]
        for r in diff_res.get("probable_renames", [])
    ]

    br_cols = ["source_variable", "source_form", "source_attribute", "target_reference", "target_variable", "status", "reason"]
    br_rows = [[b.get(k, "") for k in br_cols] for b in diff_res.get("broken_references", [])]

    fm_cols = ["form_name", "status", "fields_a", "fields_b", "added", "removed", "modified", "critical_count", "high_count"]
    fm_rows = [[f.get(k, "") for k in fm_cols] for f in diff_res.get("form_summary", [])]

    return build_xlsx_bytes([
        {"name": "Summary", "headers": ["Metric", "Value"], "rows": sum_rows},
        {"name": "Changes", "headers": chg_cols, "rows": chg_rows},
        {"name": "Project_Metadata", "headers": pm_cols, "rows": pm_rows},
        {"name": "Probable_Renames", "headers": ren_cols, "rows": ren_rows},
        {"name": "Broken_Refs", "headers": br_cols, "rows": br_rows},
        {"name": "Form_Summary", "headers": fm_cols, "rows": fm_rows},
    ])


def build_validation_xlsx(val_res: dict[str, Any]) -> bytes:
    """Build 3-sheet Excel workbook for Pre-Flight Data Validation."""
    m = val_res.get("meta", {})
    s = val_res.get("summary", {})
    sum_rows = [
        ["data_file", m.get("data_file", "")],
        ["target_label", m.get("target_label", "")],
        ["target_format", m.get("target_format", "")],
        ["rows_checked", m.get("rows_checked", 0)],
        ["columns_checked", m.get("columns_checked", 0)],
        ["ready_for_import", str(s.get("ready_for_import", False))],
        ["critical", s.get("critical", 0)],
        ["high", s.get("high", 0)],
        ["medium", s.get("medium", 0)],
        ["low", s.get("low", 0)],
        ["total_occurrences", s.get("total_occurrences", 0)],
        ["phi_populated_columns", s.get("phi_populated_columns", 0)],
    ]
    iss_cols = ["severity", "rule_id", "column", "variable_name", "form_name", "count", "sample_records", "sample_rows", "sample_values", "details"]
    iss_rows = [
        [
            i.get("severity", ""),
            i.get("rule_id", ""),
            i.get("column", ""),
            i.get("variable_name", ""),
            i.get("form_name", ""),
            i.get("count", 0),
            "; ".join(str(x) for x in i.get("sample_records", [])),
            "; ".join(str(x) for x in i.get("sample_rows", [])),
            "; ".join(str(x) for x in i.get("sample_values", [])),
            i.get("details", ""),
        ]
        for i in val_res.get("issues", [])
    ]
    phi_cols = ["column", "variable_name", "form_name", "non_empty_rows"]
    phi_rows = [[p.get(k, "") for k in phi_cols] for p in val_res.get("phi_audit", [])]
    return build_xlsx_bytes([
        {"name": "Summary", "headers": ["Metric", "Value"], "rows": sum_rows},
        {"name": "Validation_Issues", "headers": iss_cols, "rows": iss_rows},
        {"name": "PHI_Audit", "headers": phi_cols, "rows": phi_rows},
    ])


def build_multisite_xlsx(matrix_res: dict[str, Any]) -> bytes:
    """Build 2-sheet Excel workbook for Multi-Site Matrix Diff."""
    ss_cols = ["site_label", "filename", "schema_format", "field_count", "concordance_pct", "critical", "high", "medium", "low", "total_changes"]
    ss_rows = [[s.get(k, "") for k in ss_cols] for s in matrix_res.get("site_summaries", [])]
    labels = matrix_res.get("meta", {}).get("site_labels", [])
    mx_cols = ["variable_name", "master_form", "master_type", "in_master"]
    for lbl in labels:
        mx_cols.extend([f"{lbl}__status", f"{lbl}__summary"])
    mx_rows = []
    for r in matrix_res.get("variable_matrix", []):
        vals = [r.get("variable_name", ""), r.get("master_form", ""), r.get("master_type", ""), "true" if r.get("in_master") else "false"]
        for lbl in labels:
            st = (r.get("sites") or {}).get(lbl, {})
            vals.extend([st.get("status", ""), st.get("summary", "")])
        mx_rows.append(vals)
    return build_xlsx_bytes([
        {"name": "Site_Summary", "headers": ss_cols, "rows": ss_rows},
        {"name": "Variable_Matrix", "headers": mx_cols, "rows": mx_rows},
    ])
