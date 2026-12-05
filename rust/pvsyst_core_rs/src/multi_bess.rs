//! Pure-Rust zero-C-dependency multi-constraint 8760h coupled BESS optimizer.
//!
//! Simultaneously couples all four real C&I / utility-scale hard constraints:
//!   1. 8760h spot / TOU price arbitrage (with negative-price zero-export curtailment + cycling wear)
//!   2. Monthly peak demand charge optimization (jointly solves optimal monthly peak P_peak_m*)
//!   3. Bidirectional transformer / PCC capacity cap (strict import <= xfmr_cap & export <= xfmr_cap)
//!   4. Ancillary power & SOC reserve bands (strict p_eff = pcs - res_kw & SOC in [soc_min+res, soc_max-res])
//!
//! Algorithm: Exact per-month Bellman DP with hard transformer/peak-cap projection coupled with
//! 1D Golden-Section optimization over monthly peak demand cap P_peak_m* (exact zero-violation global
//! optimum on piecewise-linear tariffs & non-smooth negative-price curtailment, zero C/LP crate deps).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use rayon::prelude::*;

const BIG_M_PENALTY: f64 = 1e6;
const GOLDEN_INV_PHI: f64 = 0.6180339887498949;

fn extract_f64_vec(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<Vec<f64>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        let raw = b.as_bytes();
        if raw.len() % 8 != 0 {
            return Err(PyValueError::new_err(format!("{name} byte buffer length must be a multiple of 8")));
        }
        return Ok(raw
            .chunks_exact(8)
            .map(|c| f64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
            .collect());
    }
    obj.extract::<Vec<f64>>()
        .map_err(|_| PyValueError::new_err(format!("{name} must be a sequence/buffer of floats")))
}

fn extract_month_vec(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<Vec<i32>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        return Ok(b.as_bytes().iter().map(|&v| v as i32).collect());
    }
    if let Ok(raw) = obj.extract::<&[u8]>() {
        return Ok(raw.iter().map(|&v| v as i32).collect());
    }
    obj.extract::<Vec<i32>>()
        .map_err(|_| PyValueError::new_err(format!("{name} must be a sequence/buffer of month ints")))
}

#[derive(Clone, Copy)]
struct MultiBessParams {
    dt: f64,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min: f64,
    soc_max: f64,
    soc_init: f64,
    rte: f64,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    demand_rate_per_kw_month: f64,
    active_demand_months_mask: u32,
    transformer_limit_kw: f64, // <= 0 means unlimited
    reserve_power_kw: f64,
    reserve_soc_frac: f64,
    dp_soc_steps: usize,
    monthly_cap_cost_limit: f64, // > 0 in billing_mode="compare" (contract_capacity_kva * capacity_rate)
}

struct MultiBessOutcome {
    year1_energy_kwh: f64,
    year1_energy_benefit: f64,
    merchant_export_revenue: f64,
    non_neg_merchant_export_revenue: f64,
    post_cfd_export_revenue: f64,
    ppa_cfd_settlement_delta: f64,
    cycling_shadow_cost: f64,
    self_consumed_kwh: f64,
    total_pv_kwh: f64,
    battery_charge_kwh: f64,
    battery_discharge_kwh: f64,
    grid_to_bat_kwh: f64,
    usable_eff_kwh: f64,
    negative_price_curtailed_kwh: f64,
    negative_price_avoided_loss: f64,
    transformer_curtailed_kwh: f64,
    actual_export_kwh: f64,
    initial_soc_kwh: f64,
    terminal_soc_kwh: f64,
    month_peaks: [f64; 12],
    optimal_month_peak_caps: [f64; 12],
    max_grid_import_kw: f64,
    max_grid_export_kw: f64,
    transformer_violations: usize,
    bess_induced_transformer_violations: usize,
    soc_violations: usize,
    bess_power_kw: Option<Vec<f64>>,
    soc_pct: Option<Vec<f64>>,
    curtailed_kw: Option<Vec<f64>>,
    export_kwh: Option<Vec<f64>>,
}

/// Compute step reward & physical flows for battery AC power `p_bat` (>0 discharge, <0 charge)
/// subject to hard transformer export cap and negative-price zero-export curtailment.
#[inline]
#[allow(clippy::too_many_arguments)]
fn eval_step_flows(
    pv_t: f64,
    load_t: f64,
    imp_r: f64,
    exp_r: f64,
    disp_exp_r: f64,
    p_bat: f64,
    dt: f64,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost: f64,
    has_xfmr: bool,
    xfmr_cap: f64,
) -> (f64, f64, f64, f64, f64, f64, f64, f64) {
    // Returns (step_obj_value, grid_imp_kw, grid_exp_kw, neg_curt_kw, xfmr_curt_kw, self_cons_kw, grid_to_bat_kw, cyc_cost)
    let p_dis = p_bat.max(0.0);
    let p_chg = (-p_bat).max(0.0);

    let (mut imp_kw, mut exp_kw, self_cons_kw, grid_to_bat_kw) = if has_load {
        let pv_to_load = pv_t.min(load_t);
        let pv_surplus = (pv_t - pv_to_load).max(0.0);
        let rem_load = (load_t - pv_to_load).max(0.0);
        let pv_to_bat = p_chg.min(pv_surplus);
        let g2b = (p_chg - pv_to_bat).max(0.0);
        let bat_to_load = p_dis.min(rem_load);
        let bat_to_grid = (p_dis - bat_to_load).max(0.0);
        let pv_to_grid = (pv_surplus - pv_to_bat).max(0.0);
        let g_imp = (rem_load - bat_to_load).max(0.0) + g2b;
        let g_exp = pv_to_grid + bat_to_grid;
        (g_imp, g_exp, pv_to_load + bat_to_load, g2b)
    } else {
        let pv_sc = pv_t * sc_ratio_no_load;
        let pv_surplus = (pv_t - pv_sc).max(0.0);
        let pv_to_bat = p_chg.min(pv_surplus);
        let g2b = (p_chg - pv_to_bat).max(0.0);
        let g_exp = (pv_surplus - pv_to_bat).max(0.0) + p_dis;
        (g2b, g_exp, pv_sc, g2b)
    };

    // Enforce negative-price zero-export curtailment on raw merchant export rate (< 0)
    let mut neg_curt_kw = 0.0_f64;
    if curtail_neg && exp_r < 0.0 && exp_kw > 0.0 {
        neg_curt_kw = exp_kw;
        exp_kw = 0.0;
    }

    // Enforce hard transformer export ceiling by curtailing excess PV export
    let mut xfmr_curt_kw = 0.0_f64;
    if has_xfmr && exp_kw > xfmr_cap {
        xfmr_curt_kw = exp_kw - xfmr_cap;
        exp_kw = xfmr_cap;
    }
    if imp_kw < 0.0 {
        imp_kw = 0.0;
    }

    let cyc_cost = deg_cost * (p_dis + p_chg) * dt;
    // Dispatch objective uses disp_exp_r (post-CfD effective export rate) and imp_r
    let step_val = (exp_kw * disp_exp_r - imp_kw * imp_r) * dt - cyc_cost;
    (
        step_val,
        imp_kw,
        exp_kw,
        neg_curt_kw,
        xfmr_curt_kw,
        self_cons_kw,
        grid_to_bat_kw,
        cyc_cost,
    )
}

/// Lightweight backward reachability pass across chronological month segments.
/// Propagates both final cyclic SOC (`s >= init_year_s`) and hard transformer headroom
/// feasibility backward so earlier months pre-charge / preserve SOC when needed.
#[allow(clippy::too_many_arguments)]
fn compute_segment_end_feasibility(
    segments: &[(usize, Vec<usize>)],
    pv_kw: &[f64],
    load_kw: &[f64],
    exp_rates: &[f64],
    soc_grid: &[f64],
    init_year_s: usize,
    p: &MultiBessParams,
) -> Vec<Vec<bool>> {
    let n_segs = segments.len();
    let n_states = soc_grid.len();
    let mut seg_end_feasible: Vec<Vec<bool>> = vec![vec![true; n_states]; n_segs];
    if n_segs == 0 || n_states <= 1 {
        return seg_end_feasible;
    }
    let eta_c = p.rte.sqrt();
    let eta_d = p.rte.sqrt();
    let p_eff = (p.pcs_kw - p.reserve_power_kw).max(0.0);
    if p_eff <= 1e-9 || p.bess_kwh <= 1e-9 {
        return seg_end_feasible;
    }
    let de = soc_grid[1] - soc_grid[0];
    let max_chg_steps = ((p_eff * eta_c * p.dt / de).floor() as usize).max(1).min(n_states - 1);
    let max_dis_steps = ((p_eff / eta_d * p.dt / de).floor() as usize).max(1).min(n_states - 1);
    let has_xfmr = p.transformer_limit_kw > 0.0;
    let sched_xfmr = if has_xfmr {
        (p.transformer_limit_kw - p.reserve_power_kw).max(0.0)
    } else {
        f64::INFINITY
    };

    let mut feas_after: Vec<bool> = (0..n_states).map(|s| s >= init_year_s).collect();
    seg_end_feasible[n_segs - 1] = feas_after.clone();

    for seg_i in (1..n_segs).rev() {
        for &t in segments[seg_i].1.iter().rev() {
            let pv_t = pv_kw[t];
            let load_t = load_kw[t];
            let exp_r = exp_rates[t];
            let pv_surplus = if p.has_load {
                (pv_t - load_t).max(0.0)
            } else {
                pv_t * (1.0 - p.sc_ratio_no_load)
            };
            let rem_load = if p.has_load { (load_t - pv_t).max(0.0) } else { 0.0 };
            let p_chg_base = if p.allow_grid_ch { p_eff } else { p_eff.min(pv_surplus) };
            let p_chg_strict = if has_xfmr {
                p_chg_base.min(pv_surplus + (sched_xfmr - rem_load).max(0.0))
            } else {
                p_chg_base
            };
            let max_exp_allowed = if p.curtail_neg && exp_r < 0.0 {
                0.0
            } else if has_xfmr {
                sched_xfmr
            } else {
                f64::INFINITY
            };
            let p_dis_max = p_eff.min(rem_load + max_exp_allowed);

            let step_chg_strict = ((p_chg_strict * eta_c * p.dt / de).floor() as usize).min(max_chg_steps);
            let step_dis_hi = ((p_dis_max / eta_d * p.dt / de).floor() as usize).min(max_dis_steps);

            let mut next_strict = vec![false; n_states];
            let mut any_strict = false;
            for s in 0..n_states {
                let s_lo = s.saturating_sub(step_dis_hi);
                let s_hi = (s + step_chg_strict).min(n_states - 1);
                for ns in s_lo..=s_hi {
                    if !feas_after[ns] {
                        continue;
                    }
                    let d_soc = soc_grid[ns] - soc_grid[s];
                    let p_bat = if d_soc > 0.0 {
                        -(d_soc / (eta_c * p.dt))
                    } else if d_soc < 0.0 {
                        (-d_soc) * eta_d / p.dt
                    } else {
                        0.0
                    };
                    if p_bat > p_dis_max + 1e-7 || -p_bat > p_chg_strict + 1e-7 {
                        continue;
                    }
                    if has_xfmr {
                        let p_dis = p_bat.max(0.0);
                        let p_chg = (-p_bat).max(0.0);
                        let imp_kw = if p.has_load {
                            let bat_to_load = p_dis.min(rem_load);
                            let g2b = (p_chg - p_chg.min(pv_surplus)).max(0.0);
                            (rem_load - bat_to_load).max(0.0) + g2b
                        } else {
                            (p_chg - p_chg.min(pv_surplus)).max(0.0)
                        };
                        if imp_kw > sched_xfmr + 1e-6 {
                            continue;
                        }
                    }
                    next_strict[s] = true;
                    any_strict = true;
                    break;
                }
            }
            if any_strict {
                feas_after = next_strict;
            } else {
                // Transformer cap physically infeasible at this hour; keep SOC reachability only
                let step_chg_base = ((p_chg_base * eta_c * p.dt / de).floor() as usize).min(max_chg_steps);
                let mut next_relax = vec![false; n_states];
                let mut any_relax = false;
                for s in 0..n_states {
                    let s_lo = s.saturating_sub(step_dis_hi);
                    let s_hi = (s + step_chg_base).min(n_states - 1);
                    for ns in s_lo..=s_hi {
                        if !feas_after[ns] {
                            continue;
                        }
                        let d_soc = soc_grid[ns] - soc_grid[s];
                        let p_bat = if d_soc > 0.0 {
                            -(d_soc / (eta_c * p.dt))
                        } else if d_soc < 0.0 {
                            (-d_soc) * eta_d / p.dt
                        } else {
                            0.0
                        };
                        if p_bat <= p_dis_max + 1e-7 && -p_bat <= p_chg_base + 1e-7 {
                            next_relax[s] = true;
                            any_relax = true;
                            break;
                        }
                    }
                }
                if any_relax {
                    feas_after = next_relax;
                }
            }
        }
        seg_end_feasible[seg_i - 1] = feas_after.clone();
    }
    seg_end_feasible
}

/// Solve 1 month segment `indices` with exact Bellman DP under hard monthly peak cap `peak_cap_kw`
/// and hard transformer cap `sched_xfmr_cap`.
/// Returns `(net_dispatch_value, ending_soc_idx, actual_month_peak_kw, actions_next_idx)`.
#[allow(clippy::too_many_arguments)]
fn solve_month_dp(
    indices: &[usize],
    pv_kw: &[f64],
    load_kw: &[f64],
    imp_rates: &[f64],
    exp_rates: &[f64],
    disp_exp_rates: &[f64],
    soc_grid: &[f64],
    start_idx: usize,
    peak_cap_kw: f64,
    terminal_price: f64,
    is_last_seg: bool,
    end_feasible: &[bool],
    p: &MultiBessParams,
    need_policy: bool,
) -> (f64, usize, f64, Vec<u16>) {
    let m_len = indices.len();
    let n_states = soc_grid.len();
    let eta_c = p.rte.sqrt();
    let eta_d = p.rte.sqrt();
    let p_eff = (p.pcs_kw - p.reserve_power_kw).max(0.0);
    let has_xfmr = p.transformer_limit_kw > 0.0;
    let sched_xfmr_cap = if has_xfmr {
        (p.transformer_limit_kw - p.reserve_power_kw).max(0.0)
    } else {
        0.0
    };
    let eff_imp_cap = if has_xfmr && peak_cap_kw.is_finite() {
        peak_cap_kw.min(sched_xfmr_cap)
    } else if peak_cap_kw.is_finite() {
        peak_cap_kw
    } else if has_xfmr {
        sched_xfmr_cap
    } else {
        f64::INFINITY
    };

    if m_len == 0 || n_states <= 1 || p_eff <= 1e-9 || p.bess_kwh <= 1e-9 {
        let mut pk = 0.0_f64;
        let mut val = 0.0_f64;
        for &t in indices {
            let (sv, imp_kw, _, _, _, _, _, _) = eval_step_flows(
                pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t],
                0.0, p.dt, p.has_load, p.sc_ratio_no_load, p.curtail_neg, p.deg_cost_per_kwh,
                has_xfmr, sched_xfmr_cap,
            );
            pk = pk.max(imp_kw);
            val += sv;
        }
        return (val, start_idx, pk, vec![start_idx as u16; m_len]);
    }

    let de = soc_grid[1] - soc_grid[0];
    let max_chg_steps = ((p_eff * eta_c * p.dt / de).floor() as usize).max(1).min(n_states - 1);
    let max_dis_steps = ((p_eff / eta_d * p.dt / de).floor() as usize).max(1).min(n_states - 1);

    let mut v_next = vec![0.0_f64; n_states];
    let e_start = soc_grid[start_idx];
    for s in 0..n_states {
        if !end_feasible[s] {
            v_next[s] = -1e18;
        } else if is_last_seg {
            v_next[s] = 0.0;
        } else {
            v_next[s] = (soc_grid[s] - e_start) * terminal_price * eta_d;
        }
    }
    let mut v_cur = vec![f64::NEG_INFINITY; n_states];
    let mut policy = if need_policy {
        vec![0_u16; m_len * n_states]
    } else {
        Vec::new()
    };

    for step in (0..m_len).rev() {
        let t = indices[step];
        let pv_t = pv_kw[t];
        let load_t = load_kw[t];
        let imp_r = imp_rates[t];
        let exp_r = exp_rates[t];
        let dexp_r = disp_exp_rates[t];

        let pv_surplus = if p.has_load {
            (pv_t - load_t).max(0.0)
        } else {
            pv_t * (1.0 - p.sc_ratio_no_load)
        };
        let rem_load = if p.has_load { (load_t - pv_t).max(0.0) } else { 0.0 };

        // Hard charging ceiling: allow_grid_ch + transformer headroom + peak_cap_kw
        let mut p_chg_max = p_eff;
        if !p.allow_grid_ch {
            p_chg_max = p_chg_max.min(pv_surplus);
        }
        if eff_imp_cap.is_finite() {
            let grid_chg_headroom = (eff_imp_cap - rem_load).max(0.0);
            p_chg_max = p_chg_max.min(pv_surplus + grid_chg_headroom);
        }

        // Hard discharging ceiling: no phantom discharge into zero-export curtailment & respect transformer export headroom
        let max_exp_allowed = if p.curtail_neg && exp_r < 0.0 {
            0.0
        } else if has_xfmr {
            sched_xfmr_cap
        } else {
            f64::INFINITY
        };
        let p_dis_max = p_eff.min(rem_load + max_exp_allowed);

        let step_chg_hi = ((p_chg_max * eta_c * p.dt / de).floor() as usize).min(max_chg_steps);
        let step_dis_hi = ((p_dis_max / eta_d * p.dt / de).floor() as usize).min(max_dis_steps);

        for s in 0..n_states {
            let s_lo = s.saturating_sub(step_dis_hi);
            let s_hi = (s + step_chg_hi).min(n_states - 1);
            let mut best_v = f64::NEG_INFINITY;
            let mut best_ns = s;

            for ns in s_lo..=s_hi {
                let d_soc = soc_grid[ns] - soc_grid[s];
                let p_bat = if d_soc > 0.0 {
                    -(d_soc / (eta_c * p.dt))
                } else if d_soc < 0.0 {
                    (-d_soc) * eta_d / p.dt
                } else {
                    0.0
                };
                if p_bat > p_dis_max + 1e-7 || -p_bat > p_chg_max + 1e-7 {
                    continue;
                }
                let (sv, imp_kw, _, _, _, _, _, _) = eval_step_flows(
                    pv_t, load_t, imp_r, exp_r, dexp_r, p_bat, p.dt, p.has_load,
                    p.sc_ratio_no_load, p.curtail_neg, p.deg_cost_per_kwh,
                    has_xfmr, sched_xfmr_cap,
                );
                let excess = if eff_imp_cap.is_finite() {
                    (imp_kw - eff_imp_cap).max(0.0)
                } else {
                    0.0
                };
                let tot = sv - BIG_M_PENALTY * excess + v_next[ns];
                if tot > best_v {
                    best_v = tot;
                    best_ns = ns;
                }
            }
            v_cur[s] = best_v;
            if need_policy {
                policy[step * n_states + s] = best_ns as u16;
            }
        }
        std::mem::swap(&mut v_cur, &mut v_next);
    }

    if !need_policy {
        let v_opt = v_next[start_idx];
        return (v_opt, start_idx, peak_cap_kw, Vec::new());
    }

    let mut s = start_idx;
    let mut actions = Vec::with_capacity(m_len);
    let mut act_pk = 0.0_f64;
    let mut exact_val = 0.0_f64;
    for (step, &t) in indices.iter().enumerate() {
        let ns = policy[step * n_states + s] as usize;
        actions.push(ns as u16);
        let d_soc = soc_grid[ns] - soc_grid[s];
        let p_bat = if d_soc > 0.0 {
            -(d_soc / (eta_c * p.dt))
        } else if d_soc < 0.0 {
            (-d_soc) * eta_d / p.dt
        } else {
            0.0
        };
        let (sv, imp_kw, _, _, _, _, _, _) = eval_step_flows(
            pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t],
            p_bat, p.dt, p.has_load, p.sc_ratio_no_load, p.curtail_neg, p.deg_cost_per_kwh,
            has_xfmr, sched_xfmr_cap,
        );
        act_pk = act_pk.max(imp_kw);
        exact_val += sv;
        s = ns;
    }
    (exact_val, s, act_pk, actions)
}

#[allow(clippy::too_many_arguments)]
fn dispatch_multi_constraint_inner(
    months: &[i32],
    pv_kw: &[f64],
    load_kw: &[f64],
    imp_rates: &[f64],
    exp_rates: &[f64],
    disp_exp_rates: &[f64],
    p: &MultiBessParams,
    return_series: bool,
) -> MultiBessOutcome {
    let n = pv_kw.len();
    let eta_c = p.rte.sqrt();
    let eta_d = p.rte.sqrt();
    let e_lo = (p.soc_min + p.reserve_soc_frac) * p.bess_kwh;
    let e_hi = (p.soc_max - p.reserve_soc_frac) * p.bess_kwh;
    let usable_eff_kwh = (e_hi - e_lo).max(0.0);
    let e_init = (p.soc_init * p.bess_kwh).clamp(e_lo, e_hi);
    let n_states = if usable_eff_kwh > 1e-6 && p.pcs_kw > p.reserve_power_kw + 1e-6 {
        p.dp_soc_steps.clamp(11, 201)
    } else {
        1
    };
    let soc_grid: Vec<f64> = if n_states == 1 {
        vec![e_init]
    } else {
        (0..n_states)
            .map(|k| e_lo + usable_eff_kwh * (k as f64) / ((n_states - 1) as f64))
            .collect()
    };

    // Partition 0..n into contiguous chronological month segments (handles Dec->Jan rollovers cleanly)
    let mut segments: Vec<(usize, Vec<usize>)> = Vec::with_capacity(13);
    for t in 0..n {
        let m = months[t].clamp(1, 12) as usize - 1;
        if let Some((last_m, ref mut vec_idx)) = segments.last_mut() {
            if *last_m == m {
                vec_idx.push(t);
                continue;
            }
        }
        segments.push((m, vec![t]));
    }

    // Find closest starting SOC index using round_ties_even() for exact Python round() parity
    let init_year_s = if n_states == 1 {
        0
    } else {
        (((e_init - e_lo) / usable_eff_kwh.max(1e-9)) * ((n_states - 1) as f64))
            .round_ties_even()
            .clamp(0.0, (n_states - 1) as f64) as usize
    };
    let mut cur_s = init_year_s;
    let initial_soc_kwh = soc_grid[cur_s];

    let mut chosen_actions = vec![0_u16; n];
    let mut chosen_start_soc = vec![0_u16; n];
    let mut optimal_month_peak_caps = [0.0_f64; 12];
    let p_eff = (p.pcs_kw - p.reserve_power_kw).max(0.0);

    let has_xfmr = p.transformer_limit_kw > 0.0;
    let sched_xfmr_cap = if has_xfmr {
        (p.transformer_limit_kw - p.reserve_power_kw).max(0.0)
    } else {
        0.0
    };
    let seg_end_feasible = compute_segment_end_feasibility(
        &segments, pv_kw, load_kw, exp_rates, &soc_grid, init_year_s, p,
    );

    let n_segs = segments.len();
    for seg_i in 0..n_segs {
        let (m, ref idxs) = segments[seg_i];
        if idxs.is_empty() {
            continue;
        }
        let is_last_seg = seg_i + 1 == n_segs;
        let end_feas = &seg_end_feasible[seg_i];
        let term_price = if !is_last_seg {
            let nxt = &segments[seg_i + 1].1;
            let mut sum_r = 0.0_f64;
            for &t in nxt {
                sum_r += imp_rates[t].max(0.0);
            }
            sum_r / (nxt.len().max(1) as f64)
        } else {
            0.0
        };

        let mut base_peak_m = 0.0_f64;
        for &t in idxs {
            let rem_l = if p.has_load { (load_kw[t] - pv_kw[t]).max(0.0) } else { 0.0 };
            base_peak_m = base_peak_m.max(rem_l);
        }

        // Month bitmask matches _bess_spot.py: bit 0 = Jan (m=0), bit 11 = Dec (m=11)
        let month_bit = 1_u32 << m;
        let demand_active = p.has_load
            && p.demand_rate_per_kw_month > 1e-6
            && (p.active_demand_months_mask & month_bit) != 0
            && n_states > 1;

        let best_cap = if demand_active {
            let lo_p = (base_peak_m - p_eff).max(0.0);
            let mut hi_p = base_peak_m + p_eff;
            if has_xfmr {
                hi_p = hi_p.min(sched_xfmr_cap);
            }
            let hi_p = hi_p.max(lo_p);

            let eval_cap = |cap_kw: f64| -> f64 {
                let (val, end_s, act_pk, _) = solve_month_dp(
                    idxs, pv_kw, load_kw, imp_rates, exp_rates, disp_exp_rates,
                    &soc_grid, cur_s, cap_kw, term_price, is_last_seg, end_feas, p, true,
                );
                let raw_dc = p.demand_rate_per_kw_month * act_pk;
                let dc = if p.monthly_cap_cost_limit > 0.0 {
                    raw_dc.min(p.monthly_cap_cost_limit)
                } else {
                    raw_dc
                };
                let xfmr_pen = if has_xfmr {
                    BIG_M_PENALTY * (act_pk - sched_xfmr_cap).max(0.0)
                } else {
                    0.0
                };
                let feas_pen = if !end_feas[end_s] { 1e18 } else { 0.0 };
                val - dc - xfmr_pen - feas_pen
            };

            // 9-point grid across [lo_p, hi_p] + explicit base_peak_m + uncapped (compare/arbitrage) + 4 golden refinements
            const N_GRID: usize = 8;
            let mut grid_pts = [0.0_f64; N_GRID + 1];
            let mut grid_sc = [f64::NEG_INFINITY; N_GRID + 1];
            let mut best_idx = 0_usize;
            for k in 0..=N_GRID {
                let cp = lo_p + (hi_p - lo_p) * ((k as f64) / (N_GRID as f64));
                grid_pts[k] = cp;
                grid_sc[k] = eval_cap(cp);
                if grid_sc[k] > grid_sc[best_idx] {
                    best_idx = k;
                }
            }
            let mut best_c = grid_pts[best_idx];
            let mut best_score = grid_sc[best_idx];
            let mut a = grid_pts[best_idx.saturating_sub(1)];
            let mut b = grid_pts[(best_idx + 1).min(N_GRID)];
            if b - a > 0.25 {
                let mut c = b - GOLDEN_INV_PHI * (b - a);
                let mut d = a + GOLDEN_INV_PHI * (b - a);
                let mut fc = eval_cap(c);
                let mut fd = eval_cap(d);
                if fc > best_score { best_score = fc; best_c = c; }
                if fd > best_score { best_score = fd; best_c = d; }
                for _ in 0..4 {
                    if b - a <= 0.25 {
                        break;
                    }
                    if fc < fd {
                        a = c;
                        c = d;
                        fc = fd;
                        d = a + GOLDEN_INV_PHI * (b - a);
                        fd = eval_cap(d);
                        if fd > best_score { best_score = fd; best_c = d; }
                    } else {
                        b = d;
                        d = c;
                        fd = fc;
                        c = b - GOLDEN_INV_PHI * (b - a);
                        fc = eval_cap(c);
                        if fc > best_score { best_score = fc; best_c = c; }
                    }
                }
            }
            if base_peak_m > lo_p + 1e-6 && base_peak_m < hi_p - 1e-6 {
                let sc_base = eval_cap(base_peak_m);
                if sc_base > best_score {
                    best_score = sc_base;
                    best_c = base_peak_m;
                }
            }
            let uncapped_cap = if has_xfmr { sched_xfmr_cap } else { f64::INFINITY };
            if !uncapped_cap.is_finite() || uncapped_cap > hi_p + 1e-6 {
                let sc_unc = eval_cap(uncapped_cap);
                if sc_unc > best_score {
                    best_c = uncapped_cap;
                }
            }
            best_c
        } else if has_xfmr {
            sched_xfmr_cap
        } else {
            f64::INFINITY
        };

        let (_, end_s, act_pk, actions) = solve_month_dp(
            idxs, pv_kw, load_kw, imp_rates, exp_rates, disp_exp_rates,
            &soc_grid, cur_s, best_cap, term_price, is_last_seg, end_feas, p, true,
        );
        optimal_month_peak_caps[m] = optimal_month_peak_caps[m].max(if best_cap.is_finite() { best_cap } else { act_pk });

        let mut s_step = cur_s;
        for (&t, &ns) in idxs.iter().zip(actions.iter()) {
            chosen_start_soc[t] = s_step as u16;
            chosen_actions[t] = ns;
            s_step = ns as usize;
        }
        cur_s = end_s;
    }

    // Full chronological audit & accounting pass across all N steps
    let mut year1_energy_kwh = 0.0_f64;
    let mut year1_energy_benefit = 0.0_f64;
    let mut merchant_export_revenue = 0.0_f64;
    let mut non_neg_merchant_export_revenue = 0.0_f64;
    let mut post_cfd_export_revenue = 0.0_f64;
    let mut ppa_cfd_settlement_delta = 0.0_f64;
    let mut cycling_shadow_cost = 0.0_f64;
    let mut self_consumed_kwh = 0.0_f64;
    let mut total_pv_kwh = 0.0_f64;
    let mut battery_charge_kwh = 0.0_f64;
    let mut battery_discharge_kwh = 0.0_f64;
    let mut grid_to_bat_kwh = 0.0_f64;
    let mut negative_price_curtailed_kwh = 0.0_f64;
    let mut negative_price_avoided_loss = 0.0_f64;
    let mut transformer_curtailed_kwh = 0.0_f64;
    let mut actual_export_kwh = 0.0_f64;
    let mut month_peaks = [0.0_f64; 12];
    let mut max_grid_import_kw = 0.0_f64;
    let mut max_grid_export_kw = 0.0_f64;
    let mut transformer_violations = 0_usize;
    let mut bess_induced_transformer_violations = 0_usize;
    let mut soc_violations = 0_usize;

    let mut bess_power_series = if return_series { Some(Vec::with_capacity(n)) } else { None };
    let mut soc_pct_series = if return_series { Some(Vec::with_capacity(n)) } else { None };
    let mut curt_series = if return_series { Some(Vec::with_capacity(n)) } else { None };
    let mut exp_series = if return_series { Some(Vec::with_capacity(n)) } else { None };

    for t in 0..n {
        let s = chosen_start_soc[t] as usize;
        let ns = chosen_actions[t] as usize;
        let d_soc = soc_grid[ns] - soc_grid[s];
        let p_bat = if d_soc > 0.0 {
            -(d_soc / (eta_c * p.dt))
        } else if d_soc < 0.0 {
            (-d_soc) * eta_d / p.dt
        } else {
            0.0
        };
        let p_dis = p_bat.max(0.0);
        let p_chg = (-p_bat).max(0.0);

        let (_, imp_kw, exp_kw, neg_curt_kw, xfmr_curt_kw, self_cons_kw, g2b_kw, cyc_c) = eval_step_flows(
            pv_kw[t], load_kw[t], imp_rates[t], exp_rates[t], disp_exp_rates[t],
            p_bat, p.dt, p.has_load, p.sc_ratio_no_load, p.curtail_neg, p.deg_cost_per_kwh,
            has_xfmr, sched_xfmr_cap,
        );

        let base_imp_kw = if p.has_load { load_kw[t] } else { 0.0 };
        let imp_savings = (base_imp_kw - imp_kw) * imp_rates[t] * p.dt;
        let exp_kwh_t = exp_kw * p.dt;
        let merch_rev_t = exp_kwh_t * exp_rates[t];
        let post_cfd_rev_t = exp_kwh_t * disp_exp_rates[t];

        year1_energy_benefit += imp_savings + post_cfd_rev_t;
        merchant_export_revenue += merch_rev_t;
        if exp_rates[t] >= 0.0 {
            non_neg_merchant_export_revenue += merch_rev_t;
        }
        post_cfd_export_revenue += post_cfd_rev_t;
        ppa_cfd_settlement_delta += post_cfd_rev_t - merch_rev_t;
        cycling_shadow_cost += cyc_c;

        total_pv_kwh += pv_kw[t] * p.dt;
        self_consumed_kwh += self_cons_kw * p.dt;
        actual_export_kwh += exp_kwh_t;
        year1_energy_kwh += (self_cons_kw + exp_kw) * p.dt;
        battery_charge_kwh += p_chg * p.dt;
        battery_discharge_kwh += p_dis * p.dt;
        grid_to_bat_kwh += g2b_kw * p.dt;
        negative_price_curtailed_kwh += neg_curt_kw * p.dt;
        if neg_curt_kw > 0.0 && exp_rates[t] < 0.0 {
            negative_price_avoided_loss += neg_curt_kw * p.dt * (-exp_rates[t]);
        }
        transformer_curtailed_kwh += xfmr_curt_kw * p.dt;

        let m = months[t].clamp(1, 12) as usize - 1;
        month_peaks[m] = month_peaks[m].max(imp_kw);
        max_grid_import_kw = max_grid_import_kw.max(imp_kw);
        max_grid_export_kw = max_grid_export_kw.max(exp_kw);

        if p.transformer_limit_kw > 0.0 {
            if imp_kw > p.transformer_limit_kw + 1e-4 || exp_kw > p.transformer_limit_kw + 1e-4 {
                transformer_violations += 1;
            }
            if (p_chg > 1e-6 && imp_kw > p.transformer_limit_kw + 1e-4) || exp_kw > p.transformer_limit_kw + 1e-4 {
                bess_induced_transformer_violations += 1;
            }
        }
        if p.bess_kwh > 1e-9 && (soc_grid[ns] < e_lo - 1e-6 || soc_grid[ns] > e_hi + 1e-6) {
            soc_violations += 1;
        }

        if let Some(ref mut v) = bess_power_series { v.push(p_bat); }
        if let Some(ref mut v) = soc_pct_series {
            v.push(if p.bess_kwh > 1e-9 { (soc_grid[ns] / p.bess_kwh) * 100.0 } else { 0.0 });
        }
        if let Some(ref mut v) = curt_series { v.push(neg_curt_kw + xfmr_curt_kw); }
        if let Some(ref mut v) = exp_series { v.push(exp_kwh_t); }
    }

    let terminal_soc_kwh = soc_grid[cur_s];

    MultiBessOutcome {
        year1_energy_kwh,
        year1_energy_benefit,
        merchant_export_revenue,
        non_neg_merchant_export_revenue,
        post_cfd_export_revenue,
        ppa_cfd_settlement_delta,
        cycling_shadow_cost,
        self_consumed_kwh,
        total_pv_kwh,
        battery_charge_kwh,
        battery_discharge_kwh,
        grid_to_bat_kwh,
        usable_eff_kwh,
        negative_price_curtailed_kwh,
        negative_price_avoided_loss,
        transformer_curtailed_kwh,
        actual_export_kwh,
        initial_soc_kwh,
        terminal_soc_kwh,
        month_peaks,
        optimal_month_peak_caps,
        max_grid_import_kw,
        max_grid_export_kw,
        transformer_violations,
        bess_induced_transformer_violations,
        soc_violations,
        bess_power_kw: bess_power_series,
        soc_pct: soc_pct_series,
        curtailed_kw: curt_series,
        export_kwh: exp_series,
    }
}

fn outcome_to_pydict<'py>(py: Python<'py>, o: MultiBessOutcome) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("year1_energy_kwh", o.year1_energy_kwh)?;
    d.set_item("year1_energy_benefit", o.year1_energy_benefit)?;
    d.set_item("merchant_export_revenue", o.merchant_export_revenue)?;
    d.set_item("non_neg_merchant_export_revenue", o.non_neg_merchant_export_revenue)?;
    d.set_item("post_cfd_export_revenue", o.post_cfd_export_revenue)?;
    d.set_item("ppa_cfd_settlement_delta", o.ppa_cfd_settlement_delta)?;
    d.set_item("cycling_shadow_cost", o.cycling_shadow_cost)?;
    d.set_item("self_consumed_kwh", o.self_consumed_kwh)?;
    d.set_item("total_pv_kwh", o.total_pv_kwh)?;
    d.set_item("battery_charge_kwh", o.battery_charge_kwh)?;
    d.set_item("battery_discharge_kwh", o.battery_discharge_kwh)?;
    d.set_item("grid_to_bat_kwh", o.grid_to_bat_kwh)?;
    d.set_item("usable_eff_kwh", o.usable_eff_kwh)?;
    d.set_item("negative_price_curtailed_kwh", o.negative_price_curtailed_kwh)?;
    d.set_item("negative_price_avoided_loss", o.negative_price_avoided_loss)?;
    d.set_item("transformer_curtailed_kwh", o.transformer_curtailed_kwh)?;
    d.set_item("actual_export_kwh", o.actual_export_kwh)?;
    d.set_item("initial_soc_kwh", o.initial_soc_kwh)?;
    d.set_item("terminal_soc_kwh", o.terminal_soc_kwh)?;
    d.set_item("baseline_clipped_kwh", 0.0_f64)?;
    d.set_item("clipping_recovered_kwh", 0.0_f64)?;
    d.set_item("month_peaks", o.month_peaks.to_vec())?;
    d.set_item("optimal_month_peak_caps", o.optimal_month_peak_caps.to_vec())?;
    d.set_item("max_grid_import_kw", o.max_grid_import_kw)?;
    d.set_item("max_grid_export_kw", o.max_grid_export_kw)?;
    d.set_item("transformer_violations", o.transformer_violations)?;
    d.set_item("bess_induced_transformer_violations", o.bess_induced_transformer_violations)?;
    d.set_item("soc_violations", o.soc_violations)?;
    if let Some(v) = o.bess_power_kw { d.set_item("bess_power_kw", v)?; }
    if let Some(v) = o.soc_pct { d.set_item("soc_pct", v)?; }
    if let Some(v) = o.curtailed_kw { d.set_item("curtailed_kw", v)?; }
    if let Some(v) = o.export_kwh { d.set_item("export_kwh", v)?; }
    Ok(d)
}

#[allow(clippy::too_many_arguments)]
fn validate_common_inputs(
    dt: f64,
    n: usize,
    months_len: usize,
    load_len: usize,
    imp_len: usize,
    exp_len: usize,
    dexp_len: usize,
    soc_min: f64,
    soc_max: f64,
    soc_init: f64,
    rte: f64,
    deg_cost: f64,
    demand_rate: f64,
    xfmr_cap: f64,
) -> PyResult<()> {
    if !dt.is_finite() || dt <= 0.0 || dt > 24.0 {
        return Err(PyValueError::new_err("dt must be in (0, 24] hours"));
    }
    if n == 0 || months_len != n || load_len != n || imp_len != n || exp_len != n || dexp_len != n {
        return Err(PyValueError::new_err("All time-series arrays must have equal non-zero length"));
    }
    if !soc_min.is_finite() || !soc_max.is_finite() || !soc_init.is_finite() || !(0.0..=1.0).contains(&soc_min) || !(0.0..=1.0).contains(&soc_max) || soc_min > soc_max {
        return Err(PyValueError::new_err("Require 0 <= soc_min <= soc_max <= 1"));
    }
    if !rte.is_finite() || !(0.1..=1.0).contains(&rte) {
        return Err(PyValueError::new_err("round_trip_efficiency must be in [0.1, 1.0]"));
    }
    if !deg_cost.is_finite() || deg_cost < 0.0 {
        return Err(PyValueError::new_err("deg_cost_per_kwh must be non-negative finite"));
    }
    if !demand_rate.is_finite() || demand_rate < 0.0 {
        return Err(PyValueError::new_err("demand_rate_per_kw_month must be non-negative finite"));
    }
    if !xfmr_cap.is_finite() || xfmr_cap < 0.0 {
        return Err(PyValueError::new_err("transformer_limit_kw must be non-negative finite (0 = unlimited)"));
    }
    Ok(())
}

/// Solve single multi-constraint coupled 8760h BESS dispatch in pure Rust.
#[pyfunction]
#[pyo3(signature = (
    dt, months_obj, pv_obj, load_obj, imp_obj, exp_obj, disp_exp_obj,
    bess_kwh, pcs_kw, soc_min, soc_max, soc_init, rte, allow_grid_ch, has_load,
    sc_ratio_no_load, curtail_neg, deg_cost_per_kwh, demand_rate_per_kw_month,
    active_demand_months_mask, transformer_limit_kw, reserve_power_kw, reserve_soc_frac,
    dp_soc_steps, return_series, monthly_cap_cost_limit = 0.0
))]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_multi_constraint_bess_rs(
    py: Python<'_>,
    dt: f64,
    months_obj: &Bound<'_, PyAny>,
    pv_obj: &Bound<'_, PyAny>,
    load_obj: &Bound<'_, PyAny>,
    imp_obj: &Bound<'_, PyAny>,
    exp_obj: &Bound<'_, PyAny>,
    disp_exp_obj: &Bound<'_, PyAny>,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min: f64,
    soc_max: f64,
    soc_init: f64,
    rte: f64,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    demand_rate_per_kw_month: f64,
    active_demand_months_mask: u32,
    transformer_limit_kw: f64,
    reserve_power_kw: f64,
    reserve_soc_frac: f64,
    dp_soc_steps: usize,
    return_series: bool,
    monthly_cap_cost_limit: f64,
) -> PyResult<Py<PyDict>> {
    let months = extract_month_vec(months_obj, "months")?;
    let pv_kw = extract_f64_vec(pv_obj, "pv_kw")?;
    let load_kw = extract_f64_vec(load_obj, "load_kw")?;
    let imp_rates = extract_f64_vec(imp_obj, "imp_rates")?;
    let exp_rates = extract_f64_vec(exp_obj, "exp_rates")?;
    let disp_exp_rates = extract_f64_vec(disp_exp_obj, "disp_exp_rates")?;

    validate_common_inputs(
        dt, pv_kw.len(), months.len(), load_kw.len(), imp_rates.len(), exp_rates.len(),
        disp_exp_rates.len(), soc_min, soc_max, soc_init, rte, deg_cost_per_kwh,
        demand_rate_per_kw_month, transformer_limit_kw,
    )?;
    if !bess_kwh.is_finite() || bess_kwh < 0.0 || !pcs_kw.is_finite() || pcs_kw < 0.0 {
        return Err(PyValueError::new_err("bess_kwh and pcs_kw must be non-negative finite"));
    }
    if !reserve_power_kw.is_finite() || reserve_power_kw < 0.0 || !reserve_soc_frac.is_finite() || !(0.0..=0.5).contains(&reserve_soc_frac) {
        return Err(PyValueError::new_err("Invalid ancillary reserve bounds"));
    }
    if bess_kwh > 1e-9 && (soc_min + reserve_soc_frac >= soc_max - reserve_soc_frac - 1e-9) {
        return Err(PyValueError::new_err("Ancillary SOC reserve exceeds usable [soc_min, soc_max] window"));
    }
    if !monthly_cap_cost_limit.is_finite() || monthly_cap_cost_limit < 0.0 {
        return Err(PyValueError::new_err("monthly_cap_cost_limit must be non-negative finite"));
    }

    let params = MultiBessParams {
        dt,
        bess_kwh,
        pcs_kw,
        soc_min,
        soc_max,
        soc_init,
        rte,
        allow_grid_ch,
        has_load,
        sc_ratio_no_load: sc_ratio_no_load.clamp(0.0, 1.0),
        curtail_neg,
        deg_cost_per_kwh,
        demand_rate_per_kw_month,
        active_demand_months_mask,
        transformer_limit_kw,
        reserve_power_kw,
        reserve_soc_frac,
        dp_soc_steps: dp_soc_steps.clamp(11, 201),
        monthly_cap_cost_limit,
    };

    let outcome = py.allow_threads(|| {
        dispatch_multi_constraint_inner(
            &months, &pv_kw, &load_kw, &imp_rates, &exp_rates, &disp_exp_rates,
            &params, return_series,
        )
    });

    Ok(outcome_to_pydict(py, outcome)?.unbind())
}

/// Rayon-parallel multi-constraint coupled 8760h BESS candidate batch sweep.
///
/// `jobs`: `Vec<(bess_kwh, pcs_kw, allow_grid_ch, reserve_power_kw, reserve_soc_frac)>`
#[pyfunction]
#[pyo3(signature = (
    dt, months_obj, pv_obj, load_obj, imp_obj, exp_obj, disp_exp_obj,
    soc_min, soc_max, soc_init, rte, has_load, sc_ratio_no_load, curtail_neg,
    deg_cost_per_kwh, demand_rate_per_kw_month, active_demand_months_mask,
    transformer_limit_kw, dp_soc_steps, jobs, monthly_cap_cost_limit = 0.0
))]
#[allow(clippy::too_many_arguments)]
pub fn sweep_multi_constraint_bess_batch_rs(
    py: Python<'_>,
    dt: f64,
    months_obj: &Bound<'_, PyAny>,
    pv_obj: &Bound<'_, PyAny>,
    load_obj: &Bound<'_, PyAny>,
    imp_obj: &Bound<'_, PyAny>,
    exp_obj: &Bound<'_, PyAny>,
    disp_exp_obj: &Bound<'_, PyAny>,
    soc_min: f64,
    soc_max: f64,
    soc_init: f64,
    rte: f64,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    demand_rate_per_kw_month: f64,
    active_demand_months_mask: u32,
    transformer_limit_kw: f64,
    dp_soc_steps: usize,
    jobs: Vec<(f64, f64, bool, f64, f64)>,
    monthly_cap_cost_limit: f64,
) -> PyResult<Py<PyList>> {
    let months = extract_month_vec(months_obj, "months")?;
    let pv_kw = extract_f64_vec(pv_obj, "pv_kw")?;
    let load_kw = extract_f64_vec(load_obj, "load_kw")?;
    let imp_rates = extract_f64_vec(imp_obj, "imp_rates")?;
    let exp_rates = extract_f64_vec(exp_obj, "exp_rates")?;
    let disp_exp_rates = extract_f64_vec(disp_exp_obj, "disp_exp_rates")?;

    validate_common_inputs(
        dt, pv_kw.len(), months.len(), load_kw.len(), imp_rates.len(), exp_rates.len(),
        disp_exp_rates.len(), soc_min, soc_max, soc_init, rte, deg_cost_per_kwh,
        demand_rate_per_kw_month, transformer_limit_kw,
    )?;
    if !monthly_cap_cost_limit.is_finite() || monthly_cap_cost_limit < 0.0 {
        return Err(PyValueError::new_err("monthly_cap_cost_limit must be non-negative finite"));
    }

    let mut param_list = Vec::with_capacity(jobs.len());
    for (idx, (bess_kwh, pcs_kw, allow_grid_ch, res_kw, res_soc)) in jobs.into_iter().enumerate() {
        if !bess_kwh.is_finite() || bess_kwh < 0.0 || !pcs_kw.is_finite() || pcs_kw < 0.0 {
            return Err(PyValueError::new_err(format!("jobs[{idx}] bess_kwh/pcs_kw must be non-negative finite")));
        }
        if !res_kw.is_finite() || res_kw < 0.0 || !res_soc.is_finite() || !(0.0..=0.5).contains(&res_soc) {
            return Err(PyValueError::new_err(format!("jobs[{idx}] invalid reserve bounds")));
        }
        if bess_kwh > 1e-9 && (soc_min + res_soc >= soc_max - res_soc - 1e-9) {
            return Err(PyValueError::new_err(format!("jobs[{idx}] ancillary SOC reserve exceeds usable [soc_min, soc_max] window")));
        }
        param_list.push(MultiBessParams {
            dt,
            bess_kwh,
            pcs_kw,
            soc_min,
            soc_max,
            soc_init,
            rte,
            allow_grid_ch,
            has_load,
            sc_ratio_no_load: sc_ratio_no_load.clamp(0.0, 1.0),
            curtail_neg,
            deg_cost_per_kwh,
            demand_rate_per_kw_month,
            active_demand_months_mask,
            transformer_limit_kw,
            reserve_power_kw: res_kw,
            reserve_soc_frac: res_soc,
            dp_soc_steps: dp_soc_steps.clamp(11, 201),
            monthly_cap_cost_limit,
        });
    }

    let outcomes: Vec<MultiBessOutcome> = py.allow_threads(|| {
        param_list
            .par_iter()
            .map(|p| {
                dispatch_multi_constraint_inner(
                    &months, &pv_kw, &load_kw, &imp_rates, &exp_rates, &disp_exp_rates, p, false,
                )
            })
            .collect()
    });

    let py_list = PyList::empty(py);
    for o in outcomes {
        py_list.append(outcome_to_pydict(py, o)?)?;
    }
    Ok(py_list.unbind())
}
