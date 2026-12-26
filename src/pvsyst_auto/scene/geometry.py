"""Coordinate transforms and table footprints shared by authoring, terrain and reports."""
from __future__ import annotations
import math
from typing import Any
from pvsyst_auto.validation import finite_number as _finite

SMALLEST = 5e-7

def coordinate_text(value):
    """Six-decimal text that never collapses a tiny nonzero coordinate to zero."""
    if not math.isfinite(value):
        raise ValueError("Coordinate is not finite")
    if value != 0.0 and abs(value) < SMALLEST:
        raise ValueError("Coordinate is too small to serialize at six decimals")
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text

def rotate_z(point, degrees):
    angle = math.radians(degrees)
    x, y, z = point
    return (x * math.cos(angle) - y * math.sin(angle), x * math.sin(angle) + y * math.cos(angle), z)

def rotate_local_to_world(ox: float, oy: float, du: float, dv: float, azim_deg: float) -> tuple[float, float]:
    rad = math.radians(azim_deg)
    c, s = math.cos(rad), math.sin(rad)
    return ox + du * c + dv * s, oy - du * s + dv * c

def point2(pt: Any, label: str) -> tuple[float, float]:
    if not isinstance(pt, (list, tuple)) or len(pt) < 2:
        raise ValueError(f"{label} must be a [x, y] coordinate pair")
    return _finite(pt[0], f"{label}[0]"), _finite(pt[1], f"{label}[1]")


def point3(pt: Any, label: str) -> tuple[float, float, float]:
    if not isinstance(pt, (list, tuple)) or len(pt) < 3:
        raise ValueError(f"{label} must be a 3D [x, y, z] coordinate")
    return _finite(pt[0], f"{label}[0]"), _finite(pt[1], f"{label}[1]"), _finite(pt[2], f"{label}[2]")

def table_corners(tbl: Any, idx: int = 0) -> list[tuple[float, float, float]]:
    if not isinstance(tbl, dict):
        raise ValueError(f"layout_preview.tables[{idx}] must be an object")
    pfx = f"layout_preview.tables[{idx}]"
    orig_raw = tbl.get("origin_m")
    if orig_raw is not None:
        if not isinstance(orig_raw, (list, tuple)) or len(orig_raw) < 2:
            raise ValueError(f"{pfx}.origin_m must be [x, y] or [x, y, z]")
        ox = _finite(orig_raw[0], f"{pfx}.origin_m[0]")
        oy = _finite(orig_raw[1], f"{pfx}.origin_m[1]")
        oz = _finite(orig_raw[2], f"{pfx}.origin_m[2]") if len(orig_raw) >= 3 else 0.0
    else:
        ox, oy, oz = 0.0, 0.0, 0.0

    poly = tbl.get("footprint") if tbl.get("footprint") is not None else tbl.get("polygon")
    if poly is not None:
        if not isinstance(poly, (list, tuple)) or len(poly) < 3:
            raise ValueError(f"{pfx} footprint/polygon must have at least 3 vertices")
        corners: list[tuple[float, float, float]] = []
        for vi, p in enumerate(poly):
            if isinstance(p, (list, tuple)) and len(p) >= 3:
                corners.append(point3(p, f"{pfx}.polygon[{vi}]"))
            else:
                x, y = point2(p, f"{pfx}.polygon[{vi}]")
                corners.append((x, y, oz))
        return corners

    long_s = _finite(tbl.get("long_shed_m", 4.0) if tbl.get("long_shed_m") is not None else 4.0, f"{pfx}.long_shed_m", positive=True)
    larg_s = _finite(tbl.get("larg_shed_m", 2.0) if tbl.get("larg_shed_m") is not None else 2.0, f"{pfx}.larg_shed_m", positive=True)
    kind = tbl.get("kind") or ("tracker" if "axis_azimuth_deg" in tbl else "fixed")

    if kind == "tracker":
        az = _finite(tbl.get("axis_azimuth_deg", tbl.get("azimuth_deg", 0.0)), f"{pfx}.axis_azimuth_deg")
        axis_tilt = _finite(tbl.get("axis_tilt_deg", 0.0), f"{pfx}.axis_tilt_deg")
        ca, sa = math.cos(math.radians(axis_tilt)), math.sin(math.radians(axis_tilt))
        type_orig_raw = tbl.get("type_origine", 7)
        if type(type_orig_raw) is not int:
            raise ValueError(f"{pfx}.type_origine must be an integer")
        v0, v1 = (-0.5 * larg_s, 0.5 * larg_s) if type_orig_raw == 7 else (0.0, larg_s)
        local = [(-0.5 * long_s, v0), (0.5 * long_s, v0), (0.5 * long_s, v1), (-0.5 * long_s, v1)]
        return [(*rotate_local_to_world(ox, oy, du, dv * ca, az), oz + dv * sa) for du, dv in local]

    tilt = _finite(tbl.get("tilt_deg", 20.0), f"{pfx}.tilt_deg")
    az = _finite(tbl.get("azimuth_deg", 0.0), f"{pfx}.azimuth_deg")
    slope = _finite(tbl.get("base_slope_deg", 0.0), f"{pfx}.base_slope_deg")
    cs, ss = math.cos(math.radians(slope)), math.sin(math.radians(slope))
    proj_v = larg_s * math.cos(math.radians(tilt))
    rise_z = larg_s * math.sin(math.radians(tilt))

    def _place(du0: float, dv0: float, dz0: float) -> tuple[float, float, float]:
        du1 = du0 * cs - dz0 * ss
        dz1 = du0 * ss + dz0 * cs
        wx, wy = rotate_local_to_world(ox, oy, du1, dv0, az)
        return wx, wy, oz + dz1

    if kind == "dome":
        top_sp = _finite(tbl.get("top_spacing_m", 0.2), f"{pfx}.top_spacing_m", minimum=0.0)
        is_back = tbl.get("dome_face") == "back"
        v_lo = -(proj_v + top_sp) if is_back else 0.0
        v_hi = -(2.0 * proj_v + top_sp) if is_back else -proj_v
        dz_lo, dz_hi = (rise_z, 0.0) if is_back else (0.0, rise_z)
        local = [(-0.5 * long_s, v_lo, dz_lo), (0.5 * long_s, v_lo, dz_lo), (0.5 * long_s, v_hi, dz_hi), (-0.5 * long_s, v_hi, dz_hi)]
        return [_place(du, dv, dz) for du, dv, dz in local]

    type_orig = tbl.get("type_origine", 2)
    if type(type_orig) is not int:
        raise ValueError(f"{pfx}.type_origine must be an integer")
    u0, u1 = (-long_s, 0.0) if type_orig == 1 else (-0.5 * long_s, 0.5 * long_s)
    v0, v1 = (0.5 * proj_v, -0.5 * proj_v) if type_orig == 7 else (0.0, -proj_v)
    dz0, dz1 = (-0.5 * rise_z, 0.5 * rise_z) if type_orig == 7 else (0.0, rise_z)
    local = [(u0, v0, dz0), (u1, v0, dz0), (u1, v1, dz1), (u0, v1, dz1)]
    return [_place(du, dv, dz) for du, dv, dz in local]


def subtract(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(left: tuple[float, float, float], right: tuple[float, float, float]) -> float:
    return left[0] * right[0] + left[1] * right[1] + left[2] * right[2]


def cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )
