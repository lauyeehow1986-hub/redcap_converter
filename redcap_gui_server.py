#!/usr/bin/env python3
"""Zero-dependency local HTTP GUI server for REDCap Single-Line Conversion.

Serves redcap_converter.html on loopback (127.0.0.1) only and delegates all
CSV/TSV inspection, preview, and conversion directly to redcap_flatten.py.
Requires only Python 3 standard library - no pip install, no tkinter, no PowerShell.
"""

from __future__ import annotations

import argparse
import atexit
import json
import platform
import secrets
import shutil
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from redcap_dict_diff import (  # noqa: E402
    diff_dictionary_files,
    diff_multisite_dictionaries,
    parse_dictionary_any,
    render_diff_csv,
    render_diff_html,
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
from redcap_validate import (  # noqa: E402
    render_validation_csv,
    render_validation_html,
    validate_redcap_data,
)
from redcap_xlsx import (  # noqa: E402
    build_converter_xlsx,
    build_diff_xlsx,
    build_multisite_xlsx,
    build_validation_xlsx,
)


def _locate_html_path() -> Path:
    candidates = [
        SCRIPT_DIR / "redcap_converter.html",
        SCRIPT_DIR.parent / "assets" / "redcap_converter.html",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(
        f"redcap_converter.html not found in {[str(c) for c in candidates]}"
    )


def _safe_filename(name: str, fallback: str = "redcap_export.csv") -> str:
    cleaned = Path(name).name.replace('"', "").replace("\r", "").replace("\n", "").strip()
    return cleaned or fallback


def _get_header(headers: dict[str, str], target: str, default: str = "") -> str:
    low = target.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return v
    return default


class RedcapGuiApp:
    """Pure in-process request router and state manager for the Hybrid GUI."""

    def __init__(
        self,
        html_path: Path,
        preloaded_input: str | None = None,
        on_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self.html_path = html_path
        self.on_shutdown = on_shutdown
        self.token = secrets.token_urlsafe(24)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="redcap_gui_"))
        self.lock = threading.Lock()
        self.uploaded_files: dict[str, dict[str, Any]] = {}
        self.downloads: dict[str, dict[str, Any]] = {}
        self.preloaded: dict[str, Any] | None = None

        if preloaded_input:
            p = Path(preloaded_input).resolve()
            if not p.is_file():
                raise FileNotFoundError(f"Preloaded input file not found: {p}")
            info = inspect_redcap(p)
            self.preloaded = {
                "file_key": None,
                "filename": p.name,
                "source": "path",
                "input_path": str(p),
                "inspect": info,
            }

    def cleanup(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def resolve_input(self, payload: dict[str, Any]) -> tuple[Path, str, str | None, str | None]:
        file_key = payload.get("file_key")
        input_path = payload.get("input_path")
        if file_key:
            with self.lock:
                entry = self.uploaded_files.get(str(file_key))
            if not entry:
                raise FileNotFoundError("Uploaded file session expired or not found.")
            return Path(entry["path"]), str(entry["filename"]), str(file_key), None
        if input_path:
            p = Path(str(input_path)).expanduser().resolve()
            if not p.is_file():
                raise FileNotFoundError(f"Input file not found: {p}")
            return p, p.name, None, str(p)
        raise ValueError("Missing file_key or input_path.")

    def _resolve_file(self, file_key: Any, input_path: Any, which: str = "") -> tuple[Path, str]:
        if file_key:
            with self.lock:
                entry = self.uploaded_files.get(str(file_key))
            if not entry:
                raise FileNotFoundError(f"Uploaded file session expired or not found ({which}).")
            return Path(entry["path"]), str(entry["filename"])
        if input_path:
            p = Path(str(input_path)).expanduser().resolve()
            if not p.is_file():
                raise FileNotFoundError(f"Dictionary file not found ({which}): {p}")
            return p, p.name
        raise ValueError(f"Missing file_key or input_path for dictionary {which}.")

    def _resolve_optional_dict(self, body: dict[str, Any]) -> dict[str, Any] | None:
        dfk = body.get("dict_file_key")
        dp = body.get("dictionary_path")
        if not dfk and not dp:
            return None
        path, fname = self._resolve_file(dfk, dp, "attached dictionary")
        return parse_dictionary_any(path, label=fname)

    def _response(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Connection": "close",
        }
        if extra_headers:
            headers.update(extra_headers)
        return status, headers, body

    def _json_response(self, status: int, data: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        raw = json.dumps(data).encode("utf-8")
        return self._response(status, raw, "application/json; charset=utf-8")

    def _require_post_token(self, headers: dict[str, str]) -> bool:
        got = _get_header(headers, "X-Redcap-Token", "")
        return bool(got) and secrets.compare_digest(got, self.token)

    def handle_get(self, raw_path: str) -> tuple[int, dict[str, str], bytes]:
        try:
            parsed = urlparse(raw_path)
            if parsed.path == "/":
                html_text = self.html_path.read_text(encoding="utf-8")
                boot_payload = {
                    "enabled": True,
                    "token": self.token,
                    "python_version": platform.python_version(),
                    "preloaded": self.preloaded,
                }
                boot_js = (
                    "window.__REDCAP_SERVER__ = "
                    + json.dumps(boot_payload).replace("</", "<\\/")
                    + ";"
                )
                marker = "window.__REDCAP_SERVER__ = null;"
                if marker not in html_text:
                    raise RuntimeError("Boot marker missing in redcap_converter.html")
                rendered = html_text.replace(marker, boot_js, 1)
                return self._response(200, rendered.encode("utf-8"), "text/html; charset=utf-8")

            if parsed.path == "/api/health":
                return self._json_response(
                    200,
                    {
                        "ok": True,
                        "mode": "python",
                        "python_version": platform.python_version(),
                        "preloaded": self.preloaded is not None,
                    },
                )

            if parsed.path.startswith("/api/download/"):
                qs = parse_qs(parsed.query)
                tok = (qs.get("token") or [""])[0]
                if not tok or not secrets.compare_digest(tok, self.token):
                    return self._json_response(403, {"error": "Invalid or missing download token."})
                dl_id = unquote(parsed.path[len("/api/download/") :]).strip("/")
                with self.lock:
                    entry = self.downloads.get(dl_id)
                if not entry or not Path(entry["path"]).is_file():
                    return self._json_response(404, {"error": "Download not found or expired."})
                raw = Path(entry["path"]).read_bytes()
                dl_name = _safe_filename(str(entry["filename"]), "redcap_singleline.csv")
                low_name = dl_name.lower()
                if low_name.endswith(".html"):
                    ctype = "text/html; charset=utf-8"
                elif low_name.endswith(".xlsx"):
                    ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                elif low_name.endswith(".py"):
                    ctype = "text/x-python; charset=utf-8"
                elif low_name.endswith(".tsv"):
                    ctype = "text/tab-separated-values; charset=utf-8"
                else:
                    ctype = "text/csv; charset=utf-8"
                return self._response(
                    200,
                    raw,
                    ctype,
                    {"Content-Disposition": f'attachment; filename="{dl_name}"'},
                )

            return self._json_response(404, {"error": f"Not found: {parsed.path}"})
        except Exception as exc:
            return self._json_response(500, {"error": str(exc)})

    def handle_post(
        self, raw_path: str, headers: dict[str, str], body_bytes: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        try:
            if not self._require_post_token(headers):
                return self._json_response(403, {"error": "Invalid or missing security token."})

            parsed = urlparse(raw_path)

            if parsed.path == "/api/upload":
                raw_name = unquote(_get_header(headers, "X-Filename", "redcap_export.csv"))
                fname = _safe_filename(raw_name, "redcap_export.csv")
                if not body_bytes:
                    return self._json_response(400, {"error": "Uploaded file is empty."})
                fkey = secrets.token_urlsafe(12)
                dest = self.temp_dir / f"upload_{fkey}_{fname}"
                dest.write_bytes(body_bytes)
                info = inspect_redcap(dest)
                with self.lock:
                    self.uploaded_files[fkey] = {"path": str(dest), "filename": fname}
                return self._json_response(
                    200,
                    {
                        "file_key": fkey,
                        "filename": fname,
                        "source": "upload",
                        "input_path": None,
                        "inspect": info,
                    },
                )

            if parsed.path == "/api/dict/upload":
                raw_name = unquote(_get_header(headers, "X-Filename", "data_dictionary.csv"))
                fname = _safe_filename(raw_name, "data_dictionary.csv")
                if not body_bytes:
                    return self._json_response(400, {"error": "Uploaded dictionary file is empty."})
                fkey = secrets.token_urlsafe(12)
                dest = self.temp_dir / f"dict_{fkey}_{fname}"
                dest.write_bytes(body_bytes)
                schema = parse_dictionary_any(dest, label=fname)
                with self.lock:
                    self.uploaded_files[fkey] = {"path": str(dest), "filename": fname}
                pm = schema.get("project_metadata") or {}
                return self._json_response(
                    200,
                    {
                        "file_key": fkey,
                        "filename": fname,
                        "schema_format": schema["schema_format"],
                        "field_count": schema["field_count"],
                        "form_count": schema["form_count"],
                        "event_count": len(pm.get("events", [])),
                        "record_id_field": schema["record_id_field"],
                        "warnings": schema["warnings"],
                    },
                )

            if body_bytes:
                body = json.loads(body_bytes.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object body.")
            else:
                body = {}

            if parsed.path == "/api/inspect":
                target, fname, fkey, resolved_input = self.resolve_input(body)
                dict_schema = self._resolve_optional_dict(body)
                info = inspect_redcap(target, id_col=body.get("id_col") or None, dictionary_schema=dict_schema)
                return self._json_response(
                    200,
                    {
                        "file_key": fkey,
                        "filename": fname,
                        "source": "upload" if fkey else "path",
                        "input_path": resolved_input,
                        "inspect": info,
                    },
                )

            if parsed.path == "/api/preview":
                target, _fname, _fkey, _resolved = self.resolve_input(body)
                default_mode = str(body.get("default_mode") or "wide")
                if default_mode not in VALID_MODES:
                    raise ValueError(f"Invalid default_mode '{default_mode}'")
                column_order = str(body.get("column_order") or "field")
                if column_order not in VALID_COLUMN_ORDERS:
                    raise ValueError(f"Invalid column_order '{column_order}'")
                dict_schema = self._resolve_optional_dict(body)
                res = convert_redcap(
                    input_path=target,
                    output_path=None,
                    fields=body.get("fields"),
                    default_mode=default_mode,
                    field_modes=body.get("field_modes"),
                    id_col=body.get("id_col") or None,
                    include_dag=bool(body.get("include_dag", True)),
                    sep=str(body["sep"]) if "sep" in body and body["sep"] is not None else "; ",
                    tag_instance=bool(body.get("tag_instance", False)),
                    filter_events=body.get("filter_events") or None,
                    filter_instruments=body.get("filter_instruments") or None,
                    preview_limit=int(body.get("preview_limit", 5)),
                    column_order=column_order,
                    dictionary_schema=dict_schema,
                    decode_labels=bool(body.get("decode_labels", False)),
                    label_checkbox_headers=bool(body.get("label_checkbox_headers", False)),
                    exclude_identifiers=bool(body.get("exclude_identifiers", False)),
                    event_order=body.get("event_order") or None,
                    instrument_order=body.get("instrument_order") or None,
                )
                return self._json_response(200, res)

            if parsed.path == "/api/convert":
                target, fname, _fkey, _resolved = self.resolve_input(body)
                default_mode = str(body.get("default_mode") or "wide")
                if default_mode not in VALID_MODES:
                    raise ValueError(f"Invalid default_mode '{default_mode}'")
                column_order = str(body.get("column_order") or "field")
                if column_order not in VALID_COLUMN_ORDERS:
                    raise ValueError(f"Invalid column_order '{column_order}'")
                fmt = str(body.get("format") or "csv").lower()
                raw_out_path = str(body.get("output_path") or "").strip()
                wants_download = bool(body.get("download", not bool(raw_out_path)))
                dict_schema = self._resolve_optional_dict(body)

                if raw_out_path and not wants_download:
                    out_path = Path(raw_out_path).expanduser().resolve()
                    dl_id = None
                    dl_name = out_path.name
                else:
                    ext = ".xlsx" if fmt == "xlsx" else (".tsv" if fmt == "tsv" else ".csv")
                    stem = Path(fname).stem or "redcap_export"
                    dl_name = f"{stem}_singleline{ext}"
                    dl_id = secrets.token_urlsafe(12)
                    out_path = self.temp_dir / f"out_{dl_id}_{dl_name}"

                if fmt == "xlsx":
                    res = convert_redcap(
                        input_path=target,
                        output_path=None,
                        fields=body.get("fields"),
                        default_mode=default_mode,
                        field_modes=body.get("field_modes"),
                        id_col=body.get("id_col") or None,
                        include_dag=bool(body.get("include_dag", True)),
                        sep=str(body["sep"]) if "sep" in body and body["sep"] is not None else "; ",
                        tag_instance=bool(body.get("tag_instance", False)),
                        filter_events=body.get("filter_events") or None,
                        filter_instruments=body.get("filter_instruments") or None,
                        column_order=column_order,
                        dictionary_schema=dict_schema,
                        decode_labels=bool(body.get("decode_labels", False)),
                        label_checkbox_headers=bool(body.get("label_checkbox_headers", False)),
                        exclude_identifiers=bool(body.get("exclude_identifiers", False)),
                        return_all_rows=True,
                        event_order=body.get("event_order") or None,
                        instrument_order=body.get("instrument_order") or None,
                    )
                    xlsx_bytes = build_converter_xlsx(res, dict_schema=dict_schema)
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(xlsx_bytes)
                    res.pop("all_rows", None)
                    res["output_file"] = str(out_path.resolve()) if not dl_id else None
                else:
                    res = convert_redcap(
                        input_path=target,
                        output_path=out_path,
                        fields=body.get("fields"),
                        default_mode=default_mode,
                        field_modes=body.get("field_modes"),
                        id_col=body.get("id_col") or None,
                        include_dag=bool(body.get("include_dag", True)),
                        sep=str(body["sep"]) if "sep" in body and body["sep"] is not None else "; ",
                        tag_instance=bool(body.get("tag_instance", False)),
                        filter_events=body.get("filter_events") or None,
                        filter_instruments=body.get("filter_instruments") or None,
                        column_order=column_order,
                        dictionary_schema=dict_schema,
                        decode_labels=bool(body.get("decode_labels", False)),
                        label_checkbox_headers=bool(body.get("label_checkbox_headers", False)),
                        exclude_identifiers=bool(body.get("exclude_identifiers", False)),
                        event_order=body.get("event_order") or None,
                        instrument_order=body.get("instrument_order") or None,
                    )
                if dl_id:
                    with self.lock:
                        self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                    res["download_id"] = dl_id
                    res["download_filename"] = dl_name
                    res["output_file"] = None
                return self._json_response(200, res)

            if parsed.path == "/api/unpivot":
                target, fname, _fkey, _resolved = self.resolve_input(body)
                fmt = str(body.get("format") or "csv").lower()
                is_preview = bool(body.get("preview", False))
                preview_limit = int(body.get("preview_limit", 5)) if is_preview else None
                known_events = body.get("known_events") or None
                known_insts = body.get("known_instruments") or None

                if is_preview:
                    res = unpivot_singleline(
                        input_source=target,
                        output_path=None,
                        id_col=body.get("id_col") or None,
                        known_events=known_events,
                        known_instruments=known_insts,
                        preview_limit=preview_limit,
                    )
                    return self._json_response(200, res)

                ext = ".xlsx" if fmt == "xlsx" else (".tsv" if fmt == "tsv" else ".csv")
                stem = Path(fname).stem or "redcap_wide"
                dl_name = f"{stem}_long{ext}"
                dl_id = secrets.token_urlsafe(12)
                out_path = self.temp_dir / f"unp_{dl_id}_{dl_name}"

                if fmt == "xlsx":
                    res = unpivot_singleline(
                        input_source=target,
                        output_path=None,
                        id_col=body.get("id_col") or None,
                        known_events=known_events,
                        known_instruments=known_insts,
                        return_all_rows=True,
                    )
                    out_path.write_bytes(build_converter_xlsx(res))
                    res.pop("all_rows", None)
                else:
                    res = unpivot_singleline(
                        input_source=target,
                        output_path=out_path,
                        id_col=body.get("id_col") or None,
                        known_events=known_events,
                        known_instruments=known_insts,
                    )
                with self.lock:
                    self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                res["download_id"] = dl_id
                res["download_filename"] = dl_name
                res["output_file"] = None
                return self._json_response(200, res)

            if parsed.path == "/api/dict/diff":
                path_a, fname_a = self._resolve_file(body.get("file_key_a"), body.get("input_path_a"), "A")
                path_b, fname_b = self._resolve_file(body.get("file_key_b"), body.get("input_path_b"), "B")
                label_a = str(body.get("label_a") or fname_a)
                label_b = str(body.get("label_b") or fname_b)
                diff_res = diff_dictionary_files(
                    path_a,
                    path_b,
                    label_a=label_a,
                    label_b=label_b,
                    ignore_whitespace_html=bool(body.get("ignore_whitespace_html", False)),
                    ignore_same_form_reorder=bool(body.get("ignore_same_form_reorder", False)),
                )
                return self._json_response(200, diff_res)

            if parsed.path == "/api/generate_sample":
                dict_path, dict_fname = self._resolve_file(
                    body.get("dict_file_key"),
                    body.get("dictionary_path"),
                    "XML/Dictionary",
                )
                schema = parse_dictionary_any(dict_path, label=dict_fname)
                num_records = int(body.get("num_records", 5))
                export_format = str(body.get("export_format", "raw"))
                max_repeat = int(body.get("max_repeat", 3))
                include_stress_cases = bool(body.get("include_stress_cases", True))
                seed = int(body.get("seed", 42))
                include_dag = bool(body.get("include_dag", False))
                do_diag = bool(body.get("run_diagnostics", False))
                do_load = bool(body.get("load_into_converter", False))
                include_csv = bool(body.get("include_csv_text", False))

                sample = generate_sample_csv(
                    schema,
                    num_records=num_records,
                    export_format=export_format,
                    max_repeat=max_repeat,
                    include_stress_cases=include_stress_cases,
                    seed=seed,
                    include_dag=include_dag,
                )
                sample_meta = {k: v for k, v in sample.items() if k != "csv_text"}
                resp_payload: dict[str, Any] = {
                    "sample": sample_meta,
                    "dict_file_key": body.get("dict_file_key"),
                    "dict_filename": dict_fname,
                }
                if include_csv:
                    resp_payload["csv_text"] = sample["csv_text"]
                if do_load:
                    gen_key = secrets.token_urlsafe(12)
                    gen_fname = _safe_filename(sample["filename_suggestion"], "synthetic_sample.csv")
                    gen_path = self.temp_dir / f"gen_{gen_key}_{gen_fname}"
                    gen_path.write_text("\ufeff" + sample["csv_text"].replace("\n", "\r\n"), encoding="utf-8", newline="")
                    with self.lock:
                        self.uploaded_files[gen_key] = {"path": str(gen_path), "filename": gen_fname}
                    insp = inspect_redcap(gen_path, dictionary_schema=schema)
                    resp_payload["file_key"] = gen_key
                    resp_payload["filename"] = gen_fname
                    resp_payload["inspect"] = insp
                if do_diag:
                    resp_payload["diagnostics"] = run_converter_diagnostics(
                        schema,
                        num_records=num_records,
                        export_format=export_format,
                        max_repeat=max_repeat,
                        include_stress_cases=include_stress_cases,
                        seed=seed,
                        include_dag=include_dag,
                    )
                return self._json_response(200, resp_payload)

            if parsed.path == "/api/dict/report":
                path_a, fname_a = self._resolve_file(body.get("file_key_a"), body.get("input_path_a"), "A")
                path_b, fname_b = self._resolve_file(body.get("file_key_b"), body.get("input_path_b"), "B")
                label_a = str(body.get("label_a") or fname_a)
                label_b = str(body.get("label_b") or fname_b)
                fmt = str(body.get("format") or "html").strip().lower()
                if fmt not in ("html", "csv", "xlsx"):
                    raise ValueError(f"Unsupported report format '{fmt}'; expected 'html', 'csv', or 'xlsx'.")
                diff_res = diff_dictionary_files(
                    path_a,
                    path_b,
                    label_a=label_a,
                    label_b=label_b,
                    ignore_whitespace_html=bool(body.get("ignore_whitespace_html", False)),
                    ignore_same_form_reorder=bool(body.get("ignore_same_form_reorder", False)),
                )
                dl_id = secrets.token_urlsafe(12)
                if fmt == "xlsx":
                    dl_name = "redcap_dictionary_diff_report.xlsx"
                    out_path = self.temp_dir / f"diff_{dl_id}_{dl_name}"
                    out_path.write_bytes(build_diff_xlsx(diff_res))
                else:
                    if fmt == "html":
                        dl_name = "redcap_dictionary_diff_report.html"
                        content = render_diff_html(diff_res)
                    else:
                        dl_name = "redcap_dictionary_diff.csv"
                        content = render_diff_csv(diff_res)
                    out_path = self.temp_dir / f"diff_{dl_id}_{dl_name}"
                    out_path.write_text(content, encoding="utf-8", newline="")
                with self.lock:
                    self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                return self._json_response(
                    200,
                    {
                        "download_id": dl_id,
                        "download_filename": dl_name,
                        "format": fmt,
                        "summary": diff_res["summary"],
                    },
                )

            if parsed.path == "/api/dict/migration":
                path_a, fname_a = self._resolve_file(body.get("file_key_a"), body.get("input_path_a"), "A")
                path_b, fname_b = self._resolve_file(body.get("file_key_b"), body.get("input_path_b"), "B")
                label_a = str(body.get("label_a") or fname_a)
                label_b = str(body.get("label_b") or fname_b)
                fmt = str(body.get("format") or "py").strip().lower()
                sa = parse_dictionary_any(path_a, label=label_a)
                sb = parse_dictionary_any(path_b, label=label_b)
                plan = build_migration_plan(sa, sb)
                if fmt == "json":
                    return self._json_response(200, plan)
                dl_id = secrets.token_urlsafe(12)
                if fmt == "py":
                    dl_name = "migrate_redcap_data.py"
                    content = render_migration_script_py(plan)
                elif fmt == "csv":
                    dl_name = "redcap_migration_crosswalk.csv"
                    content = render_crosswalk_csv(plan)
                else:
                    raise ValueError(f"Unsupported migration export format '{fmt}'")
                out_path = self.temp_dir / f"mig_{dl_id}_{dl_name}"
                out_path.write_text(content, encoding="utf-8", newline="")
                with self.lock:
                    self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                return self._json_response(200, {"download_id": dl_id, "download_filename": dl_name, "plan": plan})

            if parsed.path == "/api/dict/apply_migration":
                path_a, fname_a = self._resolve_file(body.get("file_key_a"), body.get("input_path_a"), "A")
                path_b, fname_b = self._resolve_file(body.get("file_key_b"), body.get("input_path_b"), "B")
                data_path, data_fname = self._resolve_file(body.get("data_file_key"), body.get("data_path"), "data")
                sa = parse_dictionary_any(path_a, label=str(body.get("label_a") or fname_a))
                sb = parse_dictionary_any(path_b, label=str(body.get("label_b") or fname_b))
                plan = build_migration_plan(sa, sb)
                dl_id = secrets.token_urlsafe(12)
                dl_name = f"{Path(data_fname).stem}_migrated.csv"
                out_path = self.temp_dir / f"mdata_{dl_id}_{dl_name}"
                res = apply_migration_crosswalk(data_path, plan, output_path=out_path)
                with self.lock:
                    self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                return self._json_response(
                    200,
                    {
                        "download_id": dl_id,
                        "download_filename": dl_name,
                        "stats": res["stats"],
                        "headers": res["headers"],
                    },
                )

            if parsed.path in ("/api/dict/multisite", "/api/dict/multisite/report"):
                path_m, fname_m = self._resolve_file(body.get("master_file_key"), body.get("master_path"), "Master")
                master_s = parse_dictionary_any(path_m, label=str(body.get("master_label") or fname_m))
                sites_spec = body.get("sites") or []
                if not isinstance(sites_spec, list) or not sites_spec:
                    raise ValueError("Provide a non-empty 'sites' list.")
                site_schemas = []
                for idx, item in enumerate(sites_spec, start=1):
                    sp, sf = self._resolve_file(item.get("file_key"), item.get("input_path"), f"Site {idx}")
                    site_schemas.append(parse_dictionary_any(sp, label=str(item.get("label") or sf)))
                mx = diff_multisite_dictionaries(
                    master_s,
                    site_schemas,
                    ignore_whitespace_html=bool(body.get("ignore_whitespace_html", False)),
                    ignore_same_form_reorder=bool(body.get("ignore_same_form_reorder", False)),
                )
                if parsed.path == "/api/dict/multisite":
                    return self._json_response(200, mx)
                fmt = str(body.get("format") or "html").strip().lower()
                dl_id = secrets.token_urlsafe(12)
                if fmt == "xlsx":
                    dl_name = "redcap_multisite_matrix.xlsx"
                    out_path = self.temp_dir / f"mx_{dl_id}_{dl_name}"
                    out_path.write_bytes(build_multisite_xlsx(mx))
                elif fmt == "html":
                    dl_name = "redcap_multisite_matrix.html"
                    out_path = self.temp_dir / f"mx_{dl_id}_{dl_name}"
                    out_path.write_text(render_multisite_html(mx), encoding="utf-8", newline="")
                elif fmt == "csv":
                    dl_name = "redcap_multisite_matrix.csv"
                    out_path = self.temp_dir / f"mx_{dl_id}_{dl_name}"
                    out_path.write_text(render_multisite_csv(mx), encoding="utf-8", newline="")
                else:
                    raise ValueError(f"Unsupported report format '{fmt}'")
                with self.lock:
                    self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                return self._json_response(200, {"download_id": dl_id, "download_filename": dl_name, "format": fmt})

            if parsed.path in ("/api/validate", "/api/validate/report"):
                data_path, _dfname = self._resolve_file(body.get("data_file_key"), body.get("data_path"), "data")
                dict_path, dict_fname = self._resolve_file(body.get("dict_file_key"), body.get("dict_path"), "dictionary")
                schema = parse_dictionary_any(dict_path, label=str(body.get("dict_label") or dict_fname))
                val_res = validate_redcap_data(data_path, schema)
                if parsed.path == "/api/validate":
                    return self._json_response(200, val_res)
                fmt = str(body.get("format") or "html").strip().lower()
                dl_id = secrets.token_urlsafe(12)
                if fmt == "xlsx":
                    dl_name = "redcap_validation_report.xlsx"
                    out_path = self.temp_dir / f"val_{dl_id}_{dl_name}"
                    out_path.write_bytes(build_validation_xlsx(val_res))
                elif fmt == "html":
                    dl_name = "redcap_validation_report.html"
                    out_path = self.temp_dir / f"val_{dl_id}_{dl_name}"
                    out_path.write_text(render_validation_html(val_res), encoding="utf-8", newline="")
                elif fmt == "csv":
                    dl_name = "redcap_validation_issues.csv"
                    out_path = self.temp_dir / f"val_{dl_id}_{dl_name}"
                    out_path.write_text(render_validation_csv(val_res), encoding="utf-8", newline="")
                else:
                    raise ValueError(f"Unsupported validation report format '{fmt}'")
                with self.lock:
                    self.downloads[dl_id] = {"path": str(out_path), "filename": dl_name}
                return self._json_response(
                    200,
                    {"download_id": dl_id, "download_filename": dl_name, "format": fmt, "summary": val_res["summary"]},
                )

            if parsed.path == "/api/shutdown":
                if self.on_shutdown is not None:
                    self.on_shutdown()
                return self._json_response(200, {"ok": True})

            return self._json_response(404, {"error": f"Not found: {parsed.path}"})
        except FileNotFoundError as exc:
            return self._json_response(404, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return self._json_response(400, {"error": str(exc)})
        except Exception as exc:
            return self._json_response(500, {"error": str(exc)})


class _LocalHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(
    port: int = 0,
    preloaded_input: str | None = None,
    html_path: Path | None = None,
) -> tuple[ThreadingHTTPServer, RedcapGuiApp, str]:
    resolved_html = html_path or _locate_html_path()
    holder: dict[str, _LocalHttpServer] = {}

    def _trigger_shutdown() -> None:
        srv = holder.get("server")
        if srv is not None:
            timer = threading.Timer(0.15, srv.shutdown)
            timer.daemon = True
            timer.start()

    app = RedcapGuiApp(
        resolved_html,
        preloaded_input=preloaded_input,
        on_shutdown=_trigger_shutdown,
    )

    class RedcapGuiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_tuple(self, resp: tuple[int, dict[str, str], bytes]) -> None:
            status, headers, body = resp
            self.close_connection = True
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._send_tuple(app.handle_get(self.path))
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

        def do_POST(self) -> None:  # noqa: N802
            try:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_tuple(app._json_response(400, {"error": "Invalid Content-Length header."}))
                    return
                if length < 0:
                    self._send_tuple(app._json_response(400, {"error": "Negative Content-Length."}))
                    return
                body_bytes = self.rfile.read(length) if length > 0 else b""
                req_headers = {k: v for k, v in self.headers.items()}
                self._send_tuple(app.handle_post(self.path, req_headers, body_bytes))
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

    server = _LocalHttpServer(("127.0.0.1", port), RedcapGuiHandler)
    holder["server"] = server
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    return server, app, url


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Launch the portable local browser GUI server for REDCap Single-Line Conversion."
    )
    ap.add_argument("--input", "-i", help="Optional REDCap CSV/TSV file to preload in the GUI")
    ap.add_argument("--port", "-p", type=int, default=0, help="Loopback TCP port (default: 0 = auto)")
    ap.add_argument("--no-browser", action="store_true", help="Do not auto-open the web browser")
    args = ap.parse_args(argv)

    server, app, url = create_server(port=args.port, preloaded_input=args.input)
    atexit.register(app.cleanup)

    print("=" * 64, flush=True)
    print(" REDCap Single-Line Converter - Local Python GUI Server", flush=True)
    print(f" REDCAP_GUI_URL={url}", flush=True)
    print(" Privacy: Bound strictly to 127.0.0.1 (offline loopback only)", flush=True)
    print(" Press Ctrl+C or click 'Stop Server' in the browser to exit.", flush=True)
    print("=" * 64, flush=True)

    if not args.no_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
