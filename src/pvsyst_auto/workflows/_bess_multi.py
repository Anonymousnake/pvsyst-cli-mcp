"""Multi-constraint coupled 8760h BESS optimizer (Rust + pure-Python fallback, v0.25.0).

Simultaneously couples:
  1. 8760h spot / TOU price arbitrage (negative-price zero-export + cycling wear)
  2. Monthly peak demand charge optimization (optimal monthly peak cap P_peak_m*)
  3. Bidirectional transformer / PCC capacity cap (strict import <= cap & export <= cap)
  4. Ancillary reserve power & SOC bands
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

MULTI_CONSTRAINT_STRATEGIES = frozenset(("multi_constraint", "spot_demand_coupled"))
_BIG_M = 1e6
_INV_PHI = 0.6180339887498949


def _eval_step_py(
    pv_t: float, load_t: float, imp_r: float, exp_r: float, disp_exp_r: float, p_bat: float, dt: float,
    has_load: bool, sc_ratio_no_load: float, curtail_neg: bool, deg_cost: float, has_xfmr: bool, xfmr_cap: float,
) -> tuple[float, float, float, float, float, float, float, float]:
    p_dis = max(0.0, p_bat)
    p_chg = max(0.0, -p_bat)
    if has_load:
        pv_to_load = min(pv_t, load_t)
        pv_surplus = max(0.0, pv_t - pv_to_load)
        rem_load = max(0.0, load_t - pv_to_load)
        pv_to_bat = min(p_chg, pv_surplus)
        g2b = max(0.0, p_chg - pv_to_bat)
        bat_to_load = min(p_dis, rem_load)
        bat_to_grid = max(0.0, p_dis - bat_to_load)
        pv_to_grid = max(0.0, pv_surplus - pv_to_bat)
        imp_kw = max(0.0, rem_load - bat_to_load) + g2b
        exp_kw = pv_to_grid + bat_to_grid
        sc_kw = pv_to_load + bat_to_load
    else:
        pv_sc = pv_t * sc_ratio_no_load
        pv_surplus = max(0.0, pv_t - pv_sc)
        pv_to_bat = min(p_chg, pv_surplus)
        g2b = max(0.0, p_chg - pv_to_bat)
        imp_kw = g2b
        exp_kw = max(0.0, pv_surplus - pv_to_bat) + p_dis
        sc_kw = pv_sc

    neg_curt = 0.0
    if curtail_neg and exp_r < 0.0 and exp_kw > 0.0:
        neg_curt = exp_kw
        exp_kw = 0.0
    xfmr_curt = 0.0
    if has_xfmr and exp_kw > xfmr_cap:
        xfmr_curt = exp_kw - xfmr_cap
        exp_kw = xfmr_cap
    cyc_cost = deg_cost * (p_dis + p_chg) * dt
    step_val = (exp_kw * disp_exp_r - imp_kw * imp_r) * dt - cyc_cost
    return step_val, imp_kw, exp_kw, neg_curt, xfmr_curt, sc_kw, g2b, cyc_cost


def _compute_segment_end_feasibility_py(
    segments: list[tuple[int, list[int]]], pv_kw, load_kw, exp_rates, soc_grid: list[float],
    init_year_s: int, *, dt: float, rte: float, bess_kwh: float, p_eff: float, allow_grid_ch: bool,
    has_load: bool, sc_ratio_no_load: float, curtail_neg: bool, has_xfmr: bool, sched_xfmr_cap: float,
) -> list[list[bool]]:
    n_segs = len(segments)
    n_states = len(soc_grid)
    seg_end_feas = [[True] * n_states for _ in range(n_segs)]
    if n_segs == 0 or n_states <= 1 or p_eff <= 1e-9 or bess_kwh <= 1e-9:
        return seg_end_feas
    eta = math.sqrt(rte)
    de = soc_grid[1] - soc_grid[0]
    max_chg = min(n_states - 1, max(1, int(math.floor(p_eff * eta * dt / de))))
    max_dis = min(n_states - 1, max(1, int(math.floor(p_eff / eta * dt / de))))
    feas_after = [s >= init_year_s for s in range(n_states)]
    seg_end_feas[n_segs - 1] = list(feas_after)

    for seg_i in range(n_segs - 1, 0, -1):
        for t in reversed(segments[seg_i][1]):
            pv_t, load_t, exp_r = pv_kw[t], load_kw[t], exp_rates[t]
            pv_surplus = max(0.0, pv_t - load_t) if has_load else pv_t * (1.0 - sc_ratio_no_load)
            rem_load = max(0.0, load_t - pv_t) if has_load else 0.0
            p_chg_base = p_eff if allow_grid_ch else min(p_eff, pv_surplus)
            p_chg_strict = min(p_chg_base, pv_surplus + max(0.0, sched_xfmr_cap - rem_load)) if has_xfmr else p_chg_base
            max_exp_allowed = 0.0 if (curtail_neg and exp_r < 0.0) else (sched_xfmr_cap if has_xfmr else math.inf)
            p_dis_max = min(p_eff, rem_load + max_exp_allowed)
            sc_strict = min(max_chg, int(math.floor(p_chg_strict * eta * dt / de)))
            sd_hi = min(max_dis, int(math.floor(p_dis_max / eta * dt / de)))

            next_strict = [False] * n_states
            any_strict = False
            for s in range(n_states):
                s_lo = max(0, s - sd_hi)
                s_hi = min(n_states - 1, s + sc_strict)
                es = soc_grid[s]
                for ns in range(s_lo, s_hi + 1):
                    if not feas_after[ns]:
                        continue
                    ds = soc_grid[ns] - es
                    p_bat = -(ds / (eta * dt)) if ds > 0.0 else ((-ds) * eta / dt if ds < 0.0 else 0.0)
                    if p_bat > p_dis_max + 1e-7 or -p_bat > p_chg_strict + 1e-7:
                        continue
                    if has_xfmr:
                        p_dis = max(0.0, p_bat)
                        p_chg = max(0.0, -p_bat)
                        if has_load:
                            imp_kw = max(0.0, rem_load - min(p_dis, rem_load)) + max(0.0, p_chg - min(p_chg, pv_surplus))
                        else:
                            imp_kw = max(0.0, p_chg - min(p_chg, pv_surplus))
                        if imp_kw > sched_xfmr_cap + 1e-6:
                            continue
                    next_strict[s] = True
                    any_strict = True
                    break
            if any_strict:
                feas_after = next_strict
            else:
                sc_base = min(max_chg, int(math.floor(p_chg_base * eta * dt / de)))
                next_relax = [False] * n_states
                any_relax = False
                for s in range(n_states):
                    s_lo = max(0, s - sd_hi)
                    s_hi = min(n_states - 1, s + sc_base)
                    es = soc_grid[s]
                    for ns in range(s_lo, s_hi + 1):
                        if not feas_after[ns]:
                            continue
                        ds = soc_grid[ns] - es
                        p_bat = -(ds / (eta * dt)) if ds > 0.0 else ((-ds) * eta / dt if ds < 0.0 else 0.0)
                        if p_bat <= p_dis_max + 1e-7 and -p_bat <= p_chg_base + 1e-7:
                            next_relax[s] = True
                            any_relax = True
                            break
                if any_relax:
                    feas_after = next_relax
        seg_end_feas[seg_i - 1] = list(feas_after)
    return seg_end_feas


def _solve_month_dp_py(
    idxs: list[int], pv_kw, load_kw, imp_rates, exp_rates, disp_exp_rates, soc_grid: list[float],
    start_idx: int, peak_cap_kw: float, term_price: float, is_last_seg: bool, end_feas: list[bool],
    *, dt: float, rte: float, p_eff: float, allow_grid_ch: bool, has_load: bool,
    sc_ratio_no_load: float, curtail_neg: bool, deg_cost: float, has_xfmr: bool, sched_xfmr_cap: float,
) -> tuple[float, int, float, list[int]]:
    m_len = len(idxs)
    n_states = len(soc_grid)
    eta = math.sqrt(rte)
    if has_xfmr and math.isfinite(peak_cap_kw):
        eff_imp_cap = min(peak_cap_kw, sched_xfmr_cap)
    elif math.isfinite(peak_cap_kw):
        eff_imp_cap = peak_cap_kw
    elif has_xfmr:
        eff_imp_cap = sched_xfmr_cap
    else:
        eff_imp_cap = math.inf

    if m_len == 0 or n_states <= 1 or p_eff <= 1e-9:
        pk = 0.0
        val = 0.0
        for t in idxs:
            sv, imp_kw, *_ = _eval_step_py(
                pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t], 0.0, dt,
                has_load, sc_ratio_no_load, curtail_neg, deg_cost, has_xfmr, sched_xfmr_cap,
            )
            pk = max(pk, imp_kw)
            val += sv
        return val, start_idx, pk, [start_idx] * m_len

    de = soc_grid[1] - soc_grid[0]
    max_chg = min(n_states - 1, max(1, int(math.floor(p_eff * eta * dt / de))))
    max_dis = min(n_states - 1, max(1, int(math.floor(p_eff / eta * dt / de))))
    e_start = soc_grid[start_idx]
    v_next = [
        -1e18 if not end_feas[s] else (0.0 if is_last_seg else (soc_grid[s] - e_start) * term_price * eta)
        for s in range(n_states)
    ]
    policy = [[0] * n_states for _ in range(m_len)]

    for step in range(m_len - 1, -1, -1):
        t = idxs[step]
        pv_t, load_t, imp_r, exp_r, dexp_r = pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t]
        pv_surplus = max(0.0, pv_t - load_t) if has_load else pv_t * (1.0 - sc_ratio_no_load)
        rem_load = max(0.0, load_t - pv_t) if has_load else 0.0
        p_chg_max = p_eff if allow_grid_ch else min(p_eff, pv_surplus)
        if math.isfinite(eff_imp_cap):
            p_chg_max = min(p_chg_max, pv_surplus + max(0.0, eff_imp_cap - rem_load))
        max_exp_allowed = 0.0 if (curtail_neg and exp_r < 0.0) else (sched_xfmr_cap if has_xfmr else math.inf)
        p_dis_max = min(p_eff, rem_load + max_exp_allowed)
        sc_hi = min(max_chg, int(math.floor(p_chg_max * eta * dt / de)))
        sd_hi = min(max_dis, int(math.floor(p_dis_max / eta * dt / de)))
        v_cur = [-math.inf] * n_states
        pol_row = policy[step]
        for s in range(n_states):
            s_lo = max(0, s - sd_hi)
            s_hi = min(n_states - 1, s + sc_hi)
            best_v, best_ns = -math.inf, s
            es = soc_grid[s]
            for ns in range(s_lo, s_hi + 1):
                ds = soc_grid[ns] - es
                p_bat = -(ds / (eta * dt)) if ds > 0.0 else ((-ds) * eta / dt if ds < 0.0 else 0.0)
                if p_bat > p_dis_max + 1e-7 or -p_bat > p_chg_max + 1e-7:
                    continue
                sv, imp_kw, *_ = _eval_step_py(
                    pv_t, load_t, imp_r, exp_r, dexp_r, p_bat, dt,
                    has_load, sc_ratio_no_load, curtail_neg, deg_cost, has_xfmr, sched_xfmr_cap,
                )
                excess = max(0.0, imp_kw - eff_imp_cap) if math.isfinite(eff_imp_cap) else 0.0
                tot = sv - _BIG_M * excess + v_next[ns]
                if tot > best_v:
                    best_v, best_ns = tot, ns
            v_cur[s] = best_v
            pol_row[s] = best_ns
        v_next = v_cur

    s = start_idx
    actions: list[int] = []
    act_pk = 0.0
    exact_val = 0.0
    for step, t in enumerate(idxs):
        ns = policy[step][s]
        actions.append(ns)
        ds = soc_grid[ns] - soc_grid[s]
        p_bat = -(ds / (eta * dt)) if ds > 0.0 else ((-ds) * eta / dt if ds < 0.0 else 0.0)
        sv, imp_kw, *_ = _eval_step_py(
            pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t], p_bat, dt,
            has_load, sc_ratio_no_load, curtail_neg, deg_cost, has_xfmr, sched_xfmr_cap,
        )
        act_pk = max(act_pk, imp_kw)
        exact_val += sv
        s = ns
    return exact_val, s, act_pk, actions


def dispatch_multi_constraint_py(
    *, dt: float, months, pv_kw, load_kw, imp_rates, exp_rates, disp_exp_rates,
    bess_kwh: float, pcs_kw: float, soc_min: float, soc_max: float, soc_init: float, rte: float,
    allow_grid_ch: bool, has_load: bool, sc_ratio_no_load: float, curtail_neg: bool,
    deg_cost_per_kwh: float, demand_rate_per_kw_month: float, active_demand_months_mask: int,
    transformer_limit_kw: float, reserve_power_kw: float, reserve_soc_frac: float,
    dp_soc_steps: int, return_series: bool, monthly_cap_cost_limit: float = 0.0,
) -> dict[str, Any]:
    """Pure-Python fallback mirroring rust/pvsyst_core_rs/src/multi_bess.rs."""
    if not (0.0 <= reserve_soc_frac <= 0.5):
        raise ValueError("Invalid ancillary reserve bounds")
    if bess_kwh > 1e-9 and (soc_min + reserve_soc_frac >= soc_max - reserve_soc_frac - 1e-9):
        raise ValueError("Ancillary SOC reserve exceeds usable [soc_min, soc_max] window")
    n = len(pv_kw)
    eta = math.sqrt(rte)
    e_lo = (soc_min + reserve_soc_frac) * bess_kwh
    e_hi = (soc_max - reserve_soc_frac) * bess_kwh
    usable = max(0.0, e_hi - e_lo)
    e_init = max(e_lo, min(e_hi, soc_init * bess_kwh))
    p_eff = max(0.0, pcs_kw - reserve_power_kw)
    has_xfmr = transformer_limit_kw > 0.0
    sched_xfmr_cap = max(0.0, transformer_limit_kw - reserve_power_kw) if has_xfmr else 0.0
    n_states = max(11, min(201, dp_soc_steps)) if (usable > 1e-6 and p_eff > 1e-6) else 1
    soc_grid = [e_init] if n_states == 1 else [e_lo + usable * k / (n_states - 1) for k in range(n_states)]
    init_year_s = 0 if n_states == 1 else max(0, min(n_states - 1, int(round((e_init - e_lo) / max(usable, 1e-9) * (n_states - 1)))))
    cur_s = init_year_s
    initial_soc_kwh = soc_grid[cur_s]

    # Contiguous chronological month segments (preserves SOC across Dec->Jan rollovers)
    segments: list[tuple[int, list[int]]] = []
    for t in range(n):
        m = max(1, min(12, int(months[t]))) - 1
        if segments and segments[-1][0] == m:
            segments[-1][1].append(t)
        else:
            segments.append((m, [t]))

    seg_end_feas = _compute_segment_end_feasibility_py(
        segments, pv_kw, load_kw, exp_rates, soc_grid, init_year_s,
        dt=dt, rte=rte, bess_kwh=bess_kwh, p_eff=p_eff, allow_grid_ch=allow_grid_ch,
        has_load=has_load, sc_ratio_no_load=sc_ratio_no_load, curtail_neg=curtail_neg,
        has_xfmr=has_xfmr, sched_xfmr_cap=sched_xfmr_cap,
    )

    chosen_start = [0] * n
    chosen_next = [0] * n
    opt_caps = [0.0] * 12

    n_segs = len(segments)
    for seg_i, (m, idxs) in enumerate(segments):
        if not idxs:
            continue
        is_last = seg_i + 1 == n_segs
        end_feas = seg_end_feas[seg_i]
        if not is_last:
            sum_r = 0.0
            for t in segments[seg_i + 1][1]:
                r_pos = imp_rates[t]
                if r_pos > 0.0:
                    sum_r += r_pos
            term_p = sum_r / max(1, len(segments[seg_i + 1][1]))
        else:
            term_p = 0.0
        base_pk = max((max(0.0, load_kw[t] - pv_kw[t]) if has_load else 0.0 for t in idxs), default=0.0)
        dem_act = has_load and demand_rate_per_kw_month > 1e-6 and bool(active_demand_months_mask & (1 << m)) and n_states > 1

        if dem_act:
            lo_p = max(0.0, base_pk - p_eff)
            hi_p = min(base_pk + p_eff, sched_xfmr_cap) if has_xfmr else (base_pk + p_eff)
            hi_p = max(lo_p, hi_p)

            def _ev(cap_v: float) -> float:
                v_m, end_s_m, pk_m, _ = _solve_month_dp_py(
                    idxs, pv_kw, load_kw, imp_rates, exp_rates, disp_exp_rates, soc_grid, cur_s, cap_v, term_p,
                    is_last, end_feas, dt=dt, rte=rte, p_eff=p_eff, allow_grid_ch=allow_grid_ch,
                    has_load=has_load, sc_ratio_no_load=sc_ratio_no_load, curtail_neg=curtail_neg,
                    deg_cost=deg_cost_per_kwh, has_xfmr=has_xfmr, sched_xfmr_cap=sched_xfmr_cap,
                )
                raw_dc = demand_rate_per_kw_month * pk_m
                dc = min(raw_dc, monthly_cap_cost_limit) if monthly_cap_cost_limit > 0.0 else raw_dc
                xp = (_BIG_M * max(0.0, pk_m - sched_xfmr_cap)) if has_xfmr else 0.0
                fp = 1e18 if not end_feas[end_s_m] else 0.0
                return v_m - dc - xp - fp

            n_grid = 8
            g_pts = [lo_p + (hi_p - lo_p) * k / n_grid for k in range(n_grid + 1)]
            g_sc = [_ev(cp) for cp in g_pts]
            best_idx = max(range(n_grid + 1), key=lambda k: g_sc[k])
            best_c, best_sc = g_pts[best_idx], g_sc[best_idx]
            a, b = g_pts[max(0, best_idx - 1)], g_pts[min(n_grid, best_idx + 1)]
            if b - a > 0.25:
                c = b - _INV_PHI * (b - a)
                d = a + _INV_PHI * (b - a)
                fc, fd = _ev(c), _ev(d)
                if fc > best_sc: best_c, best_sc = c, fc
                if fd > best_sc: best_c, best_sc = d, fd
                for _ in range(4):
                    if b - a <= 0.25:
                        break
                    if fc < fd:
                        a, c, fc = c, d, fd
                        d = a + _INV_PHI * (b - a)
                        fd = _ev(d)
                        if fd > best_sc: best_c, best_sc = d, fd
                    else:
                        b, d, fd = d, c, fc
                        c = b - _INV_PHI * (b - a)
                        fc = _ev(c)
                        if fc > best_sc: best_c, best_sc = c, fc
            if lo_p + 1e-6 < base_pk < hi_p - 1e-6:
                sc_b = _ev(base_pk)
                if sc_b > best_sc:
                    best_c, best_sc = base_pk, sc_b
            unc_cap = sched_xfmr_cap if has_xfmr else math.inf
            if not math.isfinite(unc_cap) or unc_cap > hi_p + 1e-6:
                sc_u = _ev(unc_cap)
                if sc_u > best_sc:
                    best_c = unc_cap
            cap_use = best_c
        elif has_xfmr:
            cap_use = sched_xfmr_cap
        else:
            cap_use = math.inf

        _, end_s, act_pk, acts = _solve_month_dp_py(
            idxs, pv_kw, load_kw, imp_rates, exp_rates, disp_exp_rates, soc_grid, cur_s, cap_use, term_p,
            is_last, end_feas, dt=dt, rte=rte, p_eff=p_eff, allow_grid_ch=allow_grid_ch, has_load=has_load,
            sc_ratio_no_load=sc_ratio_no_load, curtail_neg=curtail_neg, deg_cost=deg_cost_per_kwh,
            has_xfmr=has_xfmr, sched_xfmr_cap=sched_xfmr_cap,
        )
        opt_caps[m] = max(opt_caps[m], cap_use if math.isfinite(cap_use) else act_pk)
        st_s = cur_s
        for t, ns in zip(idxs, acts):
            chosen_start[t] = st_s
            chosen_next[t] = ns
            st_s = ns
        cur_s = end_s

    y1_e = y1_ben = merch_rev = non_neg_rev = post_cfd = cfd_delta = cyc_sum = 0.0
    sc_kwh = tot_pv = chg_kwh = dis_kwh = g2b_kwh = neg_curt_kwh = neg_avoid = xfmr_curt_kwh = act_exp_kwh = 0.0
    m_peaks = [0.0] * 12
    max_imp = max_exp = 0.0
    xfmr_viol = bess_xfmr_viol = soc_viol = 0
    s_pow: list[float] = []
    s_soc: list[float] = []
    s_curt: list[float] = []
    s_exp: list[float] = []

    for t in range(n):
        s, ns = chosen_start[t], chosen_next[t]
        ds = soc_grid[ns] - soc_grid[s]
        p_bat = -(ds / (eta * dt)) if ds > 0.0 else ((-ds) * eta / dt if ds < 0.0 else 0.0)
        p_dis, p_chg = max(0.0, p_bat), max(0.0, -p_bat)
        _, imp_kw, exp_kw, nc_kw, xc_kw, sc_kw, g2b_kw, cyc_c = _eval_step_py(
            pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t], p_bat, dt,
            has_load, sc_ratio_no_load, curtail_neg, deg_cost_per_kwh, has_xfmr, sched_xfmr_cap,
        )
        base_imp = load_kw[t] if has_load else 0.0
        exp_t = exp_kw * dt
        m_rev = exp_t * exp_rates[t]
        pc_rev = exp_t * disp_exp_rates[t]
        y1_ben += (base_imp - imp_kw) * imp_rates[t] * dt + pc_rev
        merch_rev += m_rev
        if exp_rates[t] >= 0.0:
            non_neg_rev += m_rev
        post_cfd += pc_rev
        cfd_delta += pc_rev - m_rev
        cyc_sum += cyc_c
        tot_pv += pv_kw[t] * dt
        sc_kwh += sc_kw * dt
        act_exp_kwh += exp_t
        y1_e += (sc_kw + exp_kw) * dt
        chg_kwh += p_chg * dt
        dis_kwh += p_dis * dt
        g2b_kwh += g2b_kw * dt
        neg_curt_kwh += nc_kw * dt
        if nc_kw > 0.0 and exp_rates[t] < 0.0:
            neg_avoid += nc_kw * dt * (-exp_rates[t])
        xfmr_curt_kwh += xc_kw * dt
        mi = max(1, min(12, int(months[t]))) - 1
        m_peaks[mi] = max(m_peaks[mi], imp_kw)
        max_imp = max(max_imp, imp_kw)
        max_exp = max(max_exp, exp_kw)
        if transformer_limit_kw > 0.0:
            if imp_kw > transformer_limit_kw + 1e-4 or exp_kw > transformer_limit_kw + 1e-4:
                xfmr_viol += 1
            if (p_chg > 1e-6 and imp_kw > transformer_limit_kw + 1e-4) or exp_kw > transformer_limit_kw + 1e-4:
                bess_xfmr_viol += 1
        if bess_kwh > 1e-9 and (soc_grid[ns] < e_lo - 1e-6 or soc_grid[ns] > e_hi + 1e-6):
            soc_viol += 1
        if return_series:
            s_pow.append(p_bat)
            s_soc.append((soc_grid[ns] / bess_kwh * 100.0) if bess_kwh > 1e-9 else 0.0)
            s_curt.append(nc_kw + xc_kw)
            s_exp.append(exp_t)

    out: dict[str, Any] = {
        "year1_energy_kwh": y1_e, "year1_energy_benefit": y1_ben,
        "merchant_export_revenue": merch_rev, "non_neg_merchant_export_revenue": non_neg_rev,
        "post_cfd_export_revenue": post_cfd, "ppa_cfd_settlement_delta": cfd_delta,
        "cycling_shadow_cost": cyc_sum, "self_consumed_kwh": sc_kwh, "total_pv_kwh": tot_pv,
        "battery_charge_kwh": chg_kwh, "battery_discharge_kwh": dis_kwh, "grid_to_bat_kwh": g2b_kwh,
        "usable_eff_kwh": usable, "negative_price_curtailed_kwh": neg_curt_kwh,
        "negative_price_avoided_loss": neg_avoid, "transformer_curtailed_kwh": xfmr_curt_kwh,
        "actual_export_kwh": act_exp_kwh, "initial_soc_kwh": initial_soc_kwh,
        "terminal_soc_kwh": soc_grid[cur_s], "baseline_clipped_kwh": 0.0, "clipping_recovered_kwh": 0.0,
        "month_peaks": m_peaks, "optimal_month_peak_caps": opt_caps,
        "max_grid_import_kw": max_imp, "max_grid_export_kw": max_exp,
        "transformer_violations": xfmr_viol,
        "bess_induced_transformer_violations": bess_xfmr_viol,
        "soc_violations": soc_viol,
    }
    if return_series:
        out["bess_power_kw"] = s_pow
        out["soc_pct"] = s_soc
        out["curtailed_kw"] = s_curt
        out["export_kwh"] = s_exp
    return out


def _attach_multi_meta(res: dict[str, Any], raw: dict[str, Any], xfmr_cap: float) -> dict[str, Any]:
    res["dispatch_mode"] = "multi_constraint_coupled"
    res["multi_constraint_audit"] = {
        "transformer_limit_kw": xfmr_cap if xfmr_cap > 0.0 else None,
        "max_grid_import_kw": round(float(raw.get("max_grid_import_kw", 0.0)), 3),
        "max_grid_export_kw": round(float(raw.get("max_grid_export_kw", 0.0)), 3),
        "transformer_curtailed_kwh": round(float(raw.get("transformer_curtailed_kwh", 0.0)), 2),
        "transformer_violations": int(raw.get("transformer_violations", 0)),
        "bess_induced_transformer_violations": int(raw.get("bess_induced_transformer_violations", 0)),
        "soc_violations": int(raw.get("soc_violations", 0)),
        "optimal_month_peak_caps_kw": [round(float(x), 2) for x in raw.get("optimal_month_peak_caps", [])],
    }
    return res


def simulate_multi_constraint_dispatch(
    *, series: dict[str, Any], bess_kwh: float, pcs_kw: float, strategy: str,
    tariff: dict[str, Any], bess_params: dict[str, Any], compute_demand_charge_savings,
    cfg: dict[str, Any], format_fn, resolve_reserve_fn, buf_arg_fn,
    stack_cfg: dict[str, Any] | None = None, allow_grid_override: bool | None = None,
    return_series: bool = False,
) -> dict[str, Any]:
    """Run coupled multi-constraint BESS optimization for a single candidate (Rust or Python fallback)."""
    allow_grid = bool(bess_params["allow_grid_charging"]) if allow_grid_override is None else bool(allow_grid_override)
    res_kw, res_soc = resolve_reserve_fn(
        stack_cfg, pcs_kw=pcs_kw, bess_kwh=bess_kwh,
        soc_min=float(bess_params["soc_min"]), soc_max=float(bess_params["soc_max"]),
    )
    xfmr_cap = float(bess_params.get("transformer_limit_kw") or 0.0)
    dc_cfg = tariff.get("demand_charge") or {}
    dem_rate = float(dc_cfg.get("demand_rate_per_kw_month") or 0.0)
    dem_mode = str(dc_cfg.get("billing_mode") or "demand")
    eff_dem_rate = dem_rate if dem_mode in ("demand", "compare") else 0.0
    cap_cost_lim = (
        float(dc_cfg.get("contract_capacity_kva") or 0.0) * float(dc_cfg.get("capacity_rate_per_kva_month") or 0.0)
        if dem_mode == "compare" else 0.0
    )

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "dispatch_multi_constraint_bess_rs"):
        raw = rs.dispatch_multi_constraint_bess_rs(
            cfg["dt"], buf_arg_fn(series["months"]), buf_arg_fn(series["pv_kw"]),
            buf_arg_fn(series["load_kw"]), buf_arg_fn(series["imp_rates"]),
            buf_arg_fn(series["exp_rates"]), buf_arg_fn(cfg["disp_exp_rates"]),
            float(bess_kwh), float(pcs_kw), float(bess_params["soc_min"]), float(bess_params["soc_max"]),
            float(bess_params["initial_soc"]), float(bess_params["round_trip_efficiency"]),
            allow_grid, bool(series["has_load"]), cfg["sc_ratio_no_load"], cfg["curtail_neg"],
            cfg["deg_cost_per_kwh"], eff_dem_rate, cfg["active_demand_months_mask"], xfmr_cap,
            res_kw, res_soc, cfg["dp_soc_steps"], return_series, cap_cost_lim,
        )
        backend = "rust_multi"
    else:
        raw = dispatch_multi_constraint_py(
            dt=cfg["dt"], months=series["months"], pv_kw=series["pv_kw"], load_kw=series["load_kw"],
            imp_rates=series["imp_rates"], exp_rates=series["exp_rates"], disp_exp_rates=cfg["disp_exp_rates"],
            bess_kwh=float(bess_kwh), pcs_kw=float(pcs_kw), soc_min=float(bess_params["soc_min"]),
            soc_max=float(bess_params["soc_max"]), soc_init=float(bess_params["initial_soc"]),
            rte=float(bess_params["round_trip_efficiency"]), allow_grid_ch=allow_grid,
            has_load=bool(series["has_load"]), sc_ratio_no_load=cfg["sc_ratio_no_load"],
            curtail_neg=cfg["curtail_neg"], deg_cost_per_kwh=cfg["deg_cost_per_kwh"],
            demand_rate_per_kw_month=eff_dem_rate, active_demand_months_mask=cfg["active_demand_months_mask"],
            transformer_limit_kw=xfmr_cap, reserve_power_kw=res_kw, reserve_soc_frac=res_soc,
            dp_soc_steps=cfg["dp_soc_steps"], return_series=return_series,
            monthly_cap_cost_limit=cap_cost_lim,
        )
        backend = "python_multi"

    res = format_fn(
        raw, series=series, tariff=tariff, bess_kwh=bess_kwh, pcs_kw=pcs_kw, strategy=strategy,
        is_dc_coupled=False, backend=backend, compute_demand_charge_savings=compute_demand_charge_savings,
        ppa_cfd=cfg["ppa_cfd"],
    )
    if not return_series:
        res.pop("spot_dispatch_series", None)
    return _attach_multi_meta(res, raw, xfmr_cap)


def sweep_multi_constraint_batch(
    *, series: dict[str, Any], tariff: dict[str, Any], bess_params: dict[str, Any],
    jobs: list[tuple[float, float, str, bool]], compute_demand_charge_savings,
    cfg: dict[str, Any], format_fn, resolve_reserve_fn, buf_arg_fn,
    stack_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Rayon-parallel batch sweep of multi-constraint coupled BESS candidates."""
    xfmr_cap = float(bess_params.get("transformer_limit_kw") or 0.0)
    dc_cfg = tariff.get("demand_charge") or {}
    dem_rate = float(dc_cfg.get("demand_rate_per_kw_month") or 0.0)
    dem_mode = str(dc_cfg.get("billing_mode") or "demand")
    eff_dem_rate = dem_rate if dem_mode in ("demand", "compare") else 0.0
    cap_cost_lim = (
        float(dc_cfg.get("contract_capacity_kva") or 0.0) * float(dc_cfg.get("capacity_rate_per_kva_month") or 0.0)
        if dem_mode == "compare" else 0.0
    )

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "sweep_multi_constraint_bess_batch_rs"):
        rs_jobs = []
        for b_kwh, p_kw, _strat, allow_g in jobs:
            rk, rsoc = resolve_reserve_fn(
                stack_cfg, pcs_kw=p_kw, bess_kwh=b_kwh,
                soc_min=float(bess_params["soc_min"]), soc_max=float(bess_params["soc_max"]),
            )
            rs_jobs.append((float(b_kwh), float(p_kw), bool(allow_g), float(rk), float(rsoc)))
        raw_list = rs.sweep_multi_constraint_bess_batch_rs(
            cfg["dt"], buf_arg_fn(series["months"]), buf_arg_fn(series["pv_kw"]),
            buf_arg_fn(series["load_kw"]), buf_arg_fn(series["imp_rates"]),
            buf_arg_fn(series["exp_rates"]), buf_arg_fn(cfg["disp_exp_rates"]),
            float(bess_params["soc_min"]), float(bess_params["soc_max"]), float(bess_params["initial_soc"]),
            float(bess_params["round_trip_efficiency"]), bool(series["has_load"]), cfg["sc_ratio_no_load"],
            cfg["curtail_neg"], cfg["deg_cost_per_kwh"], eff_dem_rate, cfg["active_demand_months_mask"],
            xfmr_cap, cfg["dp_soc_steps"], rs_jobs, cap_cost_lim,
        )
        out = []
        for (b_kwh, p_kw, strat, _), raw in zip(jobs, raw_list):
            res = format_fn(
                raw, series=series, tariff=tariff, bess_kwh=b_kwh, pcs_kw=p_kw, strategy=strat,
                is_dc_coupled=False, backend="rust_multi",
                compute_demand_charge_savings=compute_demand_charge_savings, ppa_cfd=cfg["ppa_cfd"],
            )
            out.append(_attach_multi_meta(res, raw, xfmr_cap))
        return out

    return [
        simulate_multi_constraint_dispatch(
            series=series, bess_kwh=b_kwh, pcs_kw=p_kw, strategy=strat, tariff=tariff,
            bess_params=bess_params, compute_demand_charge_savings=compute_demand_charge_savings,
            cfg=cfg, format_fn=format_fn, resolve_reserve_fn=resolve_reserve_fn, buf_arg_fn=buf_arg_fn,
            stack_cfg=stack_cfg, allow_grid_override=allow_g, return_series=False,
        )
        for b_kwh, p_kw, strat, allow_g in jobs
    ]
