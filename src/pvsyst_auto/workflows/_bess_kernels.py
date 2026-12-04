"""Numerical BESS dispatch kernels (Python fallback & optional Rust `_core_rs` acceleration)."""
from __future__ import annotations

from array import array
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bess_series import load_baseline_series  # noqa: F401


def _buf_arg(seq: Any, expected_typecode: str) -> Any:
    """Pass raw native-endian bytes when `seq` is a matching stdlib `array` or `memoryview`, else pass through."""
    if isinstance(seq, array) and seq.typecode == expected_typecode:
        return seq.tobytes()
    if isinstance(seq, memoryview) and seq.format == expected_typecode:
        return seq.tobytes()
    return seq


def dispatch_tou_peak_shaving_py(
    *,
    dt: float,
    day_keys,
    weekends,
    months,
    hours,
    pv_list,
    ld_list,
    imp_list,
    exp_list,
    has_load: bool,
    bess_kwh: float,
    pcs_kw: float,
    soc_min_f: float,
    soc_max_f: float,
    soc_init_f: float,
    reserve_f: float,
    rte: float,
    allow_grid_ch: bool,
    peak_limit_cfg: float | None,
    max_daily_cycles: float | None,
    margin: float,
    dc_cfg: dict[str, Any] | None,
    sc_ratio_no_load: float,
    win_flags: bytes | bytearray,
    base_month_peaks: list[float],
    max_load: float,
) -> tuple[float, float, float, float, float, float, float, float, float, float, float, float, float, list[float]]:
    """Pure-Python / optional Rust hot loop for C&I two-charge-two-discharge TOU + demand peak-shaving."""
    rs = get_rust_core()
    if rs is not None and (not day_keys or isinstance(day_keys[0], int)):
        scalars, peaks = rs.dispatch_tou_peak_shaving_rs(
            float(dt),
            _buf_arg(day_keys, "I"),
            _buf_arg(weekends, "B"),
            _buf_arg(months, "B"),
            _buf_arg(hours, "B"),
            _buf_arg(pv_list, "d"),
            _buf_arg(ld_list, "d"),
            _buf_arg(imp_list, "d"),
            _buf_arg(exp_list, "d"),
            bool(has_load),
            float(bess_kwh),
            float(pcs_kw),
            float(soc_min_f),
            float(soc_max_f),
            float(soc_init_f),
            float(reserve_f),
            float(rte),
            bool(allow_grid_ch),
            float(peak_limit_cfg) if peak_limit_cfg is not None else None,
            float(max_daily_cycles) if max_daily_cycles is not None else None,
            float(margin),
            dc_cfg is not None,
            float(sc_ratio_no_load),
            bytes(win_flags),
            [float(v) for v in base_month_peaks],
            float(max_load),
        )
        return (*scalars, peaks)
    eta_ch = math.sqrt(rte)
    eta_dis = math.sqrt(rte)
    e_min = bess_kwh * soc_min_f
    e_max = bess_kwh * soc_max_f
    e_reserve = bess_kwh * reserve_f
    usable_kwh = max(0.0, e_max - e_min)
    soc_kwh = min(e_max, max(e_min, bess_kwh * soc_init_f)) if bess_kwh > 0 else 0.0
    has_daily_cap = max_daily_cycles is not None and usable_kwh > 0.0
    daily_cap_kwh = (float(max_daily_cycles) * usable_kwh) if has_daily_cap else math.inf

    peak_limit = peak_limit_cfg if peak_limit_cfg is not None else max(0.0, max_load - 0.85 * pcs_kw)
    act_month_peaks = [0.0] * 13

    eff_ceil_by_month = [math.inf] * 13
    has_ceil_by_month = [False] * 13
    if dc_cfg is not None:
        for m_idx in range(1, 13):
            base_ceil = base_month_peaks[m_idx] * margin
            c_val = min(peak_limit, base_ceil) if peak_limit_cfg is not None else base_ceil
            eff_ceil_by_month[m_idx] = c_val
            has_ceil_by_month[m_idx] = math.isfinite(c_val)
    elif peak_limit_cfg is not None:
        fin_pl = math.isfinite(peak_limit)
        for m_idx in range(1, 13):
            eff_ceil_by_month[m_idx] = peak_limit
            has_ceil_by_month[m_idx] = fin_pl

    eff_pcs = pcs_kw if bess_kwh > 0 else 0.0
    active_bess = eff_pcs > 0.0 and usable_kwh > 0.0
    inv_eta_ch_dt = 1.0 / (eta_ch * dt)
    eta_dis_inv_dt = eta_dis / dt
    dt_div_eta_dis = dt / eta_dis
    eta_ch_dt = eta_ch * dt

    cur_day = None
    day_dis_kwh = 0.0
    max_day_dis_kwh = 0.0

    pv_export_kwh = grid_import_kwh = self_cons_kwh = 0.0
    bat_ch_ac_kwh = bat_dis_ac_kwh = bat_dis_dc_kwh = 0.0
    pv_to_bat_kwh = grid_to_bat_kwh = grid_charge_cost = 0.0
    export_rev = baseline_bill = actual_bill = 0.0

    for dkey, is_wknd, m, h, p_kw, l_kw, imp_r, exp_r in zip(
        day_keys, weekends, months, hours, pv_list, ld_list, imp_list, exp_list
    ):
        if dkey != cur_day:
            cur_day = dkey
            day_dis_kwh = 0.0

        if has_load:
            direct_pv = p_kw if p_kw < l_kw else l_kw
            excess_pv = p_kw - direct_pv
            if excess_pv < 0.0:
                excess_pv = 0.0
            net_load = l_kw - direct_pv
            if net_load < 0.0:
                net_load = 0.0
        else:
            direct_pv = 0.0
            excess_pv = p_kw if p_kw > 0.0 else 0.0
            net_load = 0.0

        ch_ac_kw = 0.0
        dis_ac_kw = 0.0

        if active_bess:
            wflag = win_flags[m * 48 + (24 if is_wknd else 0) + h]
            if has_load and net_load > peak_limit:
                need_shave = net_load - peak_limit
                max_dis = (soc_kwh - e_min) * eta_dis_inv_dt
                if max_dis < 0.0:
                    max_dis = 0.0
                d_val = need_shave if need_shave < eff_pcs else eff_pcs
                if max_dis < d_val:
                    d_val = max_dis
                if has_daily_cap:
                    md = (daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt
                    if md < 0.0:
                        md = 0.0
                    if md < d_val:
                        d_val = md
                dis_ac_kw = d_val
            elif has_load and (wflag & 2) and net_load > 0.0:
                max_dis = (soc_kwh - e_reserve) * eta_dis_inv_dt
                if max_dis < 0.0:
                    max_dis = 0.0
                d_val = net_load if net_load < eff_pcs else eff_pcs
                if max_dis < d_val:
                    d_val = max_dis
                if has_daily_cap:
                    md = (daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt
                    if md < 0.0:
                        md = 0.0
                    if md < d_val:
                        d_val = md
                dis_ac_kw = d_val
            elif wflag & 1:
                if allow_grid_ch and has_load:
                    if has_ceil_by_month[m]:
                        grid_cap = eff_ceil_by_month[m] - net_load
                        if grid_cap < 0.0:
                            grid_cap = 0.0
                    else:
                        grid_cap = eff_pcs
                    desired_ch = excess_pv + grid_cap
                    if desired_ch > eff_pcs:
                        desired_ch = eff_pcs
                    max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                    if max_ch < 0.0:
                        max_ch = 0.0
                    ch_ac_kw = desired_ch if desired_ch < max_ch else max_ch
                elif excess_pv > 0.0:
                    max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                    if max_ch < 0.0:
                        max_ch = 0.0
                    c_val = excess_pv if excess_pv < eff_pcs else eff_pcs
                    ch_ac_kw = c_val if c_val < max_ch else max_ch
            elif excess_pv > 0.0:
                max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                if max_ch < 0.0:
                    max_ch = 0.0
                c_val = excess_pv if excess_pv < eff_pcs else eff_pcs
                ch_ac_kw = c_val if c_val < max_ch else max_ch

            soc_kwh += ch_ac_kw * eta_ch_dt - dis_ac_kw * dt_div_eta_dis
            if soc_kwh > e_max:
                soc_kwh = e_max
            elif soc_kwh < e_min:
                soc_kwh = e_min
            if dis_ac_kw > 0.0:
                dis_bat_kwh = dis_ac_kw * dt_div_eta_dis
                day_dis_kwh += dis_bat_kwh
                bat_dis_dc_kwh += dis_bat_kwh
                if day_dis_kwh > max_day_dis_kwh:
                    max_day_dis_kwh = day_dis_kwh

        pv_to_bat = excess_pv if excess_pv < ch_ac_kw else ch_ac_kw
        grid_to_bat = ch_ac_kw - pv_to_bat
        if grid_to_bat < 0.0:
            grid_to_bat = 0.0
        export_kw = excess_pv - pv_to_bat
        if export_kw < 0.0:
            export_kw = 0.0
        rem_load = net_load - dis_ac_kw
        import_kw = (rem_load if rem_load > 0.0 else 0.0) + grid_to_bat

        if import_kw > act_month_peaks[m]:
            act_month_peaks[m] = import_kw

        e_exp = export_kw * dt
        e_imp = import_kw * dt
        if has_load:
            e_sc = (direct_pv + pv_to_bat) * dt
            b_bill = l_kw * dt * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp * exp_r
        else:
            e_sc = e_exp * sc_ratio_no_load
            e_exp -= e_sc
            b_bill = e_sc * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp * exp_r

        pv_export_kwh += e_exp
        grid_import_kwh += e_imp
        self_cons_kwh += e_sc
        bat_ch_ac_kwh += ch_ac_kw * dt
        bat_dis_ac_kwh += dis_ac_kw * dt
        pv_to_bat_kwh += pv_to_bat * dt
        g2b_kwh = grid_to_bat * dt
        grid_to_bat_kwh += g2b_kwh
        grid_charge_cost += g2b_kwh * imp_r
        baseline_bill += b_bill
        actual_bill += a_bill
        export_rev += e_rev

    return (
        pv_export_kwh,
        grid_import_kwh,
        self_cons_kwh,
        bat_ch_ac_kwh,
        bat_dis_ac_kwh,
        bat_dis_dc_kwh,
        pv_to_bat_kwh,
        grid_to_bat_kwh,
        grid_charge_cost,
        export_rev,
        baseline_bill,
        actual_bill,
        max_day_dis_kwh,
        act_month_peaks,
    )


def dispatch_candidate_fast_py(
    *,
    dt: float,
    day_keys,
    months,
    hours,
    pv_list,
    ld_list,
    imp_list,
    exp_list,
    has_load: bool,
    bess_kwh: float,
    pcs_kw: float,
    strat_code: int,
    soc_min_f: float,
    soc_max_f: float,
    soc_init_f: float,
    rte: float,
    allow_grid_ch: bool,
    peak_limit_cfg: float | None,
    max_daily_cycles: float | None,
    has_dc: bool,
    sc_ratio_no_load: float,
    ch_mask: bytes | bytearray,
    dis_mask: bytes | bytearray,
    no_charge_hours: bool,
    base_month_peaks: list[float],
    max_load: float,
) -> tuple[float, float, float, float, float, float, float, float, float, float, float, list[float]]:
    """Pure-Python / optional Rust hot loop for self_consumption / peak_shaving / tou_arbitrage dispatch."""
    rs = get_rust_core()
    if rs is not None and (not day_keys or isinstance(day_keys[0], int)):
        scalars, peaks = rs.dispatch_candidate_fast_rs(
            float(dt),
            _buf_arg(day_keys, "I"),
            _buf_arg(months, "B"),
            _buf_arg(hours, "B"),
            _buf_arg(pv_list, "d"),
            _buf_arg(ld_list, "d"),
            _buf_arg(imp_list, "d"),
            _buf_arg(exp_list, "d"),
            bool(has_load),
            float(bess_kwh),
            float(pcs_kw),
            int(strat_code),
            float(soc_min_f),
            float(soc_max_f),
            float(soc_init_f),
            float(rte),
            bool(allow_grid_ch),
            float(peak_limit_cfg) if peak_limit_cfg is not None else None,
            float(max_daily_cycles) if max_daily_cycles is not None else None,
            bool(has_dc),
            float(sc_ratio_no_load),
            bytes(ch_mask),
            bytes(dis_mask),
            bool(no_charge_hours),
            [float(v) for v in base_month_peaks],
            float(max_load),
        )
        return (*scalars, peaks)
    eta_ch = math.sqrt(rte)
    eta_dis = math.sqrt(rte)
    e_min = bess_kwh * soc_min_f
    e_max = bess_kwh * soc_max_f
    usable_kwh = max(0.0, e_max - e_min)
    soc_kwh = min(e_max, max(e_min, bess_kwh * soc_init_f)) if bess_kwh > 0 else 0.0
    has_daily_cap = max_daily_cycles is not None and usable_kwh > 0.0
    daily_cap_kwh = (usable_kwh * max_daily_cycles) if has_daily_cap else math.inf

    peak_limit = peak_limit_cfg if peak_limit_cfg is not None else max(0.0, max_load - 0.85 * pcs_kw)
    act_month_peaks = [0.0] * 13
    dc_ceil = [p * 0.98 for p in base_month_peaks]
    pl_85 = peak_limit * 0.85

    cur_day = None
    day_dis_kwh = 0.0
    pv_export_kwh = grid_import_kwh = self_cons_kwh = 0.0
    bat_ch_ac_kwh = bat_dis_ac_kwh = bat_dis_dc_kwh = 0.0
    grid_to_bat_kwh = grid_charge_cost = export_rev = baseline_bill = actual_bill = 0.0
    eff_pcs = pcs_kw if bess_kwh > 0 else 0.0
    active_bess = eff_pcs > 0.0 and usable_kwh > 0.0
    inv_eta_ch_dt = 1.0 / (eta_ch * dt)
    eta_dis_inv_dt = eta_dis / dt
    dt_div_eta_dis = dt / eta_dis
    eta_ch_dt = eta_ch * dt

    for dkey, m, h, p_kw, l_kw, imp_r, exp_r in zip(day_keys, months, hours, pv_list, ld_list, imp_list, exp_list):
        if dkey != cur_day:
            cur_day = dkey
            day_dis_kwh = 0.0
        if has_load:
            direct_pv = p_kw if p_kw < l_kw else l_kw
            excess_pv = p_kw - direct_pv
            if excess_pv < 0.0:
                excess_pv = 0.0
            net_load = l_kw - direct_pv
            if net_load < 0.0:
                net_load = 0.0
        else:
            direct_pv = 0.0
            excess_pv = p_kw if p_kw > 0.0 else 0.0
            net_load = 0.0
        ch_ac_kw = dis_ac_kw = 0.0

        if active_bess:
            if strat_code == 0:
                if excess_pv > 0.0:
                    max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                    if max_ch < 0.0:
                        max_ch = 0.0
                    c_val = excess_pv if excess_pv < eff_pcs else eff_pcs
                    ch_ac_kw = c_val if c_val < max_ch else max_ch
                elif net_load > 0.0:
                    max_dis = (soc_kwh - e_min) * eta_dis_inv_dt
                    if max_dis < 0.0:
                        max_dis = 0.0
                    d_val = net_load if net_load < eff_pcs else eff_pcs
                    if max_dis < d_val:
                        d_val = max_dis
                    if has_daily_cap:
                        md = (daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt
                        if md < 0.0:
                            md = 0.0
                        if md < d_val:
                            d_val = md
                    dis_ac_kw = d_val
            elif strat_code == 1:
                if net_load > peak_limit:
                    max_dis = (soc_kwh - e_min) * eta_dis_inv_dt
                    if max_dis < 0.0:
                        max_dis = 0.0
                    need = net_load - peak_limit
                    d_val = need if need < eff_pcs else eff_pcs
                    if max_dis < d_val:
                        d_val = max_dis
                    if has_daily_cap:
                        md = (daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt
                        if md < 0.0:
                            md = 0.0
                        if md < d_val:
                            d_val = md
                    dis_ac_kw = d_val
                elif excess_pv > 0.0:
                    max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                    if max_ch < 0.0:
                        max_ch = 0.0
                    c_val = excess_pv if excess_pv < eff_pcs else eff_pcs
                    ch_ac_kw = c_val if c_val < max_ch else max_ch
                elif allow_grid_ch and has_load and net_load < pl_85 and (ch_mask[h] or no_charge_hours):
                    max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                    if max_ch < 0.0:
                        max_ch = 0.0
                    headroom = peak_limit - net_load
                    if headroom < 0.0:
                        headroom = 0.0
                    c_val = headroom if headroom < eff_pcs else eff_pcs
                    ch_ac_kw = c_val if c_val < max_ch else max_ch
            else:
                if dis_mask[h] and net_load > 0.0:
                    max_dis = (soc_kwh - e_min) * eta_dis_inv_dt
                    if max_dis < 0.0:
                        max_dis = 0.0
                    d_val = net_load if net_load < eff_pcs else eff_pcs
                    if max_dis < d_val:
                        d_val = max_dis
                    if has_daily_cap:
                        md = (daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt
                        if md < 0.0:
                            md = 0.0
                        if md < d_val:
                            d_val = md
                    dis_ac_kw = d_val
                elif ch_mask[h]:
                    if allow_grid_ch and has_load:
                        if has_dc:
                            grid_cap = dc_ceil[m] - net_load
                            if grid_cap < 0.0:
                                grid_cap = 0.0
                        else:
                            grid_cap = eff_pcs
                        desired = excess_pv + grid_cap
                        if desired > eff_pcs:
                            desired = eff_pcs
                        max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                        if max_ch < 0.0:
                            max_ch = 0.0
                        ch_ac_kw = desired if desired < max_ch else max_ch
                    elif excess_pv > 0.0:
                        max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                        if max_ch < 0.0:
                            max_ch = 0.0
                        c_val = excess_pv if excess_pv < eff_pcs else eff_pcs
                        ch_ac_kw = c_val if c_val < max_ch else max_ch
                elif excess_pv > 0.0:
                    max_ch = (e_max - soc_kwh) * inv_eta_ch_dt
                    if max_ch < 0.0:
                        max_ch = 0.0
                    c_val = excess_pv if excess_pv < eff_pcs else eff_pcs
                    ch_ac_kw = c_val if c_val < max_ch else max_ch

            soc_kwh += ch_ac_kw * eta_ch_dt - dis_ac_kw * dt_div_eta_dis
            if soc_kwh > e_max:
                soc_kwh = e_max
            elif soc_kwh < e_min:
                soc_kwh = e_min

        if dis_ac_kw > 0.0:
            dis_bat_kwh = dis_ac_kw * dt_div_eta_dis
            day_dis_kwh += dis_bat_kwh
            bat_dis_dc_kwh += dis_bat_kwh
        pv_to_bat = excess_pv if excess_pv < ch_ac_kw else ch_ac_kw
        grid_to_bat = ch_ac_kw - pv_to_bat
        if grid_to_bat < 0.0:
            grid_to_bat = 0.0
        export_kw = excess_pv - pv_to_bat
        if export_kw < 0.0:
            export_kw = 0.0
        rem_load = net_load - dis_ac_kw
        import_kw = (rem_load if rem_load > 0.0 else 0.0) + grid_to_bat
        if import_kw > act_month_peaks[m]:
            act_month_peaks[m] = import_kw

        e_exp = export_kw * dt
        e_imp = import_kw * dt
        if has_load:
            e_sc = (direct_pv + pv_to_bat) * dt
            b_bill = l_kw * dt * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp * exp_r
        else:
            e_sc = e_exp * sc_ratio_no_load
            e_exp -= e_sc
            b_bill = e_sc * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp * exp_r

        pv_export_kwh += e_exp
        grid_import_kwh += e_imp
        self_cons_kwh += e_sc
        bat_ch_ac_kwh += ch_ac_kw * dt
        bat_dis_ac_kwh += dis_ac_kw * dt
        g2b_kwh = grid_to_bat * dt
        grid_to_bat_kwh += g2b_kwh
        grid_charge_cost += g2b_kwh * imp_r
        baseline_bill += b_bill
        actual_bill += a_bill
        export_rev += e_rev

    return (
        pv_export_kwh,
        grid_import_kwh,
        self_cons_kwh,
        bat_ch_ac_kwh,
        bat_dis_ac_kwh,
        bat_dis_dc_kwh,
        grid_to_bat_kwh,
        grid_charge_cost,
        export_rev,
        baseline_bill,
        actual_bill,
        act_month_peaks,
    )


def sweep_bess_batch_opt(
    *,
    series: dict[str, Any],
    tariff: dict,
    bess_params: dict[str, Any],
    windows: dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]],
    charge_hours: frozenset[int],
    discharge_hours: frozenset[int],
    jobs: list[tuple[float, float, str, bool]],
    compute_demand_charge_savings,
) -> list[dict[str, Any]] | None:
    """Evaluate a batch of BESS dispatch jobs in parallel via Rust rayon when available."""
    rs = get_rust_core()
    if rs is None or not jobs:
        return None
    day_keys = series.get("day_keys")
    if day_keys and not isinstance(day_keys[0], int):
        return None

    dt = float(series["dt_hours"])
    has_load = bool(series["has_load"])
    soc_min_f = float(bess_params["soc_min"])
    soc_max_f = float(bess_params["soc_max"])
    soc_init_f = float(bess_params["initial_soc"])
    reserve_raw = bess_params.get("demand_reserve_soc")
    reserve_f = soc_min_f if reserve_raw is None else float(reserve_raw)
    if not (soc_min_f <= reserve_f <= soc_max_f):
        raise ValueError(
            f"bess_params.demand_reserve_soc ({reserve_f}) must lie within [soc_min={soc_min_f}, soc_max={soc_max_f}]"
        )
    rte = float(bess_params["round_trip_efficiency"])
    peak_limit_cfg = bess_params.get("peak_shaving_limit_kw")
    max_daily_cycles = bess_params.get("max_daily_cycles")
    margin = float(bess_params.get("grid_charge_peak_margin", 0.98))
    dc_cfg = tariff.get("demand_charge")
    base_month_peaks = series["base_month_peaks"]
    max_load = float(series["max_load"])
    y1_energy_kwh = float(series["y1_energy_kwh"])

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

    ch_mask = bytearray(24)
    for hr in charge_hours:
        ch_mask[hr] = 1
    dis_mask = bytearray(24)
    for hr in discharge_hours:
        dis_mask[hr] = 1

    sc_ratio_no_load = (
        float(tariff["self_consumption_ratio"])
        if (not has_load and tariff["mode"] != "feed_in" and tariff["self_consumption_ratio"] is not None)
        else 0.0
    )
    strat_map = {"self_consumption": 0, "peak_shaving": 1, "tou_arbitrage": 2, "tou_peak_shaving": 3}
    rs_cands = [(float(b), float(p), strat_map[s], bool(ag)) for b, p, s, ag in jobs]

    raw_results = rs.sweep_bess_batch_rs(
        dt,
        _buf_arg(day_keys, "I"),
        _buf_arg(series["weekends"], "B"),
        _buf_arg(series["months"], "B"),
        _buf_arg(series["hours"], "B"),
        _buf_arg(series["pv_kw"], "d"),
        _buf_arg(series["load_kw"], "d"),
        _buf_arg(series["imp_rates"], "d"),
        _buf_arg(series["exp_rates"], "d"),
        has_load,
        soc_min_f,
        soc_max_f,
        soc_init_f,
        reserve_f,
        rte,
        float(peak_limit_cfg) if peak_limit_cfg is not None else None,
        float(max_daily_cycles) if max_daily_cycles is not None else None,
        margin,
        dc_cfg is not None,
        sc_ratio_no_load,
        bytes(win_flags),
        bytes(ch_mask),
        bytes(dis_mask),
        not charge_hours,
        [float(v) for v in base_month_peaks],
        max_load,
        rs_cands,
    )

    out: list[dict[str, Any]] = []
    for (b_kwh, _pcs, strat, _ag), (scalars, act_month_peaks) in zip(jobs, raw_results):
        (
            pv_export_kwh,
            grid_import_kwh,
            self_cons_kwh,
            bat_ch_ac_kwh,
            bat_dis_ac_kwh,
            bat_dis_dc_kwh,
            pv_to_bat_kwh,
            grid_to_bat_kwh,
            grid_charge_cost,
            export_rev,
            baseline_bill,
            actual_bill,
            max_day_dis_kwh,
        ) = scalars
        usable_kwh = max(0.0, b_kwh * (soc_max_f - soc_min_f))
        y1_demand_savings, avg_peak_red = compute_demand_charge_savings(
            dc_cfg, has_load, base_month_peaks, act_month_peaks,
        )
        y1_energy_benefit = export_rev + (baseline_bill - actual_bill)
        eq_cycles = (bat_dis_dc_kwh / usable_kwh) if usable_kwh > 0.0 else 0.0
        sc_rate_pct = (self_cons_kwh / y1_energy_kwh * 100.0) if y1_energy_kwh > 0.0 else 0.0
        if strat == "tou_peak_shaving":
            max_day_cycles_obs = (max_day_dis_kwh / usable_kwh) if usable_kwh > 0.0 else 0.0
            out.append({
                "year1_energy_kwh": y1_energy_kwh,
                "year1_energy_benefit": y1_energy_benefit,
                "year1_demand_savings": y1_demand_savings,
                "year1_gross_benefit": y1_energy_benefit + y1_demand_savings,
                "pv_export_kwh": round(pv_export_kwh, 2),
                "grid_import_kwh": round(grid_import_kwh, 2),
                "self_consumed_kwh": round(self_cons_kwh, 2),
                "self_consumption_pct": round(sc_rate_pct, 2),
                "battery_charge_kwh": round(bat_ch_ac_kwh, 2),
                "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
                "pv_to_bat_kwh": round(pv_to_bat_kwh, 2),
                "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
                "grid_charge_cost": round(grid_charge_cost, 2),
                "equivalent_full_cycles": round(eq_cycles, 1),
                "max_daily_cycles_observed": round(max_day_cycles_obs, 3),
                "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
                "max_monthly_peak_increase_kw": round(
                    max((act_month_peaks[m] - base_month_peaks[m] for m in range(1, 13)), default=0.0), 4
                ),
            })
        else:
            out.append({
                "year1_energy_kwh": y1_energy_kwh,
                "year1_energy_benefit": y1_energy_benefit,
                "year1_demand_savings": y1_demand_savings,
                "year1_gross_benefit": y1_energy_benefit + y1_demand_savings,
                "pv_export_kwh": round(pv_export_kwh, 2),
                "grid_import_kwh": round(grid_import_kwh, 2),
                "self_consumed_kwh": round(self_cons_kwh, 2),
                "self_consumption_pct": round(sc_rate_pct, 2),
                "battery_charge_kwh": round(bat_ch_ac_kwh, 2),
                "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
                "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
                "grid_charge_cost": round(grid_charge_cost, 2),
                "equivalent_full_cycles": round(eq_cycles, 1),
                "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
            })
    return out
