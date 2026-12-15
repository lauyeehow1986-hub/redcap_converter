#!/usr/bin/env python3
"""Tests for Milestone 5: Zero-Dependency .xlsx Workbook Export & Reverse Wide-to-Long Pivot.
Verifies Python + JS (RedcapXlsx) OpenXML ZIP integrity via zipfile & ElementTree,
leading-zero ID preservation, long->wide->long round-trip, Python-vs-JS parity,
offline safety, CLI --unpivot, live loopback HTTP endpoints, and stdio MCP tools.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = _HERE if (_HERE / "redcap_xlsx.py").exists() else (_HERE.parent / "scripts")
ASSETS_DIR = _HERE if (_HERE / "redcap_converter.html").exists() else (_HERE.parent / "assets")
HTML_PATH = ASSETS_DIR / "redcap_converter.html"
MCP_SCRIPT = SCRIPTS_DIR / "redcap_mcp_server.py"
FLATTEN_SCRIPT = SCRIPTS_DIR / "redcap_flatten.py"

sys.path.insert(0, str(SCRIPTS_DIR))
from redcap_dict_diff import diff_dictionaries, diff_multisite_dictionaries, parse_dictionary_any  # noqa: E402
from redcap_flatten import convert_redcap, unpivot_singleline  # noqa: E402
from redcap_gui_server import RedcapGuiApp, create_server  # noqa: E402
from redcap_validate import validate_redcap_data  # noqa: E402
from redcap_xlsx import (  # noqa: E402
    build_converter_xlsx,
    build_diff_xlsx,
    build_multisite_xlsx,
    build_validation_xlsx,
)


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)


def _extract_js_engines(html_text: str) -> str:
    markers = [
        ("// REDCAP_CORE_ENGINE_START", "// REDCAP_CORE_ENGINE_END"),
        ("// REDCAP_DICT_DIFF_ENGINE_START", "// REDCAP_DICT_DIFF_ENGINE_END"),
        ("// REDCAP_VALIDATE_ENGINE_START", "// REDCAP_VALIDATE_ENGINE_END"),
        ("// REDCAP_XLSX_ENGINE_START", "// REDCAP_XLSX_ENGINE_END"),
    ]
    chunks = []
    for s_m, e_m in markers:
        s_idx = html_text.find(s_m)
        e_idx = html_text.find(e_m)
        assert s_idx != -1 and e_idx != -1 and e_idx > s_idx, f"Missing JS marker {s_m}"
        chunks.append(html_text[s_idx:e_idx])
    return "\n".join(chunks)


def _inspect_xlsx_bytes(raw_bytes: bytes) -> dict[str, list[dict[str, str]]]:
    """Validate OpenXML .xlsx integrity with zipfile & ElementTree and extract cell values by sheet name."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        assert zf.testzip() is None, "Corrupt CRC inside XLSX ZIP archive"
        names = set(zf.namelist())
        for req in ("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/styles.xml"):
            assert req in names, f"Missing OpenXML part: {req}"
        for name in names:
            if name.endswith(".xml") or name.endswith(".rels"):
                ET.fromstring(zf.read(name))

        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        sheet_Els = wb.findall(f".//{{{ns_main}}}sheet")
        assert len(sheet_Els) >= 1

        out: dict[str, list[dict[str, str]]] = {}
        for idx, sel in enumerate(sheet_Els, start=1):
            sname = sel.attrib["name"]
            ws = ET.fromstring(zf.read(f"xl/worksheets/sheet{idx}.xml"))
            cells_info: list[dict[str, str]] = []
            for cel in ws.findall(f".//{{{ns_main}}}c"):
                ref = cel.attrib.get("r", "")
                ctype = cel.attrib.get("t", "n")
                if ctype == "inlineStr":
                    t_el = cel.find(f"{{{ns_main}}}is/{{{ns_main}}}t")
                    val = (t_el.text or "") if t_el is not None else ""
                else:
                    v_el = cel.find(f"{{{ns_main}}}v")
                    val = (v_el.text or "") if v_el is not None else ""
                cells_info.append({"ref": ref, "type": ctype, "value": val})
            out[sname] = cells_info
        return out


def test_offline_html_source() -> None:
    html_text = HTML_PATH.read_text(encoding="utf-8")
    bad = re.findall(r"(?:https?://|//cdn\.|@import\s+url)", html_text, flags=re.IGNORECASE)
    assert not bad, f"Unexpected external URL pattern in redcap_converter.html: {bad}"


def test_xlsx_python_and_js(td: Path) -> None:
    # Fixture long CSV with leading-zero study_id
    long_csv = td / "long_leading_zero.csv"
    _write_csv(
        long_csv,
        ["study_id", "redcap_event_name", "redcap_repeat_instrument", "redcap_repeat_instance", "age", "med_name"],
        [
            ["00123", "baseline_arm_1", "", "", "42", ""],
            ["00123", "baseline_arm_1", "meds", "1", "", "Aspirin"],
            ["00123", "baseline_arm_1", "meds", "2", "", "Statin"],
            ["00456", "baseline_arm_1", "", "", "55", ""],
        ],
    )
    conv_res = convert_redcap(long_csv, default_mode="wide", return_all_rows=True)

    dict_a = td / "d_a.csv"
    dict_b = td / "d_b.csv"
    hdr = [
        "Variable / Field Name", "Form Name", "Section Header", "Field Type", "Field Label",
        "Choices, Calculations, OR Slider Labels", "Field Note", "Text Validation Type OR Show Slider Number",
        "Text Validation Min", "Text Validation Max", "Identifier?", "Branching Logic (Show field only if...)",
        "Required Field?", "Custom Alignment", "Question Number", "Matrix Group Name", "Matrix Ranking?", "Field Annotation",
    ]
    _write_csv(dict_a, hdr, [
        ["study_id", "demo", "", "text", "ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
        ["age", "demo", "", "text", "Age", "", "", "integer", "0", "120", "", "", "", "", "", "", "", ""],
    ])
    _write_csv(dict_b, hdr, [
        ["study_id", "demo", "", "text", "ID", "", "", "", "", "", "y", "", "y", "", "", "", "", ""],
        ["age", "demo", "", "text", "Age", "", "", "integer", "0", "100", "", "", "y", "", "", "", "", ""],
    ])
    sa = parse_dictionary_any(dict_a, label="A")
    sb = parse_dictionary_any(dict_b, label="B")
    diff_res = diff_dictionaries(sa, sb)
    mx_res = diff_multisite_dictionaries(sa, [sb])
    val_res = validate_redcap_data(long_csv, sa)

    py_conv_xlsx = build_converter_xlsx(conv_res, dict_schema=sa)
    py_diff_xlsx = build_diff_xlsx(diff_res)
    py_val_xlsx = build_validation_xlsx(val_res)
    py_mx_xlsx = build_multisite_xlsx(mx_res)

    parsed_py_conv = _inspect_xlsx_bytes(py_conv_xlsx)
    assert set(parsed_py_conv.keys()) == {"SingleLine_Data", "Summary", "Dictionary"}
    a2 = next(c for c in parsed_py_conv["SingleLine_Data"] if c["ref"] == "A2")
    b2 = next(c for c in parsed_py_conv["SingleLine_Data"] if c["ref"] == "B2")
    assert a2["type"] == "inlineStr" and a2["value"] == "00123"
    assert b2["type"] == "n" and b2["value"] == "42"

    assert set(_inspect_xlsx_bytes(py_diff_xlsx).keys()) == {
        "Summary", "Changes", "Project_Metadata", "Probable_Renames", "Broken_Refs", "Form_Summary",
    }
    assert set(_inspect_xlsx_bytes(py_val_xlsx).keys()) == {"Summary", "Validation_Issues", "PHI_Audit"}
    assert set(_inspect_xlsx_bytes(py_mx_xlsx).keys()) == {"Site_Summary", "Variable_Matrix"}

    # Now build identical 4 workbooks via JS RedcapXlsx in Node & inspect with zipfile/ET!
    engines_js = _extract_js_engines(HTML_PATH.read_text(encoding="utf-8"))
    js_script = td / "xlsx_parity.mjs"
    js_script.write_text(
        'import fs from "node:fs";\n'
        + engines_js
        + "\n"
        + """
const [pLong, pDa, pDb] = process.argv.slice(2);
const longTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pLong));
const daTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pDa));
const dbTxt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(pDb));
const sa = globalThis.RedcapDictDiff.parseDictionaryAnyText(daTxt, "A", "d_a.csv");
const sb = globalThis.RedcapDictDiff.parseDictionaryAnyText(dbTxt, "B", "d_b.csv");
const conv = globalThis.RedcapEngine.convertRedcapText(longTxt, { filename: "long.csv", default_mode: "wide" });
const diff = globalThis.RedcapDictDiff.diffDictionaries(sa, sb);
const mx = globalThis.RedcapDictDiff.diffMultisiteDictionaries(sa, [sb]);
const val = globalThis.RedcapValidate.validateRedcapData(longTxt, sa, { filename: "long.csv" });

const convB64 = Buffer.from(globalThis.RedcapXlsx.buildConverterXlsx(conv, sa)).toString("base64");
const diffB64 = Buffer.from(globalThis.RedcapXlsx.buildDiffXlsx(diff)).toString("base64");
const valB64 = Buffer.from(globalThis.RedcapXlsx.buildValidationXlsx(val)).toString("base64");
const mxB64 = Buffer.from(globalThis.RedcapXlsx.buildMultisiteXlsx(mx)).toString("base64");
process.stdout.write(JSON.stringify({ convB64, diffB64, valB64, mxB64 }));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(js_script), str(long_csv), str(dict_a), str(dict_b)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js_out = json.loads(proc.stdout)
    js_conv = _inspect_xlsx_bytes(base64.b64decode(js_out["convB64"]))
    assert set(js_conv.keys()) == {"SingleLine_Data", "Summary", "Dictionary"}
    js_a2 = next(c for c in js_conv["SingleLine_Data"] if c["ref"] == "A2")
    js_b2 = next(c for c in js_conv["SingleLine_Data"] if c["ref"] == "B2")
    assert js_a2 == {"ref": "A2", "type": "inlineStr", "value": "00123"}
    assert js_b2 == {"ref": "B2", "type": "n", "value": "42"}

    assert set(_inspect_xlsx_bytes(base64.b64decode(js_out["diffB64"])).keys()) == {
        "Summary", "Changes", "Project_Metadata", "Probable_Renames", "Broken_Refs", "Form_Summary",
    }
    assert set(_inspect_xlsx_bytes(base64.b64decode(js_out["valB64"])).keys()) == {
        "Summary", "Validation_Issues", "PHI_Audit",
    }
    assert set(_inspect_xlsx_bytes(base64.b64decode(js_out["mxB64"])).keys()) == {
        "Site_Summary", "Variable_Matrix",
    }


def test_unpivot_roundtrip_and_parity(td: Path) -> None:
    long_in = td / "longitudinal_source.csv"
    _write_csv(
        long_in,
        [
            "study_id",
            "redcap_event_name",
            "redcap_repeat_instrument",
            "redcap_repeat_instance",
            "redcap_data_access_group",
            "age",
            "bp",
            "med_name",
        ],
        [
            ["001", "baseline_arm_1", "", "", "hosp_a", "45", "120", ""],
            ["001", "baseline_arm_1", "meds", "1", "hosp_a", "", "", "Aspirin"],
            ["001", "baseline_arm_1", "meds", "2", "hosp_a", "", "", "Statin"],
            ["001", "followup_arm_1", "", "", "hosp_a", "", "115", ""],
            ["002", "baseline_arm_1", "", "", "hosp_b", "62", "138", ""],
        ],
    )

    for order in ("field", "event"):
        wide_p = td / f"wide_{order}.csv"
        conv = convert_redcap(long_in, output_path=wide_p, default_mode="wide", column_order=order)
        assert conv["output_rows"] == 2

        unp_out = td / f"reconstructed_{order}.csv"
        unp = unpivot_singleline(
            wide_p,
            output_path=unp_out,
            known_events=["baseline_arm_1", "followup_arm_1"],
            known_instruments=["meds"],
            return_all_rows=True,
        )
        assert unp["unique_records_total"] == 2
        assert unp["output_rows"] >= 5

        # Re-flatten reconstructed long CSV back to single-line and confirm identical data!
        orig_flat = convert_redcap(long_in, default_mode="wide", column_order=order, return_all_rows=True)
        reflatten = convert_redcap(unp_out, default_mode="wide", column_order=order, return_all_rows=True)
        assert [dict(r) for r in reflatten["all_rows"]] == [dict(r) for r in orig_flat["all_rows"]]
        if order == "field":
            assert reflatten["all_rows"] == orig_flat["all_rows"]

        # Python vs JS unpivot parity
        engines_js = _extract_js_engines(HTML_PATH.read_text(encoding="utf-8"))
        js_unp = td / f"unp_{order}.mjs"
        js_unp.write_text(
            'import fs from "node:fs";\n'
            + engines_js
            + "\n"
            + """
const txt = globalThis.RedcapEngine.decodeBytes(fs.readFileSync(process.argv[2]));
const res = globalThis.RedcapEngine.unpivotSinglelineText(txt, {
  filename: "wide.csv",
  known_events: ["baseline_arm_1", "followup_arm_1"],
  known_instruments: ["meds"],
});
process.stdout.write(JSON.stringify(res));
""",
            encoding="utf-8",
        )
        proc = subprocess.run(["node", str(js_unp), str(wide_p)], capture_output=True, text=True, encoding="utf-8", check=True)
        js_res = json.loads(proc.stdout)
        assert js_res["output_columns"] == unp["output_columns"]
        assert js_res["all_rows"] == unp["all_rows"]

    # CLI --unpivot test
    cli_wide = td / "wide_field.csv"
    cli_long = td / "cli_unp_long.csv"
    subprocess.run(
        [
            sys.executable,
            str(FLATTEN_SCRIPT),
            str(cli_wide),
            "--unpivot",
            "-o",
            str(cli_long),
            "--events",
            "baseline_arm_1,followup_arm_1",
            "--instruments",
            "meds",
        ],
        check=True,
        capture_output=True,
    )
    assert cli_long.is_file() and "redcap_repeat_instrument" in cli_long.read_text(encoding="utf-8")


def test_http_and_mcp_milestone5(td: Path, require_live_socket: bool) -> None:
    wide_p = td / "wide_field.csv"
    long_in = td / "longitudinal_source.csv"

    app = RedcapGuiApp(HTML_PATH)
    try:
        # Converter format=xlsx
        st1, _h1, b1 = app.handle_post(
            "/api/convert",
            {"X-Redcap-Token": app.token},
            json.dumps({"input_path": str(long_in), "format": "xlsx"}).encode("utf-8"),
        )
        assert st1 == 200
        dl1 = json.loads(b1)["download_id"]
        gs1, _gh1, raw1 = app.handle_get(f"/api/download/{dl1}?token={app.token}")
        assert gs1 == 200 and "SingleLine_Data" in _inspect_xlsx_bytes(raw1)

        # /api/unpivot preview, csv, xlsx
        for body_obj, expect_xlsx in [
            ({"input_path": str(wide_p), "preview": True}, False),
            ({"input_path": str(wide_p), "format": "csv", "known_events": ["baseline_arm_1", "followup_arm_1"], "known_instruments": ["meds"]}, False),
            ({"input_path": str(wide_p), "format": "xlsx", "known_events": ["baseline_arm_1", "followup_arm_1"], "known_instruments": ["meds"]}, True),
        ]:
            st_u, _hu, bu = app.handle_post("/api/unpivot", {"X-Redcap-Token": app.token}, json.dumps(body_obj).encode("utf-8"))
            assert st_u == 200
            ju = json.loads(bu)
            if not body_obj.get("preview"):
                gs_u, _gh_u, raw_u = app.handle_get(f"/api/download/{ju['download_id']}?token={app.token}")
                assert gs_u == 200
                if expect_xlsx:
                    assert "SingleLine_Data" in _inspect_xlsx_bytes(raw_u)
                else:
                    assert b"redcap_event_name" in raw_u
    finally:
        app.cleanup()

    if require_live_socket:
        server, live_app, url = create_server(port=0, html_path=HTML_PATH)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                url + "api/unpivot",
                data=json.dumps({"input_path": str(wide_p), "preview": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Redcap-Token": live_app.token},
                method="POST",
            )
            with opener.open(req, timeout=10) as resp:
                live_u = json.loads(resp.read().decode("utf-8"))
            assert live_u["unique_records_total"] == 2 and live_u["output_rows"] >= 5
        finally:
            server.shutdown()
            server.server_close()
            live_app.cleanup()
            th.join(timeout=2)

    # MCP .xlsx + unpivot_singleline_to_redcap
    mcp_conv_xlsx = td / "mcp_conv.xlsx"
    mcp_diff_xlsx = td / "mcp_diff.xlsx"
    mcp_unp_csv = td / "mcp_unp.csv"
    mcp_unp_xlsx = td / "mcp_unp.xlsx"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "convert_redcap_to_singleline",
                "arguments": {"input_path": str(long_in), "output_path": str(mcp_conv_xlsx)},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "diff_redcap_dictionaries",
                "arguments": {
                    "dict_a_path": str(td / "d_a.csv"),
                    "dict_b_path": str(td / "d_b.csv"),
                    "xlsx_output_path": str(mcp_diff_xlsx),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "unpivot_singleline_to_redcap",
                "arguments": {
                    "input_path": str(wide_p),
                    "output_path": str(mcp_unp_csv),
                    "known_events": ["baseline_arm_1", "followup_arm_1"],
                    "known_instruments": ["meds"],
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "unpivot_singleline_to_redcap",
                "arguments": {"input_path": str(wide_p), "output_path": str(mcp_unp_xlsx)},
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
    assert len(resps) == 5
    assert all(r["result"]["isError"] is False for r in resps[1:])
    assert "SingleLine_Data" in _inspect_xlsx_bytes(mcp_conv_xlsx.read_bytes())
    assert "Changes" in _inspect_xlsx_bytes(mcp_diff_xlsx.read_bytes())
    assert mcp_unp_csv.is_file() and "redcap_repeat_instrument" in mcp_unp_csv.read_text(encoding="utf-8")
    assert "SingleLine_Data" in _inspect_xlsx_bytes(mcp_unp_xlsx.read_bytes())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-live-socket", action="store_true")
    args = ap.parse_args()

    test_offline_html_source()
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        test_xlsx_python_and_js(td)
        test_unpivot_roundtrip_and_parity(td)
        test_http_and_mcp_milestone5(td, require_live_socket=args.require_live_socket)

    print("ALL XLSX & UNPIVOT TESTS PASSED (Python + JS OpenXML + leading-zero strings + round-trip + HTTP + MCP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
