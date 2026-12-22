//! Deterministic Dynamic Programming (DP) spot-price BESS dispatch kernels.
//!
//! Supports both `perfect_foresight` (full-horizon optimal upper bound) and
//! `rolling_horizon` (causal lookahead EMS), AC-coupled and analytical DC-coupled
//! topologies, negative-price export curtailment, cycling degradation shadow cost,
//! ancillary power/SOC reserve deduction, and soft peak-demand shaving penalties.
//!
//! Designed for `< 1e-9` numerical parity with `pvsyst_auto.workflows._bess_spot`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use rayon::prelude::*;

const NEG_INF: f64 = -1.0e30;
const EPS: f64 = 1.0e-9;

fn extract_f64_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        let raw = b.as_bytes();
        if raw.len() % 8 != 0 {
            return Err(PyValueError::new_err(
                "f64 byte buffer length must be a multiple of 8",
            ));
        }
        return Ok(raw
            .chunks_exact(8)
            .map(|c| f64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
            .collect());
    }
    obj.extract::<Vec<f64>>()
}

fn extract_u8_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        return Ok(b.as_bytes().to_vec());
    }
    if let Ok(raw) = obj.extract::<&[u8]>() {
        return Ok(raw.to_vec());
    }
    let ints: Vec<i64> = obj.extract()?;
    let mut out = Vec::with_capacity(ints.len());
    for v in ints {
        out.push(
            u8::try_from(v)
                .map_err(|_| PyValueError::new_err(format!("Integer {v} out of u8 range")))?,
        );
    }
    Ok(out)
}

#[derive(Clone, Copy)]
struct StepEval {
    step_benefit: f64,
    wear_cost: f64,
    pv_kwh: f64,
    load_kwh: f64,
    grid_import_kwh: f64,
    net_import_kw: f64,
    actual_export_kwh: f64,
    curtailed_kwh: f64,
    neg_avoided_loss: f64,
    bat_ch_kwh: f64,
    bat_dis_kwh: f64,
    grid_to_bat_kwh: f64,
    clip_rec_kwh: f64,
    self_consumed_kwh: f64,
    signed_bess_kw: f64, // +discharge, -charge
}

#[derive(Clone, Copy)]
struct DispatchParams {
    dt: f64,
    is_dc_coupled: bool,
    eta_ch: f64,
    eta_dis: f64,
    eta_dcdc: f64,
    eta_inv: f64,
    ac_limit_kw: f64,
    pcs_eff: f64,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    peak_limit_kw: f64,
    demand_penalty_per_kw: f64,
}

#[inline]
fn eval_step(
    ds: f64,
    pv: f64,
    clip: f64,
    load: f64,
    imp_r: f64,
    exp_r: f64,
    disp_exp_r: f64,
    p: &DispatchParams,
) -> StepEval {
    let dt = p.dt;
    let pv_raw = if pv > 0.0 { pv } else { 0.0 };
    let (pv_pos, clip_pos) = if p.is_dc_coupled {
        let base_clip = if clip > 0.0 { clip } else { 0.0 };
        if p.ac_limit_kw > 0.0 && pv_raw > p.ac_limit_kw {
            (p.ac_limit_kw, base_clip + (pv_raw - p.ac_limit_kw) / p.eta_inv)
        } else {
            (pv_raw, base_clip)
        }
    } else {
        (pv_raw, 0.0)
    };
    let load_pos = if p.has_load && load > 0.0 { load } else { 0.0 };

    let mut net_import_kw = 0.0;
    let raw_export_kw: f64;
    let sc_kw: f64;
    let mut bat_ch_kwh = 0.0;
    let mut bat_dis_kwh = 0.0;
    let mut grid_to_bat_kw = 0.0;
    let mut clip_rec_kwh = 0.0;
    let mut signed_bess_kw = 0.0;

    if ds.abs() <= 1.0e-12 {
        if p.has_load {
            let pv_to_load = pv_pos.min(load_pos);
            sc_kw = pv_to_load;
            net_import_kw = load_pos - pv_to_load;
            raw_export_kw = pv_pos - pv_to_load;
        } else {
            sc_kw = pv_pos * p.sc_ratio_no_load;
            raw_export_kw = pv_pos - sc_kw;
        }
    } else if ds > 0.0 {
        // Charging
        if !p.is_dc_coupled {
            let p_ch_ac = ds / (p.eta_ch * dt);
            if p_ch_ac > p.pcs_eff + EPS {
                return infeasible_step();
            }
            if p.has_load {
                let pv_to_load = pv_pos.min(load_pos);
                let pv_surplus = pv_pos - pv_to_load;
                let pv_to_bat = p_ch_ac.min(pv_surplus);
                grid_to_bat_kw = (p_ch_ac - pv_to_bat).max(0.0);
                if !p.allow_grid_ch && grid_to_bat_kw > EPS {
                    return infeasible_step();
                }
                sc_kw = pv_to_load;
                net_import_kw = (load_pos - pv_to_load) + grid_to_bat_kw;
                raw_export_kw = (pv_surplus - pv_to_bat).max(0.0);
            } else {
                let pv_sc = pv_pos * p.sc_ratio_no_load;
                let pv_surplus = pv_pos - pv_sc;
                let pv_to_bat = p_ch_ac.min(pv_surplus);
                grid_to_bat_kw = (p_ch_ac - pv_to_bat).max(0.0);
                if !p.allow_grid_ch && grid_to_bat_kw > EPS {
                    return infeasible_step();
                }
                sc_kw = pv_sc;
                net_import_kw = grid_to_bat_kw;
                raw_export_kw = (pv_surplus - pv_to_bat).max(0.0);
            }
            bat_ch_kwh = p_ch_ac * dt;
            signed_bess_kw = -p_ch_ac;
        } else {
            let p_dc_needed = ds / (p.eta_ch * p.eta_dcdc * dt);
            if p_dc_needed > p.pcs_eff + EPS {
                return infeasible_step();
            }
            let p_from_clip = p_dc_needed.min(clip_pos);
            let rem_dc = (p_dc_needed - p_from_clip).max(0.0);
            let pv_dc_avail = pv_pos / p.eta_inv;
            let p_from_pv_dc = rem_dc.min(pv_dc_avail);
            let pv_ac_rem = (pv_pos - p_from_pv_dc * p.eta_inv).max(0.0);
            let rem_after_pv = (rem_dc - p_from_pv_dc).max(0.0);
            if rem_after_pv > EPS {
                if !p.allow_grid_ch {
                    return infeasible_step();
                }
                grid_to_bat_kw = rem_after_pv / p.eta_inv;
                if p.ac_limit_kw > 0.0 && grid_to_bat_kw > p.ac_limit_kw + EPS {
                    return infeasible_step();
                }
            }
            if p.has_load {
                let pv_to_load = pv_ac_rem.min(load_pos);
                sc_kw = pv_to_load;
                net_import_kw = (load_pos - pv_to_load) + grid_to_bat_kw;
                raw_export_kw = (pv_ac_rem - pv_to_load).max(0.0);
            } else {
                sc_kw = pv_ac_rem * p.sc_ratio_no_load;
                net_import_kw = grid_to_bat_kw;
                raw_export_kw = (pv_ac_rem - sc_kw).max(0.0);
            }
            bat_ch_kwh = p_dc_needed * dt;
            clip_rec_kwh = p_from_clip * dt;
            signed_bess_kw = -p_dc_needed;
        }
    } else {
        // Discharging
        let p_dis_ac = if !p.is_dc_coupled {
            let pac = (-ds * p.eta_dis) / dt;
            if pac > p.pcs_eff + EPS {
                return infeasible_step();
            }
            pac
        } else {
            let p_dc_out = (-ds * p.eta_dis * p.eta_dcdc) / dt;
            if p_dc_out > p.pcs_eff + EPS {
                return infeasible_step();
            }
            let pac = p_dc_out * p.eta_inv;
            if p.ac_limit_kw > 0.0 && (pv_pos + pac) > p.ac_limit_kw + EPS {
                return infeasible_step();
            }
            pac
        };
        if p.has_load {
            let pv_to_load = pv_pos.min(load_pos);
            let rem_load = load_pos - pv_to_load;
            let bat_to_load = p_dis_ac.min(rem_load);
            sc_kw = pv_to_load + bat_to_load;
            net_import_kw = rem_load - bat_to_load;
            raw_export_kw = (pv_pos - pv_to_load) + (p_dis_ac - bat_to_load);
        } else {
            sc_kw = pv_pos * p.sc_ratio_no_load;
            raw_export_kw = (pv_pos - sc_kw) + p_dis_ac;
        }
        bat_dis_kwh = p_dis_ac * dt;
        signed_bess_kw = p_dis_ac;
    }

    let (actual_export_kw, curtailed_kw, neg_avoided_loss) = if p.curtail_neg && exp_r < 0.0 {
        (0.0, raw_export_kw, raw_export_kw * dt * (-exp_r))
    } else {
        (raw_export_kw, 0.0, 0.0)
    };

    let grid_import_kwh = net_import_kw * dt;
    let actual_export_kwh = actual_export_kw * dt;
    let curtailed_kwh = curtailed_kw * dt;
    let grid_to_bat_kwh = grid_to_bat_kw * dt;
    let self_consumed_kwh = sc_kw * dt;
    let pv_kwh = pv_pos * dt;
    let load_kwh = load_pos * dt;

    let step_benefit = if p.has_load {
        let baseline_bill = load_kwh * imp_r;
        let actual_bill = grid_import_kwh * imp_r;
        (baseline_bill - actual_bill) + actual_export_kwh * disp_exp_r
    } else {
        self_consumed_kwh * imp_r + actual_export_kwh * disp_exp_r - grid_to_bat_kwh * imp_r
    };

    let wear_cost = bat_dis_kwh * p.deg_cost_per_kwh;

    StepEval {
        step_benefit,
        wear_cost,
        pv_kwh,
        load_kwh,
        grid_import_kwh,
        net_import_kw,
        actual_export_kwh,
        curtailed_kwh,
        neg_avoided_loss,
        bat_ch_kwh,
        bat_dis_kwh,
        grid_to_bat_kwh,
        clip_rec_kwh,
        self_consumed_kwh,
        signed_bess_kw,
    }
}

#[inline(always)]
fn eval_obj_only(
    ds: f64,
    pv_raw: f64,
    clip_raw: f64,
    load_pos: f64,
    imp_r: f64,
    exp_r: f64,
    disp_exp_r: f64,
    month_demand_active: bool,
    p: &DispatchParams,
    inv_eta_ch_dt: f64,
    inv_eta_dc_ch_dt: f64,
    inv_dt: f64,
    inv_eta_inv: f64,
) -> f64 {
    let dt = p.dt;
    let (pv_pos, clip_pos) = if p.is_dc_coupled && p.ac_limit_kw > 0.0 && pv_raw > p.ac_limit_kw {
        (p.ac_limit_kw, clip_raw + (pv_raw - p.ac_limit_kw) * inv_eta_inv)
    } else {
        (pv_raw, clip_raw)
    };
    let mut net_import_kw = 0.0;
    let raw_export_kw: f64;
    let sc_kw: f64;
    let mut bat_ch_kwh = 0.0;
    let mut bat_dis_kwh = 0.0;
    let mut grid_to_bat_kw = 0.0;

    if ds.abs() <= 1.0e-12 {
        if p.has_load {
            let pv_to_load = pv_pos.min(load_pos);
            sc_kw = pv_to_load;
            net_import_kw = load_pos - pv_to_load;
            raw_export_kw = pv_pos - pv_to_load;
        } else {
            sc_kw = pv_pos * p.sc_ratio_no_load;
            raw_export_kw = pv_pos - sc_kw;
        }
    } else if ds > 0.0 {
        if !p.is_dc_coupled {
            let p_ch_ac = ds * inv_eta_ch_dt;
            if p_ch_ac > p.pcs_eff + EPS {
                return NEG_INF;
            }
            if p.has_load {
                let pv_to_load = pv_pos.min(load_pos);
                let pv_surplus = pv_pos - pv_to_load;
                let pv_to_bat = p_ch_ac.min(pv_surplus);
                grid_to_bat_kw = (p_ch_ac - pv_to_bat).max(0.0);
                if !p.allow_grid_ch && grid_to_bat_kw > EPS {
                    return NEG_INF;
                }
                sc_kw = pv_to_load;
                net_import_kw = (load_pos - pv_to_load) + grid_to_bat_kw;
                raw_export_kw = (pv_surplus - pv_to_bat).max(0.0);
            } else {
                let pv_sc = pv_pos * p.sc_ratio_no_load;
                let pv_surplus = pv_pos - pv_sc;
                let pv_to_bat = p_ch_ac.min(pv_surplus);
                grid_to_bat_kw = (p_ch_ac - pv_to_bat).max(0.0);
                if !p.allow_grid_ch && grid_to_bat_kw > EPS {
                    return NEG_INF;
                }
                sc_kw = pv_sc;
                net_import_kw = grid_to_bat_kw;
                raw_export_kw = (pv_surplus - pv_to_bat).max(0.0);
            }
            bat_ch_kwh = p_ch_ac * dt;
        } else {
            let p_dc_needed = ds * inv_eta_dc_ch_dt;
            if p_dc_needed > p.pcs_eff + EPS {
                return NEG_INF;
            }
            let p_from_clip = p_dc_needed.min(clip_pos);
            let rem_dc = (p_dc_needed - p_from_clip).max(0.0);
            let pv_dc_avail = pv_pos * inv_eta_inv;
            let p_from_pv_dc = rem_dc.min(pv_dc_avail);
            let pv_ac_rem = (pv_pos - p_from_pv_dc * p.eta_inv).max(0.0);
            let rem_after_pv = (rem_dc - p_from_pv_dc).max(0.0);
            if rem_after_pv > EPS {
                if !p.allow_grid_ch {
                    return NEG_INF;
                }
                grid_to_bat_kw = rem_after_pv * inv_eta_inv;
                if p.ac_limit_kw > 0.0 && grid_to_bat_kw > p.ac_limit_kw + EPS {
                    return NEG_INF;
                }
            }
            if p.has_load {
                let pv_to_load = pv_ac_rem.min(load_pos);
                sc_kw = pv_to_load;
                net_import_kw = (load_pos - pv_to_load) + grid_to_bat_kw;
                raw_export_kw = (pv_ac_rem - pv_to_load).max(0.0);
            } else {
                sc_kw = pv_ac_rem * p.sc_ratio_no_load;
                net_import_kw = grid_to_bat_kw;
                raw_export_kw = (pv_ac_rem - sc_kw).max(0.0);
            }
            bat_ch_kwh = p_dc_needed * dt;
        }
    } else {
        let p_dis_ac = if !p.is_dc_coupled {
            let pac = (-ds * p.eta_dis) * inv_dt;
            if pac > p.pcs_eff + EPS {
                return NEG_INF;
            }
            pac
        } else {
            let p_dc_out = (-ds * p.eta_dis * p.eta_dcdc) * inv_dt;
            if p_dc_out > p.pcs_eff + EPS {
                return NEG_INF;
            }
            let pac = p_dc_out * p.eta_inv;
            if p.ac_limit_kw > 0.0 && (pv_pos + pac) > p.ac_limit_kw + EPS {
                return NEG_INF;
            }
            pac
        };
        if p.has_load {
            let pv_to_load = pv_pos.min(load_pos);
            let rem_load = load_pos - pv_to_load;
            let bat_to_load = p_dis_ac.min(rem_load);
            sc_kw = pv_to_load + bat_to_load;
            net_import_kw = rem_load - bat_to_load;
            raw_export_kw = (pv_pos - pv_to_load) + (p_dis_ac - bat_to_load);
        } else {
            sc_kw = pv_pos * p.sc_ratio_no_load;
            raw_export_kw = (pv_pos - sc_kw) + p_dis_ac;
        }
        bat_dis_kwh = p_dis_ac * dt;
    }

    let actual_export_kw = if p.curtail_neg && exp_r < 0.0 { 0.0 } else { raw_export_kw };
    let step_benefit = if p.has_load {
        ((load_pos - net_import_kw) * imp_r + actual_export_kw * disp_exp_r) * dt
    } else {
        (sc_kw * imp_r + actual_export_kw * disp_exp_r - grid_to_bat_kw * imp_r) * dt
    };
    let demand_pen = if month_demand_active
        && p.has_load
        && p.peak_limit_kw > 0.0
        && p.demand_penalty_per_kw > 0.0
        && net_import_kw > p.peak_limit_kw
    {
        (net_import_kw - p.peak_limit_kw) * p.demand_penalty_per_kw
    } else {
        0.0
    };
    step_benefit - bat_dis_kwh * p.deg_cost_per_kwh - demand_pen - 1.0e-12 * (bat_ch_kwh + bat_dis_kwh)
}

#[inline]
fn infeasible_step() -> StepEval {
    StepEval {
        step_benefit: 0.0,
        wear_cost: 0.0,
        pv_kwh: 0.0,
        load_kwh: 0.0,
        grid_import_kwh: 0.0,
        net_import_kw: 0.0,
        actual_export_kwh: 0.0,
        curtailed_kwh: 0.0,
        neg_avoided_loss: 0.0,
        bat_ch_kwh: 0.0,
        bat_dis_kwh: 0.0,
        grid_to_bat_kwh: 0.0,
        clip_rec_kwh: 0.0,
        self_consumed_kwh: 0.0,
        signed_bess_kw: 0.0,
    }
}

struct SpotDpOutcome {
    year1_energy_kwh: f64,
    year1_energy_benefit: f64,
    cycling_shadow_cost: f64,
    self_consumed_kwh: f64,
    total_pv_kwh: f64,
    total_load_kwh: f64,
    grid_import_kwh: f64,
    actual_export_kwh: f64,
    merchant_export_revenue: f64,
    non_neg_merchant_export_revenue: f64,
    post_cfd_export_revenue: f64,
    curtailed_kwh: f64,
    neg_avoided_loss: f64,
    bat_ch_kwh: f64,
    bat_dis_kwh: f64,
    grid_to_bat_kwh: f64,
    clip_rec_kwh: f64,
    baseline_clipped_kwh: f64,
    usable_eff_kwh: f64,
    initial_soc_kwh: f64,
    terminal_soc_kwh: f64,
    month_peaks: Vec<f64>,
    bess_kw_series: Vec<f64>,
    soc_pct_series: Vec<f64>,
    curtailed_kw_series: Vec<f64>,
    export_kwh_series: Vec<f64>,
}

#[allow(clippy::too_many_arguments)]
fn run_spot_dp_core(
    dt: f64,
    months: &[u8],
    pv_kw: &[f64],
    clipped_kw: &[f64],
    load_kw: &[f64],
    imp_rates: &[f64],
    exp_rates: &[f64],
    disp_exp_rates: &[f64],
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    rte: f64,
    is_dc_coupled: bool,
    eta_dcdc: f64,
    eta_inv: f64,
    ac_limit_kw: f64,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    peak_limit_kw: f64,
    demand_penalty_per_kw: f64,
    active_demand_months_mask: u16,
    reserve_power_kw: f64,
    reserve_soc_frac: f64,
    mode_rolling: bool,
    dp_soc_steps: usize,
    rolling_horizon_steps: usize,
    rolling_step_steps: usize,
    return_series: bool,
) -> Result<SpotDpOutcome, String> {
    let n = pv_kw.len();
    let eta_ch = rte.sqrt();
    let eta_dis = rte.sqrt();

    let pcs_eff = (pcs_kw - reserve_power_kw).max(0.0);
    let soc_span_raw = (soc_max_f - soc_min_f).max(0.0);
    let soc_res_half = 0.5 * reserve_soc_frac.clamp(0.0, 1.0) * soc_span_raw;
    let eff_min_f = (soc_min_f + soc_res_half).min(soc_max_f);
    let eff_max_f = (soc_max_f - soc_res_half).max(eff_min_f);
    let e_min = bess_kwh * eff_min_f;
    let e_max = bess_kwh * eff_max_f;
    let usable_eff = (e_max - e_min).max(0.0);

    let params = DispatchParams {
        dt,
        is_dc_coupled,
        eta_ch,
        eta_dis,
        eta_dcdc,
        eta_inv,
        ac_limit_kw,
        pcs_eff,
        allow_grid_ch,
        has_load,
        sc_ratio_no_load,
        curtail_neg,
        deg_cost_per_kwh,
        peak_limit_kw,
        demand_penalty_per_kw,
    };

    let baseline_clipped_kwh: f64 = if is_dc_coupled {
        pv_kw
            .iter()
            .zip(clipped_kw.iter().chain(std::iter::repeat(&0.0)))
            .map(|(&pv, &c)| {
                let c_pos = if c > 0.0 { c } else { 0.0 };
                let extra = if ac_limit_kw > 0.0 && pv > ac_limit_kw {
                    (pv - ac_limit_kw) / eta_inv
                } else {
                    0.0
                };
                (c_pos + extra) * dt
            })
            .sum()
    } else {
        0.0
    };

    // Zero-battery or zero-power fast path (exact idle evaluation preserving clamped initial SOC)
    if bess_kwh <= EPS || pcs_eff <= EPS || usable_eff <= EPS || n == 0 {
        let idle_soc = if bess_kwh > EPS {
            (bess_kwh * soc_init_f).clamp(e_min, e_max)
        } else {
            0.0
        };
        let mut month_peaks = vec![0.0f64; 12];
        let mut total_pv = 0.0;
        let mut total_load = 0.0;
        let mut total_imp = 0.0;
        let mut total_exp = 0.0;
        let mut total_merch_exp_rev = 0.0;
        let mut total_non_neg_merch = 0.0;
        let mut total_disp_exp_rev = 0.0;
        let mut total_curt = 0.0;
        let mut total_neg_avoid = 0.0;
        let mut total_sc = 0.0;
        let mut total_ben = 0.0;
        let mut bess_ser = if return_series {
            vec![0.0; n]
        } else {
            Vec::new()
        };
        let mut soc_ser = if return_series {
            vec![0.0; n]
        } else {
            Vec::new()
        };
        let mut curt_ser = if return_series {
            vec![0.0; n]
        } else {
            Vec::new()
        };
        let mut exp_ser = if return_series {
            vec![0.0; n]
        } else {
            Vec::new()
        };

        for t in 0..n {
            let c_val = if is_dc_coupled { clipped_kw.get(t).copied().unwrap_or(0.0) } else { 0.0 };
            let ev = eval_step(
                0.0,
                pv_kw[t],
                c_val,
                load_kw[t],
                imp_rates[t],
                exp_rates[t],
                disp_exp_rates[t],
                &params,
            );
            total_pv += ev.pv_kwh;
            total_load += ev.load_kwh;
            total_imp += ev.grid_import_kwh;
            total_exp += ev.actual_export_kwh;
            total_merch_exp_rev += ev.actual_export_kwh * exp_rates[t];
            if exp_rates[t] >= 0.0 {
                total_non_neg_merch += ev.actual_export_kwh * exp_rates[t];
            }
            total_disp_exp_rev += ev.actual_export_kwh * disp_exp_rates[t];
            total_curt += ev.curtailed_kwh;
            total_neg_avoid += ev.neg_avoided_loss;
            total_sc += ev.self_consumed_kwh;
            total_ben += ev.step_benefit;
            let mi = (months[t] as usize).saturating_sub(1);
            if mi < 12 && ev.net_import_kw > month_peaks[mi] {
                month_peaks[mi] = ev.net_import_kw;
            }
            if return_series {
                bess_ser[t] = 0.0;
                soc_ser[t] = if bess_kwh > EPS {
                    (idle_soc / bess_kwh) * 100.0
                } else {
                    0.0
                };
                curt_ser[t] = ev.curtailed_kwh / dt;
                exp_ser[t] = ev.actual_export_kwh;
            }
        }
        return Ok(SpotDpOutcome {
            year1_energy_kwh: total_pv,
            year1_energy_benefit: total_ben,
            cycling_shadow_cost: 0.0,
            self_consumed_kwh: total_sc,
            total_pv_kwh: total_pv,
            total_load_kwh: total_load,
            grid_import_kwh: total_imp,
            actual_export_kwh: total_exp,
            merchant_export_revenue: total_merch_exp_rev,
            non_neg_merchant_export_revenue: total_non_neg_merch,
            post_cfd_export_revenue: total_disp_exp_rev,
            curtailed_kwh: total_curt,
            neg_avoided_loss: total_neg_avoid,
            bat_ch_kwh: 0.0,
            bat_dis_kwh: 0.0,
            grid_to_bat_kwh: 0.0,
            clip_rec_kwh: 0.0,
            baseline_clipped_kwh,
            usable_eff_kwh: usable_eff,
            initial_soc_kwh: idle_soc,
            terminal_soc_kwh: idle_soc,
            month_peaks,
            bess_kw_series: bess_ser,
            soc_pct_series: soc_ser,
            curtailed_kw_series: curt_ser,
            export_kwh_series: exp_ser,
        });
    }

    let m_states = dp_soc_steps.max(3);
    let step_e = usable_eff / ((m_states - 1) as f64);
    let soc_grid: Vec<f64> = (0..m_states)
        .map(|i| e_min + (i as f64) * step_e)
        .collect();

    let init_e = (bess_kwh * soc_init_f).clamp(e_min, e_max);
    let init_idx = ((((init_e - e_min) / step_e) + 0.5).floor() as isize)
        .clamp(0, (m_states - 1) as isize) as usize;

    // Maximum reachable index delta in one step (upper bound for fast inner loop)
    let max_ch_ds = if is_dc_coupled {
        pcs_eff * eta_ch * eta_dcdc * dt
    } else {
        pcs_eff * eta_ch * dt
    };
    let max_dis_ds = if is_dc_coupled {
        (pcs_eff * dt) / (eta_dis * eta_dcdc)
    } else {
        (pcs_eff * dt) / eta_dis
    };
    if step_e > max_ch_ds + EPS && step_e > max_dis_ds + EPS {
        return Err(format!(
            "dp_soc_steps={m_states} yields SOC grid step {step_e:.3} kWh exceeding single-step BESS capability \
             (max charge {max_ch_ds:.3} kWh, max discharge {max_dis_ds:.3} kWh); increase bess_params.dp_soc_steps"
        ));
    }
    let max_up_steps = ((max_ch_ds / step_e).floor() as usize + 1).min(m_states - 1);
    let max_dn_steps = ((max_dis_ds / step_e).floor() as usize + 1).min(m_states - 1);

    let inv_dt = 1.0 / dt;
    let inv_eta_ch_dt = 1.0 / (eta_ch * dt);
    let inv_eta_dc_ch_dt = 1.0 / (eta_ch * eta_dcdc * dt);
    let inv_eta_inv = 1.0 / eta_inv;
    let mut chosen_next: Vec<usize> = vec![init_idx; n];

    if !mode_rolling {
        // Full-horizon Perfect Foresight backward DP with strict terminal SOC equality
        let mut policy: Vec<u16> = vec![0u16; n * m_states];
        let mut v_next = vec![NEG_INF; m_states];
        v_next[init_idx] = 0.0;
        let mut v_curr = vec![NEG_INF; m_states];

        for t in (0..n).rev() {
            let pv_pos = pv_kw[t].max(0.0);
            let clip_pos = if is_dc_coupled { clipped_kw.get(t).copied().unwrap_or(0.0).max(0.0) } else { 0.0 };
            let load_pos = if has_load { load_kw[t].max(0.0) } else { 0.0 };
            let imp_r = imp_rates[t];
            let exp_r = exp_rates[t];
            let disp_r = disp_exp_rates[t];
            let m_bit = 1u16 << ((months[t] as usize).saturating_sub(1).min(11));
            let month_dem_active = (active_demand_months_mask & m_bit) != 0;
            let row_off = t * m_states;

            for i in 0..m_states {
                let s_i = soc_grid[i];
                let j_lo = i.saturating_sub(max_dn_steps);
                let j_hi = (i + max_up_steps).min(m_states - 1);
                let mut best_val = NEG_INF;
                let mut best_j = i;
                for j in j_lo..=j_hi {
                    let vn = v_next[j];
                    if vn <= NEG_INF * 0.5 {
                        continue;
                    }
                    let r_obj = eval_obj_only(
                        soc_grid[j] - s_i,
                        pv_pos,
                        clip_pos,
                        load_pos,
                        imp_r,
                        exp_r,
                        disp_r,
                        month_dem_active,
                        &params,
                        inv_eta_ch_dt,
                        inv_eta_dc_ch_dt,
                        inv_dt,
                        inv_eta_inv,
                    );
                    if r_obj > NEG_INF * 0.5 {
                        let cand = r_obj + vn;
                        if cand > best_val + 1.0e-11 {
                            best_val = cand;
                            best_j = j;
                        }
                    }
                }
                v_curr[i] = best_val;
                policy[row_off + i] = best_j as u16;
            }
            std::mem::swap(&mut v_curr, &mut v_next);
        }

        let mut cur = init_idx;
        for t in 0..n {
            let nxt = policy[t * m_states + cur] as usize;
            chosen_next[t] = nxt;
            cur = nxt;
        }
    } else {
        // Causal Rolling-Horizon DP with exact remaining-steps reachability cone to guarantee strict terminal SOC equality
        let mut rem_up = vec![0usize; n + 1];
        let mut rem_dn = vec![0usize; n + 1];
        for t in (0..n).rev() {
            let pv_raw = pv_kw[t].max(0.0);
            let clip_raw = if is_dc_coupled { clipped_kw.get(t).copied().unwrap_or(0.0).max(0.0) } else { 0.0 };
            let (pv_pos, clip_pos) = if is_dc_coupled && ac_limit_kw > 0.0 && pv_raw > ac_limit_kw {
                (ac_limit_kw, clip_raw + (pv_raw - ac_limit_kw) * inv_eta_inv)
            } else {
                (pv_raw, clip_raw)
            };
            let ld_pos = if has_load { load_kw[t].max(0.0) } else { 0.0 };
            let step_up = if allow_grid_ch {
                if is_dc_coupled && ac_limit_kw > 0.0 {
                    let max_p_dc = (clip_pos + pv_pos * inv_eta_inv + ac_limit_kw * inv_eta_inv).min(pcs_eff);
                    ((max_p_dc * eta_ch * eta_dcdc * dt / step_e).floor() as usize).min(max_up_steps)
                } else {
                    ((max_ch_ds / step_e).floor() as usize).min(max_up_steps)
                }
            } else if !is_dc_coupled {
                let pv_surp = if has_load { (pv_pos - ld_pos).max(0.0) } else { pv_pos * (1.0 - sc_ratio_no_load) };
                let p_avail = pv_surp.min(pcs_eff);
                ((p_avail * eta_ch * dt / step_e).floor() as usize).min(max_up_steps)
            } else {
                let p_avail = (clip_pos + pv_pos * inv_eta_inv).min(pcs_eff);
                ((p_avail * eta_ch * eta_dcdc * dt / step_e).floor() as usize).min(max_up_steps)
            };
            let step_dn = if is_dc_coupled && ac_limit_kw > 0.0 {
                let ac_room = (ac_limit_kw - pv_pos).max(0.0);
                let p_dc_room = (ac_room * inv_eta_inv).min(pcs_eff);
                (((p_dc_room * dt) / (eta_dis * eta_dcdc * step_e)).floor() as usize).min(max_dn_steps)
            } else {
                ((max_dis_ds / step_e).floor() as usize).min(max_dn_steps)
            };
            rem_up[t] = rem_up[t + 1].saturating_add(step_up);
            rem_dn[t] = rem_dn[t + 1].saturating_add(step_dn);
        }

        let h_steps = rolling_horizon_steps.max(1);
        let s_steps = rolling_step_steps.clamp(1, h_steps);
        let mut policy_win: Vec<u16> = vec![0u16; h_steps * m_states];
        let mut v_next = vec![0.0f64; m_states];
        let mut v_curr = vec![NEG_INF; m_states];

        let mut cur = init_idx;
        let mut t0 = 0usize;
        while t0 < n {
            let t1 = (t0 + h_steps).min(n);
            let win_len = t1 - t0;
            let is_final_win = t1 == n;

            let mut sum_pos = 0.0;
            let mut cnt_pos = 0usize;
            for t in t0..t1 {
                let ref_p = if has_load {
                    imp_rates[t].max(disp_exp_rates[t])
                } else {
                    disp_exp_rates[t]
                };
                if ref_p > 0.0 {
                    sum_pos += ref_p;
                    cnt_pos += 1;
                }
            }
            let avg_pos = if cnt_pos > 0 {
                sum_pos / (cnt_pos as f64)
            } else {
                0.0
            };
            let term_eff = if is_dc_coupled {
                eta_dis * eta_dcdc * eta_inv
            } else {
                eta_dis
            };
            let term_rate = (avg_pos * term_eff - deg_cost_per_kwh * term_eff).max(0.0);

            let run_win_dp = |term_vals: &[f64], p_win: &mut [u16], v_n: &mut [f64], v_c: &mut [f64]| -> f64 {
                v_n.copy_from_slice(term_vals);
                for k in (0..win_len).rev() {
                    let t = t0 + k;
                    let cone_lo = init_idx.saturating_sub(rem_up[t + 1]);
                    let cone_hi = init_idx.saturating_add(rem_dn[t + 1]).min(m_states - 1);
                    let pv_pos = pv_kw[t].max(0.0);
                    let clip_pos = if is_dc_coupled { clipped_kw.get(t).copied().unwrap_or(0.0).max(0.0) } else { 0.0 };
                    let load_pos = if has_load { load_kw[t].max(0.0) } else { 0.0 };
                    let imp_r = imp_rates[t];
                    let exp_r = exp_rates[t];
                    let disp_r = disp_exp_rates[t];
                    let m_bit = 1u16 << ((months[t] as usize).saturating_sub(1).min(11));
                    let month_dem_active = (active_demand_months_mask & m_bit) != 0;
                    let row_off = k * m_states;

                    for i in 0..m_states {
                        let s_i = soc_grid[i];
                        let j_lo = i.saturating_sub(max_dn_steps).max(cone_lo);
                        let j_hi = (i + max_up_steps).min(m_states - 1).min(cone_hi);
                        let mut best_val = NEG_INF;
                        let mut best_j = i;
                        if j_lo <= j_hi {
                            for j in j_lo..=j_hi {
                                let vn = v_n[j];
                                if vn <= NEG_INF * 0.5 {
                                    continue;
                                }
                                let r_obj = eval_obj_only(
                                    soc_grid[j] - s_i,
                                    pv_pos,
                                    clip_pos,
                                    load_pos,
                                    imp_r,
                                    exp_r,
                                    disp_r,
                                    month_dem_active,
                                    &params,
                                    inv_eta_ch_dt,
                                    inv_eta_dc_ch_dt,
                                    inv_dt,
                                    inv_eta_inv,
                                );
                                if r_obj > NEG_INF * 0.5 {
                                    let cand = r_obj + vn;
                                    if cand > best_val + 1.0e-11 {
                                        best_val = cand;
                                        best_j = j;
                                    }
                                }
                            }
                        }
                        v_c[i] = best_val;
                        p_win[row_off + i] = best_j as u16;
                    }
                    v_n.swap_with_slice(v_c);
                }
                v_n[cur]
            };

            if is_final_win {
                let mut exact_term = vec![NEG_INF; m_states];
                exact_term[init_idx] = 0.0;
                let v0 = run_win_dp(&exact_term, &mut policy_win, &mut v_next, &mut v_curr);
                if v0 <= NEG_INF * 0.5 {
                    return Err("Rolling-horizon spot DP could not satisfy strict terminal SOC equality".to_string());
                }
            } else {
                let salv_term: Vec<f64> = (0..m_states)
                    .map(|j| (soc_grid[j] - e_min) * term_rate)
                    .collect();
                run_win_dp(&salv_term, &mut policy_win, &mut v_next, &mut v_curr);
            }

            let exec_len = if is_final_win { win_len } else { s_steps.min(win_len) };
            for k in 0..exec_len {
                let nxt = policy_win[k * m_states + cur] as usize;
                chosen_next[t0 + k] = nxt;
                cur = nxt;
            }
            t0 += exec_len;
        }
    }

    // Forward replay for exact accounting & optional 8760h telemetry
    let mut month_peaks = vec![0.0f64; 12];
    let mut total_pv = 0.0;
    let mut total_load = 0.0;
    let mut total_imp = 0.0;
    let mut total_exp = 0.0;
    let mut total_merch_exp_rev = 0.0;
    let mut total_non_neg_merch = 0.0;
    let mut total_disp_exp_rev = 0.0;
    let mut total_curt = 0.0;
    let mut total_neg_avoid = 0.0;
    let mut total_sc = 0.0;
    let mut total_ben = 0.0;
    let mut total_wear = 0.0;
    let mut total_ch = 0.0;
    let mut total_dis = 0.0;
    let mut total_g2b = 0.0;
    let mut total_clip_rec = 0.0;

    let mut bess_ser = if return_series {
        vec![0.0; n]
    } else {
        Vec::new()
    };
    let mut soc_ser = if return_series {
        vec![0.0; n]
    } else {
        Vec::new()
    };
    let mut curt_ser = if return_series {
        vec![0.0; n]
    } else {
        Vec::new()
    };
    let mut exp_ser = if return_series {
        vec![0.0; n]
    } else {
        Vec::new()
    };

    let mut cur = init_idx;
    for t in 0..n {
        let nxt = chosen_next[t];
        let c_val = if is_dc_coupled { clipped_kw.get(t).copied().unwrap_or(0.0) } else { 0.0 };
        let ev = eval_step(
            soc_grid[nxt] - soc_grid[cur],
            pv_kw[t],
            c_val,
            load_kw[t],
            imp_rates[t],
            exp_rates[t],
            disp_exp_rates[t],
            &params,
        );
        total_pv += ev.pv_kwh;
        total_load += ev.load_kwh;
        total_imp += ev.grid_import_kwh;
        total_exp += ev.actual_export_kwh;
        total_merch_exp_rev += ev.actual_export_kwh * exp_rates[t];
        if exp_rates[t] >= 0.0 {
            total_non_neg_merch += ev.actual_export_kwh * exp_rates[t];
        }
        total_disp_exp_rev += ev.actual_export_kwh * disp_exp_rates[t];
        total_curt += ev.curtailed_kwh;
        total_neg_avoid += ev.neg_avoided_loss;
        total_sc += ev.self_consumed_kwh;
        total_ben += ev.step_benefit;
        total_wear += ev.wear_cost;
        total_ch += ev.bat_ch_kwh;
        total_dis += ev.bat_dis_kwh;
        total_g2b += ev.grid_to_bat_kwh;
        total_clip_rec += ev.clip_rec_kwh;
        let mi = (months[t] as usize).saturating_sub(1);
        if mi < 12 && ev.net_import_kw > month_peaks[mi] {
            month_peaks[mi] = ev.net_import_kw;
        }
        cur = nxt;
        if return_series {
            bess_ser[t] = ev.signed_bess_kw;
            soc_ser[t] = (soc_grid[cur] / bess_kwh) * 100.0;
            curt_ser[t] = ev.curtailed_kwh / dt;
            exp_ser[t] = ev.actual_export_kwh;
        }
    }

    let y1_energy = total_pv + total_clip_rec;

    Ok(SpotDpOutcome {
        year1_energy_kwh: y1_energy,
        year1_energy_benefit: total_ben,
        cycling_shadow_cost: total_wear,
        self_consumed_kwh: total_sc,
        total_pv_kwh: total_pv,
        total_load_kwh: total_load,
        grid_import_kwh: total_imp,
        actual_export_kwh: total_exp,
        merchant_export_revenue: total_merch_exp_rev,
        non_neg_merchant_export_revenue: total_non_neg_merch,
        post_cfd_export_revenue: total_disp_exp_rev,
        curtailed_kwh: total_curt,
        neg_avoided_loss: total_neg_avoid,
        bat_ch_kwh: total_ch,
        bat_dis_kwh: total_dis,
        grid_to_bat_kwh: total_g2b,
        clip_rec_kwh: total_clip_rec,
        baseline_clipped_kwh,
        usable_eff_kwh: usable_eff,
        initial_soc_kwh: soc_grid[init_idx],
        terminal_soc_kwh: soc_grid[cur],
        month_peaks,
        bess_kw_series: bess_ser,
        soc_pct_series: soc_ser,
        curtailed_kw_series: curt_ser,
        export_kwh_series: exp_ser,
    })
}

fn outcome_to_pydict(py: Python<'_>, o: SpotDpOutcome, return_series: bool) -> PyResult<Py<PyDict>> {
    let d = PyDict::new(py);
    d.set_item("year1_energy_kwh", o.year1_energy_kwh)?;
    d.set_item("year1_energy_benefit", o.year1_energy_benefit)?;
    d.set_item("cycling_shadow_cost", o.cycling_shadow_cost)?;
    d.set_item("self_consumed_kwh", o.self_consumed_kwh)?;
    d.set_item("total_pv_kwh", o.total_pv_kwh)?;
    d.set_item("total_load_kwh", o.total_load_kwh)?;
    d.set_item("grid_import_kwh", o.grid_import_kwh)?;
    d.set_item("actual_export_kwh", o.actual_export_kwh)?;
    d.set_item("merchant_export_revenue", o.merchant_export_revenue)?;
    d.set_item("non_neg_merchant_export_revenue", o.non_neg_merchant_export_revenue)?;
    d.set_item("post_cfd_export_revenue", o.post_cfd_export_revenue)?;
    d.set_item("ppa_cfd_settlement_delta", o.post_cfd_export_revenue - o.merchant_export_revenue)?;
    d.set_item("negative_price_curtailed_kwh", o.curtailed_kwh)?;
    d.set_item("negative_price_avoided_loss", o.neg_avoided_loss)?;
    d.set_item("battery_charge_kwh", o.bat_ch_kwh)?;
    d.set_item("battery_discharge_kwh", o.bat_dis_kwh)?;
    d.set_item("grid_to_bat_kwh", o.grid_to_bat_kwh)?;
    d.set_item("clipping_recovered_kwh", o.clip_rec_kwh)?;
    d.set_item("baseline_clipped_kwh", o.baseline_clipped_kwh)?;
    d.set_item("usable_eff_kwh", o.usable_eff_kwh)?;
    d.set_item("initial_soc_kwh", o.initial_soc_kwh)?;
    d.set_item("terminal_soc_kwh", o.terminal_soc_kwh)?;
    d.set_item("month_peaks", o.month_peaks)?;
    if return_series {
        d.set_item("bess_power_kw", o.bess_kw_series)?;
        d.set_item("soc_pct", o.soc_pct_series)?;
        d.set_item("curtailed_kw", o.curtailed_kw_series)?;
        d.set_item("export_kwh", o.export_kwh_series)?;
    }
    Ok(d.unbind())
}

fn validate_spot_inputs(
    dt: f64,
    months: &[u8],
    pv_kw: &[f64],
    clipped_kw: &[f64],
    load_kw: &[f64],
    imp_rates: &[f64],
    exp_rates: &[f64],
    disp_exp_rates: &[f64],
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    rte: f64,
    eta_dcdc: f64,
    eta_inv: f64,
    ac_limit_kw: f64,
    deg_cost_per_kwh: f64,
    dp_soc_steps: usize,
) -> PyResult<()> {
    let n = pv_kw.len();
    if months.len() != n
        || load_kw.len() != n
        || imp_rates.len() != n
        || exp_rates.len() != n
        || disp_exp_rates.len() != n
        || (!clipped_kw.is_empty() && clipped_kw.len() != n)
    {
        return Err(PyValueError::new_err("Spot DP input arrays must have identical length"));
    }
    if !dt.is_finite() || dt <= 0.0 {
        return Err(PyValueError::new_err("dt must be positive finite"));
    }
    if !rte.is_finite() || rte <= 0.0 || rte > 1.0 {
        return Err(PyValueError::new_err("rte must be in (0, 1]"));
    }
    if !eta_dcdc.is_finite() || eta_dcdc <= 0.0 || eta_dcdc > 1.0 {
        return Err(PyValueError::new_err("eta_dcdc must be in (0, 1]"));
    }
    if !eta_inv.is_finite() || eta_inv <= 0.0 || eta_inv > 1.0 {
        return Err(PyValueError::new_err("eta_inv must be in (0, 1]"));
    }
    if !ac_limit_kw.is_finite() || ac_limit_kw < 0.0 {
        return Err(PyValueError::new_err("ac_limit_kw must be finite and >= 0"));
    }
    if !soc_min_f.is_finite()
        || !soc_max_f.is_finite()
        || !soc_init_f.is_finite()
        || soc_min_f < 0.0
        || soc_max_f > 1.0
        || soc_min_f > soc_max_f
    {
        return Err(PyValueError::new_err("Invalid SOC bounds"));
    }
    if !deg_cost_per_kwh.is_finite() || deg_cost_per_kwh < 0.0 {
        return Err(PyValueError::new_err("deg_cost_per_kwh must be finite and >= 0"));
    }
    if !(3..=401).contains(&dp_soc_steps) {
        return Err(PyValueError::new_err("dp_soc_steps must be in 3..=401"));
    }
    if months.iter().any(|&m| !(1..=12).contains(&m)) {
        return Err(PyValueError::new_err("months values must be in 1..=12"));
    }
    if pv_kw.iter().any(|v| !v.is_finite())
        || load_kw.iter().any(|v| !v.is_finite())
        || imp_rates.iter().any(|v| !v.is_finite())
        || exp_rates.iter().any(|v| !v.is_finite())
        || disp_exp_rates.iter().any(|v| !v.is_finite())
        || clipped_kw.iter().any(|v| !v.is_finite())
    {
        return Err(PyValueError::new_err("Spot DP time-series inputs must be finite"));
    }
    Ok(())
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_spot_dp_rs(
    py: Python<'_>,
    dt: f64,
    months_obj: &Bound<'_, PyAny>,
    pv_kw_obj: &Bound<'_, PyAny>,
    clipped_kw_obj: &Bound<'_, PyAny>,
    load_kw_obj: &Bound<'_, PyAny>,
    imp_rates_obj: &Bound<'_, PyAny>,
    exp_rates_obj: &Bound<'_, PyAny>,
    disp_exp_rates_obj: &Bound<'_, PyAny>,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    rte: f64,
    is_dc_coupled: bool,
    eta_dcdc: f64,
    eta_inv: f64,
    ac_limit_kw: f64,
    allow_grid_ch: bool,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    peak_limit_kw: f64,
    demand_penalty_per_kw: f64,
    active_demand_months_mask: u16,
    reserve_power_kw: f64,
    reserve_soc_frac: f64,
    mode_rolling: bool,
    dp_soc_steps: usize,
    rolling_horizon_steps: usize,
    rolling_step_steps: usize,
    return_series: bool,
) -> PyResult<Py<PyDict>> {
    let months = extract_u8_vec(months_obj)?;
    let pv_kw = extract_f64_vec(pv_kw_obj)?;
    let clipped_kw = extract_f64_vec(clipped_kw_obj)?;
    let load_kw = extract_f64_vec(load_kw_obj)?;
    let imp_rates = extract_f64_vec(imp_rates_obj)?;
    let exp_rates = extract_f64_vec(exp_rates_obj)?;
    let disp_exp_rates = extract_f64_vec(disp_exp_rates_obj)?;

    if !bess_kwh.is_finite() || bess_kwh < 0.0 || !pcs_kw.is_finite() || pcs_kw < 0.0 {
        return Err(PyValueError::new_err("bess_kwh and pcs_kw must be finite and >= 0"));
    }
    if !reserve_power_kw.is_finite()
        || reserve_power_kw < 0.0
        || !reserve_soc_frac.is_finite()
        || !(0.0..=1.0).contains(&reserve_soc_frac)
    {
        return Err(PyValueError::new_err("Invalid ancillary reserve bounds"));
    }
    validate_spot_inputs(
        dt,
        &months,
        &pv_kw,
        &clipped_kw,
        &load_kw,
        &imp_rates,
        &exp_rates,
        &disp_exp_rates,
        soc_min_f,
        soc_max_f,
        soc_init_f,
        rte,
        eta_dcdc,
        eta_inv,
        ac_limit_kw,
        deg_cost_per_kwh,
        dp_soc_steps,
    )?;

    let out = py.allow_threads(|| {
        run_spot_dp_core(
            dt,
            &months,
            &pv_kw,
            &clipped_kw,
            &load_kw,
            &imp_rates,
            &exp_rates,
            &disp_exp_rates,
            bess_kwh,
            pcs_kw,
            soc_min_f,
            soc_max_f,
            soc_init_f,
            rte,
            is_dc_coupled,
            eta_dcdc,
            eta_inv,
            ac_limit_kw,
            allow_grid_ch,
            has_load,
            sc_ratio_no_load,
            curtail_neg,
            deg_cost_per_kwh,
            peak_limit_kw,
            demand_penalty_per_kw,
            active_demand_months_mask,
            reserve_power_kw,
            reserve_soc_frac,
            mode_rolling,
            dp_soc_steps,
            rolling_horizon_steps,
            rolling_step_steps,
            return_series,
        )
    })
    .map_err(PyValueError::new_err)?;
    outcome_to_pydict(py, out, return_series)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn sweep_spot_bess_batch_rs(
    py: Python<'_>,
    dt: f64,
    months_obj: &Bound<'_, PyAny>,
    pv_kw_obj: &Bound<'_, PyAny>,
    clipped_kw_obj: &Bound<'_, PyAny>,
    load_kw_obj: &Bound<'_, PyAny>,
    imp_rates_obj: &Bound<'_, PyAny>,
    exp_rates_obj: &Bound<'_, PyAny>,
    disp_exp_rates_obj: &Bound<'_, PyAny>,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    rte: f64,
    is_dc_coupled: bool,
    eta_dcdc: f64,
    eta_inv: f64,
    ac_limit_kw: f64,
    has_load: bool,
    sc_ratio_no_load: f64,
    curtail_neg: bool,
    deg_cost_per_kwh: f64,
    peak_limit_kw: f64,
    demand_penalty_per_kw: f64,
    active_demand_months_mask: u16,
    dp_soc_steps: usize,
    rolling_horizon_steps: usize,
    rolling_step_steps: usize,
    // Each job: (bess_kwh, pcs_kw, mode_rolling, allow_grid_ch, reserve_power_kw, reserve_soc_frac)
    jobs: Vec<(f64, f64, bool, bool, f64, f64)>,
) -> PyResult<Vec<Py<PyDict>>> {
    let months = extract_u8_vec(months_obj)?;
    let pv_kw = extract_f64_vec(pv_kw_obj)?;
    let clipped_kw = extract_f64_vec(clipped_kw_obj)?;
    let load_kw = extract_f64_vec(load_kw_obj)?;
    let imp_rates = extract_f64_vec(imp_rates_obj)?;
    let exp_rates = extract_f64_vec(exp_rates_obj)?;
    let disp_exp_rates = extract_f64_vec(disp_exp_rates_obj)?;

    validate_spot_inputs(
        dt,
        &months,
        &pv_kw,
        &clipped_kw,
        &load_kw,
        &imp_rates,
        &exp_rates,
        &disp_exp_rates,
        soc_min_f,
        soc_max_f,
        soc_init_f,
        rte,
        eta_dcdc,
        eta_inv,
        ac_limit_kw,
        deg_cost_per_kwh,
        dp_soc_steps,
    )?;
    for &(b, p, _, _, rp, rs) in &jobs {
        if !b.is_finite() || b < 0.0 || !p.is_finite() || p < 0.0 {
            return Err(PyValueError::new_err("Job bess_kwh and pcs_kw must be finite and >= 0"));
        }
        if !rp.is_finite() || rp < 0.0 || !rs.is_finite() || !(0.0..=1.0).contains(&rs) {
            return Err(PyValueError::new_err("Job ancillary reserve bounds invalid"));
        }
    }

    let results: Result<Vec<SpotDpOutcome>, String> = py.allow_threads(|| {
        jobs.par_iter()
            .map(|&(b_kwh, p_kw, mode_rolling, allow_grid_ch, res_kw, res_soc)| {
                run_spot_dp_core(
                    dt,
                    &months,
                    &pv_kw,
                    &clipped_kw,
                    &load_kw,
                    &imp_rates,
                    &exp_rates,
                    &disp_exp_rates,
                    b_kwh,
                    p_kw,
                    soc_min_f,
                    soc_max_f,
                    soc_init_f,
                    rte,
                    is_dc_coupled,
                    eta_dcdc,
                    eta_inv,
                    ac_limit_kw,
                    allow_grid_ch,
                    has_load,
                    sc_ratio_no_load,
                    curtail_neg,
                    deg_cost_per_kwh,
                    peak_limit_kw,
                    demand_penalty_per_kw,
                    active_demand_months_mask,
                    res_kw,
                    res_soc,
                    mode_rolling,
                    dp_soc_steps,
                    rolling_horizon_steps,
                    rolling_step_steps,
                    false,
                )
            })
            .collect()
    });
    let results = results.map_err(PyValueError::new_err)?;

    let mut out = Vec::with_capacity(results.len());
    for o in results {
        out.push(outcome_to_pydict(py, o, false)?);
    }
    Ok(out)
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    #[test]
    fn dc_missing_clip_is_zero_for_idle_full_and_rolling_dispatch() {
        for (capacity, rolling) in [(0.0, false), (4.0, false), (4.0, true)] {
            let run = |clipped: &[f64]| run_spot_dp_core(
                1.0, &[1; 4], &[0.0, 2.0, 1.0, 0.0], clipped, &[1.0; 4],
                &[0.1, 0.2, 0.4, 0.5], &[0.05; 4], &[0.05; 4],
                capacity, 2.0, 0.0, 1.0, 0.5, 0.9, true, 0.95, 0.96, 3.0,
                true, true, 0.0, false, 0.0, 5.0, 0.0, 0, 0.0, 0.0,
                rolling, 9, 3, 1, true,
            ).unwrap();
            let absent = run(&[]);
            let zeros = run(&[0.0; 4]);
            assert_eq!(absent.baseline_clipped_kwh, 0.0);
            assert_eq!(absent.year1_energy_benefit, zeros.year1_energy_benefit);
            assert_eq!(absent.bess_kw_series, zeros.bess_kw_series);
            assert_eq!(absent.soc_pct_series, zeros.soc_pct_series);
        }
    }
}
