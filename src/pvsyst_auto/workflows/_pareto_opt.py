"""Full-Stack Pre-Design Multi-Objective Pareto Optimizer.

Evaluates hundreds to thousands of PV + BESS pre-design candidates in parallel (`rayon`)
across 8,760h physics (Fixed Sheds / Single-Axis Tracker with backtracking & wind-stow /
East-West Dome with inter-dome shading + bifacial rear gain + Faiman thermal) and multi-year
(25y) pre-clipping PV degradation, inverter + grid clipping recovery, BESS fade & augmentation,
TOU/flat-tariff dispatch, and after-tax cash flows (LCOE / IRR / NPV / land density), extracting
the exact non-dominated Pareto Front via the native Rust core.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo

_ARCH_TO_CODE: dict[str, int] = {
    "fixed_sheds": 0,
    "ground_sheds": 0,
    "single_axis_tracker": 1,
    "ground_tracker": 1,
    "east_west_dome": 2,
    "ground_dome": 2,
}
_CODE_TO_ARCH: tuple[str, ...] = ("fixed_sheds", "single_axis_tracker", "east_west_dome")


def _check_num(val: Any, name: str, lo: float | None = None, hi: float | None = None, *, strict_lo: bool = False) -> float:
    if isinstance(val, bool):
        raise ValueError(f"{name} must be numeric, not bool")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite")
    if lo is not None and (f <= lo if strict_lo else f < lo):
        raise ValueError(f"{name} out of range")
    if hi is not None and f > hi:
        raise ValueError(f"{name} out of range")
    return f


def optimize_predesign_pareto(
    *,
    candidates: list[dict[str, Any]],
    latitude_deg: float,
    usable_site_area_m2: float,
    ghi: list[float] | None = None,
    dhi: list[float] | None = None,
    tamb: list[float] | None = None,
    wind_vel: list[float] | None = None,
    tariff_hourly: list[float] | None = None,
    flat_tariff_per_kwh: float = 0.08,
    longitude_deg: float | None = None,
    time_zone_hours: float | None = None,
    module_eff: float = 0.215,
    bifaciality: float = 0.75,
    albedo: float = 0.22,
    dc_loss_frac: float = 0.06,
    inv_eff: float = 0.985,
    gamma_p_per_c: float = -0.0032,
    max_dc_kw: float = 0.0,
    grid_export_limit_kw: float = 0.0,
    v_stow_enter_ms: float = 15.0,
    v_stow_exit_ms: float = 12.0,
    bess_capex_per_kwh: float = 180.0,
    bess_capex_per_kw: float = 60.0,
    bess_opex_per_kwh_yr: float = 4.0,
    bess_rte: float = 0.88,
    bess_augment_year: int = 12,
    bess_augment_frac: float = 0.35,
    fixed_capex: float = 0.0,
    project_life_years: int = 25,
    discount_rate_pct: float = 7.0,
    deg_y1_pct: float = 1.0,
    deg_annual_pct: float = 0.4,
    opex_escalation_pct: float = 2.0,
    cit_rate_pct: float = 25.0,
    top_k: int = 10,
) -> dict[str, Any]:
    """Evaluate PV + BESS pre-design candidate grids in parallel and extract the non-dominated Pareto Front."""
    if not candidates:
        raise ValueError("candidates must be non-empty")
    lat_f = _check_num(latitude_deg, "latitude_deg", -89.0, 89.0)
    area_f = _check_num(usable_site_area_m2, "usable_site_area_m2", 0.0, strict_lo=True)
    if (longitude_deg is None) != (time_zone_hours is None):
        raise ValueError("Provide both longitude_deg and time_zone_hours or omit both")
    lon_opt: float | None = None
    tz_opt: float | None = None
    if longitude_deg is not None and time_zone_hours is not None:
        lon_opt = _check_num(longitude_deg, "longitude_deg", -180.0, 180.0)
        tz_opt = _check_num(time_zone_hours, "time_zone_hours", -12.0, 14.0)

    mod_eff_f = _check_num(module_eff, "module_eff", 0.05, 0.45)
    bifi_f = _check_num(bifaciality, "bifaciality", 0.0, 1.0)
    alb_f = _check_num(albedo, "albedo", 0.0, 1.0)
    dcl_f = _check_num(dc_loss_frac, "dc_loss_frac", 0.0, 0.5)
    inve_f = _check_num(inv_eff, "inv_eff", 0.7, 1.0)
    gam_f = _check_num(gamma_p_per_c, "gamma_p_per_c", -0.01, 0.0)
    max_dc_f = _check_num(max_dc_kw, "max_dc_kw", 0.0)
    grid_lim_f = _check_num(grid_export_limit_kw, "grid_export_limit_kw", 0.0)
    v_ent_f = _check_num(v_stow_enter_ms, "v_stow_enter_ms", 0.0, strict_lo=True)
    v_ext_f = _check_num(v_stow_exit_ms, "v_stow_exit_ms", 0.0, v_ent_f)
    b_cpx_e = _check_num(bess_capex_per_kwh, "bess_capex_per_kwh", 0.0)
    b_cpx_p = _check_num(bess_capex_per_kw, "bess_capex_per_kw", 0.0)
    b_opx = _check_num(bess_opex_per_kwh_yr, "bess_opex_per_kwh_yr", 0.0)
    b_rte = _check_num(bess_rte, "bess_rte", 0.5, 1.0)
    if isinstance(bess_augment_year, bool) or not isinstance(bess_augment_year, int) or bess_augment_year < 0:
        raise ValueError("bess_augment_year must be a non-negative integer")
    b_aug_f = _check_num(bess_augment_frac, "bess_augment_frac", 0.0, 1.0)
    fix_cpx = _check_num(fixed_capex, "fixed_capex", 0.0)
    if isinstance(project_life_years, bool) or not isinstance(project_life_years, int) or not (1 <= project_life_years <= 50):
        raise ValueError("project_life_years must be an integer in [1, 50]")
    disc_f = _check_num(discount_rate_pct, "discount_rate_pct", 0.0, 50.0)
    deg1_f = _check_num(deg_y1_pct, "deg_y1_pct", 0.0, 15.0)
    dega_f = _check_num(deg_annual_pct, "deg_annual_pct", 0.0, 10.0)
    esc_f = _check_num(opex_escalation_pct, "opex_escalation_pct", -10.0, 20.0)
    cit_f = _check_num(cit_rate_pct, "cit_rate_pct", 0.0, 60.0)
    flat_tar_f = _check_num(flat_tariff_per_kwh, "flat_tariff_per_kwh")

    if ghi is None:
        ghi, dhi, tamb = generate_clear_sky_meteo(
            lat_f, n_hours=8760, longitude_deg=lon_opt, timezone_offset_h=tz_opt,
        )
    n_h = len(ghi)
    if n_h == 0 or dhi is None or tamb is None or len(dhi) != n_h or len(tamb) != n_h:
        raise ValueError("ghi, dhi, tamb must have matching non-zero length")
    if wind_vel is None:
        wind_vel = [3.5] * n_h
    if tariff_hourly is None:
        tariff_hourly = [flat_tar_f] * n_h
    if len(wind_vel) != n_h or len(tariff_hourly) != n_h:
        raise ValueError("wind_vel and tariff_hourly must match ghi length")

    cand_tuples: list[tuple[int, float, float, float, float, float, float, float, float]] = []
    for ci, c in enumerate(candidates):
        arch_raw = str(c.get("architecture", "fixed_sheds")).strip().lower()
        if arch_raw not in _ARCH_TO_CODE:
            raise ValueError(f"Unknown architecture {arch_raw!r} at candidate {ci}")
        arch_code = _ARCH_TO_CODE[arch_raw]
        tilt = _check_num(c.get("tilt_deg", 20.0), "tilt_deg", 0.0, 85.0)
        az = _check_num(c.get("azimuth_deg", 0.0), "azimuth_deg", -180.0, 180.0)
        gcr = _check_num(c.get("gcr", 0.42 if arch_code == 0 else (0.35 if arch_code == 1 else 0.72)), "gcr", 0.10, 0.92)
        dc_ac = _check_num(c.get("dc_ac_ratio", 1.25), "dc_ac_ratio", 0.6, 3.0)
        bh = _check_num(c.get("bess_hours", 0.0), "bess_hours", 0.0, 12.0)
        bpr = _check_num(c.get("bess_power_ratio", 0.0), "bess_power_ratio", 0.0, 2.0)
        cpx = _check_num(c.get("capex_per_kw_dc", 520.0 if arch_code == 0 else (580.0 if arch_code == 1 else 490.0)), "capex_per_kw_dc", 0.0, strict_lo=True)
        opx = _check_num(c.get("opex_per_kw_yr", 9.0 if arch_code != 1 else 12.0), "opex_per_kw_yr", 0.0)
        cand_tuples.append((arch_code, tilt, az, gcr, dc_ac, bh, bpr, cpx, opx))

    rs = require_rust_core()
    rows, front_idx = rs.optimize_predesign_pareto_rs(
        cand_tuples, lat_f, area_f,
        ghi, dhi, tamb, wind_vel, tariff_hourly,
        lon_opt, tz_opt,
        mod_eff_f, bifi_f, alb_f, dcl_f, inve_f, gam_f, max_dc_f, grid_lim_f,
        v_ent_f, v_ext_f,
        b_cpx_e, b_cpx_p, b_opx, b_rte, bess_augment_year, b_aug_f,
        fix_cpx, project_life_years, disc_f, deg1_f, dega_f, esc_f, cit_f,
    )
    backend = "rust_pareto_predesign"

    def _fmt(row: tuple[Any, ...]) -> dict[str, Any]:
        ci = int(row[0])
        ct = cand_tuples[ci]
        dc_kw = float(row[1])
        return {
            "candidate_index": ci,
            "architecture": _CODE_TO_ARCH[ct[0]],
            "tilt_deg": ct[1],
            "azimuth_deg": ct[2],
            "gcr": ct[3],
            "dc_ac_ratio": ct[4],
            "bess_hours": ct[5],
            "bess_power_ratio": ct[6],
            "installed_dc_kw": round(dc_kw, 2),
            "installed_ac_kw": round(float(row[2]), 2),
            "bess_kwh": round(float(row[3]), 2),
            "mwp_per_ha": round((dc_kw / 1000.0) / (area_f / 10000.0), 4),
            "y1_export_mwh": round(float(row[4]), 2),
            "y1_clipped_mwh": round(float(row[5]), 2),
            "specific_yield_kwh_kwp": round(float(row[6]), 2),
            "lcoe": round(float(row[7]), 5),
            "irr_pct": round(float(row[8]), 3),
            "npv": round(float(row[9]), 2),
            "capex_total": round(float(row[10]), 2),
            "pareto_rank": int(row[11]),
        }

    formatted = [_fmt(r) for r in rows]
    pareto_front = [formatted[i] for i in front_idx]
    # Select champions using raw unrounded metrics so rounding can never select a dominated candidate
    best_lcoe_idx = min(range(len(rows)), key=lambda i: (rows[i][7], -rows[i][8], -rows[i][9], i))
    best_irr_idx = min(range(len(rows)), key=lambda i: (-rows[i][8], rows[i][7], -rows[i][9], i))
    best_npv_idx = min(range(len(rows)), key=lambda i: (-rows[i][9], rows[i][7], -rows[i][8], i))
    return {
        "backend": backend,
        "evaluated_count": len(formatted),
        "pareto_front_count": len(pareto_front),
        "pareto_front": pareto_front[: max(1, int(top_k))],
        "champions": {
            "min_lcoe": formatted[best_lcoe_idx],
            "max_irr": formatted[best_irr_idx],
            "max_npv": formatted[best_npv_idx],
        },
        "all_candidates": formatted,
    }
