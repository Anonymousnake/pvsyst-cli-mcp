"""Pure-Python deterministic DP spot-price BESS dispatch kernel (exact <1e-9 fallback for Rust ``spot_dp.rs``)."""
from __future__ import annotations

from array import array
import math
from typing import Any

_NEG_INF = -1.0e30
_EPS = 1.0e-9


def _eval_step_py(
    ds: float,
    pv: float,
    clip: float,
    load: float,
    imp_r: float,
    exp_r: float,
    disp_exp_r: float,
    month_demand_active: bool,
    *,
    dt: float,
    is_dc_coupled: bool,
    eta_ch: float,
    eta_dis: float,
    eta_dcdc: float,
    eta_inv: float,
    ac_limit_kw: float,
    pcs_eff: float,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: float,
    curtail_neg: bool,
    deg_cost_per_kwh: float,
    peak_limit_kw: float,
    demand_penalty_per_kw: float,
) -> tuple[bool, float, float, float, float, float, float, float, float, float, float, float, float, float, float, float, float]:
    """Evaluate one step transition; exact Python equivalent of Rust ``eval_step``."""
    pv_raw = pv if pv > 0.0 else 0.0
    if is_dc_coupled:
        base_clip = clip if clip > 0.0 else 0.0
        if ac_limit_kw > 0.0 and pv_raw > ac_limit_kw:
            pv_pos = ac_limit_kw
            clip_pos = base_clip + (pv_raw - ac_limit_kw) / eta_inv
        else:
            pv_pos, clip_pos = pv_raw, base_clip
    else:
        pv_pos, clip_pos = pv_raw, 0.0
    load_pos = load if (has_load and load > 0.0) else 0.0

    net_import_kw = raw_export_kw = sc_kw = 0.0
    bat_ch_kwh = bat_dis_kwh = grid_to_bat_kw = clip_rec_kwh = signed_bess_kw = 0.0

    if abs(ds) <= 1.0e-12:
        if has_load:
            pv_to_load = pv_pos if pv_pos < load_pos else load_pos
            sc_kw = pv_to_load
            net_import_kw = load_pos - pv_to_load
            raw_export_kw = pv_pos - pv_to_load
        else:
            sc_kw = pv_pos * sc_ratio_no_load
            raw_export_kw = pv_pos - sc_kw
    elif ds > 0.0:
        if not is_dc_coupled:
            p_ch_ac = ds / (eta_ch * dt)
            if p_ch_ac > pcs_eff + _EPS:
                return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            if has_load:
                pv_to_load = pv_pos if pv_pos < load_pos else load_pos
                pv_surplus = pv_pos - pv_to_load
                pv_to_bat = p_ch_ac if p_ch_ac < pv_surplus else pv_surplus
                grid_to_bat_kw = max(0.0, p_ch_ac - pv_to_bat)
                if not allow_grid_ch and grid_to_bat_kw > _EPS:
                    return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
                sc_kw = pv_to_load
                net_import_kw = (load_pos - pv_to_load) + grid_to_bat_kw
                raw_export_kw = max(0.0, pv_surplus - pv_to_bat)
            else:
                pv_sc = pv_pos * sc_ratio_no_load
                pv_surplus = pv_pos - pv_sc
                pv_to_bat = p_ch_ac if p_ch_ac < pv_surplus else pv_surplus
                grid_to_bat_kw = max(0.0, p_ch_ac - pv_to_bat)
                if not allow_grid_ch and grid_to_bat_kw > _EPS:
                    return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
                sc_kw = pv_sc
                net_import_kw = grid_to_bat_kw
                raw_export_kw = max(0.0, pv_surplus - pv_to_bat)
            bat_ch_kwh = p_ch_ac * dt
            signed_bess_kw = -p_ch_ac
        else:
            p_dc_needed = ds / (eta_ch * eta_dcdc * dt)
            if p_dc_needed > pcs_eff + _EPS:
                return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            p_from_clip = p_dc_needed if p_dc_needed < clip_pos else clip_pos
            rem_dc = max(0.0, p_dc_needed - p_from_clip)
            pv_dc_avail = pv_pos / eta_inv
            p_from_pv_dc = rem_dc if rem_dc < pv_dc_avail else pv_dc_avail
            pv_ac_rem = max(0.0, pv_pos - p_from_pv_dc * eta_inv)
            rem_after_pv = max(0.0, rem_dc - p_from_pv_dc)
            if rem_after_pv > _EPS:
                if not allow_grid_ch:
                    return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
                grid_to_bat_kw = rem_after_pv / eta_inv
                if ac_limit_kw > 0.0 and grid_to_bat_kw > ac_limit_kw + _EPS:
                    return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            if has_load:
                pv_to_load = pv_ac_rem if pv_ac_rem < load_pos else load_pos
                sc_kw = pv_to_load
                net_import_kw = (load_pos - pv_to_load) + grid_to_bat_kw
                raw_export_kw = max(0.0, pv_ac_rem - pv_to_load)
            else:
                sc_kw = pv_ac_rem * sc_ratio_no_load
                net_import_kw = grid_to_bat_kw
                raw_export_kw = max(0.0, pv_ac_rem - sc_kw)
            bat_ch_kwh = p_dc_needed * dt
            clip_rec_kwh = p_from_clip * dt
            signed_bess_kw = -p_dc_needed
    else:
        if not is_dc_coupled:
            p_dis_ac = (-ds * eta_dis) / dt
            if p_dis_ac > pcs_eff + _EPS:
                return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        else:
            p_dc_out = (-ds * eta_dis * eta_dcdc) / dt
            if p_dc_out > pcs_eff + _EPS:
                return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            p_dis_ac = p_dc_out * eta_inv
            if ac_limit_kw > 0.0 and (pv_pos + p_dis_ac) > ac_limit_kw + _EPS:
                return (False, _NEG_INF, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        if has_load:
            pv_to_load = pv_pos if pv_pos < load_pos else load_pos
            rem_load = load_pos - pv_to_load
            bat_to_load = p_dis_ac if p_dis_ac < rem_load else rem_load
            sc_kw = pv_to_load + bat_to_load
            net_import_kw = rem_load - bat_to_load
            raw_export_kw = (pv_pos - pv_to_load) + (p_dis_ac - bat_to_load)
        else:
            sc_kw = pv_pos * sc_ratio_no_load
            raw_export_kw = (pv_pos - sc_kw) + p_dis_ac
        bat_dis_kwh = p_dis_ac * dt
        signed_bess_kw = p_dis_ac

    if curtail_neg and exp_r < 0.0:
        actual_export_kw, curtailed_kw, neg_avoided_loss = 0.0, raw_export_kw, raw_export_kw * dt * (-exp_r)
    else:
        actual_export_kw, curtailed_kw, neg_avoided_loss = raw_export_kw, 0.0, 0.0

    grid_import_kwh = net_import_kw * dt
    actual_export_kwh = actual_export_kw * dt
    curtailed_kwh = curtailed_kw * dt
    grid_to_bat_kwh = grid_to_bat_kw * dt
    self_consumed_kwh = sc_kw * dt
    pv_kwh, load_kwh = pv_pos * dt, load_pos * dt

    if has_load:
        step_benefit = ((load_pos - net_import_kw) * imp_r + actual_export_kw * disp_exp_r) * dt
    else:
        step_benefit = (sc_kw * imp_r + actual_export_kw * disp_exp_r - grid_to_bat_kw * imp_r) * dt

    wear_cost = bat_dis_kwh * deg_cost_per_kwh
    demand_pen = (
        (net_import_kw - peak_limit_kw) * demand_penalty_per_kw
        if (month_demand_active and has_load and peak_limit_kw > 0.0 and demand_penalty_per_kw > 0.0 and net_import_kw > peak_limit_kw)
        else 0.0
    )
    obj_reward = step_benefit - wear_cost - demand_pen - 1.0e-12 * (bat_ch_kwh + bat_dis_kwh)
    return (
        True, obj_reward, step_benefit, wear_cost, pv_kwh, load_kwh,
        grid_import_kwh, net_import_kw, actual_export_kwh, curtailed_kwh,
        neg_avoided_loss, bat_ch_kwh, bat_dis_kwh, grid_to_bat_kwh,
        clip_rec_kwh, self_consumed_kwh, signed_bess_kw,
    )


def dispatch_spot_dp_py(
    *,
    dt: float,
    months: Any,
    pv_kw: Any,
    clipped_kw: Any,
    load_kw: Any,
    imp_rates: Any,
    exp_rates: Any,
    disp_exp_rates: Any,
    bess_kwh: float,
    pcs_kw: float,
    soc_min_f: float,
    soc_max_f: float,
    soc_init_f: float,
    rte: float,
    is_dc_coupled: bool,
    eta_dcdc: float,
    eta_inv: float,
    ac_limit_kw: float,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: float,
    curtail_neg: bool,
    deg_cost_per_kwh: float,
    peak_limit_kw: float,
    demand_penalty_per_kw: float,
    active_demand_months_mask: int,
    reserve_power_kw: float,
    reserve_soc_frac: float,
    mode_rolling: bool,
    dp_soc_steps: int,
    rolling_horizon_steps: int,
    rolling_step_steps: int,
    return_series: bool,
) -> dict[str, Any]:
    """Pure-Python deterministic DP spot dispatch fallback with <1e-9 parity to Rust."""
    n = len(pv_kw)
    eta_ch = eta_dis = math.sqrt(rte)
    pcs_eff = max(0.0, pcs_kw - reserve_power_kw)
    soc_span_raw = max(0.0, soc_max_f - soc_min_f)
    soc_res_half = 0.5 * max(0.0, min(1.0, reserve_soc_frac)) * soc_span_raw
    eff_min_f = min(soc_max_f, soc_min_f + soc_res_half)
    eff_max_f = max(eff_min_f, soc_max_f - soc_res_half)
    e_min, e_max = bess_kwh * eff_min_f, bess_kwh * eff_max_f
    usable_eff = max(0.0, e_max - e_min)

    baseline_clipped_kwh = 0.0
    if is_dc_coupled:
        for t in range(n):
            c_pos = clipped_kw[t] if (t < len(clipped_kw) and clipped_kw[t] > 0.0) else 0.0
            extra = ((pv_kw[t] - ac_limit_kw) / eta_inv) if (ac_limit_kw > 0.0 and pv_kw[t] > ac_limit_kw) else 0.0
            baseline_clipped_kwh += (c_pos + extra) * dt

    step_kw = dict(
        dt=dt, is_dc_coupled=is_dc_coupled, eta_ch=eta_ch, eta_dis=eta_dis,
        eta_dcdc=eta_dcdc, eta_inv=eta_inv, ac_limit_kw=ac_limit_kw, pcs_eff=pcs_eff,
        allow_grid_ch=allow_grid_ch, has_load=has_load, sc_ratio_no_load=sc_ratio_no_load,
        curtail_neg=curtail_neg, deg_cost_per_kwh=deg_cost_per_kwh,
        peak_limit_kw=peak_limit_kw, demand_penalty_per_kw=demand_penalty_per_kw,
    )

    if bess_kwh <= _EPS or pcs_eff <= _EPS or usable_eff <= _EPS or n == 0:
        idle_soc = min(e_max, max(e_min, bess_kwh * soc_init_f)) if bess_kwh > _EPS else 0.0
        month_peaks = [0.0] * 12
        total_pv = total_load = total_imp = total_exp = total_curt = total_neg_avoid = total_sc = total_ben = 0.0
        total_merch_exp_rev = total_non_neg_merch = total_disp_exp_rev = 0.0
        bess_ser = [0.0] * n if return_series else []
        soc_ser = [0.0] * n if return_series else []
        curt_ser = [0.0] * n if return_series else []
        exp_ser = [0.0] * n if return_series else []
        for t in range(n):
            c_val = clipped_kw[t] if (is_dc_coupled and t < len(clipped_kw)) else 0.0
            ev = _eval_step_py(0.0, pv_kw[t], c_val, load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t], False, **step_kw)
            total_ben += ev[2]
            total_pv += ev[4]
            total_load += ev[5]
            total_imp += ev[6]
            total_exp += ev[8]
            total_merch_exp_rev += ev[8] * exp_rates[t]
            if exp_rates[t] >= 0.0:
                total_non_neg_merch += ev[8] * exp_rates[t]
            total_disp_exp_rev += ev[8] * disp_exp_rates[t]
            total_curt += ev[9]
            total_neg_avoid += ev[10]
            total_sc += ev[15]
            mi = months[t] - 1
            if 0 <= mi < 12 and ev[7] > month_peaks[mi]:
                month_peaks[mi] = ev[7]
            if return_series:
                soc_ser[t] = (idle_soc / bess_kwh) * 100.0 if bess_kwh > _EPS else 0.0
                curt_ser[t] = ev[9] / dt
                exp_ser[t] = ev[8]
        out = {
            "year1_energy_kwh": total_pv, "year1_energy_benefit": total_ben, "cycling_shadow_cost": 0.0,
            "self_consumed_kwh": total_sc, "total_pv_kwh": total_pv, "total_load_kwh": total_load,
            "grid_import_kwh": total_imp, "actual_export_kwh": total_exp,
            "merchant_export_revenue": total_merch_exp_rev, "non_neg_merchant_export_revenue": total_non_neg_merch,
            "post_cfd_export_revenue": total_disp_exp_rev, "ppa_cfd_settlement_delta": total_disp_exp_rev - total_merch_exp_rev,
            "negative_price_curtailed_kwh": total_curt, "negative_price_avoided_loss": total_neg_avoid,
            "battery_charge_kwh": 0.0, "battery_discharge_kwh": 0.0, "grid_to_bat_kwh": 0.0,
            "clipping_recovered_kwh": 0.0, "baseline_clipped_kwh": baseline_clipped_kwh,
            "usable_eff_kwh": usable_eff, "initial_soc_kwh": idle_soc, "terminal_soc_kwh": idle_soc,
            "month_peaks": month_peaks,
        }
        if return_series:
            out.update(bess_power_kw=bess_ser, soc_pct=soc_ser, curtailed_kw=curt_ser, export_kwh=exp_ser)
        return out

    m_states = max(3, int(dp_soc_steps))
    step_e = usable_eff / (m_states - 1)
    soc_grid = [e_min + i * step_e for i in range(m_states)]
    init_e = min(e_max, max(e_min, bess_kwh * soc_init_f))
    init_idx = max(0, min(m_states - 1, int(math.floor(((init_e - e_min) / step_e) + 0.5))))

    max_ch_ds = (pcs_eff * eta_ch * eta_dcdc * dt) if is_dc_coupled else (pcs_eff * eta_ch * dt)
    max_dis_ds = ((pcs_eff * dt) / (eta_dis * eta_dcdc)) if is_dc_coupled else ((pcs_eff * dt) / eta_dis)
    if step_e > max_ch_ds + _EPS and step_e > max_dis_ds + _EPS:
        raise ValueError(
            f"dp_soc_steps={m_states} yields SOC grid step {step_e:.3f} kWh exceeding single-step BESS capability "
            f"(max charge {max_ch_ds:.3f} kWh, max discharge {max_dis_ds:.3f} kWh); increase bess_params.dp_soc_steps"
        )
    max_up = min(m_states - 1, int(math.floor(max_ch_ds / step_e)) + 1)
    max_dn = min(m_states - 1, int(math.floor(max_dis_ds / step_e)) + 1)
    chosen_next = [init_idx] * n

    if not mode_rolling:
        policy = [array("H", [0]) * m_states for _ in range(n)]
        v_next = [_NEG_INF] * m_states
        v_next[init_idx] = 0.0
        for t in range(n - 1, -1, -1):
            pv = pv_kw[t]
            clip = clipped_kw[t] if (is_dc_coupled and t < len(clipped_kw)) else 0.0
            ld, imp_r, exp_r, disp_r = load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t]
            m_act = bool(active_demand_months_mask & (1 << max(0, min(11, months[t] - 1))))
            v_curr = [_NEG_INF] * m_states
            p_row = policy[t]
            for i in range(m_states):
                s_i = soc_grid[i]
                j_lo, j_hi = max(0, i - max_dn), min(m_states - 1, i + max_up)
                best_val, best_j = _NEG_INF, i
                for j in range(j_lo, j_hi + 1):
                    vn = v_next[j]
                    if vn <= _NEG_INF * 0.5:
                        continue
                    ev = _eval_step_py(soc_grid[j] - s_i, pv, clip, ld, imp_r, exp_r, disp_r, m_act, **step_kw)
                    if ev[0]:
                        cand = ev[1] + vn
                        if cand > best_val + 1.0e-11:
                            best_val, best_j = cand, j
                v_curr[i] = best_val
                p_row[i] = best_j
            v_next = v_curr
        cur = init_idx
        for t in range(n):
            nxt = policy[t][cur]
            chosen_next[t] = nxt
            cur = nxt
    else:
        rem_up = [0] * (n + 1)
        rem_dn = [0] * (n + 1)
        for t in range(n - 1, -1, -1):
            pv_raw = max(0.0, pv_kw[t])
            clip_raw = max(0.0, clipped_kw[t]) if (is_dc_coupled and t < len(clipped_kw)) else 0.0
            if is_dc_coupled and ac_limit_kw > 0.0 and pv_raw > ac_limit_kw:
                pv_p, clip_p = ac_limit_kw, clip_raw + (pv_raw - ac_limit_kw) / eta_inv
            else:
                pv_p, clip_p = pv_raw, clip_raw
            ld_p = max(0.0, load_kw[t]) if has_load else 0.0
            if allow_grid_ch:
                if is_dc_coupled and ac_limit_kw > 0.0:
                    max_p_dc = min(pcs_eff, clip_p + pv_p / eta_inv + ac_limit_kw / eta_inv)
                    s_up = min(max_up, int(math.floor(max_p_dc * eta_ch * eta_dcdc * dt / step_e)))
                else:
                    s_up = min(max_up, int(math.floor(max_ch_ds / step_e)))
            elif not is_dc_coupled:
                pv_surp = max(0.0, pv_p - ld_p) if has_load else pv_p * (1.0 - sc_ratio_no_load)
                s_up = min(max_up, int(math.floor(min(pcs_eff, pv_surp) * eta_ch * dt / step_e)))
            else:
                p_avail = min(pcs_eff, clip_p + pv_p / eta_inv)
                s_up = min(max_up, int(math.floor(p_avail * eta_ch * eta_dcdc * dt / step_e)))
            if is_dc_coupled and ac_limit_kw > 0.0:
                p_dc_room = min(pcs_eff, max(0.0, ac_limit_kw - pv_p) / eta_inv)
                s_dn = min(max_dn, int(math.floor((p_dc_room * dt) / (eta_dis * eta_dcdc * step_e))))
            else:
                s_dn = min(max_dn, int(math.floor(max_dis_ds / step_e)))
            rem_up[t] = rem_up[t + 1] + s_up
            rem_dn[t] = rem_dn[t + 1] + s_dn

        h_steps = max(1, int(rolling_horizon_steps))
        s_steps = max(1, min(h_steps, int(rolling_step_steps)))
        term_eff = (eta_dis * eta_dcdc * eta_inv) if is_dc_coupled else eta_dis
        cur = init_idx
        t0 = 0
        while t0 < n:
            t1 = min(n, t0 + h_steps)
            win_len, is_final = t1 - t0, (t1 == n)
            sum_pos = cnt_pos = 0.0
            for t in range(t0, t1):
                ref_p = max(imp_rates[t], disp_exp_rates[t]) if has_load else disp_exp_rates[t]
                if ref_p > 0.0:
                    sum_pos += ref_p
                    cnt_pos += 1
            term_rate = max(0.0, ((sum_pos / cnt_pos) if cnt_pos > 0 else 0.0) * term_eff - deg_cost_per_kwh * term_eff)
            vn_arr = ([_NEG_INF] * m_states) if is_final else [(soc_grid[j] - e_min) * term_rate for j in range(m_states)]
            if is_final:
                vn_arr[init_idx] = 0.0
            p_win = [array("H", [0]) * m_states for _ in range(win_len)]
            for k in range(win_len - 1, -1, -1):
                t = t0 + k
                cone_lo = max(0, init_idx - rem_up[t + 1])
                cone_hi = min(m_states - 1, init_idx + rem_dn[t + 1])
                pv = pv_kw[t]
                clip = clipped_kw[t] if (is_dc_coupled and t < len(clipped_kw)) else 0.0
                ld, imp_r, exp_r, disp_r = load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t]
                m_act = bool(active_demand_months_mask & (1 << max(0, min(11, months[t] - 1))))
                vc_arr = [_NEG_INF] * m_states
                p_row = p_win[k]
                for i in range(m_states):
                    s_i = soc_grid[i]
                    j_lo = max(cone_lo, max(0, i - max_dn))
                    j_hi = min(cone_hi, min(m_states - 1, i + max_up))
                    best_val, best_j = _NEG_INF, i
                    for j in range(j_lo, j_hi + 1):
                        vn = vn_arr[j]
                        if vn <= _NEG_INF * 0.5:
                            continue
                        ev = _eval_step_py(soc_grid[j] - s_i, pv, clip, ld, imp_r, exp_r, disp_r, m_act, **step_kw)
                        if ev[0]:
                            cand = ev[1] + vn
                            if cand > best_val + 1.0e-11:
                                best_val, best_j = cand, j
                    vc_arr[i] = best_val
                    p_row[i] = best_j
                vn_arr = vc_arr
            if is_final and vn_arr[cur] <= _NEG_INF * 0.5:
                raise ValueError("Rolling-horizon spot DP could not satisfy strict terminal SOC equality")
            exec_len = win_len if is_final else min(s_steps, win_len)
            for k in range(exec_len):
                nxt = p_win[k][cur]
                chosen_next[t0 + k] = nxt
                cur = nxt
            t0 += exec_len

    month_peaks = [0.0] * 12
    total_pv = total_load = total_imp = total_exp = total_curt = total_neg_avoid = 0.0
    total_merch_exp_rev = total_non_neg_merch = total_disp_exp_rev = 0.0
    total_sc = total_ben = total_wear = total_ch = total_dis = total_g2b = total_clip_rec = 0.0
    bess_ser = [0.0] * n if return_series else []
    soc_ser = [0.0] * n if return_series else []
    curt_ser = [0.0] * n if return_series else []
    exp_ser = [0.0] * n if return_series else []

    cur = init_idx
    for t in range(n):
        nxt = chosen_next[t]
        c_val = clipped_kw[t] if (is_dc_coupled and t < len(clipped_kw)) else 0.0
        ev = _eval_step_py(soc_grid[nxt] - soc_grid[cur], pv_kw[t], c_val, load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t], False, **step_kw)
        total_ben += ev[2]
        total_wear += ev[3]
        total_pv += ev[4]
        total_load += ev[5]
        total_imp += ev[6]
        total_exp += ev[8]
        total_merch_exp_rev += ev[8] * exp_rates[t]
        if exp_rates[t] >= 0.0:
            total_non_neg_merch += ev[8] * exp_rates[t]
        total_disp_exp_rev += ev[8] * disp_exp_rates[t]
        total_curt += ev[9]
        total_neg_avoid += ev[10]
        total_ch += ev[11]
        total_dis += ev[12]
        total_g2b += ev[13]
        total_clip_rec += ev[14]
        total_sc += ev[15]
        mi = months[t] - 1
        if 0 <= mi < 12 and ev[7] > month_peaks[mi]:
            month_peaks[mi] = ev[7]
        cur = nxt
        if return_series:
            bess_ser[t] = ev[16]
            soc_ser[t] = (soc_grid[cur] / bess_kwh) * 100.0
            curt_ser[t] = ev[9] / dt
            exp_ser[t] = ev[8]

    out = {
        "year1_energy_kwh": total_pv + total_clip_rec, "year1_energy_benefit": total_ben,
        "cycling_shadow_cost": total_wear, "self_consumed_kwh": total_sc,
        "total_pv_kwh": total_pv, "total_load_kwh": total_load, "grid_import_kwh": total_imp,
        "actual_export_kwh": total_exp, "merchant_export_revenue": total_merch_exp_rev,
        "non_neg_merchant_export_revenue": total_non_neg_merch, "post_cfd_export_revenue": total_disp_exp_rev,
        "ppa_cfd_settlement_delta": total_disp_exp_rev - total_merch_exp_rev,
        "negative_price_curtailed_kwh": total_curt, "negative_price_avoided_loss": total_neg_avoid,
        "battery_charge_kwh": total_ch, "battery_discharge_kwh": total_dis,
        "grid_to_bat_kwh": total_g2b, "clipping_recovered_kwh": total_clip_rec,
        "baseline_clipped_kwh": baseline_clipped_kwh, "usable_eff_kwh": usable_eff,
        "initial_soc_kwh": soc_grid[init_idx], "terminal_soc_kwh": soc_grid[cur], "month_peaks": month_peaks,
    }
    if return_series:
        out.update(bess_power_kw=bess_ser, soc_pct=soc_ser, curtailed_kw=curt_ser, export_kwh=exp_ser)
    return out
