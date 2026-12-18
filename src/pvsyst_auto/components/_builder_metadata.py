"""Guarded battery curve and commercial metadata editing, and datasheet search terms."""
from __future__ import annotations
from typing import Any

import math
import re
from datetime import datetime

from pvsyst_auto.components.editor import (
    ASSIGNMENT, MAX_POINTS, NUMBER, ObjectBlock, Profile, checked_points,
    inspect_profile_points, objects, point_count_errors, replace_key, replace_value, write_points,
)
from pvsyst_auto.validation import NATIVE_TEXT, TEXT_LABEL

CAPACITY_TAG = "CapaCourant"
CAPACITY_ALIAS = "Capa_DischRate"
CAPACITY_PATHS = frozenset((CAPACITY_TAG, CAPACITY_ALIAS))
BTR_CURVE_ALIASES = {CAPACITY_ALIAS: CAPACITY_TAG, "SelfDisch_Temp": "IAutoShape",
                     "Capa_Temperature": "CapaTemper", "VMaxCharge_Rate": "VMaxChargeRate"}
BTR_KNOWN_TAGS = frozenset((*BTR_CURVE_ALIASES.values(), "DVGassShape", "NbCycleMax"))
RATIO_RANGE = (1.15, 1.45)

FORM = {
    "Manufacturer": {"type": "text", "required": True},
    "Model": {"type": "text", "required": True},
    "DataSource": {"type": "text", "required": False},
    "YearBeg": {"type": "integer", "minimum": 0, "maximum": 9999},
    "Width": {"type": "number", "minimum": 0, "unit": "m"},
    "Height": {"type": "number", "minimum": 0, "unit": "m"},
    "Depth": {"type": "number", "minimum": 0, "unit": "m"},
    "Weight": {"type": "number", "minimum": 0, "unit": "kg"},
    "NPieces": {"type": "integer", "minimum": 1, "maximum": 2147483647},
    "PriceDate": {"type": "date", "format": "dd/mm/yy HH:MM", "required": False},
}
COMMERCIAL_PATH = "PVObject_Commercial"
MAX_TEXT = 2048
MAX_REMARKS = 5


# ---------------------------------------------------------------------------
# Guarded BTR capacity curve editing
# ---------------------------------------------------------------------------

def _btr_control(blocks: list[ObjectBlock]) -> dict:
    result = {"source": "unknown", "path": None, "version": None,
              "battery_technology": None, "ratio_100h_range": None, "errors": []}
    try:
        roots = [b for b in blocks if b.path == ""]
        if len(roots) != 1 or roots[0].object_type != "pvBattery":
            raise ValueError("Expected exactly one root pvBattery object")
        root = roots[0]
        version, technology = root.one("Version")[1], root.one("BattTechnol")[1]
        result.update(version=version[:256], battery_technology=technology[:256])
        capacity = [b for b in blocks if b.path in CAPACITY_PATHS]
        if len(capacity) != 1 or not isinstance(capacity[0], Profile):
            raise ValueError("Expected exactly one root CapaCourant or Capa_DischRate curve, never both")
        result.update(path=capacity[0].path, source="file" if capacity[0].path == CAPACITY_TAG else "unrecognized-tag")
        if version not in NATIVE_TEXT:
            raise ValueError(f"Battery curve editing is verified only for BTR Version={TEXT_LABEL}")
        norm = technology.casefold().removeprefix("bt")
        if norm not in ("pb_sealed_agm", "pb_sealed_gel"):
            raise ValueError("Battery curve editing supports Pb_Sealed_AGM and Pb_Sealed_Gel only")
        result["ratio_100h_range"] = list(RATIO_RANGE)
    except ValueError as exc:
        result["errors"].append(str(exc))
    return result


def _btr_profile_errors(profile: Profile, points: list) -> list[str]:
    errors = [] if len(points) >= 4 else ["Battery capacity curves require at least four active points"]
    try:
        if profile.one("Mode")[1] != "1":
            errors.append("Only battery profile Mode=1 (linear) is supported for editing")
    except ValueError as exc:
        errors.append(str(exc))
    return errors


def capacity_ratio(points: list[list[float]]) -> float:
    """Validate our supported domain and interpolate the native C100/C10 check."""
    points = checked_points(points, len(points))
    if len(points) < 4:
        raise ValueError("Battery capacity curves require at least four active points")
    if any(x <= 0 or y <= 0 for x, y in points):
        raise ValueError("Discharge duration and relative capacity must be positive")
    if any(a[1] > b[1] for a, b in zip(points, points[1:])):
        raise ValueError("Supported capacity curves require nondecreasing relative capacity")
    if not points[0][0] <= 100 <= points[-1][0]:
        raise ValueError("Capacity curve must cover 100 hours; extrapolation is unsupported")
    for (xa, ya), (xb, yb) in zip(points, points[1:]):
        if xa <= 100 <= xb:
            ratio = ya + (yb - ya) * ((100 - xa) / (xb - xa))
            if not math.isfinite(ratio) or not RATIO_RANGE[0] <= ratio <= RATIO_RANGE[1]:
                raise ValueError("Capacity ratio C100/C10 at 100 hours must be within [1.15, 1.45]")
            return ratio
    raise ValueError("Capacity curve must cover 100 hours")


def battery_curve_inventory(text: str) -> dict:
    try:
        blocks = objects(text)
    except ValueError as exc:
        return {"items": [], "errors": [str(exc)], "truncated": False}
    control = _btr_control(blocks)
    found = [b for b in blocks if isinstance(b, Profile)]
    items = []
    for profile in found[:16]:
        points, errors = inspect_profile_points(profile, blocks)
        cap = profile.path in CAPACITY_PATHS
        edit_errors = (errors + control["errors"] + _btr_profile_errors(profile, points) if cap
                       else ["Only CapaCourant / Capa_DischRate capacity curves are editable"])
        native_tag = BTR_CURVE_ALIASES.get(profile.path, profile.path if profile.path in BTR_KNOWN_TAGS else None)
        item = {
            "path": profile.path, "line": profile.line, "cli_tag": native_tag,
            "cli_recognition": ("unrecognized-tag" if profile.path in BTR_CURVE_ALIASES
                                else "recognized" if native_tag else "unverified"),
            "editable": not edit_errors, "edit_errors": edit_errors,
            "structure_complete": not errors, "errors": errors, "points": points, "point_count": len(points),
            "allocated_point_count": int(profile.one("NPtsMax")[1]) if not errors else None,
            "point_count_editable": not edit_errors and not point_count_errors(profile),
            "point_count_errors": point_count_errors(profile) if not errors else errors,
            "point_count_range": [4, MAX_POINTS], "requires_expected_sha256": True,
            "requires_use_file_curve": profile.path == CAPACITY_ALIAS,
            "axes": ["discharge duration (h)", "capacity relative to C10"] if cap else None,
        }
        if cap:
            item.update(ratio_100h=None, value_errors=[])
            try:
                if control["errors"]:
                    raise ValueError("Capacity ratio check is unavailable for this battery configuration")
                if errors:
                    raise ValueError("Cannot check capacity ratio with incomplete curve structure")
                if profile.one("Mode")[1] != "1":
                    raise ValueError("Capacity ratio inspection supports Mode=1 only")
                item["ratio_100h"] = capacity_ratio(points)
            except ValueError as exc:
                item["value_errors"].append(str(exc))
        items.append(item)
    return {"control": control, "items": items, "truncated": len(found) > len(items)}


def replace_battery_curve(text: str, updates: dict[str, list[list[float]]], use_file_curve: bool = False) -> str:
    if not isinstance(updates, dict) or len(updates) != 1 or not set(updates) <= CAPACITY_PATHS:
        raise ValueError("Battery curve edits support one existing CapaCourant or Capa_DischRate curve")
    blocks = objects(text)
    control = _btr_control(blocks)
    if control["errors"]:
        raise ValueError("; ".join(control["errors"]))
    path = next(iter(updates))
    if path != control["path"]:
        raise ValueError("Use the existing capacity curve path returned by inspection")
    if path == CAPACITY_ALIAS and not use_file_curve:
        raise ValueError("Capa_DischRate is ignored by CLI; supply use_file_curve=true to rename it to CapaCourant")
    profile = next(b for b in blocks if b.path == path)
    previous = profile.points()
    if errors := profile.problems + _btr_profile_errors(profile, previous):
        raise ValueError("; ".join(errors))
    points = checked_points(updates[path])
    capacity_ratio(points)
    lines = text.splitlines(keepends=True)
    write_points(lines, profile, previous, points)
    if path == CAPACITY_ALIAS:
        lines[profile.line - 1] = replace_key(lines[profile.line - 1], CAPACITY_TAG)
    return "".join(lines)


# ---------------------------------------------------------------------------
# Commercial form editing
# ---------------------------------------------------------------------------

def _commercial_blocks(text: str):
    blocks = objects(text)
    roots = [b for b in blocks if not b.path]
    commercial = [b for b in blocks if b.path == COMMERCIAL_PATH]
    if len(roots) != 1 or len(commercial) != 1 or commercial[0].object_type != "pvCommercial":
        raise ValueError("Expected one root object and one PVObject_Commercial=pvCommercial")
    if roots[0].one("Version")[1] not in NATIVE_TEXT:
        raise ValueError(f"Commercial form editing supports text Version={TEXT_LABEL}")
    if any(b.path.startswith(COMMERCIAL_PATH + "/") for b in blocks):
        raise ValueError("Nested commercial objects require a separate schema")
    return roots[0], commercial[0]


def _remarks(lines, block):
    """Return the exact direct-child array span; reject ambiguous or damaged arrays."""
    starts, ends = [], []
    for i in range(block.line, block.end_line - 1):
        if re.fullmatch(r"\s*Remarks\s*,\s*Count\s*=\s*\d+\s*", lines[i].rstrip("\r\n")):
            starts.append(i)
        elif re.match(r"\s*Remarks\b", lines[i]):
            raise ValueError("Malformed Remarks count header")
        if re.match(r"\s*End of Remarks\s*=", lines[i]):
            ends.append(i)
    if not starts and not ends:
        if any(name.startswith("Str_") for name in block.fields):
            raise ValueError("Orphan or unsupported string-array rows in commercial object")
        return None, []
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise ValueError("Expected one complete Remarks array")
    start, end = starts[0], ends[0]
    count = int(lines[start].split("=")[-1].strip())
    if count > 256 or end - start - 1 != count:
        raise ValueError("Remarks rows do not match Count (inspection limit 256)")
    values = []
    for n, line in enumerate(lines[start + 1:end], 1):
        match = ASSIGNMENT.fullmatch(line.rstrip("\r\n"))
        if not match or match[2] != f"Str_{n}":
            raise ValueError("Remarks rows must be numbered consecutively")
        values.append(match[4])
    footer = re.fullmatch(r"\s*End of Remarks\s*=(.*)", lines[end].rstrip("\r\n"))
    if footer[1].strip() != (values[-1].strip() if values else ""):
        raise ValueError("Remarks closing value does not match the final row")
    if any(not start < i < end for key, entries in block.fields.items() if key.startswith("Str_") for i, _ in entries):
        raise ValueError("Orphan or unsupported string-array rows outside Remarks")
    return (start, end), values


def _commercial_value(key, value):
    if not isinstance(value, str) or len(value) > MAX_TEXT or any(not c.isprintable() for c in value):
        raise ValueError(f"{key} must be single-line text of at most {MAX_TEXT} characters without controls")
    value = value.strip()
    spec = FORM[key]
    if spec["type"] == "text":
        if spec["required"] and not value:
            raise ValueError(f"{key} cannot be empty")
    elif spec["type"] == "date":
        if value:
            if not re.fullmatch(r"\d{2}/\d{2}/\d{2} \d{2}:\d{2}", value):
                raise ValueError("PriceDate must use dd/mm/yy HH:MM")
            try:
                datetime.strptime(value, "%d/%m/%y %H:%M")
            except ValueError:
                raise ValueError("PriceDate must be a valid calendar date/time") from None
    else:
        try:
            if not NUMBER.fullmatch(value):
                raise ValueError()
            number = float(value)
        except ValueError:
            raise ValueError(f"{key} must be a finite number") from None
        if not math.isfinite(number) or number < spec["minimum"] or number > spec.get("maximum", math.inf):
            raise ValueError(f"{key} is outside the supported range")
        if spec["type"] == "integer" and not re.fullmatch(r"[0-9]+", value):
            raise ValueError(f"{key} must be a decimal integer")
    return value


def commercial_inventory(kind, text):
    result = {"path": COMMERCIAL_PATH, "editable": False, "errors": [], "fields": {},
              "remarks": [], "remarks_count": 0, "remarks_truncated": False,
              "max_remarks": MAX_REMARKS, "requires_expected_sha256": True}
    try:
        root, block = _commercial_blocks(text)
        for key, spec in FORM.items():
            values = block.fields.get(key, [])
            if len(values) > 1:
                raise ValueError(f"Duplicate commercial field: {key}")
            raw = values[0][1] if values else None
            entry = {**spec, "present": bool(values), "editable": True, "can_add": True,
                     "value": raw[:MAX_TEXT] if raw is not None else None,
                     "value_truncated": raw is not None and len(raw) > MAX_TEXT,
                     "line": values[0][0] + 1 if values else None}
            if kind == "PAN" and key in ("Width", "Height"):
                paired = "LargApp" if key == "Width" else "LongApp"
                entry.update(exclusive_minimum=0, paired_root_field=paired,
                             paired_root_present=bool(root.fields.get(paired)),
                             editable=len(root.fields.get(paired, [])) <= 1)
            result["fields"][key] = entry
        _, remarks = _remarks(text.splitlines(keepends=True), block)
        result.update(
            remarks=[v[:MAX_TEXT] for v in remarks[:MAX_REMARKS]], remarks_count=len(remarks),
            remarks_truncated=(len(remarks) > MAX_REMARKS or any(len(v) > MAX_TEXT for v in remarks[:MAX_REMARKS])),
            editable=True,
        )
        if kind == "PAN":
            result["dimension_pairs"] = {"Width": "LargApp", "Height": "LongApp"}
            result["remarks_note"] = "The fifth PAN remark may encode a model association or functional option"
    except ValueError as exc:
        result["errors"].append(str(exc))
    return result


def replace_commercial(kind, text, updates, remarks=None):
    if not isinstance(updates, dict) or any(k not in FORM for k in updates):
        raise ValueError("Commercial fields: " + ", ".join(FORM))
    if remarks is not None and (not isinstance(remarks, list) or len(remarks) > MAX_REMARKS):
        raise ValueError(f"Supply at most {MAX_REMARKS} remark strings; [] clears remarks")
    values = {k: _commercial_value(k, v) for k, v in updates.items()}
    if remarks is not None:
        remarks = [_commercial_value("DataSource", v) for v in remarks]
    root, block = _commercial_blocks(text)
    lines = text.splitlines(keepends=True)
    span, previous_remarks = _remarks(lines, block)
    if any(len(block.fields.get(k, [])) > 1 for k in FORM):
        raise ValueError("Ambiguous duplicate commercial fields")
    ending = "\r\n" if lines[block.line - 1].endswith("\r\n") else "\n"
    indent = re.match(r"[ \t]*", lines[block.line - 1])[0] + "  "
    additions = []
    for key, value in values.items():
        if existing := block.fields.get(key, []):
            index, old = existing[0]
            if old != value:
                lines[index] = replace_value(lines[index], value)
        else:
            additions.append(f"{indent}{key}={value}{ending}")
        if kind == "PAN" and key in ("Width", "Height"):
            if float(value) <= 0:
                raise ValueError("PAN Width and Height must be positive")
            target = "LargApp" if key == "Width" else "LongApp"
            if target in root.fields:
                index, old = root.one(target)
                if float(old) != float(value):
                    lines[index] = replace_value(lines[index], value)
    if values.keys() & {"Manufacturer", "Model"} and "Comment" in root.fields:
        index, comment = root.one("Comment")
        parts = comment.split("\t")
        if len(parts) >= 2:
            parts[0] = values.get("Manufacturer", parts[0])
            parts[1] = values.get("Model", parts[1])
            lines[index] = replace_value(lines[index], "\t".join(parts))
    if additions:
        lines[block.end_line - 1:block.end_line - 1] = additions
    if remarks is not None and remarks != previous_remarks:
        replacement = ([f"{indent}Remarks, Count={len(remarks)}{ending}",
                        *(f"{indent}  Str_{i}={v}{ending}" for i, v in enumerate(remarks, 1)),
                        f"{indent}End of Remarks={remarks[-1]}{ending}"] if remarks else [])
        if span:
            lines[span[0]:span[1] + 1] = replacement
        else:
            lines[block.end_line - 1:block.end_line - 1] = replacement
    return "".join(lines)


# ---------------------------------------------------------------------------
# Sourced component synthesis / template derivation
# ---------------------------------------------------------------------------

def build_datasheet_web_queries(
    component_type: str, manufacturer: str, model: str, fields: list[str] | tuple[str, ...],
) -> list[dict[str, Any]]:
    """Build actionable web search queries so MCP clients proactively fetch official datasheets."""
    ctype_label = {"PAN": "solar module", "OND": "inverter", "BTR": "battery"}.get(component_type, "PV component")
    cn_label = {"PAN": "光伏组件", "OND": "逆变器", "BTR": "储能电池"}.get(component_type, "光伏设备")
    mfr = (manufacturer or "").strip()
    mdl = (model or "").strip()
    ident = f"{mfr} {mdl}".strip()
    uniq_fields = list(dict.fromkeys(str(f) for f in fields if str(f).strip()))
    if not ident:
        return []
    focus_terms = " ".join(uniq_fields[:6])
    queries = [
        {
            "query": f'"{ident}" {ctype_label} datasheet PDF {focus_terms}'.strip(),
            "purpose": f"Retrieve official {manufacturer} {model} datasheet to verify missing/defaulted fields",
            "target_fields": uniq_fields,
        },
        {
            "query": f'"{ident}" {cn_label} 规格书 参数表 PDF',
            "purpose": "Chinese manufacturer datasheet fallback for electrical/mechanical specifications",
            "target_fields": uniq_fields,
        },
    ]
    return queries
