"""Rust-accelerated roof/dome/ground packing, multi-azimuth optimization, and DXF/SHD streaming (v0.27.0).

Every function maintains exact 1:1 parity with pure-Python fallbacks under `PVSYST_DISABLE_RUST=1`.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core


def _wrap_180(deg: float) -> float:
    d = ((deg + 180.0) % 360.0) - 180.0
    if abs(d + 180.0) < 1e-9:
        return 180.0
    return 0.0 if abs(d) < 1e-9 else d


def _fold_dome_anchor(deg: float) -> float:
    d = _wrap_180(deg)
    if d > 90.0:
        d -= 180.0
    elif d <= -90.0:
        d += 180.0
    return 0.0 if abs(d) < 1e-9 else d


def pack_roof_grid_fast(
    poly_2d: list[tuple[float, float]],
    *,
    cutouts: list[list[tuple[float, float]]],
    setback_m: float,
    cell_w: float,
    cell_along: float,
    column_spacing_m: float,
    row_pitch_m: float,
    merge_rows: bool,
    max_table_columns: int | None,
    max_tables: int,
    u_offset: float = 0.0,
    v_offset: float = 0.0,
) -> tuple[list[dict[str, Any]], str] | None:
    """Delegate roof grid packing to Rust `pack_roof_grid_rs` when enabled; return None to fall back to Python."""
    rs = get_rust_core()
    if rs is None or not hasattr(rs, "pack_roof_grid_rs"):
        return None
    raw = rs.pack_roof_grid_rs(
        poly_2d, cutouts, float(setback_m), float(cell_w), float(cell_along),
        float(column_spacing_m), float(row_pitch_m), bool(merge_rows),
        max_table_columns, int(max_tables), float(u_offset), float(v_offset),
    )
    out = [
        {"u0": float(u0), "v0": float(v0), "rows": int(rows), "cols": int(cols), "modules": int(mods)}
        for u0, v0, rows, cols, mods in raw
    ]
    return out, "rust_roof_pack"


def optimize_roof_packing(
    poly_world: list[tuple[float, float]],
    *,
    cutouts_world: list[list[tuple[float, float]]],
    roof_azim: float,
    setback_m: float,
    cell_w: float,
    cell_along: float,
    column_spacing_m: float,
    row_pitch_m: float,
    merge_rows: bool,
    max_table_columns: int | None,
    max_tables: int,
    pack_fn_py: Any,
    candidate_azimuths: list[float] | None = None,
    azimuth_offset_deg: float = 0.0,
    offset_steps: int = 3,
    symmetric_180: bool = False,
) -> dict[str, Any]:
    """Search candidate azimuths x (u, v) grid offsets to maximize placed module count (Rust Rayon or Python)."""
    steps = max(1, min(6, int(offset_steps)))
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "optimize_roof_packing_rs"):
        best_az, best_du, best_dv, best_mods, raw_blocks, evaluated = rs.optimize_roof_packing_rs(
            poly_world, cutouts_world, float(roof_azim), float(setback_m), float(cell_w), float(cell_along),
            float(column_spacing_m), float(row_pitch_m), bool(merge_rows), max_table_columns, int(max_tables),
            list(candidate_azimuths) if candidate_azimuths is not None else None,
            float(azimuth_offset_deg), steps, bool(symmetric_180),
        )
        blocks = [
            {"u0": float(u0), "v0": float(v0), "rows": int(r), "cols": int(c), "modules": int(m)}
            for u0, v0, r, c, m in raw_blocks
        ]
        return {
            "best_azimuth_deg": round(float(best_az), 4),
            "best_u_offset_m": round(float(best_du), 6),
            "best_v_offset_m": round(float(best_dv), 6),
            "best_total_modules": int(best_mods),
            "blocks": blocks,
            "evaluated_candidates": int(evaluated),
            "backend": "rust_roof_pack",
        }

    # Exact 1:1 pure-Python fallback
    from pvsyst_auto.scene.roof_geometry import ensure_ccw, rotate_xy

    norm_az = _fold_dome_anchor if symmetric_180 else _wrap_180
    az_list: list[float] = []

    def _push(v: float) -> None:
        nv = round(norm_az(v), 4)
        if abs(nv) < 1e-9:
            nv = 0.0
        if math.isfinite(nv) and not any(abs(ex - nv) < 0.25 for ex in az_list):
            az_list.append(nv)

    if candidate_azimuths is not None:
        for a in candidate_azimuths[:72]:
            _push(float(a))
    if not az_list:
        base_az = 0.0 if symmetric_180 else float(roof_azim)
        _push(base_az)
        n_p = len(poly_world)
        for i in range(n_p):
            x0, y0 = poly_world[i]
            x1, y1 = poly_world[(i + 1) % n_p]
            if math.hypot(x1 - x0, y1 - y0) >= cell_w:
                edge_deg = math.degrees(math.atan2(y1 - y0, x1 - x0))
                for rot_need in (-edge_deg, -edge_deg + 90.0, -edge_deg - 90.0, -edge_deg + 180.0):
                    _push(roof_azim + rot_need - azimuth_offset_deg)
        for delta in (-15.0, -10.0, -5.0, 5.0, 10.0, 15.0):
            _push(base_az + delta)
        az_list = az_list[:36]

    cx = sum(p[0] for p in poly_world) / len(poly_world)
    cy = sum(p[1] for p in poly_world) / len(poly_world)
    col_step = cell_w + column_spacing_m
    base_ref = 0.0 if symmetric_180 else float(roof_azim)

    best_key: tuple[int, int, float, float, int, int] | None = None
    best_payload: dict[str, Any] = {
        "best_azimuth_deg": base_ref, "best_u_offset_m": 0.0, "best_v_offset_m": 0.0,
        "best_total_modules": 0, "blocks": [], "evaluated_candidates": 0, "backend": "python_roof_pack",
    }
    evaluated = 0
    for az in az_list:
        eff_az = _wrap_180(az + azimuth_offset_deg)
        rot_delta = eff_az - roof_azim

        def _rot(pt: tuple[float, float]) -> tuple[float, float]:
            if abs(rot_delta) <= 1e-6:
                return pt
            rx, ry = rotate_xy(pt[0] - cx, pt[1] - cy, rot_delta)
            return (cx + rx, cy + ry)

        poly_rot = ensure_ccw([_rot(p) for p in poly_world])
        cuts_rot = [[_rot(p) for p in c] for c in cutouts_world]
        for iu in range(steps):
            du = (iu / steps) * col_step
            for iv in range(steps):
                dv = (iv / steps) * row_pitch_m
                evaluated += 1
                blocks = pack_fn_py(
                    poly_rot, cutouts=cuts_rot, setback_m=setback_m, cell_w=cell_w, cell_along=cell_along,
                    column_spacing_m=column_spacing_m, row_pitch_m=row_pitch_m, merge_rows=merge_rows,
                    max_table_columns=max_table_columns, max_tables=max_tables, u_offset=du, v_offset=dv,
                )
                mods = sum(b["modules"] for b in blocks)
                key = (mods, -len(blocks), -abs(az - base_ref), -az, -iu, -iv)
                if best_key is None or key > best_key:
                    best_key = key
                    best_payload = {
                        "best_azimuth_deg": round(float(az), 4),
                        "best_u_offset_m": round(float(du), 6),
                        "best_v_offset_m": round(float(dv), 6),
                        "best_total_modules": int(mods),
                        "blocks": blocks,
                        "evaluated_candidates": evaluated,
                        "backend": "python_roof_pack",
                    }
    best_payload["evaluated_candidates"] = evaluated
    return best_payload


def usable_rects_for_parcel_fast(
    pts: list[tuple[float, float]],
    *,
    setback_m: float,
    excl_pts: list[list[tuple[float, float]]],
    is_rect: bool,
) -> list[tuple[float, float, float, float]] | None:
    """Delegate parcel usable-rectangle extraction to Rust when enabled."""
    rs = get_rust_core()
    if rs is None or not hasattr(rs, "usable_rects_for_parcel_rs"):
        return None
    return [tuple(r) for r in rs.usable_rects_for_parcel_rs(pts, float(setback_m), excl_pts, bool(is_rect))]


def serialize_dxf_entities_fast(
    entities: list[tuple[int, str, list[tuple[float, float, float]], float, int, str]],
    start_handle: int,
) -> tuple[str, int, float, float, float, float, float, float] | None:
    """Delegate AC1015 ASCII DXF entity serialization to Rust when enabled."""
    rs = get_rust_core()
    if rs is None or not hasattr(rs, "serialize_dxf_entities_rs"):
        return None
    return rs.serialize_dxf_entities_rs(entities, int(start_handle))


def serialize_shd_tables_fast(
    table_tuples: list[tuple[Any, ...]],
    *,
    module_name: str,
    module_width_m: float,
    module_length_m: float,
    spacing_x_m: float,
    spacing_y_m: float,
    start_obj_idx: int,
    version: str,
) -> list[str] | None:
    """Delegate PVsyst `pvShdArrayTable` block serialization to Rust when enabled."""
    rs = get_rust_core()
    if rs is None or not hasattr(rs, "serialize_shd_tables_rs"):
        return None
    text = rs.serialize_shd_tables_rs(
        table_tuples, str(module_name), float(module_width_m), float(module_length_m),
        float(spacing_x_m), float(spacing_y_m), int(start_obj_idx), str(version),
    )
    return text.rstrip("\n").split("\n") if text else []
