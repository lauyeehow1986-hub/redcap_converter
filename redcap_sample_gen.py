#!/usr/bin/env python3
"""Zero-dependency synthetic REDCap CSV generator & converter diagnostic runner.

Reads any REDCap CDISC ODM 1.3.1 Metadata XML or CSV/TSV Data Dictionary (parsed via
redcap_dict_diff.parse_dictionary_any), generates deterministic zero-PHI sample exports
(raw or labeled with duplicate 'Complete?' flags and optional stress edge cases), and
optionally runs end-to-end converter diagnostics (row parity, column uniqueness, preview
header parity, blank-column anchoring, natural numeric repeat sorting, Complete? flag
integrity, unpivot round-trip, and validator pre-flight).

Requires only Python 3 standard library - no pip install, no PowerShell, no admin rights.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import io
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from redcap_dict_diff import parse_dictionary_any  # noqa: E402
from redcap_flatten import (  # noqa: E402
    _build_dict_lookup,
    _slug,
    convert_redcap,
    inspect_redcap,
    unpivot_singleline,
)
from redcap_validate import validate_redcap_data  # noqa: E402

_CHOICE_SUFFIX_RE = re.compile(r"\s*\(choice=[^)]*\)\s*$", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")
_COMPLETE_LABEL = {"0": "Incomplete", "1": "Unverified", "2": "Complete"}
_INT_TYPES = {"integer", "int"}
_NUM_DP_RE = re.compile(r"^number(?:_(\d+)dp)?(_comma_decimal)?$")


def _imul32(a: int, b: int) -> int:
    """Exact JS Math.imul(a, b) equivalent (32-bit signed product)."""
    res = ((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF)) & 0xFFFFFFFF
    return res - 0x100000000 if res & 0x80000000 else res


class _Mulberry32:
    """Exact cross-runtime deterministic PRNG matching JS Mulberry32 bit-for-bit."""

    def __init__(self, seed: int = 42) -> None:
        self.state = int(seed) & 0xFFFFFFFF

    def next_u32(self) -> int:
        self.state = (self.state + 0x6D2B79F5) & 0xFFFFFFFF
        t = self.state
        t = _imul32(t ^ ((t & 0xFFFFFFFF) >> 15), t | 1) & 0xFFFFFFFF
        t ^= (t + (_imul32(t ^ ((t & 0xFFFFFFFF) >> 7), t | 61) & 0xFFFFFFFF)) & 0xFFFFFFFF
        return (t ^ ((t & 0xFFFFFFFF) >> 14)) & 0xFFFFFFFF

    def next_float(self) -> float:
        return self.next_u32() / 4294967296.0

    def rand_int(self, lo: int, hi: int) -> int:
        if hi <= lo:
            return lo
        return lo + int(self.next_float() * (hi - lo + 1))


def _clean_label(text: str, fallback: str = "") -> str:
    s = _TAG_RE.sub(" ", str(text or ""))
    s = _WS_RE.sub(" ", s).strip()
    return s or fallback


def _strip_choice_suffix(text: str) -> str:
    return _CHOICE_SUFFIX_RE.sub("", text).strip()


def _parse_num_bound(raw: str) -> float | None:
    s = str(raw or "").strip()
    if not s or not _NUM_RE.match(s):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_date_bound(raw: str) -> _dt.date | None:
    s = str(raw or "").strip()
    m = _ISO_DATE_RE.match(s)
    if not m:
        return None
    try:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _format_date(d: _dt.date, vtype: str) -> str:
    vl = vtype.lower()
    yyyy = f"{d.year:04d}"
    mm = f"{d.month:02d}"
    dd = f"{d.day:02d}"
    if "mdy" in vl:
        date_s = f"{mm}-{dd}-{yyyy}"
    elif "dmy" in vl:
        date_s = f"{dd}-{mm}-{yyyy}"
    else:
        date_s = f"{yyyy}-{mm}-{dd}"

    if vl.startswith("datetime_seconds"):
        return f"{date_s} 09:30:15"
    if vl.startswith("datetime"):
        return f"{date_s} 09:30"
    return date_s


def _format_number(val: float, dp: int, comma_decimal: bool) -> str:
    s = f"{val:.{dp}f}"
    return s.replace(".", ",") if comma_decimal else s


def _make_record_id(rec_idx: int, rec_field: dict[str, Any] | None) -> str:
    vt = str((rec_field or {}).get("text_validation_type_or_show_slider_number", "")).strip().lower()
    if vt in _INT_TYPES or vt == "float" or _NUM_DP_RE.match(vt):
        return str(rec_idx)
    if vt == "email":
        return f"rec{rec_idx}@example.test"
    return f"REC-{rec_idx:03d}"


def _gen_field_value(
    field: dict[str, Any],
    rec_idx: int,
    rid: str,
    inst_num: int,
    export_format: str,
    include_stress_cases: bool,
    rng: _Mulberry32,
) -> str:
    ftype = str(field.get("field_type", "text") or "text").strip().lower()
    var = str(field.get("variable_field_name", "") or "").strip()
    vtype = str(field.get("text_validation_type_or_show_slider_number", "") or "").strip().lower()
    if vtype == "int":
        vtype = "integer"
    elif vtype == "float":
        vtype = "number"
    is_phi = str(field.get("identifier", "") or "").strip().lower() == "y"
    choices = field.get("choices") or []

    if ftype in ("radio", "dropdown", "select"):
        if not choices:
            return "1" if export_format == "raw" else "Option 1"
        pick = choices[rng.rand_int(0, len(choices) - 1)]
        if export_format == "labeled":
            return str(pick.get("label") or pick.get("code") or "")
        return str(pick.get("code") or "")

    if ftype == "yesno":
        bit = rng.rand_int(0, 1)
        if export_format == "labeled":
            return "Yes" if bit == 1 else "No"
        return str(bit)

    if ftype == "truefalse":
        bit = rng.rand_int(0, 1)
        if export_format == "labeled":
            return "True" if bit == 1 else "False"
        return str(bit)

    if ftype == "slider":
        lo = _parse_num_bound(field.get("text_validation_min", ""))
        hi = _parse_num_bound(field.get("text_validation_max", ""))
        lo_i = int(lo) if lo is not None else 0
        hi_i = int(hi) if hi is not None else 100
        if hi_i < lo_i:
            hi_i = lo_i + 100
        return str(rng.rand_int(lo_i, hi_i))

    if ftype == "calc":
        return str(rng.rand_int(10, 99))

    if ftype == "sql":
        return "1"

    if ftype == "notes":
        if include_stress_cases and inst_num == 1 and rec_idx == 1:
            return f'Note for {rid}, "check"\nLine 2'
        return f"Sample note {rec_idx}"

    if ftype in ("file", "signature"):
        return ""

    # Default / text field (validation-aware)
    if vtype == "integer":
        lo = _parse_num_bound(field.get("text_validation_min", ""))
        hi = _parse_num_bound(field.get("text_validation_max", ""))
        lo_i = int(lo) if lo is not None else 1
        hi_i = int(hi) if hi is not None else max(lo_i + 10, 100)
        if hi_i < lo_i:
            hi_i = lo_i
        return str(rng.rand_int(lo_i, hi_i))

    m_num = _NUM_DP_RE.match(vtype)
    if m_num:
        dp = int(m_num.group(1)) if m_num.group(1) else 1
        comma_dec = bool(m_num.group(2))
        lo = _parse_num_bound(field.get("text_validation_min", ""))
        hi = _parse_num_bound(field.get("text_validation_max", ""))
        lo_f = lo if lo is not None else 1.0
        hi_f = hi if hi is not None else max(lo_f + 10.0, 100.0)
        if hi_f < lo_f:
            hi_f = lo_f
        raw_v = lo_f + rng.next_float() * (hi_f - lo_f)
        # Keep strictly inside [lo_f, hi_f] after rounding
        val_r = round(raw_v, dp)
        if val_r < lo_f:
            val_r = lo_f
        if val_r > hi_f:
            val_r = hi_f
        return _format_number(val_r, dp, comma_dec)

    if vtype.startswith("date"):
        d_lo = _parse_date_bound(field.get("text_validation_min", "")) or _dt.date(2025, 1, 15)
        d_hi = _parse_date_bound(field.get("text_validation_max", "")) or _dt.date(2025, 12, 20)
        if d_hi < d_lo:
            d_hi = d_lo
        span = (d_hi - d_lo).days
        pick_d = d_lo + _dt.timedelta(days=rng.rand_int(0, min(span, 3650)))
        return _format_date(pick_d, vtype)

    if vtype == "time":
        return f"{rng.rand_int(8, 17):02d}:{rng.rand_int(0, 59):02d}"
    if vtype == "time_mm_ss":
        return f"{rng.rand_int(0, 59):02d}:{rng.rand_int(0, 59):02d}"
    if vtype == "time_hh_mm_ss":
        return f"{rng.rand_int(8, 17):02d}:{rng.rand_int(0, 59):02d}:{rng.rand_int(0, 59):02d}"
    if vtype == "email":
        return f"sample{rec_idx}@example.test"
    if vtype.startswith("phone"):
        return f"(555) 010-{rec_idx:04d}"
    if vtype.startswith("zipcode"):
        return f"{10000 + (rec_idx % 89999):05d}"
    if vtype == "alpha_only":
        return "SampleAlpha"

    if is_phi:
        return f"[SYNTHETIC_ID_{rec_idx}]"
    return f"Sample {var} {rec_idx}"


def _serialize_csv_text(headers: list[str], rows: list[list[str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(headers)
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def generate_sample_csv(
    schema: dict[str, Any],
    *,
    num_records: int = 5,
    export_format: str = "raw",
    max_repeat: int = 3,
    include_stress_cases: bool = True,
    seed: int = 42,
    include_dag: bool = False,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Generate deterministic zero-PHI REDCap CSV sample data matching an XML/Dict schema."""
    n_recs = max(1, min(500, int(num_records)))
    max_rep = max(1, min(25, int(max_repeat)))
    fmt = str(export_format or "raw").strip().lower()
    if fmt not in ("raw", "labeled"):
        raise ValueError(f"Invalid export_format '{export_format}'. Choose 'raw' or 'labeled'.")

    rng = _Mulberry32(seed)
    warnings: list[str] = []

    fields_all: list[dict[str, Any]] = list(schema.get("fields") or [])
    if not fields_all:
        raise ValueError("Schema contains no fields.")

    rec_id_field = str(schema.get("record_id_field") or fields_all[0]["variable_field_name"]).strip()
    rec_field_obj = next((f for f in fields_all if f["variable_field_name"] == rec_id_field), fields_all[0])

    # Ordered forms
    forms: list[str] = []
    seen_forms: set[str] = set()
    for frm in list(schema.get("forms") or []):
        fn = str(frm or "").strip()
        if fn and fn not in seen_forms:
            seen_forms.add(fn)
            forms.append(fn)
    for f in fields_all:
        fn = str(f.get("form_name", "") or "").strip()
        if fn and fn not in seen_forms:
            seen_forms.add(fn)
            forms.append(fn)
    if not forms:
        forms = ["form_1"]

    pm = schema.get("project_metadata") or {}
    raw_form_labels = dict(pm.get("form_labels") or {})
    form_labels = {fn: str(raw_form_labels.get(fn) or fn).strip() for fn in forms}

    events_meta = list(pm.get("events") or [])
    is_longitudinal = bool(pm.get("is_longitudinal")) or len(events_meta) > 1
    if is_longitudinal and events_meta:
        events = [
            {
                "unique_event_name": str(e.get("unique_event_name") or "").strip(),
                "event_name": str(e.get("event_name") or e.get("unique_event_name") or "").strip(),
            }
            for e in events_meta
            if str(e.get("unique_event_name") or "").strip()
        ]
    else:
        events = [{"unique_event_name": "", "event_name": ""}]
        is_longitudinal = False

    ev_form_map_raw = dict(pm.get("event_form_mappings") or {})
    event_forms: dict[str, list[str]] = {}
    for ev in events:
        uev = ev["unique_event_name"]
        mapped = [fn for fn in (ev_form_map_raw.get(uev) or []) if fn in seen_forms] if uev else list(forms)
        event_forms[uev] = mapped if mapped else list(forms)

    repeating_events: set[str] = {
        str(r.get("unique_event_name") or "").strip()
        for r in (pm.get("repeating_events") or [])
        if str(r.get("unique_event_name") or "").strip()
    }
    repeating_inst_map: dict[str, set[str]] = {}
    for r in (pm.get("repeating_instruments") or []):
        r_uev = str(r.get("unique_event_name") or "").strip() if is_longitudinal else ""
        r_frm = str(r.get("form_name") or "").strip()
        if r_frm and r_frm in seen_forms:
            repeating_inst_map.setdefault(r_uev, set()).add(r_frm)

    has_repeating = bool(repeating_events) or any(bool(s) for s in repeating_inst_map.values())
    surveys_raw = pm.get("surveys") or {}
    survey_forms: set[str] = {
        str(k).strip()
        for k, v in (surveys_raw.items() if isinstance(surveys_raw, dict) else [])
        if str(k).strip() in seen_forms and (not isinstance(v, dict) or v.get("survey_enabled", True))
    }

    # Group fields by form, skipping record_id, descriptive, and synthetic <form>_complete
    form_fields: dict[str, list[dict[str, Any]]] = {fn: [] for fn in forms}
    for f in fields_all:
        vn = str(f.get("variable_field_name", "") or "").strip()
        fn = str(f.get("form_name", "") or "").strip() or forms[0]
        ft = str(f.get("field_type", "text") or "text").strip().lower()
        if not vn or vn == rec_id_field or ft == "descriptive":
            continue
        if vn == f"{fn}_complete":
            continue
        form_fields.setdefault(fn, []).append(f)

    # Pick up to 1 optional blank column per form for stress testing
    blank_vars: set[str] = set()
    if include_stress_cases:
        for fn in forms:
            flds = form_fields.get(fn, [])
            if len(flds) >= 3:
                for cand in flds:
                    c_ft = str(cand.get("field_type", "text") or "text").strip().lower()
                    c_req = str(cand.get("required_field", "") or "").strip().lower() == "y"
                    c_bl = str(cand.get("branching_logic", "") or "").strip()
                    if not c_req and not c_bl and c_ft not in ("checkbox", "file", "signature", "calc", "sql"):
                        blank_vars.add(cand["variable_field_name"])
                        break

    # Build canonical column specs: (header_label, kind, form_name, field_obj, cb_code)
    col_specs: list[dict[str, Any]] = []
    rec_hdr = (
        _clean_label(rec_field_obj.get("field_label", ""), "Record ID")
        if fmt == "labeled"
        else rec_id_field
    )
    col_specs.append({"header": rec_hdr, "kind": "record_id"})

    if is_longitudinal:
        col_specs.append({"header": "Event Name" if fmt == "labeled" else "redcap_event_name", "kind": "event"})
    if has_repeating:
        col_specs.append(
            {"header": "Repeat Instrument" if fmt == "labeled" else "redcap_repeat_instrument", "kind": "rep_inst"}
        )
        col_specs.append(
            {"header": "Repeat Instance" if fmt == "labeled" else "redcap_repeat_instance", "kind": "rep_num"}
        )
    if include_dag:
        col_specs.append(
            {"header": "Data Access Group" if fmt == "labeled" else "redcap_data_access_group", "kind": "dag"}
        )
    if survey_forms:
        col_specs.append(
            {"header": "Survey Identifier" if fmt == "labeled" else "redcap_survey_identifier", "kind": "survey_id"}
        )

    blank_columns: list[str] = []
    for fn in forms:
        if fn in survey_forms:
            col_specs.append(
                {
                    "header": "Survey Timestamp" if fmt == "labeled" else f"{fn}_timestamp",
                    "kind": "timestamp",
                    "form": fn,
                }
            )
        for f in form_fields.get(fn, []):
            vn = f["variable_field_name"]
            ft = str(f.get("field_type", "text") or "text").strip().lower()
            flbl = _strip_choice_suffix(_clean_label(f.get("field_label", ""), vn))
            if ft == "checkbox":
                ch_list = list(f.get("choices") or [])
                if not ch_list:
                    ch_list = [{"code": "1", "label": "Option 1"}]
                for c in ch_list:
                    code = str(c.get("code", "")).strip()
                    clbl = _clean_label(c.get("label", ""), code)
                    hdr = f"{flbl} (choice={clbl})" if fmt == "labeled" else f"{vn}___{code}"
                    col_specs.append(
                        {"header": hdr, "kind": "checkbox", "form": fn, "field": f, "code": code}
                    )
            else:
                hdr = flbl if fmt == "labeled" else vn
                is_blank = vn in blank_vars
                if is_blank:
                    blank_columns.append(hdr)
                col_specs.append(
                    {"header": hdr, "kind": "field", "form": fn, "field": f, "is_blank": is_blank}
                )
        col_specs.append(
            {
                "header": "Complete?" if fmt == "labeled" else f"{fn}_complete",
                "kind": "complete",
                "form": fn,
            }
        )

    headers = [c["header"] for c in col_specs]
    n_cols = len(headers)

    # Identify first repeating unit for natural-sort [1, 2, 10] stress test
    stress_i10_target: tuple[str, str] | None = None
    if include_stress_cases and n_recs >= 2 and max_rep >= 3:
        for ev in events:
            uev = ev["unique_event_name"]
            if uev in repeating_events:
                stress_i10_target = (uev, "")
                break
            ri_set = repeating_inst_map.get(uev, set())
            for fn in event_forms.get(uev, []):
                if fn in ri_set:
                    stress_i10_target = (uev, fn)
                    break
            if stress_i10_target is not None:
                break

    stress_cases_applied: list[str] = []
    if include_stress_cases:
        if blank_columns:
            stress_cases_applied.append(f"blank_columns:{len(blank_columns)}")
        if stress_i10_target is not None:
            stress_cases_applied.append("natural_sort_i1_i2_i10")
        if n_recs >= 3:
            stress_cases_applied.append("sparse_record_2")
        if any(str(f.get("field_type", "")).lower() == "notes" for f in fields_all):
            stress_cases_applied.append("multiline_quoted_notes")
        stress_cases_applied.append("varied_complete_status")

    dag_names = ["site_a", "site_b"]
    rows: list[list[str]] = []
    used_i10 = False

    def _fill_form_cells(
        row_arr: list[str],
        active_forms: set[str],
        rec_idx: int,
        rid: str,
        inst_num: int,
        row_seq: int,
    ) -> None:
        for ci, spec in enumerate(col_specs):
            kind = spec["kind"]
            fn = spec.get("form", "")
            if kind not in ("timestamp", "field", "checkbox", "complete") or fn not in active_forms:
                continue
            if kind == "timestamp":
                row_arr[ci] = f"2025-05-{((rec_idx + inst_num) % 27) + 1:02d} 10:{(row_seq * 7) % 60:02d}:00"
            elif kind == "complete":
                code = str((rec_idx + inst_num + row_seq) % 3)
                row_arr[ci] = _COMPLETE_LABEL[code] if fmt == "labeled" else code
            elif kind == "checkbox":
                # Keep one checkbox object check consistent: choose deterministically per cell
                bit = 1 if (rng.rand_int(0, 2) == 0) else 0
                if fmt == "labeled":
                    row_arr[ci] = "Checked" if bit == 1 else "Unchecked"
                else:
                    row_arr[ci] = str(bit)
            elif kind == "field":
                if spec.get("is_blank"):
                    row_arr[ci] = ""
                else:
                    row_arr[ci] = _gen_field_value(
                        spec["field"], rec_idx, rid, inst_num, fmt, include_stress_cases, rng
                    )

    row_seq = 0
    for rec_idx in range(1, n_recs + 1):
        rid = _make_record_id(rec_idx, rec_field_obj)
        dag_val = dag_names[(rec_idx - 1) % len(dag_names)] if include_dag else ""
        is_sparse_rec = include_stress_cases and n_recs >= 3 and rec_idx == 2

        for ev_idx, ev in enumerate(events):
            uev = ev["unique_event_name"]
            ev_out = ev["event_name"] if fmt == "labeled" else uev
            assigned = event_forms.get(uev, [])
            if not assigned:
                continue
            if is_sparse_rec and ev_idx > 0:
                continue

            if uev in repeating_events:
                if stress_i10_target == (uev, "") and rec_idx == n_recs:
                    inst_list = [1, 2, 10]
                    used_i10 = True
                elif is_sparse_rec:
                    inst_list = [1]
                else:
                    inst_list = list(range(1, min(max_rep, 2 if rec_idx % 2 == 0 else max_rep) + 1))
                active_set = set(assigned)
                for inst_num in inst_list:
                    row_seq += 1
                    row_arr = [""] * n_cols
                    for ci, spec in enumerate(col_specs):
                        k = spec["kind"]
                        if k == "record_id":
                            row_arr[ci] = rid
                        elif k == "event":
                            row_arr[ci] = ev_out
                        elif k == "rep_num":
                            row_arr[ci] = str(inst_num)
                        elif k == "dag":
                            row_arr[ci] = dag_val
                    _fill_form_cells(row_arr, active_set, rec_idx, rid, inst_num, row_seq)
                    rows.append(row_arr)
                continue

            ri_set = repeating_inst_map.get(uev, set())
            static_forms = [fn for fn in assigned if fn not in ri_set]
            rep_forms = [fn for fn in assigned if fn in ri_set]

            # Emit single static row for non-repeating forms (or anchor row if no repeating forms)
            if static_forms or not rep_forms:
                row_seq += 1
                row_arr = [""] * n_cols
                for ci, spec in enumerate(col_specs):
                    k = spec["kind"]
                    if k == "record_id":
                        row_arr[ci] = rid
                    elif k == "event":
                        row_arr[ci] = ev_out
                    elif k == "dag":
                        row_arr[ci] = dag_val
                _fill_form_cells(row_arr, set(static_forms), rec_idx, rid, 1, row_seq)
                rows.append(row_arr)

            # Emit repeating instrument rows
            for r_idx_f, r_frm in enumerate(rep_forms):
                if is_sparse_rec and r_idx_f > 0:
                    continue
                if stress_i10_target == (uev, r_frm) and rec_idx == n_recs:
                    inst_list = [1, 2, 10]
                    used_i10 = True
                elif is_sparse_rec:
                    inst_list = [1]
                else:
                    inst_list = list(range(1, min(max_rep, 2 if rec_idx % 2 == 0 else max_rep) + 1))
                ri_out = form_labels.get(r_frm, r_frm) if fmt == "labeled" else r_frm
                for inst_num in inst_list:
                    row_seq += 1
                    row_arr = [""] * n_cols
                    for ci, spec in enumerate(col_specs):
                        k = spec["kind"]
                        if k == "record_id":
                            row_arr[ci] = rid
                        elif k == "event":
                            row_arr[ci] = ev_out
                        elif k == "rep_inst":
                            row_arr[ci] = ri_out
                        elif k == "rep_num":
                            row_arr[ci] = str(inst_num)
                        elif k == "dag":
                            row_arr[ci] = dag_val
                    _fill_form_cells(row_arr, {r_frm}, rec_idx, rid, inst_num, row_seq)
                    rows.append(row_arr)

    csv_text = _serialize_csv_text(headers, rows)

    study_raw = str(pm.get("study_name") or schema.get("label") or "redcap_sample")
    study_slug = _slug(study_raw).lower()[:40]
    filename_suggestion = f"{study_slug}_synthetic_{fmt}.csv"

    written_path = None
    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text("\ufeff" + csv_text.replace("\n", "\r\n"), encoding="utf-8", newline="")
        written_path = str(out_p.resolve())

    return {
        "csv_text": csv_text,
        "output_file": written_path,
        "filename_suggestion": filename_suggestion,
        "export_format": fmt,
        "num_records": n_recs,
        "total_rows": len(rows),
        "total_columns": n_cols,
        "forms": forms,
        "events": [e["unique_event_name"] for e in events if e["unique_event_name"]],
        "repeating_instruments": sorted({fn for s in repeating_inst_map.values() for fn in s}),
        "repeating_events": sorted(repeating_events),
        "blank_columns": blank_columns,
        "has_i10_stress": used_i10,
        "stress_cases_applied": stress_cases_applied,
        "seed": int(seed),
        "warnings": warnings,
    }


def run_converter_diagnostics(
    schema: dict[str, Any],
    *,
    num_records: int = 5,
    export_format: str = "raw",
    max_repeat: int = 3,
    include_stress_cases: bool = True,
    seed: int = 42,
    include_dag: bool = False,
) -> dict[str, Any]:
    """Generate sample CSV from schema and run end-to-end converter self-diagnostics."""
    sample = generate_sample_csv(
        schema,
        num_records=num_records,
        export_format=export_format,
        max_repeat=max_repeat,
        include_stress_cases=include_stress_cases,
        seed=seed,
        include_dag=include_dag,
    )
    checks: list[dict[str, str]] = []

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        csv_p = td / sample["filename_suggestion"]
        csv_p.write_text(sample["csv_text"], encoding="utf-8", newline="")

        ins = inspect_redcap(csv_p, dictionary_schema=schema)
        res_field = convert_redcap(
            csv_p, default_mode="wide", column_order="field", dictionary_schema=schema, return_all_rows=True
        )
        res_event = convert_redcap(
            csv_p, default_mode="wide", column_order="event", dictionary_schema=schema, return_all_rows=True
        )
        prev_field = convert_redcap(
            csv_p, default_mode="wide", column_order="field", dictionary_schema=schema, preview_limit=1
        )
        prev_event = convert_redcap(
            csv_p, default_mode="wide", column_order="event", dictionary_schema=schema, preview_limit=1
        )

        # 1. Row count parity
        ok_rows = (
            res_field["output_rows"] == res_field["unique_records_total"] == sample["num_records"]
            and res_event["output_rows"] == res_event["unique_records_total"] == sample["num_records"]
        )
        checks.append({
            "id": "row_count_parity",
            "label": "Row count parity (output == unique records)",
            "status": "pass" if ok_rows else "fail",
            "detail": f"field={res_field['output_rows']}/{sample['num_records']}, event={res_event['output_rows']}/{sample['num_records']}",
        })

        # 2. Unique output columns
        f_cols = res_field["output_columns"]
        e_cols = res_event["output_columns"]
        ok_uniq = len(f_cols) == len(set(f_cols)) and len(e_cols) == len(set(e_cols))
        checks.append({
            "id": "unique_output_columns",
            "label": "Unique output column headers",
            "status": "pass" if ok_uniq else "fail",
            "detail": f"field={len(f_cols)} cols (unique {len(set(f_cols))}), event={len(e_cols)} cols (unique {len(set(e_cols))})",
        })

        # 3. Preview header parity
        ok_prev = prev_field["output_columns"] == f_cols and prev_event["output_columns"] == e_cols
        checks.append({
            "id": "preview_header_parity",
            "label": "Preview (limit=1) matches full export headers",
            "status": "pass" if ok_prev else "fail",
            "detail": "Exact header match in field & event modes" if ok_prev else "Header mismatch detected",
        })

        # 4. Blank column anchoring
        if sample["blank_columns"]:
            anchored_bad: list[str] = []
            # Check in event mode: if a blank column is from a non-final form, it shouldn't sit after final form's complete col
            final_form = sample["forms"][-1] if sample["forms"] else ""
            dlook = _build_dict_lookup(schema)
            for bc in sample["blank_columns"]:
                bfrm = dlook["field_to_form"].get(bc) or dlook["label_to_form"].get(_clean_label(bc).lower(), "")
                if bc in e_cols and bfrm and final_form and bfrm != final_form:
                    bc_idx = e_cols.index(bc)
                    # Check if there is at least one column from a later form after bc
                    if bc_idx == len(e_cols) - 1:
                        anchored_bad.append(bc)
            checks.append({
                "id": "blank_column_anchoring",
                "label": "Totally blank columns stay anchored",
                "status": "pass" if not anchored_bad else "fail",
                "detail": (
                    f"{len(sample['blank_columns'])} blank col(s) anchored"
                    if not anchored_bad
                    else f"Displaced to end: {anchored_bad}"
                ),
            })
        else:
            checks.append({
                "id": "blank_column_anchoring",
                "label": "Totally blank columns stay anchored",
                "status": "pass",
                "detail": "No eligible blank columns in schema",
            })

        # 5. Repeating instance natural numeric sort (i1, i2, i10)
        if sample["has_i10_stress"]:
            bad_sort: list[str] = []
            i10_cols = [c for c in f_cols if c.endswith("_i10")]
            for c10 in i10_cols:
                prefix = c10[:-4]
                c1 = prefix + "_i1"
                c2 = prefix + "_i2"
                if c1 in f_cols and c2 in f_cols:
                    if not (f_cols.index(c1) < f_cols.index(c2) < f_cols.index(c10)):
                        bad_sort.append(prefix)
            checks.append({
                "id": "repeat_natural_sort",
                "label": "Natural numeric sort (i1, i2, i10)",
                "status": "pass" if not bad_sort else "fail",
                "detail": (
                    f"Verified {len(i10_cols)} i10 column(s)"
                    if (i10_cols and not bad_sort)
                    else (f"Misordered: {bad_sort[:3]}" if bad_sort else "No i10 columns emitted")
                ),
            })
        else:
            checks.append({
                "id": "repeat_natural_sort",
                "label": "Natural numeric sort (i1, i2, i10)",
                "status": "pass",
                "detail": "No repeating i10 stress case triggered",
            })

        # 6. Complete? flag integrity
        if sample["export_format"] == "labeled":
            comp_cols = [c for c in e_cols if c.startswith("Complete?")]
            ok_comp = len(comp_cols) >= len(sample["forms"])
            detail_comp = f"{len(comp_cols)} disambiguated Complete? output column(s) for {len(sample['forms'])} form(s)"
        else:
            comp_bases = [f"{fn}_complete" for fn in sample["forms"]]
            present = sum(1 for cb in comp_bases if any(c == cb or c.startswith(cb + "__") for c in e_cols))
            ok_comp = present == len(comp_bases)
            detail_comp = f"{present}/{len(comp_bases)} form _complete flag(s) preserved"
        checks.append({
            "id": "complete_flag_integrity",
            "label": "Form status (Complete?) flag integrity",
            "status": "pass" if ok_comp else "fail",
            "detail": detail_comp,
        })

        # 7. Unpivot round-trip
        wide_buf = io.StringIO()
        w = csv.DictWriter(wide_buf, fieldnames=f_cols, lineterminator="\n")
        w.writeheader()
        w.writerows(res_field["all_rows"])
        try:
            unp = unpivot_singleline(wide_buf.getvalue(), is_text=True, filename="sample_wide.csv")
            ok_unp = unp["output_rows"] >= sample["num_records"]
            unp_detail = f"Reconstructed {unp['output_rows']} long row(s) x {len(unp['output_columns'])} col(s)"
            unp_status = "pass" if ok_unp else "fail"
        except Exception as exc:
            unp_status = "fail"
            unp_detail = str(exc)
        checks.append({
            "id": "unpivot_roundtrip",
            "label": "Round-trip Flatten -> Unpivot",
            "status": unp_status,
            "detail": unp_detail,
        })

        # 8. Validator pre-flight (raw mode only)
        if sample["export_format"] == "raw":
            val_res = validate_redcap_data(csv_p, schema)
            vs = val_res["summary"]
            v_crit = vs.get("critical", 0)
            v_high = vs.get("high", 0)
            if v_crit == 0 and v_high == 0:
                v_status = "pass"
            else:
                v_status = "warn"
            checks.append({
                "id": "validator_preflight",
                "label": "Validator pre-flight against uploaded XML/Dict",
                "status": v_status,
                "detail": f"critical={v_crit}, high={v_high}, medium={vs.get('medium', 0)}, low={vs.get('low', 0)}",
            })
        else:
            checks.append({
                "id": "validator_preflight",
                "label": "Validator pre-flight against uploaded XML/Dict",
                "status": "pass",
                "detail": "Skipped for labeled export (validator targets raw codes)",
            })

    summary = {
        "pass": sum(1 for c in checks if c["status"] == "pass"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "fail": sum(1 for c in checks if c["status"] == "fail"),
        "total": len(checks),
    }
    return {
        "sample": {k: v for k, v in sample.items() if k != "csv_text"},
        "inspect_summary": {
            "total_rows": ins["total_rows"],
            "unique_records": ins["unique_records"],
            "field_count": ins["field_count"],
            "ordering_source": ins["ordering_source"],
            "disambiguated_count": len(ins.get("disambiguated_headers", [])),
        },
        "checks": checks,
        "summary": summary,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Generate zero-PHI synthetic REDCap CSV sample data from Metadata XML or Data Dictionary."
    )
    ap.add_argument("dictionary", help="Path to REDCap ODM XML or CSV/TSV Data Dictionary")
    ap.add_argument("-o", "--output", help="Output CSV path (optional; omits file write if not set)")
    ap.add_argument("--records", type=int, default=5, help="Number of synthetic records (1-500, default 5)")
    ap.add_argument("--format", dest="export_format", choices=("raw", "labeled"), default="raw")
    ap.add_argument("--max-repeat", type=int, default=3, help="Max repeating instances per record (default 3)")
    ap.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed (default 42)")
    ap.add_argument("--no-stress", action="store_true", help="Disable injected stress edge cases")
    ap.add_argument("--dag", action="store_true", help="Include synthetic Data Access Group column")
    ap.add_argument("--diagnostics", action="store_true", help="Run converter diagnostics and print JSON summary")
    args = ap.parse_args(argv)

    schema = parse_dictionary_any(args.dictionary)
    if args.diagnostics:
        diag = run_converter_diagnostics(
            schema,
            num_records=args.records,
            export_format=args.export_format,
            max_repeat=args.max_repeat,
            include_stress_cases=not args.no_stress,
            seed=args.seed,
            include_dag=args.dag,
        )
        print(json.dumps(diag, indent=2))
        return 1 if diag["summary"]["fail"] > 0 else 0

    res = generate_sample_csv(
        schema,
        num_records=args.records,
        export_format=args.export_format,
        max_repeat=args.max_repeat,
        include_stress_cases=not args.no_stress,
        seed=args.seed,
        include_dag=args.dag,
        output_path=args.output,
    )
    meta = {k: v for k, v in res.items() if k != "csv_text"}
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
