"""Analytical DC-coupled hybrid PV+BESS dispatch with DC clipping recovery (Rust + pure-Python parity).

NOTE: PVsyst 8.1.7 native ``pvGridStorage`` only supports Common AC Bus (AC-coupled) storage.
This module provides a clearly labeled ``analytical_dc_coupled_postprocess`` dispatch model
that uses PVsyst's SFI CSV AC output (``E_Grid`` / ``EToGrid + E_Solar``) together with
inverter clipping losses (``IL_Pmax``) to model DC-bus battery charging, clipping recovery,
and shared hybrid-inverter AC export limits.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core


def _dispatch_dc_coupled_python(
    *,
    dt: float,
    day_keys: Any,
    weekends: Any,
    months: Any,
    hours: Any,
    pv_list: Any,
    clipped_list: Any,
    ld_list: Any,
    imp_list: Any,
    exp_list: Any,
    has_load: bool,
    bess_kwh: float,
    pcs_kw: float,
    soc_min_f: float,
    soc_max_f: float,
    soc_init_f: float,
    reserve_f: float,
    rte: float,
    dc_dc_eff: float,
    inv_eff: float,
    ac_limit_kw: float,
    allow_grid_ch: bool,
    peak_limit_cfg: float | None,
    max_daily_cycles: float | None,
    margin: float,
    has_dc: bool,
    sc_ratio_no_load: float,
    win_flags: bytes | bytearray,
    base_month_peaks: list[float],
    max_load: float,
    strat_code: int,
) -> tuple[list[float], list[float]]:
    eta_bat = math.sqrt(rte)
    eta_dc_ch = dc_dc_eff * eta_bat
    eta_dc_dis = eta_bat * dc_dc_eff * inv_eff
    eta_grid_ch = inv_eff * dc_dc_eff * eta_bat

    e_min = bess_kwh * soc_min_f
    e_max = bess_kwh * soc_max_f
    usable_kwh = max(0.0, e_max - e_min)
    reserve_kwh = bess_kwh * reserve_f
    soc_kwh = max(e_min, min(e_max, bess_kwh * soc_init_f))
    soc_pv_kwh = 0.0

    peak_limit = (
        float(peak_limit_cfg)
        if peak_limit_cfg is not None
        else (max(0.0, max_load - 0.5 * pcs_kw) if (has_load and max_load > 0.0) else 0.0)
    )
    daily_dis_cap = (max_daily_cycles * usable_kwh) if (max_daily_cycles is not None and usable_kwh > 0.0) else math.inf

    pv_export_kwh = grid_import_kwh = self_cons_kwh = 0.0
    bat_ch_dc_kwh = bat_dis_ac_kwh = bat_dis_dc_kwh = 0.0
    pv_to_bat_kwh = clipping_recovered_kwh = baseline_clipped_kwh = grid_to_bat_kwh = grid_charge_cost = 0.0
    export_rev = baseline_bill = actual_bill = max_day_dis_kwh = 0.0
    act_month_peaks = [0.0] * 13
    cur_day = -1
    day_dis_kwh = 0.0
    use_tou = strat_code in (1, 3)  # tou_arbitrage or tou_peak_shaving
    use_peak = strat_code in (2, 3)  # peak_shaving or tou_peak_shaving

    n = len(pv_list)
    for i in range(n):
        dk = day_keys[i]
        if dk != cur_day:
            if day_dis_kwh > max_day_dis_kwh:
                max_day_dis_kwh = day_dis_kwh
            cur_day = dk
            day_dis_kwh = 0.0

        m = months[i]
        h = hours[i]
        flag = win_flags[m * 48 + (24 if weekends[i] else 0) + h]
        in_ch_win = bool(flag & 1)
        in_dis_win = bool(flag & 2)

        pv_ac_raw = pv_list[i]
        clip_dc_raw = clipped_list[i]
        l_kw = ld_list[i] if has_load else 0.0
        imp_r = imp_list[i]
        exp_r = exp_list[i]

        # Enforce shared hybrid inverter forward AC ceiling; route excess PV DC into clipping pool,
        # and route any recoverable DC through available inverter headroom before clipping recovery.
        if pv_ac_raw > ac_limit_kw:
            pv_ac = ac_limit_kw
            clip_dc = clip_dc_raw + (pv_ac_raw - ac_limit_kw) / inv_eff
        else:
            pv_ac = pv_ac_raw
            clip_dc = clip_dc_raw
        if clip_dc > 0.0 and pv_ac < ac_limit_kw:
            dc_to_ac = min(clip_dc, (ac_limit_kw - pv_ac) / inv_eff)
            pv_ac += dc_to_ac * inv_eff
            clip_dc -= dc_to_ac
        baseline_clipped_kwh += clip_dc * dt

        direct_pv = min(pv_ac, l_kw) if has_load else 0.0
        surplus_ac = max(0.0, pv_ac - direct_pv)
        net_load = max(0.0, l_kw - direct_pv)

        p_clip_dc = 0.0
        p_pv_dc = 0.0
        p_grid_ac = 0.0
        p_dis_ac = 0.0
        pv_dis_ac = 0.0

        if bess_kwh > 0.0 and pcs_kw > 0.0:
            # 1) Recover otherwise-clipped DC PV power directly onto DC bus before inverter ceiling.
            if clip_dc > 0.0 and soc_kwh < e_max:
                room_dc_kw = (e_max - soc_kwh) / (dt * eta_dc_ch)
                p_clip_dc = min(clip_dc, pcs_kw, room_dc_kw)
                added_e = p_clip_dc * dt * eta_dc_ch
                soc_kwh = min(e_max, soc_kwh + added_e)
                soc_pv_kwh = min(soc_kwh, soc_pv_kwh + added_e)

            rem_pcs = max(0.0, pcs_kw - p_clip_dc)

            # 2) Regular DC-side surplus PV charging (avoids AC-coupled double conversion loss).
            want_pv_ch = (surplus_ac > 0.0) and (
                (not use_tou) or in_ch_win or (has_load and not in_dis_win)
            )
            if want_pv_ch and rem_pcs > 0.0 and soc_kwh < e_max:
                surplus_dc = surplus_ac / inv_eff
                room_dc_kw = (e_max - soc_kwh) / (dt * eta_dc_ch)
                p_pv_dc = min(surplus_dc, rem_pcs, room_dc_kw)
                added_e = p_pv_dc * dt * eta_dc_ch
                soc_kwh = min(e_max, soc_kwh + added_e)
                soc_pv_kwh = min(soc_kwh, soc_pv_kwh + added_e)
                rem_pcs = max(0.0, rem_pcs - p_pv_dc)

            pv_ac_after_ch = max(0.0, pv_ac - p_pv_dc * inv_eff)
            export_ac = max(0.0, surplus_ac - p_pv_dc * inv_eff)

            # 3) Optional grid charging during TOU valley charge window (single net inverter direction).
            if (
                use_tou and allow_grid_ch and in_ch_win and rem_pcs > 0.0 and soc_kwh < e_max
                and p_pv_dc <= 1e-9 and p_clip_dc <= 1e-9 and pv_ac_after_ch <= 1e-9
            ):
                room_ac_kw = (e_max - soc_kwh) / (dt * eta_grid_ch)
                max_g_kw = min(rem_pcs, ac_limit_kw, room_ac_kw)
                if has_load and (has_dc or peak_limit_cfg is not None):
                    base_pk = base_month_peaks[m]
                    cap_pk = min(peak_limit, base_pk) if (peak_limit_cfg is not None and base_pk > 0.0) else (
                        peak_limit if peak_limit_cfg is not None else base_pk
                    )
                    headroom = max(0.0, cap_pk * margin - net_load)
                    max_g_kw = min(max_g_kw, headroom)
                if max_g_kw > 0.0:
                    p_grid_ac = max_g_kw
                    soc_kwh = min(e_max, soc_kwh + p_grid_ac * dt * eta_grid_ch)

            # 4) Discharging via shared hybrid inverter AC ceiling (single DC-DC direction per interval).
            if (
                p_grid_ac <= 1e-9 and p_pv_dc <= 1e-9 and p_clip_dc <= 1e-9
                and soc_kwh > e_min and day_dis_kwh < daily_dis_cap
            ):
                inv_headroom = max(0.0, ac_limit_kw - pv_ac_after_ch)
                cyc_ac_cap = max(0.0, (daily_dis_cap - day_dis_kwh) * eta_dc_dis / dt) if math.isfinite(daily_dis_cap) else pcs_kw
                max_dis_all = min(pcs_kw, inv_headroom, (soc_kwh - e_min) * eta_dc_dis / dt, cyc_ac_cap)
                max_dis_res = min(pcs_kw, inv_headroom, max(0.0, soc_kwh - reserve_kwh) * eta_dc_dis / dt, cyc_ac_cap)

                if has_load and net_load > 0.0:
                    if use_peak and net_load > peak_limit:
                        need_peak = net_load - peak_limit
                        p_dis_ac = min(need_peak, max_dis_all)
                        if use_tou and in_dis_win and p_dis_ac < net_load:
                            extra = min(net_load - p_dis_ac, max(0.0, max_dis_res - p_dis_ac))
                            p_dis_ac += extra
                    elif (not use_peak) and ((not use_tou) or in_dis_win):
                        p_dis_ac = min(net_load, max_dis_res)
                    elif use_peak and use_tou and in_dis_win:
                        p_dis_ac = min(net_load, max_dis_res)
                elif (not has_load) and use_tou and in_dis_win:
                    p_dis_ac = max_dis_res

                if p_dis_ac > 0.0:
                    dis_bat_kwh = p_dis_ac * dt / eta_dc_dis
                    pv_frac = min(1.0, max(0.0, soc_pv_kwh / soc_kwh)) if soc_kwh > 1e-12 else 0.0
                    pv_dis_ac = p_dis_ac * pv_frac
                    soc_kwh = max(e_min, soc_kwh - dis_bat_kwh)
                    soc_pv_kwh = min(soc_kwh, max(0.0, soc_pv_kwh - dis_bat_kwh * pv_frac))
                    day_dis_kwh += dis_bat_kwh
                    bat_dis_dc_kwh += dis_bat_kwh
        else:
            export_ac = surplus_ac

        if not has_load:
            import_ac = p_grid_ac
        else:
            import_ac = max(0.0, net_load - p_dis_ac) + p_grid_ac

        if import_ac > act_month_peaks[m]:
            act_month_peaks[m] = import_ac

        e_imp = import_ac * dt
        if has_load:
            e_exp_pv = export_ac * dt
            e_sc_pv = (direct_pv + min(net_load, pv_dis_ac)) * dt
            b_bill = l_kw * dt * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp_pv * exp_r
        else:
            pv_tot = (export_ac + pv_dis_ac) * dt
            grid_dis_tot = max(0.0, p_dis_ac - pv_dis_ac) * dt
            e_sc_pv = pv_tot * sc_ratio_no_load
            e_exp_pv = pv_tot - e_sc_pv
            b_bill = e_sc_pv * imp_r
            a_bill = e_imp * imp_r
            e_rev = (e_exp_pv + grid_dis_tot) * exp_r

        pv_export_kwh += e_exp_pv
        grid_import_kwh += e_imp
        self_cons_kwh += e_sc_pv
        bat_ch_dc_kwh += (p_clip_dc + p_pv_dc) * dt + p_grid_ac * inv_eff * dt
        bat_dis_ac_kwh += p_dis_ac * dt
        pv_to_bat_kwh += (p_clip_dc + p_pv_dc) * dt
        clipping_recovered_kwh += p_clip_dc * dt
        g2b_kwh = p_grid_ac * dt
        grid_to_bat_kwh += g2b_kwh
        grid_charge_cost += g2b_kwh * imp_r
        baseline_bill += b_bill
        actual_bill += a_bill
        export_rev += e_rev

    if day_dis_kwh > max_day_dis_kwh:
        max_day_dis_kwh = day_dis_kwh

    return [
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
    ], act_month_peaks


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
    """Run analytical DC-coupled hybrid PV+BESS dispatch (Rust accelerated with pure-Python fallback)."""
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

    rust_mod = get_rust_core()
    if rust_mod is not None and hasattr(rust_mod, "dispatch_dc_coupled_rs"):
        sc_vals, act_month_peaks = rust_mod.dispatch_dc_coupled_rs(
            dt, day_keys, weekends, months, hours, pv_list, clipped_list, ld_list, imp_list, exp_list,
            has_load, bess_kwh, pcs_kw, soc_min_f, soc_max_f, soc_init_f, reserve_f,
            rte, dc_dc_eff, inv_eff, ac_limit_kw, allow_grid_ch, peak_limit_cfg, max_daily_cycles,
            margin, dc_cfg is not None, sc_ratio_no_load, bytes(win_flags), base_month_peaks, max_load, strat_code,
        )
    else:
        sc_vals, act_month_peaks = _dispatch_dc_coupled_python(
            dt=dt, day_keys=day_keys, weekends=weekends, months=months, hours=hours,
            pv_list=pv_list, clipped_list=clipped_list, ld_list=ld_list, imp_list=imp_list, exp_list=exp_list,
            has_load=has_load, bess_kwh=bess_kwh, pcs_kw=pcs_kw, soc_min_f=soc_min_f, soc_max_f=soc_max_f,
            soc_init_f=soc_init_f, reserve_f=reserve_f, rte=rte, dc_dc_eff=dc_dc_eff, inv_eff=inv_eff,
            ac_limit_kw=ac_limit_kw, allow_grid_ch=allow_grid_ch, peak_limit_cfg=peak_limit_cfg,
            max_daily_cycles=max_daily_cycles, margin=margin, has_dc=dc_cfg is not None,
            sc_ratio_no_load=sc_ratio_no_load, win_flags=win_flags, base_month_peaks=base_month_peaks,
            max_load=max_load, strat_code=strat_code,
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
    avoided = baseline_bill - actual_bill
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
