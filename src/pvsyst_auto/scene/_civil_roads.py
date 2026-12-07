"""DEM Slope-Constrained Site Access Roads, Turning Pads & Perimeter Fence Civil Engine.

Powered by native Rust ``plan_site_roads_and_fence_rs``. Enforces sub-sampled segment clearance
against site boundary & exclusions, intermediate DEM ridge grade verification, and deterministic
A* tie-breaking `(f, g, idx)`.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core


def plan_site_roads_and_fence(
    *,
    site_polygon: list[list[float]],
    exclusion_zones: list[list[list[float]]] | None = None,
    terrain: Any = None,
    substation_pt: list[float] | tuple[float, float] | None = None,
    pad_points: list[list[float]] | None = None,
    main_road_width_m: float = 5.0,
    branch_road_width_m: float = 4.0,
    max_road_slope_deg: float = 7.0,
    grid_step_m: float = 6.0,
    fence_setback_m: float = 0.5,
    turning_pad_half_m: float = 6.0,
) -> dict[str, Any]:
    """Plan slope-constrained site access roads, turning pads, corridor exclusions, and perimeter fence."""
    sp = [[float(p[0]), float(p[1])] for p in site_polygon]
    if len(sp) < 3:
        raise ValueError("site_polygon must have at least 3 vertices")
    ezs = [[[float(p[0]), float(p[1])] for p in z] for z in (exclusion_zones or ()) if len(z) >= 3]
    sub = [min(p[0] for p in sp), min(p[1] for p in sp)] if substation_pt is None else [float(substation_pt[0]), float(substation_pt[1])]
    pads = [[float(p[0]), float(p[1])] for p in (pad_points or ())]
    if not pads:
        pads = [[sum(p[0] for p in sp) / len(sp), sum(p[1] for p in sp) / len(sp)]]

    t_verts: list[list[float]] = []
    t_tris: list[list[int]] = []
    if terrain is not None:
        if isinstance(terrain, dict) and terrain.get("vertices") and terrain.get("triangles"):
            t_verts = [[float(v[0]), float(v[1]), float(v[2])] for v in terrain["vertices"]]
            t_tris = [[int(t[0]), int(t[1]), int(t[2])] for t in terrain["triangles"]]
        elif hasattr(terrain, "vertices") and hasattr(terrain, "triangles"):
            t_verts = [[float(v[0]), float(v[1]), float(v[2])] for v in terrain.vertices]
            t_tris = [[int(t[0]), int(t[1]), int(t[2])] for t in terrain.triangles]

    rs = require_rust_core()
    segs, corridors, pads_poly, fence, stats = rs.plan_site_roads_and_fence_rs(
        sp, ezs, t_verts, t_tris, sub, pads,
        float(main_road_width_m), float(branch_road_width_m), float(max_road_slope_deg),
        float(grid_step_m), float(fence_setback_m), float(turning_pad_half_m),
    )
    backend = "rust_civil_roads"

    tot_m, main_m, br_m, max_gr, ew_m3, fence_m, all_ok = stats
    fence_posts = max(len(fence), int(math.ceil(fence_m / 3.0)))
    gates = 2 if fence_m >= 800.0 else 1
    corridor_exclusions = [
        [[round(p[0], 3), round(p[1], 3)] for p in poly]
        for poly in (list(corridors) + list(pads_poly))
    ]
    return {
        "enabled": True,
        "backend": backend,
        "road_count": len(segs),
        "total_road_length_m": round(float(tot_m), 2),
        "main_road_length_m": round(float(main_m), 2),
        "branch_road_length_m": round(float(br_m), 2),
        "max_road_grade_pct": round(float(max_gr), 2),
        "all_slope_compliant": bool(all_ok),
        "estimated_road_earthwork_m3": round(float(ew_m3), 2),
        "fence_length_m": round(float(fence_m), 2),
        "fence_post_count": fence_posts,
        "gate_count": gates,
        "roads": [
            {
                "kind": "main" if is_m else "branch",
                "width_m": main_road_width_m if is_m else branch_road_width_m,
                "length_m": round(float(sl), 2),
                "max_grade_pct": round(float(mg), 2),
                "slope_compliant": bool(ok),
                "points": [[round(p[0], 3), round(p[1], 3), round(p[2], 3)] for p in pts],
            }
            for is_m, pts, sl, mg, ok in segs
        ],
        "corridor_polygons": [[[round(p[0], 3), round(p[1], 3)] for p in poly] for poly in corridors],
        "turning_pad_polygons": [[[round(p[0], 3), round(p[1], 3)] for p in poly] for poly in pads_poly],
        "corridor_exclusion_zones": corridor_exclusions,
        "fence_polygon": [[round(p[0], 3), round(p[1], 3)] for p in fence],
    }


def merge_civil_road_exclusions(
    exclusion_zones: list[list[list[float]]] | None,
    civil_plan: dict[str, Any] | None,
) -> list[list[list[float]]]:
    """Merge civil road corridors and turning pads into layout exclusion_zones for realistic PV re-packing."""
    out = [list(z) for z in (exclusion_zones or ())]
    if isinstance(civil_plan, dict):
        out.extend(civil_plan.get("corridor_exclusion_zones") or ())
    return out
