#!/usr/bin/env python3
"""Ultra-compact, zero-dependency stdio MCP Server for REDCap Single-Line Conversion.

Designed for Google Antigravity IDE / CLI with Orchestrator (Neon) + Hydrogen worker.
Implements Model Context Protocol (JSON-RPC 2.0 over stdio) using Python 3 stdlib only.
No pip install, no PowerShell, no admin privileges required.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Ensure sibling redcap_flatten.py is importable regardless of working directory
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from redcap_dict_diff import (  # noqa: E402
    diff_dictionary_files,
    diff_multisite_dictionaries,
    parse_dictionary_any,
    render_multisite_csv,
    render_multisite_html,
)
from redcap_flatten import (  # noqa: E402
    VALID_COLUMN_ORDERS,
    VALID_MODES,
    convert_redcap,
    inspect_redcap,
    unpivot_singleline,
)
from redcap_migrate import (  # noqa: E402
    apply_migration_crosswalk,
    build_migration_plan,
    render_crosswalk_csv,
    render_migration_script_py,
)
from redcap_sample_gen import (  # noqa: E402
    generate_sample_csv,
    run_converter_diagnostics,
)
from redcap_validate import validate_redcap_files  # noqa: E402
from redcap_xlsx import (  # noqa: E402
    build_converter_xlsx,
    build_diff_xlsx,
    build_multisite_xlsx,
    build_validation_xlsx,
)

SERVER_NAME = "redcap-singleline-mcp"
SERVER_VERSION = "2.0.0"
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "inspect_redcap_csv",
        "description": (
            "Inspect any REDCap CSV/TSV export (classic or longitudinal, raw or labeled headers). "
            "Returns record ID column, events, repeating instruments, max repeat instance, and all "
            "fields classified as static, repeating_instrument, repeating_event, or longitudinal."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_path": {"type": "string", "description": "Path to REDCap CSV/TSV file"},
                "id_col": {"type": "string", "description": "Optional record ID column override"},
                "dictionary_path": {"type": "string", "description": "Optional Data Dictionary CSV/TSV or ODM XML for PHI & metadata annotation"},
            },
            "required": ["input_path"],
        },
    },
    {
        "name": "preview_singleline",
        "description": (
            "Dry-run conversion on the first N records using selected fields and collapse modes "
            "(auto, wide, join, unique, first, last, count, min, max, sum, mean) without writing a file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_path": {"type": "string", "description": "Path to REDCap CSV/TSV file"},
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Fields to include (supports * wildcards, omit for all fields)",
                },
                "default_mode": {
                    "type": "string",
                    "enum": sorted(VALID_MODES),
                    "default": "wide",
                    "description": "Default collapse mode for multi-line fields",
                },
                "field_modes": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional per-field collapse mode overrides",
                },
                "sep": {"type": "string", "default": "; ", "description": "Separator for join/unique modes"},
                "tag_instance": {"type": "boolean", "default": False, "description": "Prefix joined values with [slot]"},
                "column_order": {
                    "type": "string",
                    "enum": sorted(VALID_COLUMN_ORDERS),
                    "default": "field",
                    "description": "Order wide output columns by 'field' (all events per field) or 'event' (all fields per REDCap event/instance)",
                },
                "filter_events": {"type": "array", "items": {"type": "string"}},
                "filter_instruments": {"type": "array", "items": {"type": "string"}},
                "event_order": {"type": "array", "items": {"type": "string"}, "description": "Optional custom event ordering override"},
                "instrument_order": {"type": "array", "items": {"type": "string"}, "description": "Optional custom instrument/form ordering override"},
                "dictionary_path": {"type": "string"},
                "decode_labels": {"type": "boolean", "default": False},
                "label_checkbox_headers": {"type": "boolean", "default": False},
                "exclude_identifiers": {"type": "boolean", "default": False},
                "preview_limit": {"type": "integer", "default": 5, "description": "Max records to preview"},
            },
            "required": ["input_path"],
        },
    },
    {
        "name": "convert_redcap_to_singleline",
        "description": (
            "Convert a multi-line REDCap repeating instruments/events CSV/TSV into a single-line-per-record "
            "CSV/TSV with user-selected fields and per-field collapse strategies."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_path": {"type": "string", "description": "Path to input REDCap CSV/TSV"},
                "output_path": {"type": "string", "description": "Path to output single-line CSV/TSV"},
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Selected fields (supports * wildcards)",
                },
                "default_mode": {
                    "type": "string",
                    "enum": sorted(VALID_MODES),
                    "default": "wide",
                },
                "field_modes": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "id_col": {"type": "string"},
                "sep": {"type": "string", "default": "; "},
                "tag_instance": {"type": "boolean", "default": False},
                "column_order": {
                    "type": "string",
                    "enum": sorted(VALID_COLUMN_ORDERS),
                    "default": "field",
                    "description": "Order wide output columns by 'field' (all events per field) or 'event' (all fields per REDCap event/instance)",
                },
                "filter_events": {"type": "array", "items": {"type": "string"}},
                "filter_instruments": {"type": "array", "items": {"type": "string"}},
                "event_order": {"type": "array", "items": {"type": "string"}, "description": "Optional custom event ordering override"},
                "instrument_order": {"type": "array", "items": {"type": "string"}, "description": "Optional custom instrument/form ordering override"},
                "dictionary_path": {"type": "string"},
                "decode_labels": {"type": "boolean", "default": False},
                "label_checkbox_headers": {"type": "boolean", "default": False},
                "exclude_identifiers": {"type": "boolean", "default": False},
                "profile_path": {"type": "string", "description": "Optional JSON profile to load settings from"},
            },
            "required": ["input_path", "output_path"],
        },
    },
    {
        "name": "manage_conversion_profile",
        "description": "Save or load a reusable JSON field-selection profile for recurring REDCap exports.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["save", "load"]},
                "profile_path": {"type": "string", "description": "Path to JSON profile"},
                "profile": {
                    "type": "object",
                    "description": "Profile payload when action='save' (fields, default_mode, field_modes, sep, tag_instance)",
                },
            },
            "required": ["action", "profile_path"],
        },
    },
    {
        "name": "diff_redcap_dictionaries",
        "description": (
            "Compare two REDCap Data Dictionaries (CSV/TSV, UI 18-col or API snake_case) OR REDCap "
            "Metadata-Only XML (CDISC ODM 1.3.1, supporting xml_vs_xml, csv_vs_xml, and csv_vs_csv). "
            "Classifies breaking field/project changes (arms, events, event-form mappings, repeating "
            "instruments/events, missing data codes, surveys), choice recoding, probable renamed variables, "
            "and broken cross-references, optionally writing standalone HTML and CSV audit reports."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dict_a_path": {"type": "string", "description": "Path to Baseline / Database A CSV/TSV or ODM XML"},
                "dict_b_path": {"type": "string", "description": "Path to Target / Database B CSV/TSV or ODM XML"},
                "label_a": {"type": "string", "description": "Optional display label for Database A"},
                "label_b": {"type": "string", "description": "Optional display label for Database B"},
                "ignore_whitespace_html": {
                    "type": "boolean",
                    "default": False,
                    "description": "Ignore HTML/whitespace-only metadata formatting diffs",
                },
                "ignore_same_form_reorder": {
                    "type": "boolean",
                    "default": False,
                    "description": "Ignore field reordering inside the same form",
                },
                "html_output_path": {"type": "string", "description": "Optional output path for standalone HTML audit report"},
                "csv_output_path": {"type": "string", "description": "Optional output path for audit-ready CSV delta table"},
                "xlsx_output_path": {"type": "string", "description": "Optional output path for multi-sheet Excel (.xlsx) workbook"},
            },
            "required": ["dict_a_path", "dict_b_path"],
        },
    },
    {
        "name": "generate_migration_crosswalk",
        "description": (
            "Generate a Cross-Database MigrationPlan, audit crosswalk CSV, and standalone Python 3 remapping "
            "script from two REDCap dictionaries (handles column renames, recoded choices, date format flips, "
            "missing data code recodes, and dropped variables)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dict_a_path": {"type": "string", "description": "Path to Baseline / DB A Dictionary CSV/XML"},
                "dict_b_path": {"type": "string", "description": "Path to Target / DB B Dictionary CSV/XML"},
                "label_a": {"type": "string"},
                "label_b": {"type": "string"},
                "script_output_path": {"type": "string", "description": "Optional path to write standalone migrate_redcap_data.py"},
                "crosswalk_csv_path": {"type": "string", "description": "Optional path to write crosswalk CSV"},
            },
            "required": ["dict_a_path", "dict_b_path"],
        },
    },
    {
        "name": "apply_migration_crosswalk",
        "description": (
            "Transform a Database A REDCap data CSV/TSV export using the MigrationPlan derived from "
            "Baseline Dictionary A and Target Dictionary B, writing a DB B-aligned output CSV."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dict_a_path": {"type": "string"},
                "dict_b_path": {"type": "string"},
                "data_input_path": {"type": "string"},
                "data_output_path": {"type": "string"},
                "label_a": {"type": "string"},
                "label_b": {"type": "string"},
            },
            "required": ["dict_a_path", "dict_b_path", "data_input_path", "data_output_path"],
        },
    },
    {
        "name": "validate_redcap_data",
        "description": (
            "Pre-flight validate a REDCap data CSV/TSV export against a target Data Dictionary CSV or ODM XML "
            "before import (choice codes, checkboxes, dates, numeric/email bounds, required fields, PHI audit, "
            "and XML event/form/repeating topology), optionally writing HTML, CSV, and XLSX reports."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "data_path": {"type": "string"},
                "dict_path": {"type": "string"},
                "dict_label": {"type": "string"},
                "html_output_path": {"type": "string"},
                "csv_output_path": {"type": "string"},
                "xlsx_output_path": {"type": "string"},
            },
            "required": ["data_path", "dict_path"],
        },
    },
    {
        "name": "diff_multisite_dictionaries",
        "description": (
            "Compare 1 Master REDCap dictionary (CSV or ODM XML) against multiple participating Site dictionaries "
            "to compute per-site concordance percentages and a variable-by-site drift matrix."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "master_path": {"type": "string"},
                "master_label": {"type": "string"},
                "sites": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "label": {"type": "string"},
                        },
                        "required": ["path"],
                    },
                },
                "ignore_whitespace_html": {"type": "boolean", "default": False},
                "ignore_same_form_reorder": {"type": "boolean", "default": False},
                "html_output_path": {"type": "string"},
                "csv_output_path": {"type": "string"},
                "xlsx_output_path": {"type": "string"},
            },
            "required": ["master_path", "sites"],
        },
    },
    {
        "name": "generate_sample_from_xml",
        "description": (
            "Generate deterministic zero-PHI synthetic REDCap CSV sample data from a Metadata XML "
            "or Data Dictionary (raw or labeled with duplicate 'Complete?' flags) and optionally run "
            "end-to-end converter diagnostics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dictionary_path": {"type": "string", "description": "Path to REDCap ODM XML or CSV/TSV Data Dictionary"},
                "output_path": {"type": "string", "description": "Optional path to write generated CSV"},
                "num_records": {"type": "integer", "default": 5},
                "export_format": {"type": "string", "enum": ["raw", "labeled"], "default": "raw"},
                "max_repeat": {"type": "integer", "default": 3},
                "include_stress_cases": {"type": "boolean", "default": True},
                "seed": {"type": "integer", "default": 42},
                "include_dag": {"type": "boolean", "default": False},
                "run_diagnostics": {"type": "boolean", "default": True},
            },
            "required": ["dictionary_path"],
        },
    },
    {
        "name": "unpivot_singleline_to_redcap",
        "description": (
            "Reverse wide-to-long pivot: reconstruct standard REDCap multi-line long CSV/TSV (or .xlsx) "
            "from wide single-line columns (field__event_inst_i#)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_path": {"type": "string"},
                "output_path": {"type": "string"},
                "id_col": {"type": "string"},
                "known_events": {"type": "array", "items": {"type": "string"}},
                "known_instruments": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["input_path", "output_path"],
        },
    },
]


def _dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "inspect_redcap_csv":
        return inspect_redcap(
            args["input_path"],
            id_col=args.get("id_col"),
            dictionary_path=args.get("dictionary_path"),
        )

    if name == "preview_singleline":
        return convert_redcap(
            input_path=args["input_path"],
            output_path=None,
            fields=args.get("fields"),
            default_mode=args.get("default_mode", "wide"),
            field_modes=args.get("field_modes"),
            sep=args.get("sep", "; "),
            tag_instance=bool(args.get("tag_instance", False)),
            filter_events=args.get("filter_events"),
            filter_instruments=args.get("filter_instruments"),
            preview_limit=int(args.get("preview_limit", 5)),
            column_order=args.get("column_order", "field"),
            dictionary_path=args.get("dictionary_path"),
            decode_labels=bool(args.get("decode_labels", False)),
            label_checkbox_headers=bool(args.get("label_checkbox_headers", False)),
            exclude_identifiers=bool(args.get("exclude_identifiers", False)),
            event_order=args.get("event_order") or None,
            instrument_order=args.get("instrument_order") or None,
        )

    if name == "convert_redcap_to_singleline":
        fields = args.get("fields")
        default_mode = args.get("default_mode", "wide")
        field_modes = dict(args.get("field_modes") or {})
        sep = args.get("sep", "; ")
        tag_instance = bool(args.get("tag_instance", False))
        column_order = args.get("column_order", "field")
        dict_path = args.get("dictionary_path")
        decode_labels = bool(args.get("decode_labels", False))
        label_cb = bool(args.get("label_checkbox_headers", False))
        exclude_phi = bool(args.get("exclude_identifiers", False))
        event_order = args.get("event_order") or None
        instrument_order = args.get("instrument_order") or None
        if args.get("profile_path"):
            prof = json.loads(Path(args["profile_path"]).read_text(encoding="utf-8"))
            fields = fields or prof.get("fields")
            default_mode = args.get("default_mode", prof.get("default_mode", "wide"))
            merged = dict(prof.get("field_modes", {}))
            merged.update(field_modes)
            field_modes = merged
            sep = args.get("sep", prof.get("sep", "; "))
            tag_instance = bool(args.get("tag_instance", prof.get("tag_instance", False)))
            column_order = args.get("column_order", prof.get("column_order", "field"))
            dict_path = dict_path or prof.get("dictionary_path")
            decode_labels = decode_labels or bool(prof.get("decode_labels", False))
            label_cb = label_cb or bool(prof.get("label_checkbox_headers", False))
            exclude_phi = exclude_phi or bool(prof.get("exclude_identifiers", False))
            if not event_order and isinstance(prof.get("event_order"), list) and prof["event_order"]:
                event_order = [str(x) for x in prof["event_order"] if str(x).strip()]
            if not instrument_order and isinstance(prof.get("instrument_order"), list) and prof["instrument_order"]:
                instrument_order = [str(x) for x in prof["instrument_order"] if str(x).strip()]

        out_p = Path(args["output_path"])
        if out_p.suffix.lower() == ".xlsx":
            schema = parse_dictionary_any(dict_path) if dict_path else None
            res = convert_redcap(
                input_path=args["input_path"],
                output_path=None,
                fields=fields,
                default_mode=default_mode,
                field_modes=field_modes,
                id_col=args.get("id_col"),
                sep=sep,
                tag_instance=tag_instance,
                filter_events=args.get("filter_events"),
                filter_instruments=args.get("filter_instruments"),
                column_order=column_order,
                dictionary_schema=schema,
                decode_labels=decode_labels,
                label_checkbox_headers=label_cb,
                exclude_identifiers=exclude_phi,
                return_all_rows=True,
                event_order=event_order,
                instrument_order=instrument_order,
            )
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(build_converter_xlsx(res, dict_schema=schema))
            res.pop("all_rows", None)
            res["output_file"] = str(out_p.resolve())
            return res

        return convert_redcap(
            input_path=args["input_path"],
            output_path=args["output_path"],
            fields=fields,
            default_mode=default_mode,
            field_modes=field_modes,
            id_col=args.get("id_col"),
            sep=sep,
            tag_instance=tag_instance,
            filter_events=args.get("filter_events"),
            filter_instruments=args.get("filter_instruments"),
            column_order=column_order,
            dictionary_path=dict_path,
            decode_labels=decode_labels,
            label_checkbox_headers=label_cb,
            exclude_identifiers=exclude_phi,
            event_order=event_order,
            instrument_order=instrument_order,
        )

    if name == "manage_conversion_profile":
        p = Path(args["profile_path"])
        if args["action"] == "save":
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(args.get("profile", {}), indent=2), encoding="utf-8")
            return {"status": "saved", "profile_path": str(p.resolve())}
        return {"status": "loaded", "profile": json.loads(p.read_text(encoding="utf-8"))}

    if name == "diff_redcap_dictionaries":
        res = diff_dictionary_files(
            path_a=args["dict_a_path"],
            path_b=args["dict_b_path"],
            label_a=args.get("label_a"),
            label_b=args.get("label_b"),
            ignore_whitespace_html=bool(args.get("ignore_whitespace_html", False)),
            ignore_same_form_reorder=bool(args.get("ignore_same_form_reorder", False)),
            html_out=args.get("html_output_path") or None,
            csv_out=args.get("csv_output_path") or None,
        )
        if args.get("xlsx_output_path"):
            xp = Path(args["xlsx_output_path"])
            xp.parent.mkdir(parents=True, exist_ok=True)
            xp.write_bytes(build_diff_xlsx(res))
            res["meta"]["xlsx_report_path"] = str(xp.resolve())
        return res

    if name == "generate_migration_crosswalk":
        sa = parse_dictionary_any(args["dict_a_path"], label=args.get("label_a"))
        sb = parse_dictionary_any(args["dict_b_path"], label=args.get("label_b"))
        plan = build_migration_plan(sa, sb)
        if args.get("script_output_path"):
            sp = Path(args["script_output_path"])
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(render_migration_script_py(plan), encoding="utf-8", newline="")
            plan["meta"]["script_output_path"] = str(sp.resolve())
        if args.get("crosswalk_csv_path"):
            cp = Path(args["crosswalk_csv_path"])
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(render_crosswalk_csv(plan), encoding="utf-8", newline="")
            plan["meta"]["crosswalk_csv_path"] = str(cp.resolve())
        return plan

    if name == "apply_migration_crosswalk":
        sa = parse_dictionary_any(args["dict_a_path"], label=args.get("label_a"))
        sb = parse_dictionary_any(args["dict_b_path"], label=args.get("label_b"))
        plan = build_migration_plan(sa, sb)
        res = apply_migration_crosswalk(args["data_input_path"], plan, output_path=args["data_output_path"])
        return {
            "headers": res["headers"],
            "stats": res["stats"],
            "output_file": res["output_file"],
        }

    if name == "validate_redcap_data":
        res = validate_redcap_files(
            data_path=args["data_path"],
            dict_path=args["dict_path"],
            dict_label=args.get("dict_label"),
            html_out=args.get("html_output_path") or None,
            csv_out=args.get("csv_output_path") or None,
        )
        if args.get("xlsx_output_path"):
            xp = Path(args["xlsx_output_path"])
            xp.parent.mkdir(parents=True, exist_ok=True)
            xp.write_bytes(build_validation_xlsx(res))
            res["meta"]["xlsx_report_path"] = str(xp.resolve())
        return res

    if name == "diff_multisite_dictionaries":
        master_s = parse_dictionary_any(args["master_path"], label=args.get("master_label"))
        site_schemas = [
            parse_dictionary_any(item["path"], label=item.get("label"))
            for item in (args.get("sites") or [])
        ]
        mx = diff_multisite_dictionaries(
            master_s,
            site_schemas,
            ignore_whitespace_html=bool(args.get("ignore_whitespace_html", False)),
            ignore_same_form_reorder=bool(args.get("ignore_same_form_reorder", False)),
        )
        if args.get("html_output_path"):
            hp = Path(args["html_output_path"])
            hp.parent.mkdir(parents=True, exist_ok=True)
            hp.write_text(render_multisite_html(mx), encoding="utf-8", newline="")
            mx["meta"]["html_report_path"] = str(hp.resolve())
        if args.get("csv_output_path"):
            cp = Path(args["csv_output_path"])
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(render_multisite_csv(mx), encoding="utf-8", newline="")
            mx["meta"]["csv_report_path"] = str(cp.resolve())
        if args.get("xlsx_output_path"):
            xp = Path(args["xlsx_output_path"])
            xp.parent.mkdir(parents=True, exist_ok=True)
            xp.write_bytes(build_multisite_xlsx(mx))
            mx["meta"]["xlsx_report_path"] = str(xp.resolve())
        return mx

    if name == "unpivot_singleline_to_redcap":
        out_p = Path(args["output_path"])
        if out_p.suffix.lower() == ".xlsx":
            res = unpivot_singleline(
                input_source=args["input_path"],
                output_path=None,
                id_col=args.get("id_col"),
                known_events=args.get("known_events"),
                known_instruments=args.get("known_instruments"),
                return_all_rows=True,
            )
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(build_converter_xlsx(res))
            res.pop("all_rows", None)
            res["output_file"] = str(out_p.resolve())
            return res
        return unpivot_singleline(
            input_source=args["input_path"],
            output_path=args["output_path"],
            id_col=args.get("id_col"),
            known_events=args.get("known_events"),
            known_instruments=args.get("known_instruments"),
        )

    if name == "generate_sample_from_xml":
        schema = parse_dictionary_any(args["dictionary_path"])
        sample = generate_sample_csv(
            schema,
            num_records=int(args.get("num_records", 5)),
            export_format=str(args.get("export_format", "raw")),
            max_repeat=int(args.get("max_repeat", 3)),
            include_stress_cases=bool(args.get("include_stress_cases", True)),
            seed=int(args.get("seed", 42)),
            include_dag=bool(args.get("include_dag", False)),
            output_path=args.get("output_path"),
        )
        out_payload: dict[str, Any] = {k: v for k, v in sample.items() if k != "csv_text"}
        if args.get("run_diagnostics", True):
            out_payload["diagnostics"] = run_converter_diagnostics(
                schema,
                num_records=int(args.get("num_records", 5)),
                export_format=str(args.get("export_format", "raw")),
                max_repeat=int(args.get("max_repeat", 3)),
                include_stress_cases=bool(args.get("include_stress_cases", True)),
                seed=int(args.get("seed", 42)),
                include_dag=bool(args.get("include_dag", False)),
            )
        return out_payload

    raise ValueError(f"Unknown tool: {name}")


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        try:
            data = _dispatch_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }
    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            continue
        resp = handle_request(req)
        if resp is not None:
            _send(resp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
