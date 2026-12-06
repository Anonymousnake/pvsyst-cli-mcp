"""Zero-crate pure-Rust OpenXML `<worksheet>` / `<sheetData>` streaming Excel sheet accelerator (v0.28.0).

Accelerates high-row-count (8,760h / 35,040-row) tabular sheets by streaming RFC-valid OOXML XML
directly in Rust and injecting it cleanly into an `openpyxl`-authored `.xlsx` ZIP package,
preserving 100% of `openpyxl` styles, formulas, and charts (with exact pure-Python fallback).
"""
from __future__ import annotations

import math
import os
import posixpath
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import get_rust_core

_XML_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XML_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _col_letters(col_1based: int) -> str:
    chars: list[str] = []
    c = col_1based
    while c > 0:
        c, rem = divmod(c - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _xml_escape(s: str) -> str:
    out: list[str] = []
    for ch in s:
        o = ord(ch)
        if ch == "&":
            out.append("&amp;")
        elif ch == "<":
            out.append("&lt;")
        elif ch == ">":
            out.append("&gt;")
        elif ch == '"':
            out.append("&quot;")
        elif ch == "'":
            out.append("&apos;")
        elif (o < 0x20 and ch not in ("\t", "\n", "\r")) or o in (0xFFFE, 0xFFFF):
            continue
        else:
            out.append(ch)
    return "".join(out)


def _normalize_cell_tuple(val: Any, style_idx: int = 0) -> tuple[int, float, str, int]:
    if val is None or val == "":
        return (0, 0.0, "", int(style_idx))
    if isinstance(val, bool):
        return (4, 1.0 if val else 0.0, "", int(style_idx))
    if isinstance(val, (int, float)):
        fv = float(val)
        return (1, fv, "", int(style_idx)) if math.isfinite(fv) else (0, 0.0, "", int(style_idx))
    s = str(val)
    if s.startswith("=") and len(s) > 1:
        return (3, 0.0, s[1:], int(style_idx))
    return (2, 0.0, s, int(style_idx))


def build_xlsx_sheet_xml(
    rows: list[list[Any]],
    *,
    col_widths: list[float] | None = None,
    freeze_row: int = 0,
    freeze_col: int = 0,
    header_style_idx: int = 0,
    body_style_idx: int = 0,
) -> tuple[str, str]:
    """Serialize tabular rows to OOXML `<worksheet>` XML using Rust (or exact Python fallback)."""
    typed_rows: list[list[tuple[int, float, str, int]]] = []
    for r_i, row in enumerate(rows):
        s_idx = header_style_idx if r_i == 0 else body_style_idx
        typed_rows.append([
            cell if (isinstance(cell, tuple) and len(cell) == 4 and isinstance(cell[0], int))
            else _normalize_cell_tuple(cell, s_idx)
            for cell in row
        ])
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "build_xlsx_sheet_xml_rs"):
        xml_str = rs.build_xlsx_sheet_xml_rs(typed_rows, col_widths, int(freeze_row), int(freeze_col))
        return xml_str, "rust_ooxml"

    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{_XML_NS_MAIN}">',
    ]
    if freeze_row > 0 or freeze_col > 0:
        attrs = []
        if freeze_col > 0:
            attrs.append(f'xSplit="{freeze_col}"')
        if freeze_row > 0:
            attrs.append(f'ySplit="{freeze_row}"')
        tl = f"{_col_letters(freeze_col + 1)}{freeze_row + 1}"
        parts.append(
            f'<sheetViews><sheetView workbookViewId="0"><pane {" ".join(attrs)} '
            f'topLeftCell="{tl}" activePane="bottomRight" state="frozen"/></sheetView></sheetViews>'
        )
    if col_widths:
        cols_xml = "".join(
            f'<col min="{i + 1}" max="{i + 1}" width="{w:.2f}" customWidth="1"/>'
            for i, w in enumerate(col_widths) if math.isfinite(w) and w > 0.0
        )
        if cols_xml:
            parts.append(f"<cols>{cols_xml}</cols>")
    parts.append("<sheetData>")
    for r_i, row in enumerate(typed_rows, start=1):
        row_chunks = [f'<row r="{r_i}">']
        for c_i, (kind, num_v, txt_v, s_idx) in enumerate(row, start=1):
            if kind == 0 and s_idx == 0:
                continue
            ref = f"{_col_letters(c_i)}{r_i}"
            s_attr = f' s="{s_idx}"' if s_idx > 0 else ""
            if kind == 1 and math.isfinite(num_v):
                v = 0.0 if num_v == 0.0 else num_v
                v_str = str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)
                row_chunks.append(f'<c r="{ref}"{s_attr}><v>{v_str}</v></c>')
            elif kind == 2:
                row_chunks.append(f'<c r="{ref}"{s_attr} t="inlineStr"><is><t xml:space="preserve">{_xml_escape(txt_v)}</t></is></c>')
            elif kind == 3:
                f_clean = txt_v[1:] if txt_v.startswith("=") else txt_v
                row_chunks.append(f'<c r="{ref}"{s_attr}><f>{_xml_escape(f_clean)}</f></c>')
            elif kind == 4:
                row_chunks.append(f'<c r="{ref}"{s_attr} t="b"><v>{"1" if num_v != 0.0 else "0"}</v></c>')
            else:
                row_chunks.append(f'<c r="{ref}"{s_attr}/>')
        row_chunks.append("</row>")
        parts.append("".join(row_chunks))
    parts.append("</sheetData></worksheet>")
    return "".join(parts), "python_ooxml"


def _resolve_sheet_zip_target(zf: zipfile.ZipFile, sheet_name: str) -> str:
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rel_id = None
    for sh in wb_root.findall(f".//{{{_XML_NS_MAIN}}}sheet"):
        if sh.attrib.get("name") == sheet_name:
            rel_id = sh.attrib.get(f"{{{_XML_NS_REL}}}id")
            break
    if not rel_id:
        raise KeyError(f"Worksheet {sheet_name!r} not found in workbook")
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    for rel in rels_root:
        if rel.attrib.get("Id") == rel_id:
            raw_t = rel.attrib.get("Target", "")
            norm_t = posixpath.normpath(raw_t.lstrip("/") if raw_t.startswith("/") else f"xl/{raw_t}")
            return norm_t
    raise KeyError(f"Relationship {rel_id!r} for worksheet {sheet_name!r} not found")


def write_fast_tabular_xlsx(
    output_path: Path,
    *,
    sheet_name: str,
    rows: list[list[Any]],
    col_widths: list[float] | None = None,
    freeze_row: int = 1,
) -> dict[str, Any]:
    """Create an Excel `.xlsx` workbook whose data sheet is streamed via Rust OpenXML (preserving openpyxl skeleton)."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    output_path.parent.mkdir(parents=True, exist_ok=True)
    xml_str, backend = build_xlsx_sheet_xml(rows, col_widths=col_widths, freeze_row=freeze_row)

    with tempfile.NamedTemporaryFile(dir=output_path.parent, suffix=".xlsx.tmp", delete=False) as tf:
        tmp_skel = Path(tf.name)
    try:
        wb.save(tmp_skel)
        wb.close()
        with zipfile.ZipFile(tmp_skel, "r") as zin:
            target_member = _resolve_sheet_zip_target(zin, sheet_name)
            replaced = False
            with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename == target_member:
                        zout.writestr(item, xml_str.encode("utf-8"))
                        replaced = True
                    else:
                        zout.writestr(item, zin.read(item.filename))
            if not replaced:
                raise KeyError(f"Target worksheet archive member {target_member!r} not found in workbook ZIP")
    finally:
        try:
            tmp_skel.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "xlsx_path": str(output_path),
        "sheet_name": sheet_name,
        "row_count": len(rows),
        "bytes": output_path.stat().st_size,
        "backend": backend,
    }


def inject_fast_sheets_into_xlsx(
    xlsx_path: Path,
    fast_sheets: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Inject one or more Rust-streamed OpenXML `<worksheet>` sheets into a multi-sheet `.xlsx` ZIP.

    Preserves 100% of existing `openpyxl` worksheets, formulas, styles, charts, and shared strings
    on all other sheets while accelerating large tabular sheets (8,760h/35,040-row telemetry or BOM).
    """
    if not fast_sheets:
        return {"injected_sheets": [], "backend": "none"}
    if not xlsx_path.is_file():
        raise FileNotFoundError(f"Workbook not found for OpenXML injection: {xlsx_path}")

    sheet_xml_by_name: dict[str, bytes] = {}
    backends: set[str] = set()
    for s_name, spec in fast_sheets.items():
        xml_str, backend = build_xlsx_sheet_xml(
            spec["rows"],
            col_widths=spec.get("col_widths"),
            freeze_row=int(spec.get("freeze_row", 1)),
            freeze_col=int(spec.get("freeze_col", 0)),
            header_style_idx=int(spec.get("header_style_idx", 0)),
            body_style_idx=int(spec.get("body_style_idx", 0)),
        )
        sheet_xml_by_name[s_name] = xml_str.encode("utf-8")
        backends.add(backend)

    with tempfile.NamedTemporaryFile(dir=xlsx_path.parent, suffix=".xlsx.fast.tmp", delete=False) as tf:
        tmp_out = Path(tf.name)
    try:
        with zipfile.ZipFile(xlsx_path, "r") as zin:
            member_map: dict[str, bytes] = {}
            for s_name, xml_bytes in sheet_xml_by_name.items():
                member_map[_resolve_sheet_zip_target(zin, s_name)] = xml_bytes
            replaced: set[str] = set()
            with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename in member_map:
                        zout.writestr(item, member_map[item.filename])
                        replaced.add(item.filename)
                    else:
                        zout.writestr(item, zin.read(item.filename))
            missing = set(member_map) - replaced
            if missing:
                raise KeyError(f"Target worksheet archive member(s) not found in workbook ZIP: {sorted(missing)}")
        for attempt in range(6):
            try:
                os.replace(tmp_out, xlsx_path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                import time
                time.sleep(0.03 * (attempt + 1))
    finally:
        try:
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "injected_sheets": list(fast_sheets.keys()),
        "backend": next(iter(backends)) if len(backends) == 1 else "mixed",
        "bytes": xlsx_path.stat().st_size,
    }


def save_workbook_with_fast_sheets(
    wb: Any,
    output_path: Path,
    fast_sheets: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Save an `openpyxl` workbook and stream any registered high-row-count sheets via Rust OpenXML."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not fast_sheets:
        wb.save(output_path)
        wb.close()
        return {"injected_sheets": [], "backend": "openpyxl"}

    sheet_xml_by_name: dict[str, bytes] = {}
    backends: set[str] = set()
    for s_name, spec in fast_sheets.items():
        xml_str, backend = build_xlsx_sheet_xml(
            spec["rows"],
            col_widths=spec.get("col_widths"),
            freeze_row=int(spec.get("freeze_row", 1)),
            freeze_col=int(spec.get("freeze_col", 0)),
            header_style_idx=int(spec.get("header_style_idx", 0)),
            body_style_idx=int(spec.get("body_style_idx", 0)),
        )
        sheet_xml_by_name[s_name] = xml_str.encode("utf-8")
        backends.add(backend)

    with tempfile.NamedTemporaryFile(dir=output_path.parent, suffix=".xlsx.skel.tmp", delete=False) as tf:
        tmp_skel = Path(tf.name)
    try:
        wb.save(tmp_skel)
        wb.close()
        with zipfile.ZipFile(tmp_skel, "r") as zin:
            member_map = {_resolve_sheet_zip_target(zin, s_name): xb for s_name, xb in sheet_xml_by_name.items()}
            replaced: set[str] = set()
            with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename in member_map:
                        zout.writestr(item, member_map[item.filename])
                        replaced.add(item.filename)
                    else:
                        zout.writestr(item, zin.read(item.filename))
            missing = set(member_map) - replaced
            if missing:
                raise KeyError(f"Target worksheet archive member(s) not found in workbook ZIP: {sorted(missing)}")
    finally:
        try:
            tmp_skel.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "injected_sheets": list(fast_sheets.keys()),
        "backend": next(iter(backends)) if len(backends) == 1 else "mixed",
        "bytes": output_path.stat().st_size,
    }
