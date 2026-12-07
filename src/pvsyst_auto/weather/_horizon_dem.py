"""Offline DEM 360-degree far-horizon ray-marching & Erbs diffuse decomposition (v0.45.0).

Uses native Rust `extract_dem_horizon_360_rs` / `erbs_decompose_weather_rs`.
"""
from __future__ import annotations

from typing import Any

from pvsyst_auto._accel import require_rust_core


def extract_dem_horizon_360(
    terrain_points: list[tuple[float, float, float]] | list[list[float]],
    *,
    origin: tuple[float, float, float] | None = None,
    n_sectors: int = 36,
    min_radius_m: float = 50.0,
    max_radius_m: float = 50_000.0,
    earth_curvature: bool = True,
    pvsyst_frame: bool = False,
    triangles: list[tuple[int, int, int]] | None = None,
    profile_name: str = "Local DEM Horizon",
) -> dict[str, Any]:
    """Compute a 360-degree PVsyst-convention far-horizon profile offline from local DEM points."""
    pts3 = [(float(p[0]), float(p[1]), float(p[2])) for p in terrain_points if len(p) >= 3]
    if not pts3:
        return {
            "mode": "none", "is_flat": True, "source": "dem_local", "backend": "none",
            "profile_name": None, "points": [], "point_count": 0, "max_elevation_deg": 0.0,
            "usable_samples": 0,
        }
    if origin is None:
        ox = sum(p[0] for p in pts3) / len(pts3)
        oy = sum(p[1] for p in pts3) / len(pts3)
        near = sorted(pts3, key=lambda p: (p[0] - ox) ** 2 + (p[1] - oy) ** 2)[:max(1, min(8, len(pts3)))]
        oz = sum(p[2] for p in near) / len(near)
    else:
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])

    sectors = max(4, min(96, int(n_sectors)))
    min_r = max(1.0, float(min_radius_m))
    tris_clean = [(int(t[0]), int(t[1]), int(t[2])) for t in triangles] if triangles else None

    raw_pts, usable_samples = require_rust_core().extract_dem_horizon_360_rs(
        pts3, ox, oy, oz, sectors, float(max_radius_m), bool(earth_curvature), bool(pvsyst_frame), tris_clean, min_r,
    )
    hz_pts = [[float(az), float(el)] for az, el in raw_pts]
    usable_samples = int(usable_samples)
    backend = "rust_dem_horizon"

    max_elev = max((p[1] for p in hz_pts), default=0.0)
    is_flat = max_elev < 0.1
    return {
        "mode": "none" if is_flat else "profile",
        "is_flat": is_flat,
        "source": "dem_local",
        "backend": backend,
        "profile_name": None if is_flat else str(profile_name),
        "origin_m": [round(ox, 3), round(oy, 3), round(oz, 3)],
        "points": [] if is_flat else hz_pts,
        "point_count": 0 if is_flat else len(hz_pts),
        "max_elevation_deg": round(max_elev, 2),
        "terrain_point_count": len(pts3),
        "usable_samples": usable_samples,
    }


def erbs_decompose_weather(
    ghi: list[float],
    *,
    latitude_deg: float,
    step_minutes: int = 60,
) -> dict[str, Any]:
    """Run Erbs (1982) diffuse/direct irradiance decomposition and clearness-index QA."""
    dhi, dni, kt, night_pos, kt_exc = require_rust_core().erbs_decompose_weather_rs(
        [float(x) for x in ghi], float(latitude_deg), int(step_minutes),
    )
    return {
        "dhi": list(dhi), "dni": list(dni), "kt": list(kt),
        "night_positive_count": int(night_pos), "kt_exceed_count": int(kt_exc),
        "backend": "rust_weather_opt",
    }
