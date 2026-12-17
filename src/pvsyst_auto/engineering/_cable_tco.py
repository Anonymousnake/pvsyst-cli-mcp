"""8,760h Dynamic Thermal Cable Power-Flow & 25-Year TCO Economic Sizing Engine.

Powered by `rayon`-parallel Rust ``optimize_cable_tco_8760_rs``. Evaluates dynamic conductor
temperature (solar heating / soil thermal resistivity + 1st-order thermal inertia + AC
skin/proximity factor), signed lagging/leading PF voltage-rise vs sag, and 25-year TCO across
standard IEC 60228 sizes.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core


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

    def samples(values, name, default):
        if values is None:
            return default
        converted = []
        for index, value in enumerate(values):
            if type(value) not in (int, float):
                raise ValueError(f"{name}[{index}] must be a number")
            converted.append(float(value))
        return converted  # Rust checks finiteness in the hourly scan.

    d_lf = d_ta = d_gh = None
    if load_frac_8760 is None or tamb_8760 is None or ghi_8760 is None:
        d_lf, d_ta, d_gh = _default_solar_load_profile(len(load_frac_8760) if load_frac_8760 else 8760)
    lf = samples(load_frac_8760, "load_frac_8760", d_lf)
    ta = samples(tamb_8760, "tamb_8760", d_ta)
    gh = samples(ghi_8760, "ghi_8760", d_gh)

    n_h = len(lf)
    if n_h == 0 or len(ta) != n_h or len(gh) != n_h:
        raise ValueError("load_frac_8760, tamb_8760, and ghi_8760 must have matching non-zero length")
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

    rs = require_rust_core()
    raw = rs.optimize_cable_tco_8760_rs(
        tuples, lf, ta, gh, float(derating), float(soil_rho_km_w),
        float(electricity_price_usd_kwh), float(discount_rate), int(project_life_years), float(annual_degradation),
    )
    backend = "rust_cable_tco"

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
