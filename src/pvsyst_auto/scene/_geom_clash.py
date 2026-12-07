"""Rust-accelerated 2D Polygon Offset, Exact Boolean Clipping (Intersection / Difference / Union),
and Spatial-Grid Full-Site General-Arrangement (GA) Clash & Setback Audit.

Powered by `rayon`-parallel Rust ``offset_polygon_2d_rs``, ``clip_polygon_2d_rs``, and
``audit_site_layout_clashes_rs``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core

_CLASH_LABELS: tuple[str, ...] = (
    "table_table_gap",
    "site_boundary_setback",
    "exclusion_zone",
    "road_corridor",
    "equipment_pad",
    "cable_trench",
)


def offset_polygon_2d(polygon: list[Any], delta_m: float, *, miter_limit: float = 4.0) -> list[list[float]]:
    """Offset a 2D simple polygon outward (`delta_m > 0`) or inward (`delta_m < 0`) via Rust."""
    if len(polygon) < 3:
        raise ValueError("polygon must have at least 3 vertices")
    if isinstance(delta_m, bool) or not math.isfinite(float(delta_m)):
        raise ValueError("delta_m must be finite")
    if isinstance(miter_limit, bool) or not math.isfinite(float(miter_limit)) or float(miter_limit) < 1.0:
        raise ValueError("miter_limit must be finite and >= 1.0")
    rs = require_rust_core()
    return [[float(p[0]), float(p[1])] for p in rs.offset_polygon_2d_rs(polygon, float(delta_m), float(miter_limit))]


def clip_polygon_2d(subject: list[Any], clip: list[Any], *, mode: str = "difference") -> dict[str, Any]:
    """Exact 2D polygon Boolean clipping ('intersection', 'difference', or 'union') via Rust."""
    if mode not in ("intersection", "difference", "union"):
        raise ValueError("mode must be 'intersection', 'difference', or 'union'")
    rs = require_rust_core()
    polys, area = rs.clip_polygon_2d_rs(subject, clip, mode)
    return {
        "backend": "rust_geom_clip",
        "mode": mode,
        "polygons": [[[float(p[0]), float(p[1])] for p in lp] for lp in polys],
        "area_m2": round(float(area), 4),
    }


def audit_site_layout_clashes(
    *,
    table_quads: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], int]],
    site_polygon: list[Any] | None = None,
    boundary_setback_m: float = 0.0,
    exclusion_polygons: list[list[Any]] | None = None,
    exclusion_clearance_m: float = 0.0,
    road_segments: list[tuple[tuple[float, float], tuple[float, float], float]] | None = None,
    road_clearance_m: float = 0.5,
    pad_boxes: list[tuple[tuple[float, float], float, float]] | None = None,
    pad_clearance_m: float = 1.0,
    trench_segments: list[tuple[tuple[float, float], tuple[float, float], float]] | None = None,
    min_table_gap_m: float = 0.2,
    max_records: int = 500,
) -> dict[str, Any]:
    """Full-site General-Arrangement (GA) clash & clearance audit across 6 EPC geometric rules."""
    for name, val in (
        ("boundary_setback_m", boundary_setback_m), ("exclusion_clearance_m", exclusion_clearance_m),
        ("road_clearance_m", road_clearance_m), ("pad_clearance_m", pad_clearance_m), ("min_table_gap_m", min_table_gap_m),
    ):
        if isinstance(val, bool) or not math.isfinite(float(val)) or float(val) < 0.0:
            raise ValueError(f"{name} must be finite and >= 0")

    excls = list(exclusion_polygons or [])
    roads = list(road_segments or [])
    pads = list(pad_boxes or [])
    trenches = list(trench_segments or [])

    rs = require_rust_core()
    counts, clash_ids, records = rs.audit_site_layout_clashes_rs(
        table_quads, site_polygon, float(boundary_setback_m), excls, float(exclusion_clearance_m),
        roads, float(road_clearance_m), pads, float(pad_clearance_m), trenches, float(min_table_gap_m), int(max_records),
    )
    backend = "rust_ga_clash_audit"

    tot = sum(counts)
    quad_centers = {
        int(q[4]): (
            round(0.25 * sum(float(p[0]) for p in q[:4]), 3),
            round(0.25 * sum(float(p[1]) for p in q[:4]), 3),
        )
        for q in table_quads
    }
    return {
        "backend": backend,
        "table_count": len(table_quads),
        "compliance_pass": tot == 0,
        "total_clashes": int(tot),
        "clashing_table_count": len(clash_ids),
        "clean_table_count": len(table_quads) - len(clash_ids),
        "clashing_table_ids": [int(x) for x in clash_ids],
        "counts_by_category": {lbl: int(counts[i]) for i, lbl in enumerate(_CLASH_LABELS)},
        "clashes": [
            {
                "table_id": int(r[0]),
                "x": quad_centers[int(r[0])][0] if int(r[0]) in quad_centers else None,
                "y": quad_centers[int(r[0])][1] if int(r[0]) in quad_centers else None,
                "category": _CLASH_LABELS[int(r[1])],
                "target_id": int(r[2]),
                "measured_dist_m": round(float(r[3]), 4),
                "required_clearance_m": round(float(r[4]), 4),
            }
            for r in records
        ],
    }
