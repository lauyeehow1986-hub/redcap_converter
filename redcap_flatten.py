#!/usr/bin/env python3
"""Compact, zero-dependency REDCap Repeating Instruments & Events Single-Line Converter.

Works on any REDCap CSV/TSV export (classic or longitudinal, raw or labeled headers).
Requires only Python 3 standard library - no pip install, no PowerShell, no admin rights.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import statistics
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any

# Allow large clinical narrative cells without hitting Python's 131 KB CSV field default
_csv_limit = min(sys.maxsize, 2**31 - 1)
while _csv_limit > 131072:
    try:
        csv.field_size_limit(_csv_limit)
        break
    except OverflowError:
        _csv_limit //= 2

# Raw and labeled REDCap system column aliases (lowercased for matching)
SYS_EVENT_COLS = {"redcap_event_name", "event name"}
SYS_INST_NAME_COLS = {"redcap_repeat_instrument", "repeat instrument"}
SYS_INST_NUM_COLS = {"redcap_repeat_instance", "repeat instance"}
SYS_DAG_COLS = {"redcap_data_access_group", "data access group"}
SYS_SURVEY_COLS = {"redcap_survey_identifier", "survey identifier"}

VALID_MODES = {"auto", "wide", "join", "unique", "first", "last", "count", "min", "max", "sum", "mean"}
VALID_COLUMN_ORDERS = {"field", "event"}


def _open_text(path: str | Path):
    """Open CSV/TSV handling UTF-8 BOM and common Windows encodings."""
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            with open(path, "r", encoding=enc, newline="") as fh:
                while fh.read(65536):
                    pass
            return open(path, "r", encoding=enc, newline="")
        except UnicodeDecodeError:
            continue
    return open(path, "r", encoding="latin-1", newline="")


def _detect_delimiter(path: str | Path) -> str:
    with _open_text(path) as fh:
        sample = fh.read(8192)
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        return dialect.delimiter
    except csv.Error:
        return "\t" if str(path).lower().endswith(".tsv") else ","


def _norm_label(text: str) -> str:
    """Strip HTML tags and collapse whitespace + lowercase for REDCap label matching."""
    s = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", s).strip().lower()


def _disambiguate_headers(
    raw_headers: list[str],
    raw_rows: list[list[str]],
    dlook: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Deterministically disambiguate duplicate CSV headers (e.g. REDCap labeled 'Complete?').

    Returns (unique_headers, header_meta). When all non-empty headers are already unique,
    returns immediately with zero row scanning overhead.
    """
    empty_meta: dict[str, Any] = {
        "disambiguated_owner_form": {},
        "disambiguated_complete_cols": set(),
        "disambiguated_headers": [],
    }
    counts: dict[str, int] = {}
    for h in raw_headers:
        if h:
            counts[h] = counts.get(h, 0) + 1
    if not any(cnt > 1 for cnt in counts.values()):
        return raw_headers, empty_meta

    f2f = dlook.get("field_to_form", {}) if dlook else {}
    l2f = dlook.get("label_to_form", {}) if dlook else {}
    fn2l = dlook.get("form_name_to_label", {}) if dlook else {}
    fl2n = dlook.get("form_label_to_name", {}) if dlook else {}
    canon_forms = dlook.get("canonical_forms", []) if dlook else []

    inst_name_idx = -1
    sys_idxs: set[int] = set()
    for i, h in enumerate(raw_headers):
        hl = h.strip().lower()
        if hl in SYS_INST_NAME_COLS and inst_name_idx == -1:
            inst_name_idx = i
        if hl in SYS_EVENT_COLS or hl in SYS_INST_NAME_COLS or hl in SYS_INST_NUM_COLS or hl in SYS_DAG_COLS or hl in SYS_SURVEY_COLS:
            sys_idxs.add(i)
    first_nonempty_idx = next((i for i, h in enumerate(raw_headers) if h), 0)
    sys_idxs.add(first_nonempty_idx)

    dup_idxs = {i for i, h in enumerate(raw_headers) if h and counts.get(h, 0) > 1 and i not in sys_idxs}
    if not dup_idxs:
        return raw_headers, empty_meta

    # Precompute single observed repeating instrument per column (only when Repeat Instrument col exists)
    single_ri_cache: dict[int, str] = {}
    if inst_name_idx != -1:
        needed: set[int] = set(dup_idxs)
        for ci in dup_idxs:
            j = ci - 1
            while j >= 0 and j not in sys_idxs and raw_headers[j].lower() != "complete?":
                needed.add(j)
                j -= 1
            if raw_headers[ci].lower() == "survey timestamp":
                j = ci + 1
                while j < len(raw_headers) and j not in sys_idxs and raw_headers[j].lower() not in ("complete?", "survey timestamp"):
                    needed.add(j)
                    j += 1
        seen_static: dict[int, bool] = {c: False for c in needed}
        seen_ri: dict[int, set[str]] = {c: set() for c in needed}
        active = list(needed)
        for r in raw_rows:
            if not active:
                break
            ri_val = r[inst_name_idx].strip() if inst_name_idx < len(r) else ""
            next_active: list[int] = []
            for c in active:
                cell = r[c].strip() if c < len(r) else ""
                if cell != "":
                    if not ri_val:
                        seen_static[c] = True
                        continue
                    seen_ri[c].add(ri_val)
                    if len(seen_ri[c]) > 1:
                        continue
                next_active.append(c)
            active = next_active
        for c in needed:
            if not seen_static[c] and len(seen_ri[c]) == 1:
                single_ri_cache[c] = next(iter(seen_ri[c]))

    def _resolve_meta_form(h_raw: str) -> str:
        if h_raw in f2f:
            return f2f[h_raw]
        if "___" in h_raw:
            bv = h_raw.split("___", 1)[0]
            if bv in f2f:
                return f2f[bv]
        nl = _norm_label(h_raw)
        if nl and nl in l2f:
            return l2f[nl]
        return ""

    complete_positions = [i for i, h in enumerate(raw_headers) if h.lower() == "complete?"]
    complete_k_map = {pos: k for k, pos in enumerate(complete_positions)}

    used_names: set[str] = {h for h in raw_headers if h and counts.get(h, 0) == 1}
    new_headers = list(raw_headers)
    occ_counter: dict[str, int] = {}
    disamb_owner: dict[str, str] = {}
    disamb_complete: set[str] = set()
    disamb_list: list[dict[str, Any]] = []

    for c_idx, h in enumerate(raw_headers):
        if c_idx not in dup_idxs:
            if h:
                used_names.add(h)
            continue
        hl = h.lower()
        occ_idx = occ_counter.get(h, 0) + 1
        occ_counter[h] = occ_idx

        section_tag = ""
        owner_form = ""

        # Tier 1: Observed single repeating instrument on column itself
        obs_ri = single_ri_cache.get(c_idx, "")
        if obs_ri:
            owner_form = fl2n.get(obs_ri.lower(), obs_ri)
            section_tag = obs_ri

        # Tier 2: Attached Metadata XML / Data Dictionary neighbor lookup
        if not section_tag and (canon_forms or f2f or l2f):
            frm = ""
            j = c_idx - 1
            while j >= 0 and j not in sys_idxs and raw_headers[j].lower() != "complete?":
                frm = _resolve_meta_form(raw_headers[j])
                if frm:
                    break
                j -= 1
            if not frm and hl == "survey timestamp":
                j = c_idx + 1
                while j < len(raw_headers) and j not in sys_idxs and raw_headers[j].lower() not in ("complete?", "survey timestamp"):
                    frm = _resolve_meta_form(raw_headers[j])
                    if frm:
                        break
                    j += 1
            if not frm and hl == "complete?" and len(complete_positions) == len(canon_forms):
                frm = canon_forms[complete_k_map[c_idx]]
            if frm:
                owner_form = frm
                section_tag = fn2l.get(frm, frm)

        # Tier 3: Preceding column's observed single repeating instrument (CSV-only fallback)
        if not section_tag:
            j = c_idx - 1
            while j >= 0 and j not in sys_idxs and raw_headers[j].lower() != "complete?":
                pri = single_ri_cache.get(j, "")
                if pri:
                    owner_form = fl2n.get(pri.lower(), pri)
                    section_tag = pri
                    break
                j -= 1
            if not section_tag and hl == "survey timestamp":
                j = c_idx + 1
                while j < len(raw_headers) and j not in sys_idxs and raw_headers[j].lower() not in ("complete?", "survey timestamp"):
                    pri = single_ri_cache.get(j, "")
                    if pri:
                        owner_form = fl2n.get(pri.lower(), pri)
                        section_tag = pri
                        break
                    j += 1

        # Tier 4: 1-based occurrence fallback
        if not section_tag:
            section_tag = str(occ_idx)

        cand = f"{h} ({section_tag})"
        if cand in used_names:
            n = 2
            while f"{h} ({section_tag} {n})" in used_names:
                n += 1
            cand = f"{h} ({section_tag} {n})"

        used_names.add(cand)
        new_headers[c_idx] = cand
        if owner_form:
            disamb_owner[cand] = owner_form
        if hl == "complete?":
            disamb_complete.add(cand)
        disamb_list.append(
            {
                "column_index": c_idx,
                "original": h,
                "renamed": cand,
                "owner_form": owner_form,
            }
        )

    return new_headers, {
        "disambiguated_owner_form": disamb_owner,
        "disambiguated_complete_cols": disamb_complete,
        "disambiguated_headers": disamb_list,
    }


def _read_rows(
    path: str | Path,
    delimiter: str | None = None,
    dlook: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, str]], str, dict[str, Any]]:
    delim = delimiter or _detect_delimiter(path)
    with _open_text(path) as fh:
        reader = csv.reader(fh, delimiter=delim)
        try:
            first_row = next(reader)
        except StopIteration:
            raise ValueError(f"No header row found in {path}")
        raw_headers = [h.strip() if h else "" for h in first_row]
        if not any(raw_headers):
            raise ValueError(f"No header row found in {path}")
        raw_rows = [r for r in reader if r]
    headers, header_meta = _disambiguate_headers(raw_headers, raw_rows, dlook)
    rows: list[dict[str, str]] = []
    hdr_len = len(headers)
    for r in raw_rows:
        r_len = len(r)
        obj: dict[str, str] = {}
        for c_idx in range(hdr_len):
            obj[headers[c_idx]] = r[c_idx] if c_idx < r_len else ""
        rows.append(obj)
    return headers, rows, delim, header_meta


def _find_col(headers: list[str], aliases: set[str]) -> str | None:
    for h in headers:
        if h.strip().lower() in aliases:
            return h
    return None


def _parse_int_safe(val: str) -> tuple[int, str]:
    s = val.strip()
    if s.isdigit():
        return (0, f"{int(s):09d}")
    return (1, s)


def _instance_sort_key(rn: str) -> tuple[int, int, str]:
    """Sort non-repeating rows (empty instance) first, then numeric instances naturally."""
    s = rn.strip()
    if not s:
        return (0, 0, "")
    if s.isdigit():
        return (1, 0, f"{int(s):09d}")
    return (1, 1, s)


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", text.strip()).strip("_")
    return s or "x"


def _load_dict_schema(
    dictionary_path: str | Path | None = None,
    dictionary_schema: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if dictionary_schema is not None:
        return dictionary_schema
    if dictionary_path:
        from redcap_dict_diff import parse_dictionary_any

        return parse_dictionary_any(dictionary_path)
    return None


def _dedup_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _build_dict_lookup(schema: dict[str, Any] | None) -> dict[str, Any]:
    if not schema:
        return {
            "field_meta": {},
            "cb_meta": {},
            "decode_maps": {},
            "phi_vars": set(),
            "forms": [],
            "canonical_forms": [],
            "canonical_events": [],
            "event_forms": {},
            "event_label_to_name": {},
            "event_name_to_label": {},
            "form_name_to_label": {},
            "form_label_to_name": {},
            "form_max_row": {},
            "repeating_instruments": set(),
            "field_to_form": {},
            "label_to_form": {},
            "label_rank": {},
            "field_rank": {},
            "has_xml_metadata": False,
        }
    field_meta: dict[str, dict[str, Any]] = {}
    cb_meta: dict[str, dict[str, str]] = {}
    decode_maps: dict[str, dict[str, str]] = {}
    phi_vars: set[str] = set()
    field_to_form: dict[str, str] = {}
    label_to_form: dict[str, str] = {}
    label_rank: dict[str, tuple[float, int]] = {}
    ambig_labels: set[str] = set()
    field_rank: dict[str, tuple[float, int]] = {}
    form_max_row: dict[str, float] = {}

    def _register_label(norm_l: str, frm_name: str, rk: tuple[float, int]) -> None:
        if not norm_l or not frm_name or norm_l in ambig_labels:
            return
        prev = label_to_form.get(norm_l)
        if prev is None:
            label_to_form[norm_l] = frm_name
            label_rank[norm_l] = rk
        elif prev != frm_name:
            ambig_labels.add(norm_l)
            label_to_form.pop(norm_l, None)
            label_rank.pop(norm_l, None)

    for idx_f, f in enumerate(schema.get("fields", []), start=1):
        v = f["variable_field_name"]
        frm = f.get("form_name", "") or ""
        r_idx = float(f.get("row_index") or idx_f)
        field_meta[v] = f
        if frm:
            field_to_form[v] = frm
            if r_idx > form_max_row.get(frm, 0.0):
                form_max_row[frm] = r_idx
            _register_label(_norm_label(f.get("field_label", "")), frm, (r_idx, 0))
        field_rank[v] = (r_idx, 0)
        if str(f.get("identifier", "")).strip().lower() == "y":
            phi_vars.add(v)
        ft = f.get("field_type", "")
        if ft in ("radio", "dropdown", "select"):
            cmap = {c["code"]: c["label"] for c in f.get("choices", []) if c.get("label")}
            if cmap:
                decode_maps[v] = cmap
        elif ft == "yesno":
            decode_maps[v] = {"1": "Yes", "0": "No"}
        elif ft == "truefalse":
            decode_maps[v] = {"1": "True", "0": "False"}
        elif ft == "checkbox":
            flbl = f.get("field_label", "") or ""
            base_flbl = re.sub(r"\s*\(choice=[^)]*\)\s*$", "", flbl, flags=re.IGNORECASE).strip()
            for c_idx, c in enumerate(f.get("choices", [])):
                cb_col = f"{v}___{c['code']}"
                cb_clbl = c.get("label", "")
                cb_meta[cb_col] = {
                    "parent_variable": v,
                    "code": c["code"],
                    "choice_label": cb_clbl,
                }
                if frm:
                    field_to_form[cb_col] = frm
                    if cb_clbl:
                        _register_label(_norm_label(f"{base_flbl} (choice={cb_clbl})"), frm, (r_idx, c_idx + 1))
                field_rank[cb_col] = (r_idx, c_idx + 1)

    canonical_forms = _dedup_preserve(list(schema.get("forms", [])))
    pm = schema.get("project_metadata") or None
    raw_form_labels = dict(pm.get("form_labels", {})) if pm else {}
    form_name_to_label: dict[str, str] = {}
    form_label_to_name: dict[str, str] = {}
    for frm in canonical_forms:
        flbl = str(raw_form_labels.get(frm) or frm).strip()
        form_name_to_label[frm] = flbl
        form_label_to_name[frm.lower()] = frm
        form_label_to_name.setdefault(frm.replace("_", " ").lower(), frm)
        if flbl:
            form_label_to_name[flbl.lower()] = frm
        comp_col = f"{frm}_complete"
        if comp_col not in field_to_form:
            field_to_form[comp_col] = frm
        if comp_col not in field_rank:
            field_rank[comp_col] = (form_max_row.get(frm, 0.0) + 0.5, 0)

    canonical_events = _dedup_preserve([e["unique_event_name"] for e in pm.get("events", [])]) if pm else []
    event_label_to_name: dict[str, str] = {}
    event_name_to_label: dict[str, str] = {}
    if pm:
        for e in pm.get("events", []):
            uev = str(e.get("unique_event_name") or "").strip()
            elbl = str(e.get("event_name") or uev).strip()
            if uev:
                event_name_to_label[uev] = elbl
                event_label_to_name[uev.lower()] = uev
                if elbl:
                    event_label_to_name.setdefault(elbl.lower(), uev)
    event_forms = dict(pm.get("event_form_mappings", {})) if pm else {}
    repeating_instruments = {r["form_name"] for r in pm.get("repeating_instruments", []) if r.get("form_name")} if pm else set()

    return {
        "field_meta": field_meta,
        "cb_meta": cb_meta,
        "decode_maps": decode_maps,
        "phi_vars": phi_vars,
        "forms": canonical_forms,
        "canonical_forms": canonical_forms,
        "canonical_events": canonical_events,
        "event_forms": event_forms,
        "event_label_to_name": event_label_to_name,
        "event_name_to_label": event_name_to_label,
        "form_name_to_label": form_name_to_label,
        "form_label_to_name": form_label_to_name,
        "form_max_row": form_max_row,
        "repeating_instruments": repeating_instruments,
        "field_to_form": field_to_form,
        "label_to_form": label_to_form,
        "label_rank": label_rank,
        "field_rank": field_rank,
        "has_xml_metadata": bool(pm),
    }


def inspect_redcap(
    path: str | Path,
    id_col: str | None = None,
    delimiter: str | None = None,
    dictionary_path: str | Path | None = None,
    dictionary_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect any REDCap CSV/TSV export and classify every field."""
    schema = _load_dict_schema(dictionary_path, dictionary_schema)
    dlook = _build_dict_lookup(schema)
    headers, rows, delim, header_meta = _read_rows(path, delimiter, dlook)
    rec_col = id_col if (id_col and id_col in headers) else next((h for h in headers if h), headers[0])
    event_col = _find_col(headers, SYS_EVENT_COLS)
    inst_name_col = _find_col(headers, SYS_INST_NAME_COLS)
    inst_num_col = _find_col(headers, SYS_INST_NUM_COLS)
    dag_col = _find_col(headers, SYS_DAG_COLS)
    survey_col = _find_col(headers, SYS_SURVEY_COLS)

    sys_cols = {c for c in (rec_col, event_col, inst_name_col, inst_num_col, dag_col, survey_col) if c}
    data_fields = [h for h in headers if h and h not in sys_cols]

    records: set[str] = set()
    events: list[str] = []
    events_seen: set[str] = set()
    repeat_instruments: list[str] = []
    rep_inst_seen: set[str] = set()
    max_instance = 0

    # Per-field provenance tracking
    field_stats: dict[str, dict[str, Any]] = {
        f: {
            "non_empty": 0,
            "in_static": False,
            "in_rep_instrument": set(),
            "in_rep_event": False,
            "events": set(),
            "max_per_record": 0,
            "_rec_counts": {},
        }
        for f in data_fields
    }

    for row in rows:
        rid = row.get(rec_col, "").strip()
        if not rid:
            continue
        records.add(rid)
        ev = row.get(event_col, "").strip() if event_col else ""
        ri = row.get(inst_name_col, "").strip() if inst_name_col else ""
        rn = row.get(inst_num_col, "").strip() if inst_num_col else ""

        if ev and ev not in events_seen:
            events_seen.add(ev)
            events.append(ev)
        if ri and ri not in rep_inst_seen:
            rep_inst_seen.add(ri)
            repeat_instruments.append(ri)
        if rn.isdigit():
            max_instance = max(max_instance, int(rn))

        is_rep_inst = bool(ri)
        is_rep_evt = bool(rn) and not is_rep_inst

        for f in data_fields:
            val = row.get(f, "").strip()
            if val != "":
                st = field_stats[f]
                st["non_empty"] += 1
                if ev:
                    st["events"].add(ev)
                if is_rep_inst:
                    st["in_rep_instrument"].add(ri)
                elif is_rep_evt:
                    st["in_rep_event"] = True
                else:
                    st["in_static"] = True
                rc = st["_rec_counts"]
                rc[rid] = rc.get(rid, 0) + 1
                if rc[rid] > st["max_per_record"]:
                    st["max_per_record"] = rc[rid]

    fields_out = []
    for idx, f in enumerate(data_fields, 1):
        st = field_stats[f]
        if st["in_rep_instrument"]:
            kind = "repeating_instrument"
        elif st["in_rep_event"]:
            kind = "repeating_event"
        elif len(st["events"]) > 1 or st["max_per_record"] > 1:
            kind = "longitudinal"
        else:
            kind = "static"
        entry = {
            "index": idx,
            "name": f,
            "kind": kind,
            "non_empty": st["non_empty"],
            "max_per_record": st["max_per_record"],
            "instruments": sorted(st["in_rep_instrument"]),
            "events": sorted(st["events"]),
        }
        if schema is not None:
            cb_info = dlook["cb_meta"].get(f)
            parent_v = cb_info["parent_variable"] if cb_info else (f.split("___", 1)[0] if "___" in f else f)
            df = dlook["field_meta"].get(f) or dlook["field_meta"].get(parent_v)
            if df:
                entry["form_name"] = df.get("form_name", "")
                entry["field_type"] = df.get("field_type", "")
                entry["field_label"] = df.get("field_label", "")
                entry["is_identifier"] = parent_v in dlook["phi_vars"]
            else:
                entry["form_name"] = dlook["field_to_form"].get(f, "")
                entry["field_type"] = ""
                entry["field_label"] = ""
                entry["is_identifier"] = False
            if cb_info:
                entry["parent_variable"] = cb_info["parent_variable"]
                entry["choice_label"] = cb_info["choice_label"]
        fields_out.append(entry)

    canonical_events = _dedup_preserve(dlook["canonical_events"] + events)
    canonical_instruments = _dedup_preserve(dlook["canonical_forms"] + repeat_instruments)
    if dlook["canonical_events"]:
        obs_ev_set = set(events)
        events = [e for e in canonical_events if e in obs_ev_set]
    if dlook["canonical_forms"]:
        obs_ri_set = set(repeat_instruments)
        repeat_instruments = [r for r in canonical_instruments if r in obs_ri_set]

    ordering_source = (
        "metadata_xml"
        if dlook["has_xml_metadata"]
        else ("data_dictionary" if schema is not None else "csv")
    )

    out_inspect: dict[str, Any] = {
        "file": str(path),
        "delimiter": delim,
        "total_rows": len(rows),
        "unique_records": len(records),
        "id_col": rec_col,
        "system_columns": {
            "event": event_col,
            "repeat_instrument": inst_name_col,
            "repeat_instance": inst_num_col,
            "dag": dag_col,
            "survey_identifier": survey_col,
        },
        "events": events,
        "repeat_instruments": repeat_instruments,
        "canonical_events": canonical_events,
        "canonical_instruments": canonical_instruments,
        "ordering_source": ordering_source,
        "max_repeat_instance": max_instance,
        "field_count": len(fields_out),
        "fields": fields_out,
    }
    if schema is not None:
        out_inspect["dictionary_loaded"] = True
        out_inspect["dictionary_label"] = schema.get("label", "")
        out_inspect["phi_fields"] = [e["name"] for e in fields_out if e.get("is_identifier")]
        out_inspect["forms"] = dlook["forms"]
    if header_meta["disambiguated_headers"]:
        out_inspect["disambiguated_headers"] = header_meta["disambiguated_headers"]
    return out_inspect


def _build_slot_key(ev: str, ri: str, rn: str, has_multi_events: bool) -> str:
    parts = []
    if ev and has_multi_events:
        parts.append(_slug(ev))
    if ri:
        parts.append(_slug(ri))
    if rn:
        parts.append(f"i{rn}")
    return "_".join(parts) if parts else "base"


def _aggregate_values(
    items: list[tuple[str, str]],
    mode: str,
    sep: str,
    tag_instance: bool,
) -> str:
    """Collapse [(slot_label, value), ...] into a single string."""
    if not items:
        return ""
    vals = [v for _, v in items]
    if mode == "first":
        return vals[0]
    if mode == "last":
        return vals[-1]
    if mode == "count":
        return str(len(vals))
    if mode == "unique":
        seen: list[str] = []
        seen_set: set[str] = set()
        for slot, v in items:
            if v not in seen_set:
                seen_set.add(v)
                seen.append(f"[{slot}] {v}" if (tag_instance and slot != "base") else v)
        return sep.join(seen)
    if mode == "join":
        if tag_instance:
            return sep.join(f"[{slot}] {v}" if slot != "base" else v for slot, v in items)
        return sep.join(vals)
    if mode in ("min", "max", "sum", "mean"):
        nums = []
        for v in vals:
            try:
                nums.append(float(v))
            except ValueError:
                pass
        if not nums:
            return ""
        if mode == "min":
            res = min(nums)
        elif mode == "max":
            res = max(nums)
        elif mode == "sum":
            res = sum(nums)
        else:
            res = statistics.fmean(nums)
        return f"{int(res)}" if res.is_integer() and mode != "mean" else f"{res:.4g}"
    return sep.join(vals)


def convert_redcap(
    input_path: str | Path,
    output_path: str | Path | None = None,
    fields: list[str] | None = None,
    default_mode: str = "wide",
    field_modes: dict[str, str] | None = None,
    id_col: str | None = None,
    include_dag: bool = True,
    sep: str = "; ",
    tag_instance: bool = False,
    filter_events: list[str] | None = None,
    filter_instruments: list[str] | None = None,
    delimiter: str | None = None,
    preview_limit: int | None = None,
    column_order: str = "field",
    dictionary_path: str | Path | None = None,
    dictionary_schema: dict[str, Any] | None = None,
    decode_labels: bool = False,
    label_checkbox_headers: bool = False,
    exclude_identifiers: bool = False,
    return_all_rows: bool = False,
    event_order: list[str] | None = None,
    instrument_order: list[str] | None = None,
) -> dict[str, Any]:
    """Flatten a multi-line REDCap export into one line per record."""
    if default_mode not in VALID_MODES:
        raise ValueError(f"Invalid default_mode '{default_mode}'. Choose from {sorted(VALID_MODES)}")
    if column_order not in VALID_COLUMN_ORDERS:
        raise ValueError(f"Invalid column_order '{column_order}'. Choose from {sorted(VALID_COLUMN_ORDERS)}")

    schema = _load_dict_schema(dictionary_path, dictionary_schema)
    dlook = _build_dict_lookup(schema)
    headers, rows, delim, header_meta = _read_rows(input_path, delimiter, dlook)
    disamb_owner_form: dict[str, str] = header_meta["disambiguated_owner_form"]
    disamb_complete_cols: set[str] = header_meta["disambiguated_complete_cols"]
    rec_col = id_col if (id_col and id_col in headers) else next((h for h in headers if h), headers[0])
    event_col = _find_col(headers, SYS_EVENT_COLS)
    inst_name_col = _find_col(headers, SYS_INST_NAME_COLS)
    inst_num_col = _find_col(headers, SYS_INST_NUM_COLS)
    dag_col = _find_col(headers, SYS_DAG_COLS)
    survey_col = _find_col(headers, SYS_SURVEY_COLS)

    sys_cols = {c for c in (rec_col, event_col, inst_name_col, inst_num_col, dag_col, survey_col) if c}

    # Resolve selected fields (supports wildcards like symptoms___*)
    if not fields:
        selected = [h for h in headers if h and h not in sys_cols]
    else:
        selected = []
        for pattern in fields:
            if "*" in pattern:
                rx = re.compile("^" + re.escape(pattern).replace(r"\*", ".*") + "$")
                for h in headers:
                    if h not in sys_cols and rx.match(h) and h not in selected:
                        selected.append(h)
            elif pattern in headers and pattern != rec_col and pattern not in selected:
                selected.append(pattern)

    excluded_phi_fields: list[str] = []
    if exclude_identifiers and dlook["phi_vars"]:
        kept_selected: list[str] = []
        for f in selected:
            parent_v = f.split("___", 1)[0] if "___" in f else f
            if f in dlook["phi_vars"] or parent_v in dlook["phi_vars"]:
                excluded_phi_fields.append(f)
            else:
                kept_selected.append(f)
        selected = kept_selected

    if not selected:
        raise ValueError("No valid fields selected for conversion.")

    fmodes = dict(field_modes or {})
    for k, v in fmodes.items():
        if v not in VALID_MODES:
            raise ValueError(f"Invalid mode '{v}' for field '{k}'.")

    ev_filter = {e.strip().lower() for e in filter_events} if filter_events else None
    inst_filter = {i.strip().lower() for i in filter_instruments} if filter_instruments else None

    # Track order of records, events, and repeat instruments across ALL rows
    record_order: list[str] = []
    record_seen: set[str] = set()
    csv_events: list[str] = []
    csv_events_seen: set[str] = set()
    csv_repeat_instruments: list[str] = []
    csv_ri_seen: set[str] = set()
    has_any_dag = False

    for row in rows:
        rid = row.get(rec_col, "").strip()
        if not rid:
            continue
        if rid not in record_seen:
            record_seen.add(rid)
            record_order.append(rid)
        if dag_col and not has_any_dag and row.get(dag_col, "").strip():
            has_any_dag = True
        if event_col:
            ev = row.get(event_col, "").strip()
            if ev and ev not in csv_events_seen:
                csv_events_seen.add(ev)
                csv_events.append(ev)
        if inst_name_col:
            ri = row.get(inst_name_col, "").strip()
            if ri and ri not in csv_ri_seen:
                csv_ri_seen.add(ri)
                csv_repeat_instruments.append(ri)

    has_multi_events = len(csv_events_seen) > 1

    ev_l2n = dlook["event_label_to_name"]
    ev_n2l = dlook["event_name_to_label"]
    fl2n = dlook["form_label_to_name"]
    fn2l = dlook["form_name_to_label"]

    def _merge_with_aliases(canon: list[str], obs: list[str], alias_map: dict[str, str]) -> list[str]:
        out = _dedup_preserve(canon)
        seen_canon = {x.lower() for x in out}
        for item in obs:
            il = item.lower()
            mapped = alias_map.get(il, "")
            if il in seen_canon or (mapped and mapped.lower() in seen_canon):
                continue
            out.append(item)
            seen_canon.add(il)
            if mapped:
                seen_canon.add(mapped.lower())
        return out

    base_events = _merge_with_aliases(dlook["canonical_events"], csv_events, ev_l2n)
    base_instruments = _merge_with_aliases(dlook["canonical_forms"], csv_repeat_instruments, fl2n)

    custom_ev = _dedup_preserve(list(event_order)) if event_order else []
    custom_inst = _dedup_preserve(list(instrument_order)) if instrument_order else []

    resolved_event_order = _merge_with_aliases(custom_ev, base_events, ev_l2n) if custom_ev else base_events
    resolved_instrument_order = _merge_with_aliases(custom_inst, base_instruments, fl2n) if custom_inst else base_instruments

    if custom_ev or custom_inst:
        ordering_source = "custom"
    elif dlook["has_xml_metadata"]:
        ordering_source = "metadata_xml"
    elif schema is not None:
        ordering_source = "data_dictionary"
    else:
        ordering_source = "csv"

    def _rank_lookup(rmap: dict[str, int], key: str, alias_map: dict[str, str]) -> int | None:
        if not key:
            return None
        if key in rmap:
            return rmap[key]
        kl = key.lower()
        if kl in rmap:
            return rmap[kl]
        mapped = alias_map.get(kl, "")
        if mapped:
            if mapped in rmap:
                return rmap[mapped]
            ml = mapped.lower()
            if ml in rmap:
                return rmap[ml]
        return None

    ev_rank_map: dict[str, int] = {}
    for idx, ev in enumerate(resolved_event_order):
        ev_rank_map.setdefault(ev, idx)
        ev_low = ev.lower()
        ev_rank_map.setdefault(ev_low, idx)
        raw_ev = ev_l2n.get(ev_low, "")
        if raw_ev:
            ev_rank_map.setdefault(raw_ev, idx)
            ev_rank_map.setdefault(raw_ev.lower(), idx)
            lbl_ev = ev_n2l.get(raw_ev, "")
            if lbl_ev:
                ev_rank_map.setdefault(lbl_ev, idx)
                ev_rank_map.setdefault(lbl_ev.lower(), idx)
        elif ev in ev_n2l:
            ev_rank_map.setdefault(ev_n2l[ev], idx)
            ev_rank_map.setdefault(ev_n2l[ev].lower(), idx)

    inst_rank_map: dict[str, int] = {}
    for idx, inst in enumerate(resolved_instrument_order):
        inst_rank_map.setdefault(inst, idx)
        inst_low = inst.lower()
        inst_rank_map.setdefault(inst_low, idx)
        raw_inst = fl2n.get(inst_low, "")
        if raw_inst:
            inst_rank_map.setdefault(raw_inst, idx)
            inst_rank_map.setdefault(raw_inst.lower(), idx)
            lbl_inst = fn2l.get(raw_inst, "")
            if lbl_inst:
                inst_rank_map.setdefault(lbl_inst, idx)
                inst_rank_map.setdefault(lbl_inst.lower(), idx)
        elif inst in fn2l:
            inst_rank_map.setdefault(fn2l[inst], idx)
            inst_rank_map.setdefault(fn2l[inst].lower(), idx)

    if preview_limit is not None and preview_limit > 0:
        target_records = record_order[:preview_limit]
        target_set = set(target_records)
    else:
        target_records = record_order
        target_set = record_seen

    def _meta_owner_form(fname: str) -> str:
        if fname in disamb_owner_form:
            return disamb_owner_form[fname]
        if fname in dlook["field_to_form"]:
            return dlook["field_to_form"][fname]
        if "___" in fname:
            base_v = fname.split("___", 1)[0]
            if base_v in dlook["field_to_form"]:
                return dlook["field_to_form"][base_v]
        nl = _norm_label(fname)
        if nl and nl in dlook["label_to_form"]:
            return dlook["label_to_form"][nl]
        if fname.endswith("_complete"):
            cand = fname[:-9]
            if cand in inst_rank_map:
                return cand
        return ""

    # Collect per-record values (target_records only) while discovering schema/slots across ALL records
    dag_map: dict[str, str] = {}
    rec_data: dict[str, dict[str, list[tuple[tuple, str, str]]]] = {
        rid: {f: [] for f in selected} for rid in target_records
    }
    all_rec_counts: dict[str, dict[str, int]] = {}
    field_max_count: dict[str, int] = {f: 0 for f in selected}
    field_slots: dict[str, dict[str, tuple]] = {f: {} for f in selected}
    field_slot_meta: dict[str, dict[str, tuple[int, int, tuple[int, int, str]]]] = {f: {} for f in selected}
    field_events: dict[str, set[str]] = {f: set() for f in selected}
    field_obs_inst: dict[str, str] = {}
    form_first_slot_meta: dict[str, tuple[int, int, tuple[int, int, str]]] = {}

    for row_idx, row in enumerate(rows):
        rid = row.get(rec_col, "").strip()
        if not rid:
            continue
        is_target = rid in target_set
        if is_target and dag_col and rid not in dag_map:
            dv = row.get(dag_col, "").strip()
            if dv:
                dag_map[rid] = dv

        ev = row.get(event_col, "").strip() if event_col else ""
        ri = row.get(inst_name_col, "").strip() if inst_name_col else ""
        rn = row.get(inst_num_col, "").strip() if inst_num_col else ""

        if ev_filter is not None and ev.lower() not in ev_filter:
            continue
        if inst_filter is not None and ri.lower() not in inst_filter:
            continue

        slot = _build_slot_key(ev, ri, rn, has_multi_events)
        ev_lk = _rank_lookup(ev_rank_map, ev, ev_l2n)
        ev_rank = ev_lk if ev_lk is not None else (len(resolved_event_order) if ev else 0)
        ri_lk = _rank_lookup(inst_rank_map, ri, fl2n)
        row_ri_rank = ri_lk if ri_lk is not None else -1
        inst_sort = _instance_sort_key(rn)
        int_rn = _parse_int_safe(rn)

        rc_bucket = all_rec_counts.get(rid)
        if rc_bucket is None:
            rc_bucket = {}
            all_rec_counts[rid] = rc_bucket

        for f in selected:
            val = row.get(f, "").strip()
            if val != "":
                owner_f = _meta_owner_form(f) or ri
                owner_lk = _rank_lookup(inst_rank_map, owner_f, fl2n) if (not ri and owner_f) else None
                eff_ri_rank = owner_lk if owner_lk is not None else row_ri_rank
                skey = (ev_rank, eff_ri_rank, int_rn, row_idx)
                col_gkey = (ev_rank, eff_ri_rank, inst_sort)

                if is_target:
                    rec_data[rid][f].append((skey, slot, val))
                new_cnt = rc_bucket.get(f, 0) + 1
                rc_bucket[f] = new_cnt
                if new_cnt > field_max_count[f]:
                    field_max_count[f] = new_cnt
                if ev:
                    field_events[f].add(ev)
                if ri and f not in field_obs_inst:
                    field_obs_inst[f] = ri
                if owner_f:
                    prev_fm = form_first_slot_meta.get(owner_f)
                    if prev_fm is None or col_gkey < prev_fm:
                        form_first_slot_meta[owner_f] = col_gkey
                if slot not in field_slots[f] or skey < field_slots[f][slot]:
                    field_slots[f][slot] = skey
                    field_slot_meta[f][slot] = col_gkey

    # Resolve owning form for every selected field (including completely blank columns)
    owner_form_map: dict[str, str] = {}
    for f in selected:
        owner_form_map[f] = _meta_owner_form(f) or field_obs_inst.get(f, "")

    # Only forward-fill unknown blank fields from a preceding repeating instrument/form when metadata is absent
    last_known_form = ""
    for f in selected:
        if owner_form_map[f]:
            last_known_form = owner_form_map[f]
        elif last_known_form:
            owner_form_map[f] = last_known_form

    # Sort selected fields canonically when Metadata XML, Data Dictionary, or custom instrument_order is active
    if custom_inst or schema is not None:
        selected_indexed = list(enumerate(selected))

        def _selected_sort_key(pair: tuple[int, str]) -> tuple[int, float, int, int]:
            orig_i, fname = pair
            ofrm = owner_form_map.get(fname, "")
            raw_ofrm = fl2n.get(ofrm.lower(), ofrm) if ofrm else ""
            ri_lk_sel = _rank_lookup(inst_rank_map, ofrm, fl2n)
            ri_rk = ri_lk_sel if ri_lk_sel is not None else -1
            if fname in disamb_complete_cols and raw_ofrm in dlook["form_max_row"]:
                fr_main, fr_sub = (dlook["form_max_row"][raw_ofrm] + 0.5, 0)
            elif fname in dlook["field_rank"]:
                fr_main, fr_sub = dlook["field_rank"][fname]
            elif "___" in fname and fname.split("___", 1)[0] in dlook["field_rank"]:
                base_v = fname.split("___", 1)[0]
                fr_main, _ = dlook["field_rank"][base_v]
                fr_sub = 1 + orig_i
            elif _norm_label(fname) in dlook["label_rank"]:
                fr_main, fr_sub = dlook["label_rank"][_norm_label(fname)]
            else:
                fr_main, fr_sub = (999999.0, orig_i)
            return (ri_rk, fr_main, fr_sub, orig_i)

        selected_indexed.sort(key=_selected_sort_key)
        selected = [fname for _, fname in selected_indexed]

    # Build output schema
    out_headers: list[str] = [rec_col]
    has_dag_out = include_dag and bool(dag_col) and has_any_dag
    if has_dag_out:
        out_headers.append(dag_col)

    resolved_modes: dict[str, str] = {}
    wide_cols_map: dict[str, list[tuple[str, str]]] = {}  # field -> [(slot, col_name)]
    col_entries: list[tuple[tuple[int, int, tuple[int, int, str], int], str]] = []

    def _header_name(field_name: str, slot: str | None = None) -> str:
        base_name = field_name
        if label_checkbox_headers and field_name in dlook["cb_meta"]:
            lbl = dlook["cb_meta"][field_name].get("choice_label", "").strip()
            if lbl:
                base_name = f"{field_name}_{_slug(lbl).lower()}"
        if slot and slot != "base":
            return f"{base_name}__{slot}"
        return base_name

    # Pre-resolve anchoring gkey for every non-wide / blank field (NO 999998/999999 push-to-end)
    resolved_field_gkey: dict[str, tuple[int, int, tuple[int, int, str]] | None] = {}
    for f in selected:
        if field_slot_meta[f]:
            resolved_field_gkey[f] = min(field_slot_meta[f].values())
        else:
            ofrm = owner_form_map.get(f, "")
            ri_lk_sel = _rank_lookup(inst_rank_map, ofrm, fl2n)
            ri_rk = ri_lk_sel if ri_lk_sel is not None else -1
            if ofrm and ofrm in form_first_slot_meta:
                resolved_field_gkey[f] = form_first_slot_meta[ofrm]
            elif ofrm and dlook["event_forms"]:
                raw_ofrm = fl2n.get(ofrm.lower(), ofrm)
                ev_hits = [
                    ev_rank_map[ev_name]
                    for ev_name in resolved_event_order
                    if (ofrm in dlook["event_forms"].get(ev_name, []) or raw_ofrm in dlook["event_forms"].get(ev_name, []))
                    and ev_name in ev_rank_map
                ]
                resolved_field_gkey[f] = (min(ev_hits) if ev_hits else 0, ri_rk, (0, 0, ""))
            else:
                resolved_field_gkey[f] = None

    last_gkey: tuple[int, int, tuple[int, int, str]] | None = None
    for f in selected:
        if resolved_field_gkey[f] is not None:
            last_gkey = resolved_field_gkey[f]
        elif last_gkey is not None:
            resolved_field_gkey[f] = last_gkey
    next_gkey: tuple[int, int, tuple[int, int, str]] | None = None
    for f in reversed(selected):
        if resolved_field_gkey[f] is not None:
            next_gkey = resolved_field_gkey[f]
        elif next_gkey is not None:
            resolved_field_gkey[f] = next_gkey

    for field_idx, f in enumerate(selected):
        m = fmodes.get(f, default_mode)
        is_multi = field_max_count[f] > 1 or len(field_slots[f]) > 1
        if m == "auto":
            m = "wide" if is_multi else "first"
        resolved_modes[f] = m

        if m == "wide" and is_multi:
            ordered_slots = sorted(field_slots[f].keys(), key=lambda s: field_slots[f][s])
            pairs = []
            for s in ordered_slots:
                col_name = _header_name(f, s)
                pairs.append((s, col_name))
                gkey = field_slot_meta[f][s]
                col_entries.append(((*gkey, field_idx), col_name))
            wide_cols_map[f] = pairs
        else:
            ofrm = owner_form_map.get(f, "")
            ri_lk_sel = _rank_lookup(inst_rank_map, ofrm, fl2n)
            ri_rk = ri_lk_sel if ri_lk_sel is not None else -1
            gkey = resolved_field_gkey[f] or (0, ri_rk, (0, 0, ""))
            col_entries.append(((*gkey, field_idx), _header_name(f, None)))

    if column_order == "event":
        col_entries.sort(key=lambda item: item[0])
    out_headers.extend(col_name for _, col_name in col_entries)

    def _maybe_decode(field_name: str, val: str, mode_name: str) -> str:
        if not decode_labels or mode_name in ("count", "min", "max", "sum", "mean"):
            return val
        cmap = dlook["decode_maps"].get(field_name)
        if not cmap:
            return val
        return cmap.get(val, val)

    # Assemble single-line rows
    out_rows: list[dict[str, str]] = []
    for rid in target_records:
        row_vals: dict[str, str] = {rec_col: rid}
        if has_dag_out:
            row_vals[dag_col] = dag_map.get(rid, "")

        for f in selected:
            items_raw = sorted(rec_data[rid][f], key=lambda x: x[0])
            m = resolved_modes[f]
            if m == "wide" and f in wide_cols_map:
                slot_vals: dict[str, list[str]] = {}
                for _, slot, val in items_raw:
                    slot_vals.setdefault(slot, []).append(_maybe_decode(f, val, m))
                for slot, col_name in wide_cols_map[f]:
                    row_vals[col_name] = sep.join(slot_vals.get(slot, []))
            else:
                eff_m = "first" if m == "wide" else m
                decoded_items = [(slot, _maybe_decode(f, val, eff_m)) for _, slot, val in items_raw]
                row_vals[_header_name(f, None)] = _aggregate_values(
                    decoded_items,
                    mode=eff_m,
                    sep=sep,
                    tag_instance=tag_instance,
                )
        out_rows.append(OrderedDict((h, row_vals.get(h, "")) for h in out_headers))

    written_path = None
    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_delim = "\t" if str(out_p).lower().endswith(".tsv") else ","
        with open(out_p, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=out_headers, delimiter=out_delim)
            writer.writeheader()
            writer.writerows(out_rows)
        written_path = str(out_p.resolve())

    result_payload: dict[str, Any] = {
        "input_file": str(input_path),
        "output_file": written_path,
        "input_rows": len(rows),
        "output_rows": len(out_rows),
        "unique_records_total": len(record_order),
        "output_column_count": len(out_headers),
        "output_columns": out_headers,
        "resolved_modes": resolved_modes,
        "column_order": column_order,
        "ordering_source": ordering_source,
        "resolved_event_order": resolved_event_order,
        "resolved_instrument_order": resolved_instrument_order,
        "preview_rows": out_rows[:10] if preview_limit is not None else out_rows[:3],
    }
    if schema is not None:
        result_payload["excluded_phi_fields"] = excluded_phi_fields
    if header_meta["disambiguated_headers"]:
        result_payload["disambiguated_headers"] = header_meta["disambiguated_headers"]
    if return_all_rows:
        result_payload["all_rows"] = out_rows
    return result_payload


def _parse_slot_str(
    slot_str: str,
    known_events: list[str] | None = None,
    known_instruments: list[str] | None = None,
) -> tuple[str, str, str]:
    """Decode wide slot suffix into (redcap_event_name, redcap_repeat_instrument, redcap_repeat_instance)."""
    s = slot_str.strip()
    if not s or s == "base":
        return ("", "", "")

    rn = ""
    rem = s
    m_inst_only = re.match(r"^i(\d+)$", rem)
    if m_inst_only:
        return ("", "", m_inst_only.group(1))
    m_tail_inst = re.match(r"^(.+)_i(\d+)$", rem)
    if m_tail_inst:
        rem = m_tail_inst.group(1)
        rn = m_tail_inst.group(2)

    if known_events:
        ev_pairs = sorted([(_slug(e), e) for e in known_events if e], key=lambda x: -len(x[0]))
        for eslug, orig_e in ev_pairs:
            if rem == eslug:
                return (orig_e, "", rn)
            if rem.startswith(eslug + "_"):
                rest_ri = rem[len(eslug) + 1 :]
                if known_instruments:
                    for ki in sorted([k for k in known_instruments if k], key=lambda k: -len(_slug(k))):
                        if rest_ri == _slug(ki):
                            return (orig_e, ki, rn)
                return (orig_e, rest_ri, rn)

    m_arm = re.match(r"^(.+?_arm_\d+)(?:_(.*))?$", rem)
    if m_arm:
        ev = m_arm.group(1)
        rest_ri = m_arm.group(2) or ""
        if rest_ri and known_instruments:
            for ki in sorted([k for k in known_instruments if k], key=lambda k: -len(_slug(k))):
                if rest_ri == _slug(ki):
                    return (ev, ki, rn)
        return (ev, rest_ri, rn)

    if known_instruments:
        for ki in sorted([k for k in known_instruments if k], key=lambda k: -len(_slug(k))):
            if rem == _slug(ki):
                return ("", ki, rn)

    if rn:
        return ("", rem, rn)
    return (rem, "", "")


def _split_wide_col(col_name: str) -> tuple[str, str]:
    """Split 'base_field__slot_suffix' on the last double-underscore that is NOT part of '___'."""
    search_end = len(col_name)
    while True:
        idx = col_name.rfind("__", 0, search_end)
        if idx <= 0:
            return (col_name, "")
        prev_is_us = col_name[idx - 1] == "_"
        after_idx = idx + 2
        next_is_us = after_idx >= len(col_name) or col_name[after_idx] == "_"
        if not prev_is_us and not next_is_us:
            return (col_name[:idx], col_name[after_idx:])
        search_end = idx


def unpivot_singleline(
    input_source: str | Path,
    output_path: str | Path | None = None,
    id_col: str | None = None,
    known_events: list[str] | None = None,
    known_instruments: list[str] | None = None,
    delimiter: str | None = None,
    preview_limit: int | None = None,
    is_text: bool = False,
    filename: str | None = None,
    return_all_rows: bool = False,
) -> dict[str, Any]:
    """Reverse wide-to-long pivot: reconstruct REDCap multi-line long CSV/TSV from wide single-line columns."""
    if is_text:
        raw_txt = str(input_source)
        if raw_txt.startswith("\ufeff"):
            raw_txt = raw_txt[1:]
        sample = raw_txt[:8192]
        try:
            delim = delimiter or csv.Sniffer().sniff(sample, delimiters=",\t;").delimiter
        except csv.Error:
            delim = delimiter or ("\t" if (filename or "").lower().endswith(".tsv") else ",")
        reader = csv.DictReader(io.StringIO(raw_txt, newline=""), delimiter=delim)
        if not reader.fieldnames:
            raise ValueError("No header row found in input")
        headers = [h.strip() if h else "" for h in reader.fieldnames]
        reader.fieldnames = headers
        rows = [{k: (v if v is not None else "") for k, v in row.items()} for row in reader]
        src_label = filename or "wide_input.csv"
    else:
        headers, rows, delim, _ = _read_rows(input_source, delimiter)
        src_label = str(input_source)

    if not headers:
        raise ValueError("Input CSV has no columns.")

    rec_col = id_col if (id_col and id_col in headers) else next((h for h in headers if h), headers[0])
    dag_col = _find_col(headers, SYS_DAG_COLS)

    base_fields: list[str] = []
    base_seen: set[str] = set()
    col_specs: list[tuple[str, str, tuple[str, str, str]]] = []
    any_event = False
    event_order: dict[str, int] = {}
    inst_order: dict[str, int] = {inst: idx for idx, inst in enumerate(_dedup_preserve(known_instruments or []))}

    for h in headers:
        if not h or h == rec_col or h == dag_col:
            continue
        bf, slot_str = _split_wide_col(h)
        if slot_str:
            ev, ri, rn = _parse_slot_str(slot_str, known_events=known_events, known_instruments=known_instruments)
        else:
            ev, ri, rn = ("", "", "")
        if ev:
            any_event = True
            if ev not in event_order:
                event_order[ev] = len(event_order)
        if ri and ri not in inst_order:
            inst_order[ri] = len(inst_order)
        if bf not in base_seen:
            base_seen.add(bf)
            base_fields.append(bf)
        col_specs.append((h, bf, (ev, ri, rn)))

    out_headers: list[str] = [rec_col]
    if any_event:
        out_headers.append("redcap_event_name")
    out_headers.extend(["redcap_repeat_instrument", "redcap_repeat_instance"])
    if dag_col:
        out_headers.append(dag_col)
    out_headers.extend(base_fields)

    out_rows: list[dict[str, str]] = []
    record_ids: list[str] = []

    for row in rows:
        rid = row.get(rec_col, "").strip()
        if not rid:
            continue
        record_ids.append(rid)
        dag_val = row.get(dag_col, "").strip() if dag_col else ""

        slot_data: dict[tuple[str, str, str], dict[str, str]] = {}
        for col_name, bf, slot_tup in col_specs:
            val = row.get(col_name, "").strip()
            if val == "":
                continue
            bucket = slot_data.setdefault(slot_tup, {})
            if bf not in bucket or bucket[bf] == "":
                bucket[bf] = val

        if not slot_data:
            slot_data[("", "", "")] = {}

        def _slot_sort_key(st: tuple[str, str, str]) -> tuple[int, int, int, tuple[int, int, str]]:
            ev_s, ri_s, rn_s = st
            is_base = 0 if st == ("", "", "") else 1
            ev_rk = event_order.get(ev_s, 999999) if ev_s else -1
            ri_rk = inst_order.get(ri_s, 999999) if ri_s else -1
            return (is_base, ev_rk, ri_rk, _instance_sort_key(rn_s))

        for ev_s, ri_s, rn_s in sorted(slot_data.keys(), key=_slot_sort_key):
            long_row: dict[str, str] = {h: "" for h in out_headers}
            long_row[rec_col] = rid
            if any_event:
                long_row["redcap_event_name"] = ev_s
            long_row["redcap_repeat_instrument"] = ri_s
            long_row["redcap_repeat_instance"] = rn_s
            if dag_col:
                long_row[dag_col] = dag_val
            for bf, v in slot_data[(ev_s, ri_s, rn_s)].items():
                long_row[bf] = v
            out_rows.append(OrderedDict((h, long_row.get(h, "")) for h in out_headers))

    written_path = None
    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_delim = "\t" if str(out_p).lower().endswith(".tsv") else ","
        with open(out_p, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=out_headers, delimiter=out_delim)
            writer.writeheader()
            writer.writerows(out_rows)
        written_path = str(out_p.resolve())

    unp_payload: dict[str, Any] = {
        "input_file": src_label,
        "output_file": written_path,
        "input_rows": len(rows),
        "output_rows": len(out_rows),
        "unique_records_total": len(set(record_ids)),
        "output_column_count": len(out_headers),
        "output_columns": out_headers,
        "base_fields": base_fields,
        "preview_rows": out_rows[:10] if preview_limit is not None else out_rows[:3],
    }
    if return_all_rows:
        unp_payload["all_rows"] = out_rows
    return unp_payload


def _parse_selection(expr: str, fields_meta: list[dict[str, Any]]) -> tuple[list[str], dict[str, str]]:
    """Parse interactive picker expressions like '1-4, 7:join, 9:wide' or 'all' or 'rep'."""
    by_idx = {f["index"]: f["name"] for f in fields_meta}
    by_name = {f["name"]: f["name"] for f in fields_meta}
    selected: list[str] = []
    overrides: dict[str, str] = {}

    tokens = [t.strip() for t in re.split(r"[,\s]+", expr.strip()) if t.strip()]
    for tok in tokens:
        mode = None
        if ":" in tok:
            tok, mode = tok.split(":", 1)
            mode = mode.strip().lower()
            if mode not in VALID_MODES:
                print(f"  [!] Ignoring unknown mode '{mode}' (valid: {', '.join(sorted(VALID_MODES))})")
                mode = None
        low = tok.lower()
        matched: list[str] = []
        if low == "all":
            matched = [f["name"] for f in fields_meta]
        elif low == "rep":
            matched = [f["name"] for f in fields_meta if f["kind"] != "static"]
        elif low == "static":
            matched = [f["name"] for f in fields_meta if f["kind"] == "static"]
        elif re.match(r"^\d+-\d+$", tok):
            a, b = (int(x) for x in tok.split("-"))
            for i in range(min(a, b), max(a, b) + 1):
                if i in by_idx:
                    matched.append(by_idx[i])
        elif tok.isdigit() and int(tok) in by_idx:
            matched = [by_idx[int(tok)]]
        elif "*" in tok:
            rx = re.compile("^" + re.escape(tok).replace(r"\*", ".*") + "$")
            matched = [f["name"] for f in fields_meta if rx.match(f["name"])]
        elif tok in by_name:
            matched = [tok]
        else:
            print(f"  [!] Unrecognized token: {tok}")
        for name in matched:
            if name not in selected:
                selected.append(name)
            if mode:
                overrides[name] = mode
    return selected, overrides


def run_interactive(input_path: str) -> int:
    """Compact Command Prompt interactive field picker."""
    info = inspect_redcap(input_path)
    print("=" * 68)
    print(f" REDCap Single-Line Converter | {Path(input_path).name}")
    print(f" Rows: {info['total_rows']} -> Unique Records: {info['unique_records']} (ID: {info['id_col']})")
    if info["events"]:
        print(f" Events ({len(info['events'])}): {', '.join(info['events'][:6])}")
    if info["repeat_instruments"]:
        print(f" Repeating Instruments: {', '.join(info['repeat_instruments'])}")
    print("=" * 68)

    fields_meta = info["fields"]
    tag_map = {
        "static": "STATIC",
        "repeating_instrument": "REP-INST",
        "repeating_event": "REP-EVT",
        "longitudinal": "LONG",
    }
    for f in fields_meta:
        tag = tag_map.get(f["kind"], f["kind"])
        extra = f" [{','.join(f['instruments'])}]" if f["instruments"] else ""
        print(f" {f['index']:>3}. {f['name']:<32} [{tag:<8}] n={f['non_empty']} max/rec={f['max_per_record']}{extra}")

    print("-" * 68)
    print(" Select fields by number/range/name (e.g. 1-3, 5:join, 8:wide) or 'all' / 'rep'.")
    print(" Modes: wide | join | unique | first | last | count | min | max | sum | mean")
    expr = input(" Fields [all]: ").strip() or "all"
    selected, overrides = _parse_selection(expr, fields_meta)
    if not selected:
        print("No fields selected. Exiting.")
        return 1

    default_mode = input(" Default collapse mode for multi-line fields [wide/join/unique/first/last] (default: wide): ").strip().lower() or "wide"
    if default_mode not in VALID_MODES:
        default_mode = "wide"

    column_order = "field"
    if default_mode in ("wide", "auto") or any(v in ("wide", "auto") for v in overrides.values()):
        col_choice = input(" Column order [field/event] (default: field): ").strip().lower() or "field"
        if col_choice in VALID_COLUMN_ORDERS:
            column_order = col_choice

    sep = "; "
    tag_inst = False
    if default_mode in ("join", "unique") or any(v in ("join", "unique") for v in overrides.values()):
        sep = input(" Join separator [; ]: ") or "; "
        tag_inst = input(" Prefix values with [event_i#]? [y/N]: ").strip().lower() == "y"

    default_out = str(Path(input_path).with_name(Path(input_path).stem + "_singleline.csv"))
    out_path = input(f" Output CSV [{default_out}]: ").strip() or default_out

    res = convert_redcap(
        input_path=input_path,
        output_path=out_path,
        fields=selected,
        default_mode=default_mode,
        field_modes=overrides,
        sep=sep,
        tag_instance=tag_inst,
        column_order=column_order,
    )
    print("-" * 68)
    print(f" DONE! {res['input_rows']} rows -> {res['output_rows']} single-line records ({res['output_column_count']} columns)")
    print(f" Saved: {res['output_file']}")

    save_prof = input(" Save field selection as reusable JSON profile? [y/N]: ").strip().lower()
    if save_prof == "y":
        prof_path = str(Path(out_path).with_suffix(".profile.json"))
        profile = {
            "fields": selected,
            "default_mode": default_mode,
            "field_modes": overrides,
            "sep": sep,
            "tag_instance": tag_inst,
            "column_order": column_order,
        }
        Path(prof_path).write_text(json.dumps(profile, indent=2), encoding="utf-8")
        print(f" Profile saved: {prof_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Convert multi-line REDCap repeating exports into a single line per record.")
    ap.add_argument("input", nargs="?", help="Input REDCap CSV/TSV file")
    ap.add_argument("-o", "--output", help="Output single-line CSV/TSV path")
    ap.add_argument("-f", "--fields", help="Comma-separated fields (supports * wildcards and field:mode overrides)")
    ap.add_argument("-m", "--mode", default="wide", choices=sorted(VALID_MODES), help="Default collapse mode (default: wide)")
    ap.add_argument(
        "--column-order",
        choices=sorted(VALID_COLUMN_ORDERS),
        default=None,
        help="Order wide columns by 'field' (default) or by REDCap 'event' / instance",
    )
    ap.add_argument("--id-col", help="Override record ID column name (default: column 1)")
    ap.add_argument("--sep", default="; ", help="Join separator (default: '; ')")
    ap.add_argument("--tag-instance", action="store_true", help="Prefix joined values with [slot]")
    ap.add_argument("--events", help="Comma-separated event names to include")
    ap.add_argument("--instruments", help="Comma-separated repeat instruments to include")
    ap.add_argument("--event-order", help="Comma-separated custom event order override")
    ap.add_argument("--instrument-order", help="Comma-separated custom instrument order override")
    ap.add_argument("--profile", help="Load field selection & modes from a JSON profile")
    ap.add_argument("--dictionary", help="Optional Data Dictionary CSV/TSV or ODM XML for decoding & PHI stripping")
    ap.add_argument("--decode-labels", action="store_true", help="Decode radio/dropdown/yesno/truefalse codes using dictionary")
    ap.add_argument("--label-checkbox-headers", action="store_true", help="Append choice labels to checkbox output columns")
    ap.add_argument("--exclude-phi", action="store_true", help="Exclude fields marked identifier=y in dictionary")
    ap.add_argument("--unpivot", action="store_true", help="Reverse pivot wide single-line CSV back into REDCap long multi-line format")
    ap.add_argument("--inspect", action="store_true", help="Print JSON schema inspection and exit")
    ap.add_argument("-i", "--interactive", action="store_true", help="Launch interactive CMD field picker")
    args = ap.parse_args(argv)

    if not args.input:
        inp = input("Enter or drag-and-drop REDCap CSV path: ").strip().strip('"')
        if not inp:
            return 1
        return run_interactive(inp)

    if args.inspect:
        print(json.dumps(inspect_redcap(args.input, id_col=args.id_col, dictionary_path=args.dictionary), indent=2))
        return 0

    if args.unpivot:
        out_path = args.output or str(Path(args.input).with_name(Path(args.input).stem + "_long.csv"))
        res_unp = unpivot_singleline(
            input_source=args.input,
            output_path=out_path,
            id_col=args.id_col,
            known_events=[e.strip() for e in args.events.split(",")] if args.events else None,
            known_instruments=[i.strip() for i in args.instruments.split(",")] if args.instruments else None,
        )
        print(json.dumps(res_unp, indent=2))
        return 0

    if args.interactive or (not args.output and not args.fields and not args.profile):
        return run_interactive(args.input)

    fields_list = None
    field_modes: dict[str, str] = {}
    default_mode = args.mode
    sep = args.sep
    tag_inst = args.tag_instance
    column_order = "field"
    dict_path = args.dictionary
    decode_labels = args.decode_labels
    label_cb = args.label_checkbox_headers
    exclude_phi = args.exclude_phi
    event_order_list: list[str] | None = None
    instrument_order_list: list[str] | None = None

    if args.profile:
        prof = json.loads(Path(args.profile).read_text(encoding="utf-8"))
        fields_list = prof.get("fields")
        default_mode = prof.get("default_mode", default_mode)
        field_modes.update(prof.get("field_modes", {}))
        sep = prof.get("sep", sep)
        tag_inst = prof.get("tag_instance", tag_inst)
        column_order = prof.get("column_order", column_order)
        if not dict_path and prof.get("dictionary_path"):
            dict_path = prof["dictionary_path"]
        if not decode_labels and prof.get("decode_labels"):
            decode_labels = bool(prof["decode_labels"])
        if not label_cb and prof.get("label_checkbox_headers"):
            label_cb = bool(prof["label_checkbox_headers"])
        if not exclude_phi and prof.get("exclude_identifiers"):
            exclude_phi = bool(prof["exclude_identifiers"])
        if isinstance(prof.get("event_order"), list) and prof["event_order"]:
            event_order_list = [str(x) for x in prof["event_order"] if str(x).strip()]
        if isinstance(prof.get("instrument_order"), list) and prof["instrument_order"]:
            instrument_order_list = [str(x) for x in prof["instrument_order"] if str(x).strip()]

    if args.event_order:
        event_order_list = [e.strip() for e in args.event_order.split(",") if e.strip()]
    if args.instrument_order:
        instrument_order_list = [i.strip() for i in args.instrument_order.split(",") if i.strip()]

    if args.column_order:
        column_order = args.column_order

    if args.fields:
        fields_list = []
        for item in args.fields.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" in item:
                fname, fmode = item.split(":", 1)
                fname, fmode = fname.strip(), fmode.strip().lower()
                fields_list.append(fname)
                field_modes[fname] = fmode
            else:
                fields_list.append(item)

    out_path = args.output or str(Path(args.input).with_name(Path(args.input).stem + "_singleline.csv"))
    res = convert_redcap(
        input_path=args.input,
        output_path=out_path,
        fields=fields_list,
        default_mode=default_mode,
        field_modes=field_modes,
        id_col=args.id_col,
        sep=sep,
        tag_instance=tag_inst,
        filter_events=[e.strip() for e in args.events.split(",")] if args.events else None,
        filter_instruments=[i.strip() for i in args.instruments.split(",")] if args.instruments else None,
        column_order=column_order,
        dictionary_path=dict_path,
        decode_labels=decode_labels,
        label_checkbox_headers=label_cb,
        exclude_identifiers=exclude_phi,
        event_order=event_order_list,
        instrument_order=instrument_order_list,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
