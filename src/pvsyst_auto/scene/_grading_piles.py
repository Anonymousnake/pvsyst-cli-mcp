"""3D per-row terrain grading (Zero-Grading vs Balanced Cut-and-Fill) & pile length BOM.

Powered by native Rust ``optimize_terrain_grading_and_piles_rs``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core


def _row_endpoints_from_table(tbl: dict[str, Any]) -> tuple[float, float, float, float, float]:
    """Extract row axis endpoints (x0, y0, x1, y1) and grading band width from a PV table dict."""
    is_tracker = tbl.get("kind") == "tracker" or any(k in tbl for k in ("axis_azimuth_deg", "axis_tilt_deg", "axis_length_m", "tracker_width_m"))
    if isinstance(tbl.get("origin_m"), (list, tuple)) and len(tbl["origin_m"]) >= 2:
        ox, oy = float(tbl["origin_m"][0]), float(tbl["origin_m"][1])
        if is_tracker:
            # Native tracker: larg_shed_m is axis length along (sin(az), cos(az)), long_shed_m is chord width
            axis_len = float(tbl.get("larg_shed_m") or tbl.get("axis_length_m") or tbl.get("length_m") or 20.0)
            chord_w = float(tbl.get("long_shed_m") or tbl.get("tracker_width_m") or tbl.get("width_m") or 2.5)
            az_r = math.radians(float(tbl.get("axis_azimuth_deg", tbl.get("azimuth_deg", 0.0))))
            dx, dy = math.sin(az_r), math.cos(az_r)
            return (ox - 0.5 * axis_len * dx, oy - 0.5 * axis_len * dy, ox + 0.5 * axis_len * dx, oy + 0.5 * axis_len * dy, max(1.5, chord_w))
        long_s = float(tbl.get("long_shed_m") or tbl.get("length_m") or tbl.get("width_m") or 20.0)
        larg_s = float(tbl.get("larg_shed_m") or tbl.get("depth_m") or 2.5)
        az_r = math.radians(float(tbl.get("azimuth_deg", 0.0)))
        dx, dy = math.cos(az_r), -math.sin(az_r)
        return (ox - 0.5 * long_s * dx, oy - 0.5 * long_s * dy, ox + 0.5 * long_s * dx, oy + 0.5 * long_s * dy, max(1.5, larg_s))
    cx = float(tbl.get("x", tbl.get("x_m", 0.0)))
    cy = float(tbl.get("y", tbl.get("y_m", 0.0)))
    if is_tracker:
        axis_len = float(tbl.get("axis_length_m") or tbl.get("larg_shed_m") or tbl.get("length_m") or 20.0)
        chord_w = float(tbl.get("tracker_width_m") or tbl.get("long_shed_m") or tbl.get("width_m") or 2.5)
        az_r = math.radians(float(tbl.get("axis_azimuth_deg", tbl.get("azimuth_deg", 0.0))))
        dx, dy = math.sin(az_r), math.cos(az_r)
        return (cx - 0.5 * axis_len * dx, cy - 0.5 * axis_len * dy, cx + 0.5 * axis_len * dx, cy + 0.5 * axis_len * dy, max(1.5, chord_w))
    w = float(tbl.get("width_m", tbl.get("length_m", 12.0)))
    d = float(tbl.get("depth_m", 3.0))
    az_r = math.radians(float(tbl.get("azimuth_deg", 0.0)))
    dx, dy = math.cos(az_r), -math.sin(az_r)
    return (cx - 0.5 * w * dx, cy - 0.5 * w * dy, cx + 0.5 * w * dx, cy + 0.5 * w * dy, max(1.5, d))


def optimize_terrain_grading_and_piles(
    *,
    tables: list[dict[str, Any]],
    terrain: Any,
    pile_spacing_m: float = 6.0,
    min_reveal_m: float = 0.8,
    max_reveal_m: float = 2.2,
    embedment_m: float = 1.8,
    max_slope_deg: float = 12.0,
    pile_steel_kg_per_m: float = 18.5,
    earthwork_unit_cost_usd_m3: float = 8.5,
    steel_unit_cost_usd_ton: float = 1350.0,
) -> dict[str, Any]:
    """Compare Zero-Grading (pile-only) vs Balanced Cut-and-Fill BOS earthwork & pile steel BOM."""
    for nm, v in (
        ("pile_spacing_m", pile_spacing_m), ("min_reveal_m", min_reveal_m),
        ("max_reveal_m", max_reveal_m), ("embedment_m", embedment_m),
        ("max_slope_deg", max_slope_deg), ("pile_steel_kg_per_m", pile_steel_kg_per_m),
        ("earthwork_unit_cost_usd_m3", earthwork_unit_cost_usd_m3),
        ("steel_unit_cost_usd_ton", steel_unit_cost_usd_ton),
    ):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{nm} must be a finite number")
    if (
        float(pile_spacing_m) <= 0.5
        or float(min_reveal_m) < 0.0
        or float(max_reveal_m) <= float(min_reveal_m)
        or float(embedment_m) <= 0.0
        or not (0.0 <= float(max_slope_deg) <= 45.0)
        or float(pile_steel_kg_per_m) <= 0.0
        or float(earthwork_unit_cost_usd_m3) < 0.0
        or float(steel_unit_cost_usd_ton) < 0.0
    ):
        raise ValueError("Invalid pile/grading parameters")
    if not tables:
        return {"enabled": False, "backend": "none", "row_count": 0, "total_piles": 0}
    if isinstance(terrain, dict):
        verts = [(float(p[0]), float(p[1]), float(p[2])) for p in (terrain.get("vertices") or terrain.get("points") or ()) if len(p) >= 3]
        tris = [(int(t[0]), int(t[1]), int(t[2])) for t in (terrain.get("triangles") or ()) if len(t) >= 3]
    elif hasattr(terrain, "vertices"):
        verts = [(float(p[0]), float(p[1]), float(p[2])) for p in terrain.vertices]
        tris = [(int(t[0]), int(t[1]), int(t[2])) for t in getattr(terrain, "triangles", ())]
    else:
        verts = [(float(p[0]), float(p[1]), float(p[2])) for p in terrain if len(p) >= 3]
        tris = []
    if not verts:
        return {"enabled": False, "backend": "none", "row_count": 0, "total_piles": 0}

    rows = [_row_endpoints_from_table(t) for t in tables]
    rs = require_rust_core()
    raw = rs.optimize_terrain_grading_and_piles_rs(
        rows, verts, tris, float(pile_spacing_m), float(min_reveal_m), float(max_reveal_m),
        float(embedment_m), float(max_slope_deg), float(pile_steel_kg_per_m),
    )
    backend = "rust_grading_piles"

    tot_piles = sum(int(ic[0]) for ic, _ in raw)
    zg_over = sum(int(ic[1]) for ic, _ in raw)
    hist = {
        "<=1.5m": sum(int(ic[2]) for ic, _ in raw),
        "1.5-2.2m": sum(int(ic[3]) for ic, _ in raw),
        "2.2-3.0m": sum(int(ic[4]) for ic, _ in raw),
        ">3.0m": sum(int(ic[5]) for ic, _ in raw),
    }
    zg_max_rev = max(float(fv[0]) for _, fv in raw)
    zg_steel_ton = sum(float(fv[1]) for _, fv in raw) / 1000.0
    tot_cut = sum(float(fv[2]) for _, fv in raw)
    tot_fill = sum(float(fv[3]) for _, fv in raw)
    gr_max_rev = max(float(fv[4]) for _, fv in raw)
    gr_steel_ton = sum(float(fv[5]) for _, fv in raw) / 1000.0

    zg_bos_usd = zg_steel_ton * steel_unit_cost_usd_ton
    gr_bos_usd = gr_steel_ton * steel_unit_cost_usd_ton + (tot_cut + tot_fill) * earthwork_unit_cost_usd_m3
    zg_feasible = (zg_over == 0) and (zg_max_rev <= max_reveal_m + 1e-6)
    gr_feasible = gr_max_rev <= max_reveal_m + 1e-6
    if zg_feasible and gr_feasible:
        rec_strat = "zero_grading" if zg_bos_usd <= gr_bos_usd else "balanced_cut_fill"
    elif zg_feasible:
        rec_strat = "zero_grading"
    elif gr_feasible:
        rec_strat = "balanced_cut_fill"
    else:
        rec_strat = "infeasible"

    return {
        "enabled": True,
        "backend": backend,
        "earthwork_model": "cross_band_3pt_min_earthwork",
        "row_count": len(rows),
        "total_piles": tot_piles,
        "zero_grading": {
            "feasible": zg_feasible,
            "max_reveal_m": round(zg_max_rev, 3),
            "overlimit_piles": zg_over,
            "steel_ton": round(zg_steel_ton, 3),
            "estimated_bos_usd": round(zg_bos_usd, 2),
        },
        "balanced_cut_fill": {
            "feasible": gr_feasible,
            "cut_m3": round(tot_cut, 2),
            "fill_m3": round(tot_fill, 2),
            "total_earthwork_m3": round(tot_cut + tot_fill, 2),
            "net_earthwork_m3": round(tot_cut - tot_fill, 2),
            "spoil_m3": round(max(0.0, tot_cut - tot_fill), 2),
            "borrow_m3": round(max(0.0, tot_fill - tot_cut), 2),
            "max_reveal_m": round(gr_max_rev, 3),
            "steel_ton": round(gr_steel_ton, 3),
            "estimated_bos_usd": round(gr_bos_usd, 2),
        },
        "recommended_strategy": rec_strat,
        "pile_reveal_histogram": hist,
        "table_grading_m": [round(float(fv[6]), 3) for _, fv in raw],
        "table_max_reveal_m": [round(float(fv[0]), 3) for _, fv in raw],
    }
