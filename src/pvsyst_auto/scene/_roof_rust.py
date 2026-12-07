"""Rust-accelerated roof/dome/ground packing, multi-azimuth optimization, and DXF/SHD streaming."""
from __future__ import annotations

from typing import Any

from pvsyst_auto._accel import require_rust_core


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
) -> tuple[list[dict[str, Any]], str]:
    """Delegate roof grid packing to the native Rust `pack_roof_grid_rs` engine."""
    rs = require_rust_core()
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
    pack_fn_py: Any = None,
    candidate_azimuths: list[float] | None = None,
    azimuth_offset_deg: float = 0.0,
    offset_steps: int = 3,
    symmetric_180: bool = False,
) -> dict[str, Any]:
    """Search candidate azimuths x (u, v) grid offsets to maximize placed module count via Rust Rayon."""
    del pack_fn_py
    steps = max(1, min(6, int(offset_steps)))
    rs = require_rust_core()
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


def usable_rects_for_parcel_fast(
    pts: list[tuple[float, float]],
    *,
    setback_m: float,
    excl_pts: list[list[tuple[float, float]]],
    is_rect: bool,
) -> list[tuple[float, float, float, float]]:
    """Delegate parcel usable-rectangle extraction to native Rust."""
    rs = require_rust_core()
    return [tuple(r) for r in rs.usable_rects_for_parcel_rs(pts, float(setback_m), excl_pts, bool(is_rect))]


def serialize_dxf_entities_fast(
    entities: list[tuple[int, str, list[tuple[float, float, float]], float, int, str]],
    start_handle: int,
) -> tuple[str, int, float, float, float, float, float, float]:
    """Delegate AC1015 ASCII DXF entity serialization to native Rust."""
    rs = require_rust_core()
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
) -> list[str]:
    """Delegate PVsyst `pvShdArrayTable` block serialization to native Rust."""
    rs = require_rust_core()
    text = rs.serialize_shd_tables_rs(
        table_tuples, str(module_name), float(module_width_m), float(module_length_m),
        float(spacing_x_m), float(spacing_y_m), int(start_obj_idx), str(version),
    )
    return text.rstrip("\n").split("\n") if text else []
