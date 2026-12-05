"""Offline DEM 360-degree far-horizon ray-marching & Erbs diffuse decomposition (v0.28.0).

Uses Rust `extract_dem_horizon_360_rs` / `erbs_decompose_weather_rs` with exact 1:1 pure-Python
fallbacks under `PVSYST_DISABLE_RUST=1`.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_DEG2RAD = math.pi / 180.0
_RAD2DEG = 180.0 / math.pi
_EARTH_RADIUS_M = 6_371_000.0


def _q1(v: float) -> float:
    r = round(float(v), 1)
    return 0.0 if abs(r) < 1e-9 else r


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

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "extract_dem_horizon_360_rs"):
        raw_pts, usable_samples = rs.extract_dem_horizon_360_rs(
            pts3, ox, oy, oz, sectors, float(max_radius_m), bool(earth_curvature), bool(pvsyst_frame), tris_clean, min_r,
        )
        hz_pts = [[float(az), float(el)] for az, el in raw_pts]
        usable_samples = int(usable_samples)
        backend = "rust_dem_horizon"
    else:
        samples = list(pts3)
        if tris_clean:
            n_v = len(pts3)
            for a, b, c in tris_clean:
                if 0 <= a < n_v and 0 <= b < n_v and 0 <= c < n_v:
                    pa, pb, pc = pts3[a], pts3[b], pts3[c]
                    samples.append((0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]), 0.5 * (pa[2] + pb[2])))
                    samples.append((0.5 * (pb[0] + pc[0]), 0.5 * (pb[1] + pc[1]), 0.5 * (pb[2] + pc[2])))
                    samples.append((0.5 * (pc[0] + pa[0]), 0.5 * (pc[1] + pa[1]), 0.5 * (pc[2] + pa[2])))
                    samples.append(((pa[0] + pb[0] + pc[0]) / 3.0, (pa[1] + pb[1] + pc[1]) / 3.0, (pa[2] + pb[2] + pc[2]) / 3.0))
        step = 360.0 / sectors
        half_bin = 0.5 * step
        min_r2 = min_r ** 2
        max_r2 = float(max_radius_m) ** 2
        sector_max = [0.0] * sectors
        usable_samples = 0
        for x, y, z in samples:
            dx, dy = x - ox, y - oy
            d2 = dx * dx + dy * dy
            if d2 < min_r2 or d2 > max_r2:
                continue
            usable_samples += 1
            d = math.sqrt(d2)
            curv = (-d2 / (2.0 * _EARTH_RADIUS_M)) if earth_curvature else 0.0
            dz = (z - oz) + curv
            if dz <= 0.0:
                continue
            elev = max(0.0, min(89.0, math.degrees(math.atan2(dz, d))))
            az_deg = math.atan2(dx, dy) * _RAD2DEG if pvsyst_frame else math.atan2(-dx, -dy) * _RAD2DEG
            shifted = (az_deg + 180.0 + half_bin) % 360.0
            idx = int(math.floor(shifted / step)) % sectors
            if elev > sector_max[idx]:
                sector_max[idx] = elev
        hz_pts = [[_q1(-180.0 + k * step), _q1(sector_max[k])] for k in range(sectors)]
        hz_pts.append([180.0, hz_pts[0][1]])
        backend = "python_dem_horizon"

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
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "erbs_decompose_weather_rs"):
        dhi, dni, kt, night_pos, kt_exc = rs.erbs_decompose_weather_rs(
            [float(x) for x in ghi], float(latitude_deg), int(step_minutes),
        )
        return {
            "dhi": list(dhi), "dni": list(dni), "kt": list(kt),
            "night_positive_count": int(night_pos), "kt_exceed_count": int(kt_exc),
            "backend": "rust_weather_opt",
        }

    if not math.isfinite(latitude_deg) or not -90.0 <= latitude_deg <= 90.0:
        raise ValueError("latitude_deg must be finite in [-90, 90]")
    if step_minutes <= 0 or 1440 % step_minutes != 0:
        raise ValueError("step_minutes must evenly divide 1440")
    steps_per_day = 1440 // step_minutes
    step_hours = step_minutes / 60.0
    lat_rad = latitude_deg * _DEG2RAD
    sin_lat, cos_lat = math.sin(lat_rad), math.cos(lat_rad)
    dhi_out: list[float] = []
    dni_out: list[float] = []
    kt_out: list[float] = []
    night_pos = kt_exc = 0
    for i, g_raw in enumerate(ghi):
        if not math.isfinite(float(g_raw)):
            raise ValueError("ghi values must be finite")
        g = max(0.0, float(g_raw))
        day = ((i // steps_per_day) % 365) + 1.0
        hod = ((i % steps_per_day) + 0.5) * step_hours
        b = 2.0 * math.pi * (day - 81.0) / 365.0
        decl = 23.45 * _DEG2RAD * math.sin(2.0 * math.pi * (284.0 + day) / 365.0)
        eot = 9.87 * math.sin(2.0 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
        ha = ((hod - 12.0) * 15.0 + eot * 0.25) * _DEG2RAD
        sin_alt = max(-1.0, min(1.0, sin_lat * math.sin(decl) + cos_lat * math.cos(decl) * math.cos(ha)))
        if sin_alt <= 0.0175:
            if g > 5.0:
                night_pos += 1
            dhi_out.append(g)
            dni_out.append(0.0)
            kt_out.append(0.0)
            continue
        g_ext = 1367.0 * (1.0 + 0.033 * math.cos(2.0 * math.pi * day / 365.0))
        g0_hor = g_ext * sin_alt
        kt_raw = (g / g0_hor) if g0_hor > 1e-6 else 0.0
        if kt_raw > 1.2:
            kt_exc += 1
        kt = max(0.0, min(1.2, kt_raw))
        if kt <= 0.22:
            kd = 1.0 - 0.09 * kt
        elif kt <= 0.80:
            kd = max(0.0, min(1.0, 0.9511 - 0.1604 * kt + 4.388 * kt**2 - 16.638 * kt**3 + 12.336 * kt**4))
        else:
            kd = 0.165
        dhi_v = max(0.0, min(g, g * kd))
        dni_v = max(0.0, (g - dhi_v) / sin_alt)
        if dni_v > 1367.0:
            dni_v = 1367.0
            dhi_v = max(0.0, min(g, g - dni_v * sin_alt))
        dhi_out.append(dhi_v)
        dni_out.append(dni_v)
        kt_out.append(kt)
    return {
        "dhi": dhi_out, "dni": dni_out, "kt": kt_out,
        "night_positive_count": night_pos, "kt_exceed_count": kt_exc,
        "backend": "python_weather_opt",
    }
