"""Multi-Year Bankable TMY Synthesis (Sandia-style weighted daily Finkelstein-Schafer),
Measured IAV / P50-P99, 50-Year Gumbel Extreme Wind Load, and
8,760h Tracker Wind-Stow Hysteresis + Marion Snow-Shedding Loss Engine (v0.45.0).

Powered by `rayon`-parallel native Rust ``synthesize_tmy_multiyear_rs`` & ``simulate_wind_stow_and_snow_rs``.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.project.paths import atomic_replace

_MONTH_DAYS: tuple[int, ...] = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _is_leap_year(y: int) -> bool:
    return (y % 4 == 0 and y % 100 != 0) or (y % 400 == 0)


def synthesize_bankable_tmy(
    *,
    years: list[int],
    months: list[int],
    days: list[int],
    hours: list[int],
    ghi: list[float],
    dhi: list[float],
    tamb: list[float],
    wind_vel: list[float],
    weights: tuple[float, float, float, float] = (0.50, 0.25, 0.15, 0.10),
    smooth_hours: int = 6,
    smooth_wind: bool = False,
    air_density_kg_m3: float = 1.225,
) -> dict[str, Any]:
    """Synthesize a bankable 8,760h TMY (Sandia-style weighted daily FS), measured IAV/P50-P99, and 50-year wind load."""
    n = len(years)
    if n == 0 or not (len(months) == len(days) == len(hours) == len(ghi) == len(dhi) == len(tamb) == len(wind_vel) == n):
        raise ValueError("All weather input columns must have matching non-zero length")
    if len(weights) != 4 or any(isinstance(w, bool) or not math.isfinite(float(w)) or float(w) < 0.0 for w in weights) or sum(float(w) for w in weights) <= 1e-12:
        raise ValueError("weights must be 4 finite non-negative numbers with positive sum")
    if isinstance(smooth_hours, bool) or not isinstance(smooth_hours, int) or not (0 <= smooth_hours <= 24):
        raise ValueError("smooth_hours must be an integer in 0..24")
    if isinstance(air_density_kg_m3, bool) or not math.isfinite(float(air_density_kg_m3)) or not (0.5 <= float(air_density_kg_m3) <= 2.0):
        raise ValueError("air_density_kg_m3 must be finite in [0.5, 2.0]")

    wf = tuple(float(w) for w in weights)
    # Pass directly to native Rust (full element-level validation runs inside Rust without Python pre-loop overhead)
    series, sel, ann, stats, ext = require_rust_core().synthesize_tmy_multiyear_rs(
        years, months, days, hours, ghi, dhi, tamb, wind_vel, wf, smooth_hours, bool(smooth_wind), float(air_density_kg_m3),
    )
    backend = "rust_tmy_fs"

    ghi_tmy, dhi_tmy, tamb_tmy, wind_tmy = series
    sel_years, fs_scores = sel
    comp_years, ann_ghi = ann
    mean_ghi, iav_pct, p50, p75, p90, p95, p99 = stats
    v50, q50, max_w, n_comp = ext
    has_multi = n_comp >= 2

    return {
        "backend": backend,
        "method": "sandia_fs_weighted_daily",
        "tmy_hours": len(ghi_tmy),
        "tmy_annual_ghi_kwh_m2": round(math.fsum(ghi_tmy) / 1000.0, 2),
        "selected_year_by_month": {m + 1: int(sel_years[m]) for m in range(12)},
        "fs_score_by_month": {m + 1: round(float(fs_scores[m]), 5) for m in range(12)},
        "complete_years_count": int(n_comp),
        "annual_ghi_kwh_m2_by_year": {int(y): round(float(g), 2) for y, g in zip(comp_years, ann_ghi)},
        "bankable_resource": {
            "available": has_multi,
            **({} if has_multi else {"reason": "Requires at least 2 complete calendar years for measured IAV and P50-P99 exceedance"}),
            "mean_annual_ghi_kwh_m2": round(float(mean_ghi), 2) if has_multi else None,
            "measured_iav_pct": round(float(iav_pct), 3) if has_multi else None,
            "p50_ghi_kwh_m2": round(float(p50), 2) if has_multi else None,
            "p75_ghi_kwh_m2": round(float(p75), 2) if has_multi else None,
            "p90_ghi_kwh_m2": round(float(p90), 2) if has_multi else None,
            "p95_ghi_kwh_m2": round(float(p95), 2) if has_multi else None,
            "p99_ghi_kwh_m2": round(float(p99), 2) if has_multi else None,
        },
        "extreme_wind_50y": {
            "available": has_multi,
            **({} if has_multi else {"reason": "Requires at least 2 complete calendar years for Gumbel Type-I 50-year return-period fit"}),
            "gumbel_v50_ms": round(float(v50), 3) if has_multi else None,
            "dynamic_pressure_q50_pa": round(float(q50), 2) if has_multi else None,
            "max_observed_wind_ms": round(float(max_w), 3),
            "air_density_kg_m3": round(float(air_density_kg_m3), 4),
            "basis_note": "Gumbel Type-I fit on hourly-mean annual maxima at input sensor height; apply gust & ASCE 7 / EN 1991-1-4 height/exposure factors for structural design.",
        },
        "series": {
            "ghi_w_m2": list(ghi_tmy),
            "dhi_w_m2": list(dhi_tmy),
            "tamb_c": list(tamb_tmy),
            "wind_vel_ms": list(wind_tmy),
        },
    }


def write_pvsyst_tmy_csv(
    tmy_result: dict[str, Any],
    output_path: str | Path,
    *,
    site: str,
    country: str,
    latitude_deg: float,
    longitude_deg: float,
    altitude_m: float,
    time_zone: float,
    data_source: str = "Multi-Year Finkelstein-Schafer TMY",
    reference_year: int = 1990,
) -> Path:
    """Export a synthesized 8,760h TMY into a PVsyst standard hourly CSV (default generic TMY year 1990)."""
    if _is_leap_year(reference_year):
        raise ValueError("reference_year for an 8,760h TMY CSV must be a non-leap year (e.g. 1990)")
    ser = tmy_result["series"]
    ghis, dhis, tmbs, wnds = ser["ghi_w_m2"], ser["dhi_w_m2"], ser["tamb_c"], ser["wind_vel_ms"]
    if any(len(values) != 8760 for values in (ghis, dhis, tmbs, wnds)):
        raise ValueError("Expected 8,760 TMY hours for each weather series")
    if not all(math.isfinite(v) for v in (latitude_deg, longitude_deg, altitude_m, time_zone)):
        raise ValueError("TMY site coordinates, altitude and time zone must be finite")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "#TMY hourly data",
        f"#Site;{site}",
        f"#Country;{country}",
        f"#Data Source;{data_source}",
        "#Time step;Hour",
        f"#Year;{reference_year}",
        f"#Latitude;{latitude_deg:.4f}",
        f"#Longitude;{longitude_deg:.4f}",
        f"#Altitude;{altitude_m:.1f}",
        f"#Time Zone;{time_zone:.2f}",
        "",
        "Year;Month;Day;Hour;GHI;DHI;Tamb;WindVel",
        ";;;;W/m2;W/m2;deg.C;m/s",
    ]
    idx = 0
    for m_idx, mdays in enumerate(_MONTH_DAYS):
        m_num = m_idx + 1
        for d in range(1, mdays + 1):
            for h in range(24):
                ghi, dhi, temp, wind = (float(values[idx]) for values in (ghis, dhis, tmbs, wnds))
                if not all(math.isfinite(v) for v in (ghi, dhi, temp, wind)):
                    raise ValueError(f"Non-finite TMY value at hour {idx + 1}")
                g = max(0.0, ghi)
                dv = max(0.0, min(g, dhi))
                lines.append(f"{reference_year};{m_num};{d};{h};{g:.2f};{dv:.2f};{temp:.2f};{max(0.0, wind):.2f}")
                idx += 1
    atomic_replace(out, ("\n".join(lines) + "\n").encode("utf-8"))
    return out


def simulate_wind_stow_and_snow(
    *,
    latitude_deg: float,
    ghi: list[float],
    dhi: list[float],
    tamb: list[float],
    wind_vel: list[float],
    longitude_deg: float | None = None,
    time_zone_hours: float | None = None,
    is_tracker: bool = True,
    tilt_deg: float = 20.0,
    azimuth_deg: float = 0.0,
    albedo: float = 0.2,
    gcr: float = 0.35,
    phi_max_deg: float = 55.0,
    backtracking: bool = True,
    v_stow_enter_ms: float = 15.0,
    v_stow_exit_ms: float = 12.0,
    min_stow_hours: int = 1,
    stow_angle_deg: float = 0.0,
    snow_precip_mm: list[float] | None = None,
    snow_depth_cm: list[float] | None = None,
    snow_melt_temp_c: float = 1.0,
    snow_slide_coeff: float = 70.0,
    snow_density_kg_m3: float = 250.0,
    include_hourly_factors: bool = False,
) -> dict[str, Any]:
    """Simulate 8,760h tracker wind-stow hysteresis & Marion snow-cover/sliding irradiance losses."""
    n = len(ghi)
    if n == 0 or not (len(dhi) == len(tamb) == len(wind_vel) == n):
        raise ValueError("ghi, dhi, tamb, wind_vel must have matching non-zero length")
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if (longitude_deg is None) != (time_zone_hours is None):
        raise ValueError("Provide both longitude_deg and time_zone_hours or omit both")
    if longitude_deg is not None and time_zone_hours is not None:
        if isinstance(longitude_deg, bool) or isinstance(time_zone_hours, bool) or not (math.isfinite(float(longitude_deg)) and -180.0 <= float(longitude_deg) <= 180.0 and math.isfinite(float(time_zone_hours)) and -12.0 <= float(time_zone_hours) <= 14.0):
            raise ValueError("longitude_deg must be in [-180, 180] and time_zone_hours in [-12, 14]")
    if isinstance(tilt_deg, bool) or not math.isfinite(float(tilt_deg)) or not (0.0 <= float(tilt_deg) <= 90.0):
        raise ValueError("tilt_deg must be finite in [0, 90]")
    if isinstance(azimuth_deg, bool) or not math.isfinite(float(azimuth_deg)) or not (-180.0 <= float(azimuth_deg) <= 180.0):
        raise ValueError("azimuth_deg must be finite in [-180, 180]")
    if isinstance(albedo, bool) or not math.isfinite(float(albedo)) or not (0.0 <= float(albedo) <= 1.0):
        raise ValueError("albedo must be finite in [0, 1]")
    if isinstance(gcr, bool) or not math.isfinite(float(gcr)) or not (0.05 <= float(gcr) <= 0.95):
        raise ValueError("gcr must be finite in [0.05, 0.95]")
    if isinstance(phi_max_deg, bool) or not math.isfinite(float(phi_max_deg)) or not (0.0 <= float(phi_max_deg) <= 89.0):
        raise ValueError("phi_max_deg must be finite in [0, 89]")
    if not (math.isfinite(float(v_stow_enter_ms)) and math.isfinite(float(v_stow_exit_ms))) or float(v_stow_enter_ms) <= 0.0 or float(v_stow_exit_ms) < 0.0 or float(v_stow_exit_ms) > float(v_stow_enter_ms):
        raise ValueError("Require 0 <= v_stow_exit_ms <= v_stow_enter_ms and v_stow_enter_ms > 0")
    if isinstance(min_stow_hours, bool) or not isinstance(min_stow_hours, int) or min_stow_hours < 0:
        raise ValueError("min_stow_hours must be a non-negative integer")
    if not math.isfinite(float(stow_angle_deg)) or not (-89.0 <= float(stow_angle_deg) <= 89.0):
        raise ValueError("stow_angle_deg must be finite in [-89, 89]")
    if not (math.isfinite(float(snow_melt_temp_c)) and math.isfinite(float(snow_slide_coeff)) and float(snow_slide_coeff) > 0.0 and math.isfinite(float(snow_density_kg_m3)) and 50.0 <= float(snow_density_kg_m3) <= 900.0):
        raise ValueError("Invalid snow physical parameters")

    energy, counts, factors = require_rust_core().simulate_wind_stow_and_snow_rs(
        float(latitude_deg), ghi, dhi, tamb, wind_vel,
        float(longitude_deg) if longitude_deg is not None else None,
        float(time_zone_hours) if time_zone_hours is not None else None,
        bool(is_tracker), float(tilt_deg), float(azimuth_deg), float(albedo),
        float(gcr), float(phi_max_deg), bool(backtracking),
        float(v_stow_enter_ms), float(v_stow_exit_ms), int(min_stow_hours), float(stow_angle_deg),
        snow_precip_mm, snow_depth_cm, float(snow_melt_temp_c), float(snow_slide_coeff), float(snow_density_kg_m3),
    )
    backend = "rust_wind_stow_snow"

    poa_norm, poa_stow, poa_eff, ws_loss, sn_loss, tot_loss = energy
    stow_h, day_stow_h, stow_ev, snow_h, max_load = counts
    return {
        "backend": backend,
        "poa_normal_kwh_m2": round(float(poa_norm), 2),
        "poa_after_stow_kwh_m2": round(float(poa_stow), 2),
        "poa_effective_kwh_m2": round(float(poa_eff), 2),
        "wind_stow_loss_pct": round(float(ws_loss), 3),
        "snow_loss_pct": round(float(sn_loss), 3),
        "total_weather_derate_loss_pct": round(float(tot_loss), 3),
        "stow_hours": int(stow_h),
        "daylight_stow_hours": int(day_stow_h),
        "stow_events": int(stow_ev),
        "snow_covered_hours": int(snow_h),
        "max_snow_load_kn_m2": round(float(max_load), 3),
        **({"hourly_effective_factor": list(factors)} if include_hourly_factors else {}),
    }
