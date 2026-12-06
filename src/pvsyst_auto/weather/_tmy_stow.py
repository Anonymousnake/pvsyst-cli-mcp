"""Multi-Year Bankable TMY Synthesis (Sandia-style weighted daily Finkelstein-Schafer),
Measured IAV / P50-P99, 50-Year Gumbel Extreme Wind Load, and
8,760h Tracker Wind-Stow Hysteresis + Marion Snow-Shedding Loss Engine (v0.34.0).

Uses `rayon`-parallel Rust ``synthesize_tmy_multiyear_rs`` & ``simulate_wind_stow_and_snow_rs``
with exact 1:1 pure-Python fallback under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import bisect
import math
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bvh_surrogate import _DEG2RAD

_MONTH_DAYS: tuple[int, ...] = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_EULER_MASCHERONI = 0.5772156649015329
_GUMBEL_Y50 = 3.901938658074888


def _is_leap_year(y: int) -> bool:
    return (y % 4 == 0 and y % 100 != 0) or (y % 400 == 0)


def _solar_vec_offset_py(lat_rad: float, hour_idx: int, meridian_offset_deg: float) -> tuple[tuple[float, float, float], float, float]:
    day = ((hour_idx // 24) % 365) + 1.0
    hod = (hour_idx % 24) + 0.5
    b = 2.0 * math.pi * (day - 81.0) / 365.0
    decl = 23.45 * _DEG2RAD * math.sin(2.0 * math.pi * (284.0 + day) / 365.0)
    eot = 9.87 * math.sin(2.0 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
    ha = ((hod - 12.0) * 15.0 + eot * 0.25 + meridian_offset_deg) * _DEG2RAD
    sin_alt = max(-1.0, min(1.0, math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha)))
    cos_alt = math.sqrt(max(0.0, 1.0 - sin_alt * sin_alt))
    sx = -math.cos(decl) * math.sin(ha)
    sy = max(-1.0, min(1.0, math.cos(lat_rad) * math.sin(decl) - math.sin(lat_rad) * math.cos(decl) * math.cos(ha)))
    lxy = math.hypot(sx, sy)
    nx, ny = (sx * cos_alt / lxy, sy * cos_alt / lxy) if lxy > 1e-12 else (0.0, 0.0)
    g_ext = 1367.0 * (1.0 + 0.033 * math.cos(2.0 * math.pi * day / 365.0))
    return (nx, ny, sin_alt), sin_alt, g_ext


def _finkelstein_schafer_py(long_sorted: list[float], cand_sorted: list[float]) -> float:
    n_long, n_cand = len(long_sorted), len(cand_sorted)
    if n_long == 0 or n_cand == 0:
        return 0.0
    acc = 0.0
    for x in cand_sorted:
        f_long = 0.5 * (bisect.bisect_left(long_sorted, x) + bisect.bisect_right(long_sorted, x)) / n_long
        f_cand = 0.5 * (bisect.bisect_left(cand_sorted, x) + bisect.bisect_right(cand_sorted, x)) / n_cand
        acc += abs(f_long - f_cand)
    return acc / n_cand


def _cosine_smooth_seams_py(series: list[float], seams: list[int], half_window: int) -> None:
    n = len(series)
    if n == 0 or half_window <= 0 or not seams:
        return
    w = min(24, half_window)
    orig = list(series)
    for b in seams:
        jump = orig[b % n] - orig[(b + n - 1) % n]
        if abs(jump) <= 1e-12:
            continue
        for k in range(w):
            frac = 0.5 * (1.0 - math.cos((k + 0.5) / w * math.pi))
            delta = 0.5 * jump * (1.0 - frac)
            series[(b + n - 1 - k) % n] += delta
            series[(b + k) % n] -= delta


def _synthesize_tmy_py(
    years: list[int], months: list[int], days: list[int], hours: list[int],
    ghi: list[float], dhi: list[float], tamb: list[float], wind_vel: list[float],
    w_norm: tuple[float, float, float, float], smooth_hours: int, smooth_wind: bool, air_density_kg_m3: float,
):
    n = len(years)
    month_slots: list[dict[int, list[tuple[float, float, float, float] | None]]] = [{} for _ in range(12)]
    feb29_slots: dict[int, list[tuple[float, float, float, float] | None]] = {}
    annual_max_wind: dict[int, float] = {}
    max_obs_wind = 0.0
    for i in range(n):
        y, m, d, h = int(years[i]), int(months[i]), int(days[i]), int(hours[i])
        if not (1 <= m <= 12 and 0 <= h <= 23):
            raise ValueError(f"Invalid calendar timestamp at row {i}")
        max_d = 29 if (m == 2 and _is_leap_year(y)) else _MONTH_DAYS[m - 1]
        if d <= 0 or d > max_d:
            raise ValueError(f"Invalid calendar date {y}-{m:02d}-{d:02d} at row {i}")
        g, dv, ta, wv = float(ghi[i]), float(dhi[i]), float(tamb[i]), float(wind_vel[i])
        if not (math.isfinite(g) and math.isfinite(dv) and math.isfinite(ta) and math.isfinite(wv)):
            raise ValueError(f"Non-finite weather sample at row {i}")
        if g < 0.0 or dv < 0.0 or dv > g + 1e-6 or wv < 0.0 or ta <= -273.15:
            raise ValueError(f"Out-of-range weather value at row {i}")
        if wv > max_obs_wind:
            max_obs_wind = wv
        if wv > annual_max_wind.get(y, 0.0):
            annual_max_wind[y] = wv
        row = (g, min(dv, g), ta, wv)
        m_idx = m - 1
        if m_idx == 1 and d == 29:
            f29 = feb29_slots.get(y)
            if f29 is None:
                f29 = [None] * 24
                feb29_slots[y] = f29
            f29[h] = row
            continue
        mdays = _MONTH_DAYS[m_idx]
        slots = month_slots[m_idx].get(y)
        if slots is None:
            slots = [None] * (mdays * 24)
            month_slots[m_idx][y] = slots
        slots[(d - 1) * 24 + h] = row

    complete_by_month: list[list[tuple[int, list[tuple[float, float, float, float]], tuple[float, float, float, float] | None]]] = []
    year_month_count: dict[int, int] = {}
    year_ghi_wh: dict[int, list[float]] = {}
    for m_idx in range(12):
        cands = []
        for y in sorted(month_slots[m_idx]):
            slots = month_slots[m_idx][y]
            if all(s is not None for s in slots):
                vals = [s for s in slots if s is not None]
                year_month_count[y] = year_month_count.get(y, 0) + 1
                year_ghi_wh.setdefault(y, []).append(math.fsum(v[0] for v in vals))
                f29_mean = None
                if m_idx == 1 and y in feb29_slots and all(s is not None for s in feb29_slots[y]):
                    f29_rows = [s for s in feb29_slots[y] if s is not None]
                    f29_mean = tuple(sum(r[k] for r in f29_rows) / 24.0 for k in range(4))
                cands.append((y, vals, f29_mean))
        if not cands:
            raise ValueError(f"No complete candidate year available for calendar month {m_idx + 1}")
        complete_by_month.append(cands)

    ghi_tmy: list[float] = []
    dhi_tmy: list[float] = []
    tamb_tmy: list[float] = []
    wind_tmy: list[float] = []
    selected_years: list[int] = []
    fs_scores: list[float] = []
    boundaries: list[int] = []

    for m_idx in range(12):
        cands = complete_by_month[m_idx]
        d_cnt = _MONTH_DAYS[m_idx]
        daily_by_cand: list[list[list[float]]] = []
        long_pools: list[list[float]] = [[] for _ in range(4)]
        for _y, rows, f29_mean in cands:
            d_vars: list[list[float]] = [[] for _ in range(4)]
            for d in range(d_cnt):
                base = d * 24
                s0 = s1 = s2 = s3 = 0.0
                for h in range(24):
                    r = rows[base + h]
                    s0 += r[0]; s1 += r[1]; s2 += r[2]; s3 += r[3]
                for vi, sv in enumerate((s0 / 24.0, s1 / 24.0, s2 / 24.0, s3 / 24.0)):
                    d_vars[vi].append(sv)
                    long_pools[vi].append(sv)
            if f29_mean is not None:
                for vi in range(4):
                    d_vars[vi].append(f29_mean[vi])
                    long_pools[vi].append(f29_mean[vi])
            for vi in range(4):
                d_vars[vi].sort()
            daily_by_cand.append(d_vars)
        for vi in range(4):
            long_pools[vi].sort()

        best_idx = 0
        best_ws = math.inf
        for ci in range(len(cands)):
            ws = sum(
                w_norm[vi] * _finkelstein_schafer_py(long_pools[vi], daily_by_cand[ci][vi])
                for vi in range(4) if w_norm[vi] > 0.0
            )
            if ws < best_ws - 1e-12:
                best_ws = ws
                best_idx = ci
        best_y, best_rows, _ = cands[best_idx]
        boundaries.append(len(ghi_tmy))
        selected_years.append(best_y)
        fs_scores.append(best_ws)
        for r in best_rows:
            ghi_tmy.append(r[0]); dhi_tmy.append(r[1]); tamb_tmy.append(r[2]); wind_tmy.append(r[3])

    if smooth_hours > 0:
        seams = [
            boundaries[m] for m in range(12)
            if not (selected_years[0] == selected_years[11] + 1 if m == 0 else selected_years[m] == selected_years[m - 1])
        ]
        _cosine_smooth_seams_py(tamb_tmy, seams, smooth_hours)
        if smooth_wind:
            _cosine_smooth_seams_py(wind_tmy, seams, smooth_hours)
            for i in range(len(wind_tmy)):
                if wind_tmy[i] < 0.0:
                    wind_tmy[i] = 0.0

    complete_years = [y for y in sorted(year_month_count) if year_month_count[y] == 12]
    annual_ghi_kwh = [math.fsum(year_ghi_wh[y]) / 1000.0 for y in complete_years]
    annual_winds = [annual_max_wind.get(y, 0.0) for y in complete_years]
    n_comp = len(complete_years)
    if n_comp >= 2:
        mu = math.fsum(annual_ghi_kwh) / n_comp
        sigma = math.sqrt(max(0.0, math.fsum((x - mu) ** 2 for x in annual_ghi_kwh) / (n_comp - 1)))
        iav = (sigma / mu * 100.0) if mu > 1e-6 else 0.0
        stats = (
            mu, iav, mu,
            max(0.0, mu - 0.6744897501960817 * sigma),
            max(0.0, mu - 1.2815515655446004 * sigma),
            max(0.0, mu - 1.6448536269514722 * sigma),
            max(0.0, mu - 2.3263478740408408 * sigma),
        )
    else:
        stats = (math.nan,) * 7

    if len(annual_winds) >= 2:
        w_mean = math.fsum(annual_winds) / len(annual_winds)
        w_std = math.sqrt(max(0.0, math.fsum((x - w_mean) ** 2 for x in annual_winds) / (len(annual_winds) - 1)))
        beta = (math.sqrt(6.0) / math.pi) * w_std
        mu_g = w_mean - _EULER_MASCHERONI * beta
        v50 = max(max_obs_wind, mu_g + _GUMBEL_Y50 * beta)
        q50 = 0.5 * air_density_kg_m3 * v50 * v50
    else:
        v50 = q50 = math.nan
    return (
        (ghi_tmy, dhi_tmy, tamb_tmy, wind_tmy),
        (selected_years, fs_scores),
        (complete_years, annual_ghi_kwh),
        stats,
        (v50, q50, max_obs_wind, n_comp),
    )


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
    w_sum = sum(wf)
    w_norm = (wf[0] / w_sum, wf[1] / w_sum, wf[2] / w_sum, wf[3] / w_sum)

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "synthesize_tmy_multiyear_rs"):
        # Pass directly to native Rust (full element-level validation runs inside Rust without Python pre-loop overhead)
        series, sel, ann, stats, ext = rs.synthesize_tmy_multiyear_rs(
            years, months, days, hours, ghi, dhi, tamb, wind_vel, wf, smooth_hours, bool(smooth_wind), float(air_density_kg_m3),
        )
        backend = "rust_tmy_fs"
    else:
        series, sel, ann, stats, ext = _synthesize_tmy_py(
            years, months, days, hours, ghi, dhi, tamb, wind_vel, w_norm, smooth_hours, bool(smooth_wind), float(air_density_kg_m3),
        )
        backend = "python_tmy_fs"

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
    if len(ghis) != 8760:
        raise ValueError(f"Expected 8,760 TMY hours, got {len(ghis)}")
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
                g = max(0.0, float(ghis[idx]))
                dv = max(0.0, min(g, float(dhis[idx])))
                lines.append(f"{reference_year};{m_num};{d};{h};{g:.2f};{dv:.2f};{float(tmbs[idx]):.2f};{max(0.0, float(wnds[idx])):.2f}")
                idx += 1
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _simulate_wind_stow_snow_py(
    latitude_deg: float, ghi: list[float], dhi: list[float], tamb: list[float], wind_vel: list[float],
    meridian_offset_deg: float,
    is_tracker: bool, tilt_deg: float, azimuth_deg: float, albedo: float,
    gcr: float, phi_max_deg: float, backtracking: bool,
    v_stow_enter_ms: float, v_stow_exit_ms: float, min_stow_hours: int, stow_angle_deg: float,
    snow_precip_mm: list[float] | None, snow_depth_cm: list[float] | None,
    snow_melt_temp_c: float, snow_slide_coeff: float, snow_density_kg_m3: float,
):
    n = len(ghi)
    for i in range(n):
        g, d, ta, wv = float(ghi[i]), float(dhi[i]), float(tamb[i]), float(wind_vel[i])
        if not (math.isfinite(g) and math.isfinite(d) and math.isfinite(ta) and math.isfinite(wv)):
            raise ValueError(f"Non-finite weather sample at index {i}")
        if wv < 0.0:
            raise ValueError(f"Negative wind_vel at index {i}")
    if snow_precip_mm is not None and (len(snow_precip_mm) != n or any(not math.isfinite(float(v)) or float(v) < 0.0 for v in snow_precip_mm)):
        raise ValueError("Invalid snow_precip_mm series")
    if snow_depth_cm is not None and (len(snow_depth_cm) != n or any(not math.isfinite(float(v)) or float(v) < 0.0 for v in snow_depth_cm)):
        raise ValueError("Invalid snow_depth_cm series")

    lat_r, tilt_r, az_r = latitude_deg * _DEG2RAD, tilt_deg * _DEG2RAD, azimuth_deg * _DEG2RAD
    pn_fixed = (-math.sin(az_r) * math.sin(tilt_r), -math.cos(az_r) * math.sin(tilt_r), math.cos(tilt_r))
    phi_max_r, stow_r = phi_max_deg * _DEG2RAD, stow_angle_deg * _DEG2RAD

    def _poa(sun, sin_alt, g_ext, gh, dh, phi_r, phi_true, apply_row_shd):
        if gh <= 1.0 or sin_alt <= 0.0175:
            return 0.0
        dni = max(0.0, min(1200.0, (gh - dh) / sin_alt))
        if is_tracker:
            ca = max(0.0, min(1.0, sun[0] * math.sin(phi_r) + sun[2] * math.cos(phi_r)))
            cb = math.cos(phi_r)
        else:
            ca = max(0.0, min(1.0, sun[0] * pn_fixed[0] + sun[1] * pn_fixed[1] + sun[2] * pn_fixed[2]))
            cb = math.cos(tilt_r)
        f_row_shd = 0.0
        if is_tracker and apply_row_shd and ca > 1e-4:
            denom = gcr * abs(math.cos(phi_r - phi_true))
            if denom > 1e-6:
                f_row_shd = max(0.0, min(1.0, 1.0 - abs(math.cos(phi_true)) / denom))
        ai = max(0.0, min(1.0, dni / max(1000.0, g_ext)))
        rb = min(5.0, ca / max(0.087, sin_alt))
        return max(0.0, (dni * ca + dh * ai * rb) * (1.0 - f_row_shd) + dh * (1.0 - ai) * 0.5 * (1.0 + cb) + albedo * gh * 0.5 * (1.0 - cb))

    stowed = False
    hold_rem = stow_hours = daylight_stow_hours = stow_events = snow_covered_hours = 0
    snow_cover = snow_depth_m = prev_ground_cm = max_snow_load = 0.0
    poa_norm_list: list[float] = []
    poa_stow_list: list[float] = []
    poa_eff_list: list[float] = []
    hourly_factor: list[float] = []

    for h in range(n):
        gh = max(0.0, float(ghi[h]))
        dh = max(0.0, min(gh, float(dhi[h])))
        ta, wv = float(tamb[h]), float(wind_vel[h])
        sun, sin_alt, g_ext = _solar_vec_offset_py(lat_r, h, meridian_offset_deg)
        phi_true = phi_norm = 0.0
        if is_tracker and sin_alt > 0.0175:
            phi_true = math.atan2(sun[0], sun[2])
            phi_norm = max(-phi_max_r, min(phi_max_r, phi_true))
            cos_pt = abs(math.cos(phi_true))
            if backtracking and cos_pt < gcr:
                bt_d = math.acos(max(-1.0, min(1.0, cos_pt / gcr)))
                phi_norm = max(-phi_max_r, min(phi_max_r, phi_true - (1.0 if phi_true >= 0.0 else -1.0) * bt_d))

        if is_tracker:
            if not stowed:
                if wv >= v_stow_enter_ms:
                    stowed = True
                    stow_events += 1
                    hold_rem = max(0, min_stow_hours - 1)
            elif wv >= v_stow_enter_ms:
                hold_rem = max(0, min_stow_hours - 1)
            elif hold_rem > 0:
                hold_rem -= 1
            elif wv <= v_stow_exit_ms:
                stowed = False
        phi_use = stow_r if stowed else phi_norm
        if stowed:
            stow_hours += 1
            if gh > 1.0 and sin_alt > 0.0175:
                daylight_stow_hours += 1

        poa_norm = _poa(sun, sin_alt, g_ext, gh, dh, phi_norm, phi_true, not backtracking)
        poa_stow = _poa(sun, sin_alt, g_ext, gh, dh, phi_use, phi_true, True) if stowed else poa_norm

        if snow_depth_cm is not None:
            cur_cm = float(snow_depth_cm[h])
            if cur_cm > prev_ground_cm + 0.5 and ta <= 1.5:
                snow_cover = 1.0
                snow_depth_m += (cur_cm - prev_ground_cm) * 0.01
            elif cur_cm <= 0.01 and ta > snow_melt_temp_c:
                snow_cover = max(0.0, snow_cover - 0.15)
                snow_depth_m = max(0.0, snow_depth_m - 0.02)
            prev_ground_cm = cur_cm
        elif snow_precip_mm is not None:
            p_mm = float(snow_precip_mm[h])
            if p_mm > 0.2 and ta <= 0.5:
                snow_cover = min(1.0, snow_cover + min(1.0, p_mm / 2.0))
                snow_depth_m += (p_mm * 0.001) * (1000.0 / snow_density_kg_m3)

        beta_r = abs(phi_use) if is_tracker else tilt_r
        beta_deg = beta_r / _DEG2RAD
        if snow_depth_m > 1e-6:
            load_kn = snow_depth_m * snow_density_kg_m3 * 9.80665 / 1000.0 * math.cos(beta_r)
            if load_kn > max_snow_load:
                max_snow_load = load_kn
        if snow_cover > 1e-6:
            if beta_deg >= 5.0 and ta > -poa_stow / snow_slide_coeff:
                slide = min(1.0, 0.10 * math.sin(beta_r))
                snow_cover = max(0.0, snow_cover - slide)
                snow_depth_m = max(0.0, snow_depth_m * (1.0 - slide))
            if ta > snow_melt_temp_c:
                melt = min(1.0, 0.04 * (ta - snow_melt_temp_c) + 0.0002 * poa_stow)
                snow_cover = max(0.0, snow_cover - melt)
                snow_depth_m = max(0.0, snow_depth_m - melt * 0.05)
        if snow_cover <= 1e-6:
            snow_cover = snow_depth_m = 0.0
        else:
            snow_covered_hours += 1

        poa_eff = poa_stow * (1.0 - snow_cover * 0.90)
        poa_norm_list.append(poa_norm)
        poa_stow_list.append(poa_stow)
        poa_eff_list.append(poa_eff)
        hourly_factor.append(max(0.0, min(2.0, poa_eff / poa_norm)) if poa_norm > 1e-6 else 1.0)

    poa_norm_wh = math.fsum(poa_norm_list)
    poa_stow_wh = math.fsum(poa_stow_list)
    poa_eff_wh = math.fsum(poa_eff_list)
    ws_loss = ((poa_norm_wh - poa_stow_wh) / poa_norm_wh * 100.0) if poa_norm_wh > 1.0 else 0.0
    sn_loss = ((poa_stow_wh - poa_eff_wh) / poa_stow_wh * 100.0) if poa_stow_wh > 1.0 else 0.0
    tot_loss = ((poa_norm_wh - poa_eff_wh) / poa_norm_wh * 100.0) if poa_norm_wh > 1.0 else 0.0
    return (
        (poa_norm_wh / 1000.0, poa_stow_wh / 1000.0, poa_eff_wh / 1000.0, ws_loss, sn_loss, tot_loss),
        (stow_hours, daylight_stow_hours, stow_events, snow_covered_hours, max_snow_load),
        hourly_factor,
    )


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
    meridian_offset_deg = 0.0
    if longitude_deg is not None and time_zone_hours is not None:
        if isinstance(longitude_deg, bool) or isinstance(time_zone_hours, bool) or not (math.isfinite(float(longitude_deg)) and -180.0 <= float(longitude_deg) <= 180.0 and math.isfinite(float(time_zone_hours)) and -12.0 <= float(time_zone_hours) <= 14.0):
            raise ValueError("longitude_deg must be in [-180, 180] and time_zone_hours in [-12, 14]")
        meridian_offset_deg = float(longitude_deg) - 15.0 * float(time_zone_hours)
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

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "simulate_wind_stow_and_snow_rs"):
        energy, counts, factors = rs.simulate_wind_stow_and_snow_rs(
            float(latitude_deg), ghi, dhi, tamb, wind_vel,
            float(longitude_deg) if longitude_deg is not None else None,
            float(time_zone_hours) if time_zone_hours is not None else None,
            bool(is_tracker), float(tilt_deg), float(azimuth_deg), float(albedo),
            float(gcr), float(phi_max_deg), bool(backtracking),
            float(v_stow_enter_ms), float(v_stow_exit_ms), int(min_stow_hours), float(stow_angle_deg),
            snow_precip_mm, snow_depth_cm, float(snow_melt_temp_c), float(snow_slide_coeff), float(snow_density_kg_m3),
        )
        backend = "rust_wind_stow_snow"
    else:
        energy, counts, factors = _simulate_wind_stow_snow_py(
            float(latitude_deg), ghi, dhi, tamb, wind_vel,
            meridian_offset_deg,
            bool(is_tracker), float(tilt_deg), float(azimuth_deg), float(albedo),
            float(gcr), float(phi_max_deg), bool(backtracking),
            float(v_stow_enter_ms), float(v_stow_exit_ms), int(min_stow_hours), float(stow_angle_deg),
            snow_precip_mm, snow_depth_cm, float(snow_melt_temp_c), float(snow_slide_coeff), float(snow_density_kg_m3),
        )
        backend = "python_wind_stow_snow"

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
