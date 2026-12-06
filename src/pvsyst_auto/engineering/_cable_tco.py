"""8,760h Dynamic Thermal Cable Power-Flow & 25-Year TCO Economic Sizing Engine (v0.32.0).

Uses `rayon`-parallel Rust ``optimize_cable_tco_8760_rs`` with exact 1:1 pure-Python fallback under
``PVSYST_DISABLE_RUST=1``. Evaluates dynamic conductor temperature (solar heating / soil thermal
resistivity + 1st-order thermal inertia + AC skin/proximity factor), signed lagging/leading PF
voltage-rise vs sag, and 25-year TCO across standard IEC 60228 sizes.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_SQRT3 = math.sqrt(3.0)

_IEC_SECTIONS: tuple[tuple[float, float, float, float, float], ...] = (
    (4.0, 44.0, 34.0, 0.95, 0.65),
    (6.0, 57.0, 44.0, 1.35, 0.85),
    (10.0, 79.0, 61.0, 2.15, 1.25),
    (16.0, 107.0, 83.0, 3.20, 1.80),
    (25.0, 142.0, 110.0, 4.85, 2.55),
    (35.0, 176.0, 136.0, 6.60, 3.35),
    (50.0, 219.0, 169.0, 9.20, 4.50),
    (70.0, 279.0, 215.0, 12.80, 6.10),
    (95.0, 338.0, 261.0, 17.20, 8.00),
    (120.0, 392.0, 303.0, 21.60, 9.90),
    (150.0, 449.0, 347.0, 26.80, 12.10),
    (185.0, 513.0, 396.0, 32.90, 14.80),
    (240.0, 603.0, 466.0, 42.50, 18.90),
    (300.0, 691.0, 534.0, 53.00, 23.40),
    (400.0, 815.0, 630.0, 70.50, 30.80),
    (500.0, 932.0, 720.0, 88.00, 38.20),
    (630.0, 1068.0, 825.0, 110.50, 47.80),
)


def _ac_skin_prox_factor(mm2: float, is_3ph: bool) -> float:
    if not is_3ph or mm2 < 120.0:
        return 1.0
    if mm2 < 240.0:
        return 1.015
    if mm2 < 400.0:
        return 1.035
    return 1.065


def _eval_feeder_section_py(
    f: tuple[float, float, float, float, bool, bool, int, float, float, float, int, float],
    mm2: float,
    base_amp_air: float,
    unit_usd_m: float,
    load_frac: list[float],
    tamb: list[float],
    ghi: list[float],
    tamb_mean: float,
    derating: float,
    soil_rho_km_w: float,
    annual_scale: float,
    pv_factor: float,
) -> tuple[float, float, float, float, float, float, float, int, bool]:
    len_1w, i_rated, i_design_in, v_nom, is_3ph, is_al, par_raw, pf_raw, x_km, max_vd_pct, burial_mode, min_sec = f
    par = float(max(1, par_raw))
    rho_20 = 0.028264 if is_al else 0.017241
    alpha_20 = 0.00403 if is_al else 0.00393
    k_ph = 3.0 if is_3ph else 2.0
    conductors_total = (3.0 if is_3ph else 2.0) * par
    soil_factor = max(0.5, min(3.0, soil_rho_km_w)) if burial_mode == 1 else 1.0
    install_amp_factor = (0.88 / math.sqrt(soil_factor)) if burial_mode == 1 else 1.0
    iz_derated = max(1e-3, base_amp_air * install_amp_factor * derating * par)
    dt_max = 50.0
    alpha_th = (1.0 - math.exp(-1.0 / 1.8)) if burial_mode == 1 else (1.0 - math.exp(-1.0 / 0.4))

    cos_phi = max(0.5, min(1.0, abs(pf_raw)))
    sin_phi = math.sqrt(max(0.0, 1.0 - cos_phi * cos_phi)) * (-1.0 if pf_raw < 0.0 else 1.0)
    x_total = (x_km * 1e-3) * len_1w / par
    k_ac = _ac_skin_prox_factor(mm2, is_3ph)
    r20_1way = rho_20 * k_ac * len_1w / (mm2 * par)

    sample_loss_kwh = 0.0
    max_vd_abs = 0.0
    max_temp = -100.0
    overv_hours = 0
    i_peak = 0.0
    t_cond_state = (0.65 * tamb[0] + 0.35 * tamb_mean) if burial_mode == 1 else tamb[0]

    for lf_raw, ta, g_raw in zip(load_frac, tamb, ghi):
        lf = max(0.0, lf_raw)
        i_h = i_rated * lf
        if i_h > i_peak:
            i_peak = i_h
        g = max(0.0, g_raw)
        lr = i_h / iz_derated
        if burial_mode == 1:
            t_soil = 0.65 * ta + 0.35 * tamb_mean
            t_ss = t_soil + dt_max * lr * lr * soil_factor
        else:
            t_ss = ta + 0.015 * g + dt_max * lr * lr
        t_cond_state += (t_ss - t_cond_state) * alpha_th
        if t_cond_state > max_temp:
            max_temp = t_cond_state
        if i_h <= 1e-9:
            continue
        r_h = r20_1way * max(0.5, 1.0 + alpha_20 * (t_cond_state - 20.0))
        sample_loss_kwh += (k_ph * i_h * i_h * r_h) * 1e-3
        if is_3ph:
            dv_signed = 100.0 * _SQRT3 * i_h * (r_h * cos_phi + x_total * sin_phi) / v_nom
        else:
            dv_signed = 100.0 * 2.0 * i_h * r_h / v_nom
        vd_mag = abs(dv_signed)
        if vd_mag > max_vd_abs:
            max_vd_abs = vd_mag
        if dv_signed > max_vd_pct + 1e-9:
            overv_hours += 1

    annual_loss_kwh = sample_loss_kwh * annual_scale
    i_design = max(i_design_in, max(i_peak, i_rated) * 1.25)
    min_ok = mm2 + 1e-9 >= min_sec
    amp_ok = iz_derated >= i_design - 1e-9 and max_temp <= 90.0 + 1e-6
    vd_ok = max_vd_abs <= max_vd_pct + 1e-9
    capex_usd = unit_usd_m * len_1w * conductors_total
    pv_loss_usd = annual_loss_kwh * pv_factor
    return (mm2, annual_loss_kwh, max_vd_abs, max_temp, capex_usd, pv_loss_usd, capex_usd + pv_loss_usd, overv_hours, min_ok and amp_ok and vd_ok)


def _optimize_tco_py(
    feeders: list[tuple[float, float, float, float, bool, bool, int, float, float, float, int, float]],
    load_frac: list[float],
    tamb: list[float],
    ghi: list[float],
    derating: float,
    soil_rho_km_w: float,
    electricity_price_usd_kwh: float,
    discount_rate: float,
    project_life_years: int,
    annual_degradation: float,
) -> list[tuple[Any, Any, float]]:
    n_h = len(load_frac)
    tamb_mean = sum(tamb) / n_h
    annual_scale = 8760.0 / n_h
    pv_mult = sum(((1.0 - annual_degradation) ** (yr - 1)) ** 2 / ((1.0 + discount_rate) ** yr) for yr in range(1, project_life_years + 1))
    pv_factor = electricity_price_usd_kwh * pv_mult

    out = []
    for f in feeders:
        is_al, min_sec = f[5], f[11]
        evals = [
            _eval_feeder_section_py(f, mm2, al_a if is_al else cu_a, al_p if is_al else cu_p, load_frac, tamb, ghi, tamb_mean, derating, soil_rho_km_w, annual_scale, pv_factor)
            for mm2, cu_a, al_a, cu_p, al_p in _IEC_SECTIONS
            if mm2 + 1e-9 >= min_sec
        ]
        if not evals:
            mm2, cu_a, al_a, cu_p, al_p = _IEC_SECTIONS[-1]
            ev = _eval_feeder_section_py(f, mm2, al_a if is_al else cu_a, al_p if is_al else cu_p, load_frac, tamb, ghi, tamb_mean, derating, soil_rho_km_w, annual_scale, pv_factor)
            out.append((ev, ev, 0.0))
            continue
        baseline = next((e for e in evals if e[8]), evals[-1])
        any_ok = any(e[8] for e in evals)
        optimal = baseline
        for ev in evals:
            if any_ok and not ev[8]:
                continue
            if ev[6] < optimal[6] - 1e-6:
                optimal = ev
        out.append((baseline, optimal, max(0.0, baseline[6] - optimal[6])))
    return out


def _default_solar_load_profile(n_hours: int = 8760) -> tuple[list[float], list[float], list[float]]:
    lf, ta, gh = [], [], []
    for h in range(n_hours):
        day = (h // 24) % 365
        hr = h % 24
        seas = 0.85 + 0.15 * math.sin(2.0 * math.pi * (day - 80) / 365.0)
        if 6 <= hr <= 18:
            elev = math.sin(math.pi * (hr - 6) / 12.0)
            g = 960.0 * seas * (elev ** 1.25)
            f = min(1.0, (g / 980.0) * 1.02)
        else:
            g, f = 0.0, 0.0
        t = 18.0 + 10.0 * math.sin(2.0 * math.pi * (day - 105) / 365.0) + 6.0 * math.sin(math.pi * (hr - 9) / 12.0)
        lf.append(f)
        ta.append(t)
        gh.append(g)
    return lf, ta, gh


def optimize_cable_tco_8760(
    *,
    feeders: list[dict[str, Any]],
    load_frac_8760: list[float] | None = None,
    tamb_8760: list[float] | None = None,
    ghi_8760: list[float] | None = None,
    derating: float = 0.80,
    soil_rho_km_w: float = 1.2,
    electricity_price_usd_kwh: float = 0.06,
    discount_rate: float = 0.06,
    project_life_years: int = 25,
    annual_degradation: float = 0.004,
) -> dict[str, Any]:
    """Run 8,760h dynamic thermal cable power-flow & 25-year TCO economic cross-section optimization."""
    if not feeders:
        return {"enabled": False, "backend": "none", "feeder_count": 0, "feeders": []}

    if load_frac_8760 is None or tamb_8760 is None or ghi_8760 is None:
        d_lf, d_ta, d_gh = _default_solar_load_profile(len(load_frac_8760) if load_frac_8760 else 8760)
        lf = list(load_frac_8760) if load_frac_8760 is not None else d_lf
        ta = list(tamb_8760) if tamb_8760 is not None else d_ta
        gh = list(ghi_8760) if ghi_8760 is not None else d_gh
    else:
        lf, ta, gh = list(load_frac_8760), list(tamb_8760), list(ghi_8760)

    n_h = len(lf)
    if n_h == 0 or len(ta) != n_h or len(gh) != n_h:
        raise ValueError("load_frac_8760, tamb_8760, and ghi_8760 must have matching non-zero length")
    for h in range(n_h):
        if not (math.isfinite(float(lf[h])) and math.isfinite(float(ta[h])) and math.isfinite(float(gh[h]))):
            raise ValueError(f"non-finite hourly sample at index {h}")
    if not math.isfinite(derating) or not (0.2 <= derating <= 1.2):
        raise ValueError("derating must be finite in [0.2, 1.2]")
    if not math.isfinite(soil_rho_km_w) or not (0.4 <= soil_rho_km_w <= 3.5):
        raise ValueError("soil_rho_km_w must be finite in [0.4, 3.5]")
    if not math.isfinite(electricity_price_usd_kwh) or electricity_price_usd_kwh < 0.0:
        raise ValueError("electricity_price_usd_kwh must be finite >= 0")
    if not math.isfinite(discount_rate) or not (-0.05 <= discount_rate <= 0.5):
        raise ValueError("discount_rate must be finite in [-0.05, 0.5]")
    if isinstance(project_life_years, bool) or not isinstance(project_life_years, int) or not (1 <= project_life_years <= 50):
        raise ValueError("project_life_years must be an integer in 1..50")
    if not math.isfinite(annual_degradation) or not (0.0 <= annual_degradation <= 0.05):
        raise ValueError("annual_degradation must be finite in [0, 0.05]")

    tuples = []
    labels = []
    for idx, f in enumerate(feeders):
        len_1w = float(f["length_1way_m"])
        i_rated = float(f["i_rated_a"])
        i_des = float(f.get("i_design_a", 0.0))
        v_nom = float(f["v_nom_v"])
        is_3ph = bool(f.get("is_three_phase", False))
        metal = str(f.get("metal", "Copper")).strip().lower()
        is_al = metal in ("aluminium", "aluminum", "al")
        par = int(f.get("parallel_runs", 1))
        pf = float(f.get("power_factor", 1.0))
        x_km = float(f.get("x_ohm_per_km", 0.08 if is_3ph else 0.0))
        max_vd = float(f.get("max_vdrop_pct", 1.5 if not is_3ph else 2.0))
        b_mode = 1 if str(f.get("burial_mode", "direct_buried")).lower() in ("buried", "direct_buried", "trench") else 0
        min_sec = float(f.get("min_section_mm2", 4.0 if not is_3ph else 16.0))
        if not all(math.isfinite(v) for v in (len_1w, i_rated, i_des, v_nom, pf, x_km, max_vd, min_sec)) or len_1w <= 0.0 or i_rated <= 0.0 or i_des < 0.0 or v_nom <= 0.0 or par <= 0 or abs(pf) < 0.5 or abs(pf) > 1.0 or x_km < 0.0 or max_vd <= 0.0 or min_sec < 0.0:
            raise ValueError(f"feeders[{idx}] has invalid electrical parameters")
        tuples.append((len_1w, i_rated, i_des, v_nom, is_3ph, is_al, par, pf, x_km, max_vd, b_mode, min_sec))
        labels.append(str(f.get("id") or f"FDR-{idx + 1:03d}"))

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "optimize_cable_tco_8760_rs"):
        raw = rs.optimize_cable_tco_8760_rs(
            tuples, lf, ta, gh, float(derating), float(soil_rho_km_w),
            float(electricity_price_usd_kwh), float(discount_rate), int(project_life_years), float(annual_degradation),
        )
        backend = "rust_cable_tco"
    else:
        raw = _optimize_tco_py(
            tuples, lf, ta, gh, float(derating), float(soil_rho_km_w),
            float(electricity_price_usd_kwh), float(discount_rate), int(project_life_years), float(annual_degradation),
        )
        backend = "python_cable_tco"

    def _fmt(ev) -> dict[str, Any]:
        return {
            "section_mm2": float(ev[0]),
            "annual_loss_kwh": round(float(ev[1]), 2),
            "max_vdrop_pct": round(float(ev[2]), 3),
            "max_conductor_temp_c": round(float(ev[3]), 2),
            "capex_usd": round(float(ev[4]), 2),
            "pv_loss_cost_usd": round(float(ev[5]), 2),
            "tco_usd": round(float(ev[6]), 2),
            "overvoltage_hours": int(ev[7]),
            "compliant": bool(ev[8]),
        }

    items = []
    tot_base_tco = tot_opt_tco = tot_base_loss = tot_opt_loss = tot_base_capex = tot_opt_capex = 0.0
    upsized_cnt = 0
    max_temp_opt = 0.0
    max_vd_opt = 0.0
    all_compliant = True
    for lbl, (base_ev, opt_ev, sav) in zip(labels, raw):
        tot_base_tco += base_ev[6]
        tot_opt_tco += opt_ev[6]
        tot_base_loss += base_ev[1]
        tot_opt_loss += opt_ev[1]
        tot_base_capex += base_ev[4]
        tot_opt_capex += opt_ev[4]
        if opt_ev[0] > base_ev[0] + 1e-6:
            upsized_cnt += 1
        max_temp_opt = max(max_temp_opt, opt_ev[3])
        max_vd_opt = max(max_vd_opt, opt_ev[2])
        all_compliant = all_compliant and bool(opt_ev[8])
        items.append({
            "id": lbl,
            "baseline": _fmt(base_ev),
            "tco_optimal": _fmt(opt_ev),
            "tco_savings_usd": round(float(sav), 2),
            "upsized_by_tco": opt_ev[0] > base_ev[0] + 1e-6,
        })

    return {
        "enabled": True,
        "backend": backend,
        "feeder_count": len(items),
        "upsized_feeder_count": upsized_cnt,
        "all_compliant": all_compliant,
        "baseline_total_capex_usd": round(tot_base_capex, 2),
        "optimal_total_capex_usd": round(tot_opt_capex, 2),
        "baseline_annual_loss_kwh": round(tot_base_loss, 2),
        "optimal_annual_loss_kwh": round(tot_opt_loss, 2),
        "annual_energy_recovered_kwh": round(max(0.0, tot_base_loss - tot_opt_loss), 2),
        "baseline_total_tco_usd": round(tot_base_tco, 2),
        "optimal_total_tco_usd": round(tot_opt_tco, 2),
        "total_tco_savings_usd": round(max(0.0, tot_base_tco - tot_opt_tco), 2),
        "max_conductor_temp_c": round(max_temp_opt, 2),
        "max_vdrop_pct": round(max_vd_opt, 3),
        "feeders": items,
    }
