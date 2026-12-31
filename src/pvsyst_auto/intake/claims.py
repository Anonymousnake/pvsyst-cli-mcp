"""Normalize explicit measurements and planar geometry in canonical engineering units."""

from dataclasses import replace
from datetime import date
from decimal import Context, Decimal, localcontext
import json
import math
import re

from .. import domain
from ..domain import require
from ..domain.values import finite_number


_SCALES = {
    "W": {"kW": "1000", "MW": "1000000"},
    "kW": {"W": "0.001", "MW": "1000"},
    "m": {"mm": "0.001", "cm": "0.01"},
    "A": {"mA": "0.001", "kA": "1000"},
    "V": {"mV": "0.001", "kV": "1000"},
    "fraction": {"%": "0.01"},
}
_GRID = ("approved_capacity", "export_limit", "controller_limit")
_NUMBER = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_AMOUNT = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


def _decimal(value, *, amount=False):
    if type(value) is str:
        pattern = _AMOUNT if amount else _NUMBER
        require(len(value) <= 64 and pattern.fullmatch(value), "invalid decimal")
    else:
        finite_number(value)
    number = Decimal(str(value))
    require(not amount or number >= 0, "negative amount")
    return number


def _finite(value):
    number = finite_number(float(value))
    require(number or not value, "underflow")
    require(Decimal(str(number)) == value, "lossy decimal")
    return number


_GEOMETRY_FLOATS = ("tilt_deg", "azimuth_deg", "width_m", "depth_m", "elevation_m", "pitch_m",
                    "module_width_m", "module_length_m", "wiring_loss", "mismatch")
_GEOMETRY_INTS = ("columns", "rows")
_GEOMETRY_KEYS = frozenset(("family", *_GEOMETRY_FLOATS, *_GEOMETRY_INTS))


def _canonical_geometry(raw):
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ValueError("invalid geometry JSON: provide an object with family, tilt_deg, azimuth_deg, width_m, "
                         "depth_m, elevation_m, pitch_m, module_width_m, module_length_m, columns, rows, "
                         "wiring_loss, mismatch") from error
    require(type(data) is dict, "invalid geometry JSON: expected object")
    if "type" in data:
        require(data["type"] == "Field", "invalid geometry record tag")
    keys = set(data) - {"type"}
    require(keys == _GEOMETRY_KEYS,
            f"invalid geometry fields: missing={sorted(_GEOMETRY_KEYS - keys)}, extra={sorted(keys - _GEOMETRY_KEYS)}")
    family = data["family"]
    require(family in ("fixed_ground", "ci_roof"), "invalid geometry family")
    out = {"type": "Field", "family": family}
    for key in _GEOMETRY_INTS:
        require(type(data[key]) is int and data[key] > 0, f"invalid geometry {key}")
        out[key] = data[key]
    for key in _GEOMETRY_FLOATS:
        out[key] = finite_number(data[key])
    require(0 <= out["tilt_deg"] < 90 and -180 < out["azimuth_deg"] <= 180, "invalid geometry orientation")
    require(out["elevation_m"] >= 0 and out["pitch_m"] >= 0, "invalid geometry elevation or pitch")
    require(0 <= out["wiring_loss"] <= 1 and 0 <= out["mismatch"] <= 1, "invalid geometry loss fraction")
    require(min(out["width_m"], out["depth_m"], out["module_width_m"], out["module_length_m"]) > 0,
            "invalid geometry extent")
    return json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical_origin(raw):
    try:
        point = json.loads(raw)
    except ValueError as error:
        raise ValueError("invalid plane_origin JSON: expected [x, y] in metres") from error
    require(type(point) is list and len(point) == 2, "invalid plane_origin JSON: expected [x, y] in metres")
    return json.dumps([finite_number(point[0]), finite_number(point[1])], separators=(",", ":"), allow_nan=False)


def _canonical_footprint(raw):
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ValueError("invalid roof_footprint JSON: expected object with unit('m'), boundary, cutouts") from error
    allowed = {"unit", "boundary", "cutouts", "setback_m", "cutout_clearance_m"}
    require(type(data) is dict and "boundary" in data and set(data) <= allowed,
            "invalid roof_footprint payload: expected unit, boundary, cutouts, setback_m, cutout_clearance_m")
    require(data.get("unit", "m") == "m", "roof_footprint requires unit='m'")
    def _poly(pts):
        require(type(pts) is list and len(pts) >= 3, "invalid roof polygon")
        return [[finite_number(p[0]), finite_number(p[1])] for p in pts
                if type(p) is list and len(p) == 2]
    boundary = _poly(data["boundary"])
    require(len(boundary) == len(data["boundary"]), "invalid roof boundary points")
    cutouts_raw = data.get("cutouts", [])
    require(type(cutouts_raw) is list, "invalid roof cutouts")
    cutouts = []
    for hole in cutouts_raw:
        pts = _poly(hole)
        require(len(pts) == len(hole), "invalid roof cutout points")
        cutouts.append(pts)
    setback = finite_number(data.get("setback_m", 0.0))
    clearance = finite_number(data.get("cutout_clearance_m", 0.0))
    require(setback >= 0 and clearance >= 0, "negative roof setback or clearance")
    out = {"unit": "m", "boundary": boundary, "cutouts": cutouts,
           "setback_m": setback, "cutout_clearance_m": clearance}
    return json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def scalar(field, value, unit=None):
    require(type(field) is str and field in domain.FIELD_SPECS, "unknown field")
    spec = domain.FIELD_SPECS[field]
    supplied = spec.unit if unit is None else unit
    require(type(supplied) is str, "invalid unit")
    factor = "1" if supplied == spec.unit else _SCALES.get(spec.unit, {}).get(supplied)
    require(factor is not None, f"incompatible_units for {field}, expected {spec.unit}")
    if spec.value_type == "text":
        require(type(value) is str, "expected text datum")
        if spec.unit == "date":
            require(date.fromisoformat(value).isoformat() == value, "invalid ISO date")
        if field == "calendar":
            require(value in ("standard", "gregorian", "no_leap"), "invalid calendar")
        if field == "geometry":
            return _canonical_geometry(value)
        if field == "plane_origin":
            return _canonical_origin(value)
        if field == "roof_footprint":
            return _canonical_footprint(value)
        return value
    with localcontext(Context(prec=96)):
        normalized = _decimal(value, amount=field in _GRID) * Decimal(factor)
    if spec.value_type == "count":
        require(normalized == normalized.to_integral_value(), "fractional count")
        if field == "cadence_seconds":
            require(normalized in (300, 600, 900, 1800, 3600), "invalid cadence")
        return int(normalized)
    return _finite(normalized)


def _single_outline(planes, rings):
    if len(rings) != 1 or len(planes) > 1:
        return planes
    plane = planes[0] if planes else domain.GeometrySpec()
    if plane.boundary or any(value is not None for value in (plane.width_m, plane.depth_m, plane.source_file)):
        return planes
    return (replace(plane, source_file=rings[0][0]),)


def geometry_from_drawings(planes, decoded):
    """Use a unique closed ring. Never guess which of several outlines is the roof."""
    rings = [(item.document.name, ring) for item in decoded if item.drawing for ring in item.drawing.rings]
    planes = _single_outline(planes, rings)
    result = []
    for plane in planes:
        if plane.source_file is None and plane.layer is None:
            result.append(plane)
            continue
        matches = [(name, ring) for name, ring in rings if plane.source_file in (None, name)
                   and plane.layer in (None, ring.layer)]
        require(len(matches) == 1, f"missing or ambiguous DXF boundary for {plane.plane_id}")
        name, ring = matches[0]
        require(not plane.boundary or plane.boundary == ring.vertices_m, "conflicting DXF boundary")
        result.append(replace(plane, boundary=ring.vertices_m, source_file=name, layer=ring.layer))
    return tuple(result)


def _projected_depth(plane, mount, panels):
    dimension = "LongApp" if mount.orientation == "portrait" else "LargApp"
    lengths = [float(f.raw) for panel in panels for f in panel.fields
               if f.key.casefold() == dimension.casefold() and len(f.path) <= 1]
    require(lengths, f"missing PAN {dimension} for {plane.plane_id}")
    rows = plane.module_rows or 1
    return (max(lengths) * rows + (rows - 1) * mount.spacing_y_m) * math.cos(math.radians(plane.tilt_deg))


def roof_mounts(design, components):
    """Infer raised rows only once the selected PAN dimensions are known."""
    features = design.features
    if design.family != "ci_roof":
        return design
    panels = {c.model: c for c in components if c.kind == "PAN"}
    defaults = {p.parameter for p in design.provenance if p.source == "default_mounting"}
    mounts, derived = [], {}
    planes = {p.plane_id: p for p in design.geometry}
    for mount in features.mounts:
        plane = planes[mount.plane_id]
        key = f"geometry.{plane.plane_id}.mounting"
        if key in defaults and plane.pitch_m and mount.mounting == "flush":
            models = {a.module.source_id for a in features.subarrays if a.plane_id == plane.plane_id}
            depth = _projected_depth(plane, mount, (panels[m] for m in models or panels))
            if plane.pitch_m > depth + 1e-9:
                mount = replace(mount, mounting="raised")
            derived[key] = mount.mounting
        mounts.append(mount)
    origins = tuple(replace(p, value=derived[p.parameter], source="pitch_and_projected_table_depth")
                    if p.parameter in derived else p for p in design.provenance)
    return replace(design, features=replace(features, mounts=tuple(mounts)), provenance=origins)
