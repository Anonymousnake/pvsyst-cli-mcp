"""Analytical DC-coupled hybrid PV+BESS dispatch with DC clipping recovery (native Rust kernel)."""
from __future__ import annotations

from typing import Any

from pvsyst_auto._accel import require_rust_core


def simulate_dc_coupled_dispatch(
    *,
    series: dict[str, Any],
    bess_kwh: float,
    pcs_kw: float,
    strategy: str,
    tariff: dict,
    bess_params: dict[str, Any],
    windows: dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]],
    compute_demand_charge_savings: Any,
    allow_grid_override: bool | None = None,
) -> dict[str, Any]:
    """Run analytical DC-coupled hybrid PV+BESS dispatch via Rust."""
    strat_map = {"self_consumption": 0, "tou_arbitrage": 1, "peak_shaving": 2, "tou_peak_shaving": 3}
    if strategy not in strat_map:
        raise ValueError(f"Unsupported strategy for DC-coupled dispatch: {strategy!r}")
    strat_code = strat_map[strategy]

    dt = series["dt_hours"]
    months = series["months"]
    hours = series["hours"]
    day_keys = series["day_keys"]
    weekends = series["weekends"]
    pv_list = series["pv_kw"]
    clipped_list = series["clipped_kw"]
    ld_list = series["load_kw"]
    imp_list = series["imp_rates"]
    exp_list = series["exp_rates"]
    has_load = series["has_load"]

    soc_min_f = bess_params["soc_min"]
    soc_max_f = bess_params["soc_max"]
    soc_init_f = bess_params["initial_soc"]
    reserve_f = bess_params.get("demand_reserve_soc")
    reserve_f = soc_min_f if reserve_f is None else float(reserve_f)
    rte = bess_params["round_trip_efficiency"]
    dc_dc_eff = float(bess_params.get("dc_dc_efficiency", 0.98))
    inv_eff = float(bess_params.get("inverter_efficiency", 0.98))
    peak_pv_ac = float(series.get("peak_pv_ac_kw") or (max(pv_list) if pv_list else 0.0))
    ac_limit_cfg = bess_params.get("inverter_ac_limit_kw")
    if ac_limit_cfg is not None:
        ac_limit_kw = float(ac_limit_cfg)
    elif series.get("has_clipping_col") and sum(clipped_list) > 0.0:
        ac_limit_kw = max(peak_pv_ac, pcs_kw)
    else:
        ac_limit_kw = peak_pv_ac + pcs_kw

    allow_grid_ch = bess_params["allow_grid_charging"] if allow_grid_override is None else allow_grid_override
    peak_limit_cfg = bess_params.get("peak_shaving_limit_kw")
    max_daily_cycles = bess_params.get("max_daily_cycles")
    margin = float(bess_params.get("grid_charge_peak_margin", 0.98))
    dc_cfg = tariff.get("demand_charge")
    base_month_peaks = series["base_month_peaks"]
    max_load = series["max_load"]

    win_flags = bytearray(624)
    for m_idx in range(1, 13):
        base_m = m_idx * 48
        for is_w, dt_key in ((0, "weekday"), (1, "weekend")):
            ch_h, dis_h = windows[(m_idx, dt_key)]
            off = base_m + (24 if is_w else 0)
            for hr in ch_h:
                win_flags[off + hr] |= 1
            for hr in dis_h:
                win_flags[off + hr] |= 2

    sc_ratio_no_load = (
        tariff["self_consumption_ratio"]
        if (not has_load and tariff["mode"] != "feed_in" and tariff["self_consumption_ratio"] is not None)
        else 0.0
    )

    rust_mod = require_rust_core()
    sc_vals, act_month_peaks = rust_mod.dispatch_dc_coupled_rs(
        dt, day_keys, weekends, months, hours, pv_list, clipped_list, ld_list, imp_list, exp_list,
        has_load, bess_kwh, pcs_kw, soc_min_f, soc_max_f, soc_init_f, reserve_f,
        rte, dc_dc_eff, inv_eff, ac_limit_kw, allow_grid_ch, peak_limit_cfg, max_daily_cycles,
        margin, dc_cfg is not None, sc_ratio_no_load, bytes(win_flags), base_month_peaks, max_load, strat_code,
    )

    (
        pv_export_kwh,
        grid_import_kwh,
        self_cons_kwh,
        bat_ch_dc_kwh,
        bat_dis_ac_kwh,
        bat_dis_dc_kwh,
        pv_to_bat_kwh,
        clipping_recovered_kwh,
        baseline_clipped_kwh,
        grid_to_bat_kwh,
        grid_charge_cost,
        export_rev,
        baseline_bill,
        actual_bill,
        max_day_dis_kwh,
    ) = sc_vals

    usable_kwh = max(0.0, bess_kwh * (soc_max_f - soc_min_f))
    demand_savings, avg_peak_red = compute_demand_charge_savings(
        dc_cfg=dc_cfg, has_load=has_load, base_month_peaks=base_month_peaks, act_month_peaks=act_month_peaks,
    )
    night_aux_kwh = 0.0 if has_load else float(series.get("night_aux_kwh") or 0.0)
    night_aux_cost = 0.0 if has_load else float(series.get("night_aux_import_cost") or 0.0)
    grid_import_kwh += night_aux_kwh
    avoided = baseline_bill - actual_bill - night_aux_cost
    y1_gross = export_rev + avoided + demand_savings
    y1_energy = pv_export_kwh + self_cons_kwh
    sc_pct = (self_cons_kwh / y1_energy * 100.0) if y1_energy > 0 else 0.0
    efc = (bat_dis_dc_kwh / usable_kwh) if usable_kwh > 0 else 0.0

    return {
        "backend": "analytical_dc_coupled_postprocess",
        "coupling": "analytical_dc_coupled",
        "year1_energy_kwh": round(y1_energy, 2),
        "year1_gross_benefit": round(y1_gross, 2),
        "year1_demand_savings": round(demand_savings, 2),
        "export_revenue": round(export_rev, 2),
        "avoided_import_savings": round(avoided, 2),
        "pv_export_kwh": round(pv_export_kwh, 2),
        "grid_import_kwh": round(grid_import_kwh, 2),
        "self_consumed_kwh": round(self_cons_kwh, 2),
        "self_consumption_pct": round(sc_pct, 2),
        "battery_charge_kwh": round(bat_ch_dc_kwh, 2),
        "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
        "pv_to_bat_kwh": round(pv_to_bat_kwh, 2),
        "clipping_recovered_kwh": round(clipping_recovered_kwh, 2),
        "baseline_clipped_kwh": round(baseline_clipped_kwh, 2),
        "clipping_recovery_pct": round(100.0 * clipping_recovered_kwh / baseline_clipped_kwh, 2) if baseline_clipped_kwh > 1e-6 else 0.0,
        "inverter_ac_limit_kw": round(ac_limit_kw, 2),
        "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
        "grid_charge_cost": round(grid_charge_cost, 2),
        "equivalent_full_cycles": round(efc, 1),
        "max_daily_cycles_observed": round((max_day_dis_kwh / usable_kwh) if usable_kwh > 0 else 0.0, 2),
        "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
    }
