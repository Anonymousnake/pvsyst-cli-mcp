"""Pure geometry, layout-aware PDF compaction, and bilingual SLD helpers for design_sources."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

from pvsyst_auto.components._pdf_table import _extract_page_text
from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.scene.dxf_import import normalize_dxf_layers, parse_ascii_dxf
from pvsyst_auto.scene.roof_geometry import net_polygon_area_2d, signed_area_2d
from pvsyst_auto.workflows.attachments import SourceBlock as _Block

_DASHES = str.maketrans("−–—\u3000", "--- ")
_WIDE_GAP = re.compile(r" {3,}")
_PLAIN_KV = re.compile(r"[^:=：]{1,110}\s*[:=：]\s*.+")
_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_UNIT_HEADS = frozenset({"unit", "units", "单位"})
_TABLE_HEADER_STARTS = frozenset({"field", "parameter", "model", "string", "group", "equipment", "型号", "参数", "字段"})
_MAX_STRINGS_PER_MPPT, _MAX_MODULES_PER_STRING = 64, 200

_INV_EXPLICIT = (
    r"(?:(?P<cn_pre>[A-Za-z0-9][A-Za-z0-9_.-]{0,20}?)\s*[#＃号]\s*(?:光伏|组串式?)?逆变器"
    r"|(?:光伏|组串式?)?逆变器\s*[#＃]?\s*(?P<cn_post>[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,29}[A-Za-z0-9])?)\s*[#＃]?"
    r"|(?:inverter\s+)?(?P<en_inv>INV(?:[A-Za-z0-9_.-]{0,28}[A-Za-z0-9]|[A-Za-z0-9]))"
    r"|inverter\s*#?\s*(?P<en_word>[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,29}[A-Za-z0-9])?))"
)
_INV_ANY = rf"(?:{_INV_EXPLICIT}|(?P<bare>[A-Za-z0-9](?:[A-Za-z0-9_.-]{{0,29}}[A-Za-z0-9])?))"
_MPPT_PART = r"MPPT\s*[#＃_-]?\s*(?P<mppt>[A-Za-z0-9][A-Za-z0-9_.-]{0,15})(?:路)?"
_INV_MPPT_SEP = r"(?:\s*[/,，-]\s*|\s+)"

_BILINGUAL_WIRE_RE = re.compile(
    r"^(?:(?:(?:pv\s+)?string\s+|(?:光伏)?组串\s*[#＃]?\s*)(?P<str_post>[A-Za-z0-9][A-Za-z0-9_.-]{0,63})"
    r"|(?P<str_pre>[A-Za-z0-9][A-Za-z0-9_.-]{0,60})\s*[#＃号]\s*(?:光伏)?组串)"
    rf"(?:\s*(?:-->|->|→|=>)\s*|\s*接入\s*){_INV_ANY}{_INV_MPPT_SEP}{_MPPT_PART}$",
    re.I,
)
_MPPT_FEEDER_RE = re.compile(
    rf"^{_INV_EXPLICIT}{_INV_MPPT_SEP}{_MPPT_PART}\s*[:=：]\s*"
    r"(?P<count>\d{1,3})\s*(?:strings?|str|组串|串)?\s*[xX×*]\s*"
    r"(?P<mods>\d{1,4})\s*(?:modules?|mods?|panels?|块组件|片组件|块|片|组件)?$",
    re.I,
)
_FEEDER_ID = r"(?P<feeder>F[0-9]{1,8})"
_FEEDER_QUANTITY = r"(?P<count>[0-9]{1,7})\s+strings?\s*[x×*]\s*(?P<mods>[0-9]{1,3})\s+modules?"
_FEEDER_TOTAL = re.compile(
    rf"Feeder\s+{_FEEDER_ID}\s+total\s*[:：]\s*{_FEEDER_QUANTITY}\s*=\s*(?P<total>[0-9]{{1,8}})\s+modules?", re.I,
)
_FEEDER_ROW = re.compile(
    rf"{_FEEDER_ID}\s+(?P<string>S[0-9]{{1,8}})\s+{_FEEDER_QUANTITY}\s*(?:->|→)\s*"
    rf"{_INV_EXPLICIT}{_INV_MPPT_SEP}{_MPPT_PART}", re.I,
)
_FEEDER_START = re.compile(r"(?:Feeder\s+F[0-9]+\s+total\b|F[0-9]+\s+S[0-9]+\s+\S+\s+strings?\b)", re.I)


def _fmt_num(value: float, places: int = 2) -> str:
    text = f"{value:.{places}f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _dxf_areas(parsed: dict, layers: dict | None) -> tuple[float, float, float]:
    """Return gross, excluded and available areas only for a verified boundary selection."""
    coverage = parsed["cad_coverage"]
    if "unselected_boundary" in coverage["reduction_reasons"]:
        raise ValueError(
            "Incomplete DXF boundary coverage: only the largest of multiple non-nested polygons was imported. "
            "Separate the boundaries into individual drawings or select a single-boundary layer via dxf_layers.boundary."
        )
    if "invalid_boundary_polygon" in coverage["reduction_reasons"]:
        raise ValueError("Incomplete DXF boundary coverage: repair invalid boundary polygons before extracting area")
    requested = normalize_dxf_layers(layers).get("boundary")
    if requested:
        covered = {layer.casefold() for layer in coverage["boundary_layers"]}
        if coverage["boundary_selection_basis"] != "explicit_layer" or not requested.issubset(covered):
            raise ValueError(
                "Incomplete DXF boundary coverage: every layer in dxf_layers.boundary must contain a closed boundary"
            )

    boundary = parsed["site_polygon"]
    gross = abs(signed_area_2d(boundary))
    available = net_polygon_area_2d(boundary, parsed["exclusion_zones"])
    return round(gross, 2), round(gross - available, 2), round(available, 2)


def dxf_source_blocks(workspace: Path, path: Path, raw: bytes, entry: dict, summary: dict) -> list[_Block]:
    """Parse already-read workspace DXF bytes and emit verifiable geometric facts."""
    del workspace  # Parse strictly from already-validated/hashed bytes without re-reading workspace.
    if not raw or not raw.strip():
        raise ValueError(f"DXF file is empty: {path.name}")
    if raw.lstrip().startswith(b"AutoCAD Binary DXF"):
        raise ValueError(f"Binary DXF is not supported ({path.name}); save or export as ASCII DXF")
    if b"\x00" in raw:
        raise ValueError(f"DXF file contains NUL bytes and cannot be parsed as ASCII DXF: {path.name}")
    try:
        dxf_name = safe_filename(path.name, ".dxf")
    except ValueError:
        dxf_name = "layout.dxf"
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            (tmp_root / "UserData").mkdir()
            (tmp_root / "UserData" / dxf_name).write_bytes(raw)
            parsed = parse_ascii_dxf(
                tmp_root, dxf_name,
                dxf_layers=entry.get("dxf_layers"), unit_scale=entry.get("dxf_unit_scale"),
            )
        gross_m2, excl_m2, net_m2 = _dxf_areas(parsed, entry.get("dxf_layers"))
    except ValueError:
        raise
    except (RuntimeError, TypeError, KeyError, IndexError, OverflowError, ZeroDivisionError) as exc:
        raise ValueError(f"Malformed DXF ({path.name}): {exc}") from exc

    obstacle_count = len(parsed.get("obstacles") or ())
    bounds = parsed["bounds_m"]
    span_x = round(float(bounds["max_x"]) - float(bounds["min_x"]), 3)
    span_y = round(float(bounds["max_y"]) - float(bounds["min_y"]), 3)
    length_m, width_m = max(span_x, span_y), min(span_x, span_y)

    summary["dxf_summary"] = {
        "gross_area_m2": gross_m2, "exclusion_area_m2": excl_m2, "available_area_m2": net_m2,
        "obstacle_count": obstacle_count, "layers": list(parsed.get("layers") or ()),
        "unit_scale": float(parsed["unit_scale"]), "bounds_m": dict(bounds),
    }

    lines: list[str] = []
    if 1.0 <= gross_m2 <= 1e9:
        lines.append(f"Gross area: {_fmt_num(gross_m2)} m2")
    lines.append(f"Exclusion area: {_fmt_num(excl_m2)} m2")
    if 1.0 <= net_m2 <= 1e9:
        lines.append(f"Available area: {_fmt_num(net_m2)} m2")
    lines.append(f"Obstacle count: {obstacle_count}")
    if 0.5 <= length_m <= 2000.0:
        lines.append(f"Roof length: {_fmt_num(length_m, 3)} m")
    if 0.5 <= width_m <= 2000.0:
        lines.append(f"Roof width: {_fmt_num(width_m, 3)} m")
    return [_Block("\n".join(lines), region=f"DXF geometry ({path.name})")]


def _classify_pdf_line(raw_line: str) -> tuple[str, Any]:
    stripped = raw_line.strip()
    if not stripped or "|" in stripped or "->" in stripped or "→" in stripped:
        return "plain", stripped
    parts = [part.strip() for part in _WIDE_GAP.split(stripped) if part.strip()]
    if len(parts) < 2:
        return "plain", stripped
    if len(parts) == 2:
        if parts[0].endswith((":", "：", "=")) or parts[1].startswith((":", "：", "=")):
            return "plain", f"{parts[0]} {parts[1]}"
        if _PLAIN_KV.fullmatch(parts[0]) and not _PLAIN_KV.fullmatch(parts[1]):
            return "plain", stripped
    if all(_PLAIN_KV.fullmatch(part) for part in parts):
        return "plain", "\n".join(parts)
    return "tabular", parts


def _looks_like_table_header(parts: list[str]) -> bool:
    return parts[0].casefold() in _TABLE_HEADER_STARTS or {"field", "value"} <= {p.casefold() for p in parts}


def compact_pdf_layout_text(text: str, *, line_numbers: list[int] | None = None) -> str:
    """Compact wide PDF layout column gaps (>=3 spaces) into pipe tables while keeping Label: Value rows."""
    classified = [_classify_pdf_line(raw_line) for raw_line in text.splitlines()]
    total = len(classified)
    non_empty = sum(1 for _, payload in classified if payload)
    out: list[str] = []
    active_cols: int | None = None
    active_unit_tail = False

    def _next_tabular_cols(start: int) -> int:
        if start >= total:
            return 0
        kind, payload = classified[start]
        if kind == "tabular":
            return len(payload)
        if payload == "" and start + 1 < total and classified[start + 1][0] == "tabular":
            nxt = classified[start + 1][1]
            if not _looks_like_table_header(nxt):
                return len(nxt)
        return 0

    for idx, (kind, payload) in enumerate(classified):
        if line_numbers is not None:
            line_numbers.extend([idx + 1] * (1 + payload.count("\n")))
        if kind != "tabular":
            if payload == "" and active_cols is not None and idx + 1 < total:
                nxt_kind, nxt_payload = classified[idx + 1]
                if nxt_kind == "tabular" and not _looks_like_table_header(nxt_payload):
                    nxt_cols = len(nxt_payload)
                    if nxt_cols == active_cols or (active_unit_tail and nxt_cols == active_cols - 1):
                        if line_numbers is not None:
                            line_numbers.pop()
                        continue
            active_cols, active_unit_tail = None, False
            out.append(payload)
            continue

        cols = len(payload)
        if active_cols is not None and {part.casefold() for part in payload} >= {"field", "value"}:
            active_cols, active_unit_tail = None, False
        if active_cols is None:
            next_cols = _next_tabular_cols(idx + 1)
            unit_tail = cols >= 3 and payload[-1].casefold() in _UNIT_HEADS
            compatible_next = next_cols == cols or (unit_tail and next_cols == cols - 1)
            unique_headers = len({p.casefold() for p in payload}) == cols
            if not compatible_next and not (non_empty == 1 and unique_headers):
                out.append(" ".join(payload))
                continue
            active_cols, active_unit_tail = cols, unit_tail
            out.append("| " + " | ".join(payload) + " |")
        elif cols == active_cols:
            out.append("| " + " | ".join(payload) + " |")
        elif active_unit_tail and cols == active_cols - 1:
            out.append("| " + " | ".join([*payload, ""]) + " |")
        else:
            active_cols, active_unit_tail = None, False
            out.append(" ".join(payload))
    return "\n".join(out)


def extract_pdf_page_text(pdf_page: Any, *, line_numbers: list[int] | None = None) -> str:
    """Extract PDF page text using layout mode when supported, with safe fallback to plain mode."""
    text, used_layout = _extract_page_text(pdf_page)
    return compact_pdf_layout_text(text, line_numbers=line_numbers) if used_layout else text


def _normalize_inverter(match: re.Match[str]) -> str | None:
    if raw := match.group("cn_pre"):
        inv = raw if raw.upper().startswith("INV") else f"INV{raw}"
    elif raw := match.group("cn_post"):
        inv = f"INV{raw}" if raw.isdigit() else raw
    elif raw := match.group("en_inv"):
        inv = "INV" + raw[3:]
    elif raw := match.group("en_word"):
        inv = f"INV{raw}" if raw.isdigit() else raw
    else:
        inv = match.groupdict().get("bare") or ""
    return inv if (inv and len(inv) <= 32 and _TAG_RE.fullmatch(inv)) else None


def parse_feeder_line(line: str) -> tuple[str, list[tuple[str, str]]] | None:
    cleaned = line.translate(_DASHES).strip()
    if not _FEEDER_START.match(cleaned):
        return None
    total = _FEEDER_TOTAL.fullmatch(cleaned)
    match = total or _FEEDER_ROW.fullmatch(cleaned)
    if not match:
        raise ValueError("Expected a complete feeder total or a single tagged string and inverter/MPPT")
    count, length = int(match['count']), int(match['mods'])
    if not 1 <= length <= _MAX_MODULES_PER_STRING or not 1 <= count <= 3_200_000:
        raise ValueError("Feeder string count or modules per string outside supported bounds")
    items = [("modules_per_string", str(length))]
    if total:
        if count * length != int(total['total']) or count * length > 20_000_000:
            raise ValueError("Feeder total must equal strings × modules per string within supported bounds")
        items.extend([("string_count", str(count)), ("module_count", total['total'])])
    else:
        inverter = _normalize_inverter(match)
        port = match['mppt']
        if count != 1 or not inverter or not port.isdigit() or not 1 <= int(port) <= 256:
            raise ValueError("A tagged feeder row must connect one string to one supported physical MPPT")
        items.append(("string_connection", f"String {match['string']} -> {inverter}/MPPT {port}"))
    return match['feeder'], items


def parse_sld_line(line: str) -> list[tuple[str, str]]:
    """Parse bilingual SLD string links and compact MPPT feeder summaries into canonical tuples."""
    try:
        return parse_scoped_sld(line)[1]
    except ValueError:
        return []


def parse_scoped_sld(line: str) -> tuple[str | None, list[tuple[str, str]]]:
    return parse_feeder_line(line) or (None, _unscoped_sld(line))


def _unscoped_sld(line: str) -> list[tuple[str, str]]:
    cleaned = line.translate(_DASHES).strip()
    if not cleaned:
        return []
    if match := _BILINGUAL_WIRE_RE.fullmatch(cleaned):
        raw_str = match.group("str_post") or match.group("str_pre") or ""
        string_id = f"S{raw_str}" if (match.group("str_pre") and raw_str.isdigit()) else raw_str
        inv, mppt = _normalize_inverter(match), match.group("mppt")
        if inv and _TAG_RE.fullmatch(string_id) and _TAG_RE.fullmatch(mppt):
            return [("string_connection", f"String {string_id} -> {inv}/MPPT {mppt}")]
        return []
    if match := _MPPT_FEEDER_RE.fullmatch(cleaned):
        inv, mppt = _normalize_inverter(match), match.group("mppt")
        count, mods = int(match.group("count")), int(match.group("mods"))
        if not inv or not _TAG_RE.fullmatch(mppt) or len(mppt) > 16:
            return []
        if not (1 <= count <= _MAX_STRINGS_PER_MPPT and 1 <= mods <= _MAX_MODULES_PER_STRING):
            return []
        return [("feeder_summary", f"{inv}/MPPT {mppt}: {count}"), ("modules_per_string", str(mods))]
    return []
