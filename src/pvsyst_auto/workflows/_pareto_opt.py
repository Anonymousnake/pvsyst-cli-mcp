"""Full-Stack Pre-Design Multi-Objective Pareto Optimizer (v0.37.0).

Evaluates hundreds to thousands of PV + BESS pre-design candidates in parallel (`rayon`)
across 8,760h physics (Fixed Sheds / Single-Axis Tracker with backtracking & wind-stow /
East-West Dome with inter-dome shading + bifacial rear gain + Faiman thermal) and multi-year
(25y) pre-clipping PV degradation, inverter + grid clipping recovery, BESS fade & augmentation,
TOU/flat-tariff dispatch, and after-tax cash flows (LCOE / IRR / NPV / land density), extracting
the exact non-dominated Pareto Front with 1:1 pure-Python fallback under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bvh_surrogate import _DEG2RAD, generate_clear_sky_meteo

_BESS_DEG_ANNUAL: float = 0.025
_ARCH_TO_CODE: dict[str, int] = {
    "fixed_sheds": 0,
    "ground_sheds": 0,
    "single_axis_tracker": 1,
    "ground_tracker": 1,
    "east_west_dome": 2,
    "ground_dome": 2,
}
_CODE_TO_ARCH: tuple[str, ...] = ("fixed_sheds", "single_axis_tracker", "east_west_dome")


def _solar_vec_offset_py(lat_rad: float, h: int, meridian_offset_deg: float):
    day = ((h // 24) % 365) + 1.0
    hod = (h % 24) + 0.5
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


def _hay_davies_py(sun, sin_alt, g_ext, g_hor, d_hor, dni, pn, cos_beta, albedo, f_beam_shd, f_diff_shd):
    ca = max(0.0, min(1.0, sun[0] * pn[0] + sun[1] * pn[1] + sun[2] * pn[2]))
    ai = max(0.0, min(1.0, dni / max(1000.0, g_ext)))
    rb = min(5.0, ca / max(0.087, sin_alt))
    gd_iso = d_hor * (1.0 - ai) * 0.5 * (1.0 + cos_beta) * (1.0 - f_diff_shd)
    return max(0.0, (dni * ca + d_hor * ai * rb) * (1.0 - f_beam_shd) + gd_iso + albedo * g_hor * 0.5 * (1.0 - cos_beta))


def _solve_irr_py(cashflows: list[float], target_disc: float) -> float:
    if len(cashflows) < 2:
        return math.nan

    def _npv(r: float) -> float:
        s, df, inv = 0.0, 1.0, 1.0 / (1.0 + r)
        for cf in cashflows:
            s += cf * df
            df *= inv
        return s

    falling_roots: list[float] = []
    other_roots: list[float] = []
    prev_r = -0.90
    prev_v = _npv(prev_r)
    if math.isfinite(prev_v) and abs(prev_v) < 1e-9:
        other_roots.append(prev_r)
    for k in range(1, 121):
        r = (-0.90 + k * 0.025) if k <= 60 else (0.60 + (k - 60) * 0.075)
        v = _npv(r)
        if math.isfinite(prev_v) and math.isfinite(v):
            if abs(v) < 1e-9:
                if prev_v > 0.0:
                    falling_roots.append(r)
                else:
                    other_roots.append(r)
            elif prev_v != 0.0 and (prev_v > 0.0) != (v > 0.0):
                is_falling = prev_v > 0.0 and v < 0.0
                lo, hi, v_lo = prev_r, r, prev_v
                for _ in range(60):
                    mid = 0.5 * (lo + hi)
                    vm = _npv(mid)
                    if abs(vm) < 1e-9 or (hi - lo) < 1e-10:
                        lo = hi = mid
                        break
                    if (v_lo > 0.0) == (vm > 0.0):
                        lo, v_lo = mid, vm
                    else:
                        hi = mid
                root = 0.5 * (lo + hi)
                if is_falling:
                    falling_roots.append(root)
                else:
                    other_roots.append(root)
        prev_r, prev_v = r, v
    if falling_roots:
        return falling_roots[-1]
    if other_roots:
        return min(other_roots, key=lambda x: abs(x - target_disc))
    return math.nan


def _optimize_pareto_py(
    cand_tuples, latitude_deg, usable_site_area_m2, ghi, dhi, tamb, wind_vel, tariff_hourly,
    meridian_offset_deg, module_eff, bifaciality, albedo, dc_loss_frac, inv_eff, gamma_p_per_c,
    max_dc_kw, grid_export_limit_kw, v_stow_enter_ms, v_stow_exit_ms,
    bess_capex_per_kwh, bess_capex_per_kw, bess_opex_per_kwh_yr, bess_rte, bess_augment_year, bess_augment_frac,
    fixed_capex, project_life_years, discount_rate_pct, deg_y1_pct, deg_annual_pct, opex_escalation_pct, cit_rate_pct,
):
    n_h = len(ghi)
    ghi_f = [float(x) for x in ghi]
    dhi_f = [float(x) for x in dhi]
    tamb_f = [float(x) for x in tamb]
    wind_f = [float(x) for x in wind_vel]
    tar_f = [float(x) for x in tariff_hourly]
    for h in range(n_h):
        if not (math.isfinite(ghi_f[h]) and math.isfinite(dhi_f[h]) and math.isfinite(tamb_f[h]) and math.isfinite(wind_f[h]) and math.isfinite(tar_f[h])):
            raise ValueError(f"Non-finite weather or tariff value at hour {h}")
        if wind_f[h] < 0.0:
            raise ValueError(f"Negative wind_vel at hour {h}")

    lat_r = latitude_deg * _DEG2RAD
    stowed_arr = [False] * n_h
    stowed = False
    for h in range(n_h):
        wv = wind_f[h]
        if wv >= v_stow_enter_ms:
            stowed = True
        elif wv <= v_stow_exit_ms:
            stowed = False
        stowed_arr[h] = stowed

    solar = []
    for h in range(n_h):
        gh = max(0.0, ghi_f[h])
        dh = max(0.0, min(gh, dhi_f[h]))
        sun, sin_alt, g_ext = _solar_vec_offset_py(lat_r, h, meridian_offset_deg)
        dni = max(0.0, min(1200.0, (gh - dh) / sin_alt)) if (gh > 1.0 and sin_alt > 0.0175) else 0.0
        phi_true = math.atan2(sun[0], sun[2]) if sin_alt > 0.0175 else 0.0
        solar.append((sun, sin_alt, g_ext, gh, dh, dni, phi_true))

    sorted_tar = sorted(tar_f)
    inv_rte = 1.0 / max(0.5, bess_rte)
    q_low = sorted_tar[min(n_h - 1, n_h * 18 // 100)]
    q_high = sorted_tar[min(n_h - 1, n_h * 82 // 100)]
    if q_high > q_low * inv_rte + 1e-6 and q_high > 0.0:
        p_low, p_high = q_low, q_high
    else:
        p_min, p_max = sorted_tar[0], sorted_tar[-1]
        span = p_max - p_min
        p_low, p_high = p_min + 0.15 * span, p_max - 0.15 * span
    has_tou = p_high > 0.0 and p_high > p_low * inv_rte + 1e-6
    eta_one = math.sqrt(bess_rte)
    ann_scale = 8760.0 / n_h

    disc = discount_rate_pct / 100.0
    deg1 = deg_y1_pct / 100.0
    dega = deg_annual_pct / 100.0
    esc = opex_escalation_pct / 100.0
    cit = cit_rate_pct / 100.0
    phi_max_r = 55.0 * _DEG2RAD

    rows = []
    for ci, (arch, tilt_deg, az_deg, gcr, dc_ac, bess_hrs, bess_pr, cpx_kw, opx_kw) in enumerate(cand_tuples):
        dc_kw = usable_site_area_m2 * gcr * module_eff
        if max_dc_kw > 0.0 and dc_kw > max_dc_kw:
            dc_kw = max_dc_kw
        ac_kw = dc_kw / dc_ac
        grid_cap_kw = min(ac_kw, grid_export_limit_kw) if grid_export_limit_kw > 0.0 else ac_kw
        if bess_hrs > 1e-6 and bess_pr > 1e-6:
            pcs = ac_kw * bess_pr
            kwh = pcs * bess_hrs
            bess_pcs_kw, bess_kwh = (pcs, kwh) if (kwh > 1e-3 and pcs > 1e-3) else (0.0, 0.0)
        else:
            bess_pcs_kw, bess_kwh = 0.0, 0.0
        use_bess = bess_kwh > 1e-3 and bess_pcs_kw > 1e-3

        tilt_r, az_r = tilt_deg * _DEG2RAD, az_deg * _DEG2RAD
        sin_b, cos_b = math.sin(tilt_r), math.cos(tilt_r)
        pn_fix = (-math.sin(az_r) * sin_b, -math.cos(az_r) * sin_b, cos_b)
        az_e, az_w = (az_deg - 90.0) * _DEG2RAD, (az_deg + 90.0) * _DEG2RAD
        sin_ae, cos_ae = math.sin(az_e), math.cos(az_e)
        sin_aw, cos_aw = math.sin(az_w), math.cos(az_w)
        pn_e = (-sin_ae * sin_b, -cos_ae * sin_b, cos_b)
        pn_w = (-sin_aw * sin_b, -cos_aw * sin_b, cos_b)
        d_ridge = max(cos_b, 2.0 / gcr - cos_b)
        f_diff_dome = 0.5 * (1.0 - math.cos(math.atan(sin_b / d_ridge)))
        bifi_f = (bifaciality * albedo * 0.20 * max(0.1, 1.0 - gcr * 0.5)) if arch == 2 else (bifaciality * albedo * 0.55 * max(0.15, 1.0 - gcr * 0.65))

        p_ac_unc_base = [0.0] * n_h
        for h in range(n_h):
            sun, sin_alt, g_ext, gh, dh, dni, phi_true = solar[h]
            if gh > 1.0 and sin_alt > 0.0175:
                if arch == 0:
                    sp = max(0.0, -sun[0] * math.sin(az_r) - sun[1] * math.cos(az_r))
                    if sp > 1e-4:
                        shd_len = cos_b + sin_b / max(0.02, sin_alt / sp)
                        f_shd = max(0.0, min(1.0, 1.0 - 1.0 / max(1e-6, gcr * shd_len)))
                    else:
                        f_shd = 0.0
                    g_poa = _hay_davies_py(sun, sin_alt, g_ext, gh, dh, dni, pn_fix, cos_b, albedo, f_shd, 0.0)
                elif arch == 1:
                    if stowed_arr[h]:
                        phi_use = 0.0
                    else:
                        phi_use = max(-phi_max_r, min(phi_max_r, phi_true))
                        cos_pt = abs(math.cos(phi_true))
                        if cos_pt < gcr:
                            bt_d = math.acos(max(-1.0, min(1.0, cos_pt / gcr)))
                            phi_use = max(-phi_max_r, min(phi_max_r, phi_true - (1.0 if phi_true >= 0.0 else -1.0) * bt_d))
                    g_poa = _hay_davies_py(sun, sin_alt, g_ext, gh, dh, dni, (math.sin(phi_use), 0.0, math.cos(phi_use)), math.cos(phi_use), albedo, 0.0, 0.0)
                else:
                    sp_e = max(0.0, -sun[0] * sin_ae - sun[1] * cos_ae)
                    if sp_e > 1e-4 and tilt_r > 1e-6:
                        tp = sin_alt / sp_e
                        f_shd_e = max(0.0, min(1.0, (sin_b - d_ridge * tp) / (sin_b + cos_b * tp)))
                    else:
                        f_shd_e = 0.0
                    sp_w = max(0.0, -sun[0] * sin_aw - sun[1] * cos_aw)
                    if sp_w > 1e-4 and tilt_r > 1e-6:
                        tp = sin_alt / sp_w
                        f_shd_w = max(0.0, min(1.0, (sin_b - d_ridge * tp) / (sin_b + cos_b * tp)))
                    else:
                        f_shd_w = 0.0
                    ge = _hay_davies_py(sun, sin_alt, g_ext, gh, dh, dni, pn_e, cos_b, albedo, f_shd_e, f_diff_dome)
                    gw = _hay_davies_py(sun, sin_alt, g_ext, gh, dh, dni, pn_w, cos_b, albedo, f_shd_w, f_diff_dome)
                    g_poa = 0.5 * (ge + gw)
            else:
                g_poa = 0.0

            g_eff = g_poa + gh * bifi_f
            if g_eff > 1.0:
                t_cell = tamb_f[h] + g_eff / (25.0 + 6.84 * wind_f[h])
                tf = max(0.6, min(1.15, 1.0 + gamma_p_per_c * (t_cell - 25.0)))
                p_ac_unc_base[h] = dc_kw * (g_eff / 1000.0) * tf * (1.0 - dc_loss_frac) * inv_eff

        nz_pairs = [(p, tar_f[h]) for h, p in enumerate(p_ac_unc_base) if p > 0.0] if not use_bess else []
        capex_tot = dc_kw * cpx_kw + fixed_capex + bess_kwh * bess_capex_per_kwh + bess_pcs_kw * bess_capex_per_kw
        opex_y1 = dc_kw * opx_kw + bess_kwh * bess_opex_per_kwh_yr
        depr = capex_tot / project_life_years
        cfs = [-capex_tot]
        pv_cost, pv_en, npv = capex_tot, 0.0, -capex_tot
        y1_exp_kwh = y1_clip_kwh = 0.0

        for yr in range(1, project_life_years + 1):
            pv_deg_f = (1.0 - deg1) * ((1.0 - dega) ** (yr - 1))
            exp_yr = clip_yr = rev_yr = 0.0
            if not use_bess:
                for p_b, pr in nz_pairs:
                    p_unc = p_b * pv_deg_f
                    p_inv = ac_kw if p_unc > ac_kw else p_unc
                    p_exp = grid_cap_kw if p_inv > grid_cap_kw else p_inv
                    exp_yr += p_exp
                    d_clip = p_unc - p_exp
                    if d_clip > 0.0:
                        clip_yr += d_clip
                    rev_yr += p_exp * pr
            else:
                base_soh = (1.0 - _BESS_DEG_ANNUAL) ** (yr - 1)
                aug_soh = (bess_augment_frac * ((1.0 - _BESS_DEG_ANNUAL) ** (yr - bess_augment_year))) if (bess_augment_year >= 1 and yr >= bess_augment_year and bess_augment_frac > 0.0) else 0.0
                cap_yr = bess_kwh * min(1.0, base_soh + aug_soh)
                soc_min, soc_max = 0.10 * cap_yr, 0.90 * cap_yr
                soc = soc_min
                for h in range(n_h):
                    p_unc = p_ac_unc_base[h] * pv_deg_f
                    p_inv = ac_kw if p_unc > ac_kw else p_unc
                    p_inv_clip = p_unc - p_inv if p_unc > p_inv else 0.0
                    p_exp = grid_cap_kw if p_inv > grid_cap_kw else p_inv
                    p_grid_curt = p_inv - p_exp if p_inv > p_exp else 0.0
                    p_avail_clip = p_inv_clip + p_grid_curt
                    p_clip_h = p_avail_clip
                    price = tar_f[h]
                    pcs_rem = bess_pcs_kw
                    charged = False
                    if p_avail_clip > 1e-6 and soc < soc_max:
                        chg = min(p_avail_clip, pcs_rem, (soc_max - soc) / eta_one)
                        if chg > 0.0:
                            soc += chg * eta_one
                            pcs_rem -= chg
                            p_clip_h = max(0.0, p_clip_h - chg)
                            charged = True
                    if has_tou:
                        if price <= p_low and p_exp > 1e-6 and pcs_rem > 1e-6 and soc < soc_max:
                            chg = min(p_exp, pcs_rem, (soc_max - soc) / eta_one)
                            if chg > 0.0:
                                soc += chg * eta_one
                                p_exp -= chg
                        elif not charged and price >= p_high and price > 0.0 and soc > soc_min and p_exp < grid_cap_kw:
                            head = min(grid_cap_kw - p_exp, pcs_rem)
                            dis = min(head, (soc - soc_min) * eta_one)
                            if dis > 0.0:
                                soc -= dis / eta_one
                                p_exp += dis
                    elif not charged and price > 0.0 and soc > soc_min and p_exp < grid_cap_kw:
                        head = min(grid_cap_kw - p_exp, pcs_rem)
                        dis = min(head, (soc - soc_min) * eta_one)
                        if dis > 0.0:
                            soc -= dis / eta_one
                            p_exp += dis
                    exp_yr += p_exp
                    clip_yr += p_clip_h
                    rev_yr += p_exp * price

            exp_yr *= ann_scale
            clip_yr *= ann_scale
            rev_yr *= ann_scale
            if yr == 1:
                y1_exp_kwh, y1_clip_kwh = exp_yr, clip_yr

            op_yr = opex_y1 * ((1.0 + esc) ** (yr - 1))
            aug = (bess_augment_frac * bess_kwh * bess_capex_per_kwh) if (use_bess and bess_augment_year == yr and bess_augment_frac > 0.0) else 0.0
            ebt = rev_yr - op_yr - depr
            tax = ebt * cit if ebt > 0.0 else 0.0
            cf = rev_yr - op_yr - tax - aug
            df = (1.0 + disc) ** (-yr)
            pv_cost += (op_yr + aug) * df
            pv_en += exp_yr * df
            npv += cf * df
            cfs.append(cf)

        lcoe = pv_cost / pv_en if pv_en > 1e-6 else math.inf
        irr_raw = _solve_irr_py(cfs, disc)
        irr_pct = irr_raw * 100.0 if math.isfinite(irr_raw) else -100.0
        spec_y = y1_exp_kwh / dc_kw if dc_kw > 1e-6 else 0.0
        rows.append([ci, dc_kw, ac_kw, bess_kwh, y1_exp_kwh / 1000.0, y1_clip_kwh / 1000.0, spec_y, lcoe, irr_pct, npv, capex_tot, 1])

    front = []
    for i in range(len(rows)):
        li, ii, ni = rows[i][7], rows[i][8], rows[i][9]
        dom = False
        for j in range(len(rows)):
            if i == j:
                continue
            lj, ij, nj = rows[j][7], rows[j][8], rows[j][9]
            if lj <= li + 1e-9 and ij >= ii - 1e-9 and nj >= ni - 1e-6 and (lj < li - 1e-9 or ij > ii + 1e-9 or nj > ni + 1e-6):
                dom = True
                break
        if not dom:
            rows[i][11] = 0
            front.append(i)
    front.sort(key=lambda idx: (rows[idx][7], -rows[idx][8], idx))
    return [tuple(r) for r in rows], front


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
    meridian_offset_deg = 0.0
    lon_opt: float | None = None
    tz_opt: float | None = None
    if longitude_deg is not None and time_zone_hours is not None:
        lon_opt = _check_num(longitude_deg, "longitude_deg", -180.0, 180.0)
        tz_opt = _check_num(time_zone_hours, "time_zone_hours", -12.0, 14.0)
        meridian_offset_deg = lon_opt - 15.0 * tz_opt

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
        ghi, dhi, tamb = generate_clear_sky_meteo(lat_f, n_hours=8760)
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

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "optimize_predesign_pareto_rs"):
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
    else:
        rows, front_idx = _optimize_pareto_py(
            cand_tuples, lat_f, area_f,
            ghi, dhi, tamb, wind_vel, tariff_hourly, meridian_offset_deg,
            mod_eff_f, bifi_f, alb_f, dcl_f, inve_f, gam_f, max_dc_f, grid_lim_f,
            v_ent_f, v_ext_f,
            b_cpx_e, b_cpx_p, b_opx, b_rte, bess_augment_year, b_aug_f,
            fix_cpx, project_life_years, disc_f, deg1_f, dega_f, esc_f, cit_f,
        )
        backend = "python_pareto_predesign"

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
