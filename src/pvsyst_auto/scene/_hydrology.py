"""DEM Priority-Flood Depression Filling, D8 Flow Accumulation, SCS-CN Stormwater Runoff,
Drainage Gully Polyline Extraction & Asset Flood/Scour Risk Audit.

Powered by native Rust ``analyze_dem_hydrology_rs``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core

_RISK_LABELS: tuple[str, ...] = ("low", "medium", "high", "outside_dem")


def analyze_dem_hydrology(
    *,
    z_grid: list[float],
    nx: int,
    ny: int,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    cell_size_m: float = 10.0,
    design_rainfall_mm: float = 120.0,
    curve_number: float = 78.0,
    channel_threshold_m2: float = 2500.0,
    asset_points: list[tuple[tuple[float, float], int]] | None = None,
) -> dict[str, Any]:
    """Run DEM Priority-Flood depression filling, D8 flow accumulation, SCS-CN runoff & flood risk audit."""
    if isinstance(nx, bool) or isinstance(ny, bool) or not isinstance(nx, int) or not isinstance(ny, int) or nx < 3 or ny < 3:
        raise ValueError("nx and ny must be integers >= 3")
    for name, val, lo, hi in (
        ("origin_x", origin_x, -1e12, 1e12), ("origin_y", origin_y, -1e12, 1e12),
        ("cell_size_m", cell_size_m, 1e-6, 1e6), ("design_rainfall_mm", design_rainfall_mm, 0.0, 1e5),
        ("curve_number", curve_number, 30.0, 98.0), ("channel_threshold_m2", channel_threshold_m2, 1e-6, 1e12),
    ):
        if isinstance(val, bool) or not math.isfinite(float(val)) or not (lo <= float(val) <= hi):
            raise ValueError(f"Invalid {name}")
    assets = list(asset_points or [])

    rs = require_rust_core()
    summary, polylines, risks = rs.analyze_dem_hydrology_rs(
        z_grid, nx, ny, float(origin_x), float(origin_y), float(cell_size_m),
        float(design_rainfall_mm), float(curve_number), float(channel_threshold_m2), assets,
    )
    backend = "rust_dem_hydrology"

    runoff_mm, runoff_m3, max_area, max_dep, chan_cnt, drain_m = summary
    high_cnt = sum(1 for r in risks if int(r[3]) == 2)
    med_cnt = sum(1 for r in risks if int(r[3]) == 1)
    out_cnt = sum(1 for r in risks if int(r[3]) == 3)
    return {
        "backend": backend,
        "grid_shape": [nx, ny],
        "cell_size_m": float(cell_size_m),
        "scs_cn_runoff_mm": round(float(runoff_mm), 3),
        "total_storm_runoff_m3": round(float(runoff_m3), 2),
        "max_contributing_area_m2": round(float(max_area), 2),
        "max_depression_depth_m": round(float(max_dep), 4),
        "channel_cell_count": int(chan_cnt),
        "drainage_polyline_count": len(polylines),
        "total_drainage_length_m": round(float(drain_m), 2),
        "drainage_polylines": [[[round(float(p[0]), 3), round(float(p[1]), 3)] for p in ln] for ln in polylines],
        "high_risk_asset_count": high_cnt,
        "medium_risk_asset_count": med_cnt,
        "outside_dem_asset_count": out_cnt,
        "asset_risks": [
            {
                "asset_id": int(r[0]),
                "x": round(float(pt[0]), 3),
                "y": round(float(pt[1]), 3),
                "in_bounds": int(r[3]) != 3,
                "depression_depth_m": None if int(r[3]) == 3 else round(float(r[1]), 4),
                "contributing_area_m2": None if int(r[3]) == 3 else round(float(r[2]), 2),
                "risk_level": _RISK_LABELS[int(r[3])],
            }
            for (pt, _aid), r in zip(assets, risks)
        ],
    }
