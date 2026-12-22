//! Deterministic AC-coupled BESS dispatch kernels (single-candidate & rayon-parallel batch sweep).
//!
//! Designed for `< 1e-9` numerical parity with `pvsyst_auto.workflows._bess_kernels`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;

/// Extract `Vec<f64>` from raw native-endian `bytes` (e.g. `array('d').tobytes()`) or a Python sequence.
fn extract_f64_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        let raw = b.as_bytes();
        if raw.len() % 8 != 0 {
            return Err(PyValueError::new_err("f64 byte buffer length must be a multiple of 8"));
        }
        return Ok(raw
            .chunks_exact(8)
            .map(|c| f64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
            .collect());
    }
    obj.extract::<Vec<f64>>()
}

/// Extract `Vec<u8>` from raw `bytes` (e.g. `array('B').tobytes()`) or a checked Python integer sequence.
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
        out.push(u8::try_from(v).map_err(|_| PyValueError::new_err(format!("Integer {v} out of u8 range 0..=255")))?);
    }
    Ok(out)
}

/// Extract `Vec<u32>` from raw native-endian `bytes` (e.g. `array('I').tobytes()`) or a checked Python integer sequence.
fn extract_u32_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u32>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        let raw = b.as_bytes();
        if raw.len() % 4 != 0 {
            return Err(PyValueError::new_err("u32 byte buffer length must be a multiple of 4"));
        }
        return Ok(raw
            .chunks_exact(4)
            .map(|c| u32::from_ne_bytes([c[0], c[1], c[2], c[3]]))
            .collect());
    }
    let ints: Vec<i64> = obj.extract()?;
    let mut out = Vec::with_capacity(ints.len());
    for v in ints {
        out.push(u32::try_from(v).map_err(|_| PyValueError::new_err(format!("Integer {v} out of u32 range")))?);
    }
    Ok(out)
}

fn validate_bess_common(
    dt: f64,
    rte: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    months: &[u8],
    hours: &[u8],
) -> PyResult<()> {
    if !dt.is_finite() || dt <= 0.0 {
        return Err(PyValueError::new_err("dt must be a positive finite number"));
    }
    if !rte.is_finite() || rte <= 0.0 || rte > 1.0 {
        return Err(PyValueError::new_err("rte must be finite in (0, 1]"));
    }
    if !soc_min_f.is_finite()
        || !soc_max_f.is_finite()
        || !soc_init_f.is_finite()
        || !reserve_f.is_finite()
        || soc_min_f < 0.0
        || soc_max_f > 1.0
        || soc_min_f > soc_max_f
        || reserve_f < soc_min_f
        || reserve_f > soc_max_f
    {
        return Err(PyValueError::new_err("Invalid SOC/reserve bounds"));
    }
    if let Some(&bad_m) = months.iter().find(|&&m| !(1..=12).contains(&m)) {
        return Err(PyValueError::new_err(format!("Month value {bad_m} out of range 1..=12")));
    }
    if let Some(&bad_h) = hours.iter().find(|&&h| h >= 24) {
        return Err(PyValueError::new_err(format!("Hour value {bad_h} out of range 0..=23")));
    }
    Ok(())
}

#[inline]
fn validate_hardware_pair(bess_kwh: f64, pcs_kw: f64) -> PyResult<()> {
    if !bess_kwh.is_finite() || bess_kwh < 0.0 {
        return Err(PyValueError::new_err("bess_kwh must be finite and >= 0"));
    }
    if !pcs_kw.is_finite() || pcs_kw < 0.0 {
        return Err(PyValueError::new_err("pcs_kw must be finite and >= 0"));
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn run_tou_peak_shaving_core(
    dt: f64,
    day_keys: &[u32],
    weekends: &[u8],
    months: &[u8],
    hours: &[u8],
    pv_kw: &[f64],
    load_kw: &[f64],
    imp_rates: &[f64],
    exp_rates: &[f64],
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    base_month_peaks: &[f64],
    max_load: f64,
) -> (f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, Vec<f64>) {
    let n = pv_kw.len();
    let eta_ch = rte.sqrt();
    let eta_dis = rte.sqrt();
    let e_min = bess_kwh * soc_min_f;
    let e_max = bess_kwh * soc_max_f;
    let e_reserve = bess_kwh * reserve_f;
    let usable_kwh = (e_max - e_min).max(0.0);
    let mut soc_kwh = if bess_kwh > 0.0 {
        (bess_kwh * soc_init_f).max(e_min).min(e_max)
    } else {
        0.0
    };
    let has_daily_cap = max_daily_cycles.is_some() && usable_kwh > 0.0;
    let daily_cap_kwh = match max_daily_cycles {
        Some(c) if usable_kwh > 0.0 => c * usable_kwh,
        _ => f64::INFINITY,
    };

    let peak_limit = peak_limit_cfg.unwrap_or_else(|| (max_load - 0.85 * pcs_kw).max(0.0));
    let mut act_month_peaks = [0.0_f64; 13];

    let mut eff_ceil_by_month = [f64::INFINITY; 13];
    let mut has_ceil_by_month = [false; 13];
    if has_dc {
        for m_idx in 1..13 {
            let base_ceil = base_month_peaks[m_idx] * margin;
            let c_val = if peak_limit_cfg.is_some() {
                peak_limit.min(base_ceil)
            } else {
                base_ceil
            };
            eff_ceil_by_month[m_idx] = c_val;
            has_ceil_by_month[m_idx] = c_val.is_finite();
        }
    } else if peak_limit_cfg.is_some() {
        let fin_pl = peak_limit.is_finite();
        for m_idx in 1..13 {
            eff_ceil_by_month[m_idx] = peak_limit;
            has_ceil_by_month[m_idx] = fin_pl;
        }
    }

    let eff_pcs = if bess_kwh > 0.0 { pcs_kw } else { 0.0 };
    let active_bess = eff_pcs > 0.0 && usable_kwh > 0.0;
    let inv_eta_ch_dt = 1.0 / (eta_ch * dt);
    let eta_dis_inv_dt = eta_dis / dt;
    let dt_div_eta_dis = dt / eta_dis;
    let eta_ch_dt = eta_ch * dt;

    let mut cur_day: Option<u32> = None;
    let mut day_dis_kwh = 0.0_f64;
    let mut max_day_dis_kwh = 0.0_f64;

    let mut pv_export_kwh = 0.0_f64;
    let mut grid_import_kwh = 0.0_f64;
    let mut self_cons_kwh = 0.0_f64;
    let mut bat_ch_ac_kwh = 0.0_f64;
    let mut bat_dis_ac_kwh = 0.0_f64;
    let mut bat_dis_dc_kwh = 0.0_f64;
    let mut pv_to_bat_kwh = 0.0_f64;
    let mut grid_to_bat_kwh = 0.0_f64;
    let mut grid_charge_cost = 0.0_f64;
    let mut export_rev = 0.0_f64;
    let mut baseline_bill = 0.0_f64;
    let mut actual_bill = 0.0_f64;

    for i in 0..n {
        let dkey = day_keys[i];
        if cur_day != Some(dkey) {
            cur_day = Some(dkey);
            day_dis_kwh = 0.0;
        }
        let m = months[i] as usize;
        let h = hours[i] as usize;
        let is_wknd = weekends[i] != 0;
        let p_kw = pv_kw[i];
        let l_kw = load_kw[i];
        let imp_r = imp_rates[i];
        let exp_r = exp_rates[i];

        let (direct_pv, excess_pv, net_load) = if has_load {
            let dp = if p_kw < l_kw { p_kw } else { l_kw };
            let ex = (p_kw - dp).max(0.0);
            let nl = (l_kw - dp).max(0.0);
            (dp, ex, nl)
        } else {
            (0.0, p_kw.max(0.0), 0.0)
        };

        let mut ch_ac_kw = 0.0_f64;
        let mut dis_ac_kw = 0.0_f64;

        if active_bess {
            let wflag = win_flags[m * 48 + if is_wknd { 24 } else { 0 } + h];
            if has_load && net_load > peak_limit {
                let need_shave = net_load - peak_limit;
                let max_dis = ((soc_kwh - e_min) * eta_dis_inv_dt).max(0.0);
                let mut d_val = need_shave.min(eff_pcs).min(max_dis);
                if has_daily_cap {
                    let md = ((daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt).max(0.0);
                    if md < d_val {
                        d_val = md;
                    }
                }
                dis_ac_kw = d_val;
            } else if has_load && (wflag & 2) != 0 && net_load > 0.0 {
                let max_dis = ((soc_kwh - e_reserve) * eta_dis_inv_dt).max(0.0);
                let mut d_val = net_load.min(eff_pcs).min(max_dis);
                if has_daily_cap {
                    let md = ((daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt).max(0.0);
                    if md < d_val {
                        d_val = md;
                    }
                }
                dis_ac_kw = d_val;
            } else if (wflag & 1) != 0 {
                if allow_grid_ch && has_load {
                    let grid_cap = if has_ceil_by_month[m] {
                        (eff_ceil_by_month[m] - net_load).max(0.0)
                    } else {
                        eff_pcs
                    };
                    let desired_ch = (excess_pv + grid_cap).min(eff_pcs);
                    let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                    ch_ac_kw = desired_ch.min(max_ch);
                } else if excess_pv > 0.0 {
                    let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                    ch_ac_kw = excess_pv.min(eff_pcs).min(max_ch);
                }
            } else if excess_pv > 0.0 {
                let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                ch_ac_kw = excess_pv.min(eff_pcs).min(max_ch);
            }

            soc_kwh = (soc_kwh + ch_ac_kw * eta_ch_dt - dis_ac_kw * dt_div_eta_dis)
                .max(e_min)
                .min(e_max);
            if dis_ac_kw > 0.0 {
                let dis_bat_kwh = dis_ac_kw * dt_div_eta_dis;
                day_dis_kwh += dis_bat_kwh;
                bat_dis_dc_kwh += dis_bat_kwh;
                if day_dis_kwh > max_day_dis_kwh {
                    max_day_dis_kwh = day_dis_kwh;
                }
            }
        }

        let pv_to_bat = excess_pv.min(ch_ac_kw);
        let grid_to_bat = (ch_ac_kw - pv_to_bat).max(0.0);
        let export_kw = (excess_pv - pv_to_bat).max(0.0);
        let import_kw = (net_load - dis_ac_kw).max(0.0) + grid_to_bat;
        if import_kw > act_month_peaks[m] {
            act_month_peaks[m] = import_kw;
        }

        let mut e_exp = export_kw * dt;
        let e_imp = import_kw * dt;
        let (e_sc, b_bill, a_bill, e_rev) = if has_load {
            (
                (direct_pv + pv_to_bat) * dt,
                l_kw * dt * imp_r,
                e_imp * imp_r,
                e_exp * exp_r,
            )
        } else {
            let sc = e_exp * sc_ratio_no_load;
            e_exp -= sc;
            (sc, sc * imp_r, e_imp * imp_r, e_exp * exp_r)
        };

        pv_export_kwh += e_exp;
        grid_import_kwh += e_imp;
        self_cons_kwh += e_sc;
        bat_ch_ac_kwh += ch_ac_kw * dt;
        bat_dis_ac_kwh += dis_ac_kw * dt;
        pv_to_bat_kwh += pv_to_bat * dt;
        let g2b_kwh = grid_to_bat * dt;
        grid_to_bat_kwh += g2b_kwh;
        grid_charge_cost += g2b_kwh * imp_r;
        baseline_bill += b_bill;
        actual_bill += a_bill;
        export_rev += e_rev;
    }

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
        act_month_peaks.to_vec(),
    )
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn run_candidate_fast_core(
    dt: f64,
    day_keys: &[u32],
    months: &[u8],
    hours: &[u8],
    pv_kw: &[f64],
    load_kw: &[f64],
    imp_rates: &[f64],
    exp_rates: &[f64],
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    strat_code: u8,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    rte: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    has_dc: bool,
    sc_ratio_no_load: f64,
    ch_mask: &[u8],
    dis_mask: &[u8],
    no_charge_hours: bool,
    base_month_peaks: &[f64],
    max_load: f64,
) -> (f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, Vec<f64>) {
    let n = pv_kw.len();
    let eta_ch = rte.sqrt();
    let eta_dis = rte.sqrt();
    let e_min = bess_kwh * soc_min_f;
    let e_max = bess_kwh * soc_max_f;
    let usable_kwh = (e_max - e_min).max(0.0);
    let mut soc_kwh = if bess_kwh > 0.0 {
        (bess_kwh * soc_init_f).max(e_min).min(e_max)
    } else {
        0.0
    };
    let has_daily_cap = max_daily_cycles.is_some() && usable_kwh > 0.0;
    let daily_cap_kwh = match max_daily_cycles {
        Some(c) if usable_kwh > 0.0 => usable_kwh * c,
        _ => f64::INFINITY,
    };

    let peak_limit = peak_limit_cfg.unwrap_or_else(|| (max_load - 0.85 * pcs_kw).max(0.0));
    let mut act_month_peaks = [0.0_f64; 13];
    let mut dc_ceil = [0.0_f64; 13];
    for m_idx in 0..13 {
        dc_ceil[m_idx] = base_month_peaks[m_idx] * 0.98;
    }
    let pl_85 = peak_limit * 0.85;

    let mut cur_day: Option<u32> = None;
    let mut day_dis_kwh = 0.0_f64;
    let mut pv_export_kwh = 0.0_f64;
    let mut grid_import_kwh = 0.0_f64;
    let mut self_cons_kwh = 0.0_f64;
    let mut bat_ch_ac_kwh = 0.0_f64;
    let mut bat_dis_ac_kwh = 0.0_f64;
    let mut bat_dis_dc_kwh = 0.0_f64;
    let mut grid_to_bat_kwh = 0.0_f64;
    let mut grid_charge_cost = 0.0_f64;
    let mut export_rev = 0.0_f64;
    let mut baseline_bill = 0.0_f64;
    let mut actual_bill = 0.0_f64;

    let eff_pcs = if bess_kwh > 0.0 { pcs_kw } else { 0.0 };
    let active_bess = eff_pcs > 0.0 && usable_kwh > 0.0;
    let inv_eta_ch_dt = 1.0 / (eta_ch * dt);
    let eta_dis_inv_dt = eta_dis / dt;
    let dt_div_eta_dis = dt / eta_dis;
    let eta_ch_dt = eta_ch * dt;

    for i in 0..n {
        let dkey = day_keys[i];
        if cur_day != Some(dkey) {
            cur_day = Some(dkey);
            day_dis_kwh = 0.0;
        }
        let m = months[i] as usize;
        let h = hours[i] as usize;
        let p_kw = pv_kw[i];
        let l_kw = load_kw[i];
        let imp_r = imp_rates[i];
        let exp_r = exp_rates[i];

        let (direct_pv, excess_pv, net_load) = if has_load {
            let dp = if p_kw < l_kw { p_kw } else { l_kw };
            let ex = (p_kw - dp).max(0.0);
            let nl = (l_kw - dp).max(0.0);
            (dp, ex, nl)
        } else {
            (0.0, p_kw.max(0.0), 0.0)
        };

        let mut ch_ac_kw = 0.0_f64;
        let mut dis_ac_kw = 0.0_f64;

        if active_bess {
            if strat_code == 0 {
                if excess_pv > 0.0 {
                    let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                    ch_ac_kw = excess_pv.min(eff_pcs).min(max_ch);
                } else if net_load > 0.0 {
                    let max_dis = ((soc_kwh - e_min) * eta_dis_inv_dt).max(0.0);
                    let mut d_val = net_load.min(eff_pcs).min(max_dis);
                    if has_daily_cap {
                        let md = ((daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt).max(0.0);
                        if md < d_val {
                            d_val = md;
                        }
                    }
                    dis_ac_kw = d_val;
                }
            } else if strat_code == 1 {
                if net_load > peak_limit {
                    let max_dis = ((soc_kwh - e_min) * eta_dis_inv_dt).max(0.0);
                    let mut d_val = (net_load - peak_limit).min(eff_pcs).min(max_dis);
                    if has_daily_cap {
                        let md = ((daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt).max(0.0);
                        if md < d_val {
                            d_val = md;
                        }
                    }
                    dis_ac_kw = d_val;
                } else if excess_pv > 0.0 {
                    let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                    ch_ac_kw = excess_pv.min(eff_pcs).min(max_ch);
                } else if allow_grid_ch
                    && has_load
                    && net_load < pl_85
                    && (ch_mask[h] != 0 || no_charge_hours)
                {
                    let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                    let headroom = (peak_limit - net_load).max(0.0);
                    ch_ac_kw = headroom.min(eff_pcs).min(max_ch);
                }
            } else {
                if dis_mask[h] != 0 && net_load > 0.0 {
                    let max_dis = ((soc_kwh - e_min) * eta_dis_inv_dt).max(0.0);
                    let mut d_val = net_load.min(eff_pcs).min(max_dis);
                    if has_daily_cap {
                        let md = ((daily_cap_kwh - day_dis_kwh) * eta_dis_inv_dt).max(0.0);
                        if md < d_val {
                            d_val = md;
                        }
                    }
                    dis_ac_kw = d_val;
                } else if ch_mask[h] != 0 {
                    if allow_grid_ch && has_load {
                        let grid_cap = if has_dc {
                            (dc_ceil[m] - net_load).max(0.0)
                        } else {
                            eff_pcs
                        };
                        let desired = (excess_pv + grid_cap).min(eff_pcs);
                        let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                        ch_ac_kw = desired.min(max_ch);
                    } else if excess_pv > 0.0 {
                        let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                        ch_ac_kw = excess_pv.min(eff_pcs).min(max_ch);
                    }
                } else if excess_pv > 0.0 {
                    let max_ch = ((e_max - soc_kwh) * inv_eta_ch_dt).max(0.0);
                    ch_ac_kw = excess_pv.min(eff_pcs).min(max_ch);
                }
            }

            soc_kwh = (soc_kwh + ch_ac_kw * eta_ch_dt - dis_ac_kw * dt_div_eta_dis)
                .max(e_min)
                .min(e_max);
        }

        if dis_ac_kw > 0.0 {
            let dis_bat_kwh = dis_ac_kw * dt_div_eta_dis;
            day_dis_kwh += dis_bat_kwh;
            bat_dis_dc_kwh += dis_bat_kwh;
        }

        let pv_to_bat = excess_pv.min(ch_ac_kw);
        let grid_to_bat = (ch_ac_kw - pv_to_bat).max(0.0);
        let export_kw = (excess_pv - pv_to_bat).max(0.0);
        let import_kw = (net_load - dis_ac_kw).max(0.0) + grid_to_bat;
        if import_kw > act_month_peaks[m] {
            act_month_peaks[m] = import_kw;
        }

        let mut e_exp = export_kw * dt;
        let e_imp = import_kw * dt;
        let (e_sc, b_bill, a_bill, e_rev) = if has_load {
            (
                (direct_pv + pv_to_bat) * dt,
                l_kw * dt * imp_r,
                e_imp * imp_r,
                e_exp * exp_r,
            )
        } else {
            let sc = e_exp * sc_ratio_no_load;
            e_exp -= sc;
            (sc, sc * imp_r, e_imp * imp_r, e_exp * exp_r)
        };

        pv_export_kwh += e_exp;
        grid_import_kwh += e_imp;
        self_cons_kwh += e_sc;
        bat_ch_ac_kwh += ch_ac_kw * dt;
        bat_dis_ac_kwh += dis_ac_kw * dt;
        let g2b_kwh = grid_to_bat * dt;
        grid_to_bat_kwh += g2b_kwh;
        grid_charge_cost += g2b_kwh * imp_r;
        baseline_bill += b_bill;
        actual_bill += a_bill;
        export_rev += e_rev;
    }

    (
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
        act_month_peaks.to_vec(),
    )
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_tou_peak_shaving_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    weekends: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    imp_rates: &Bound<'_, PyAny>,
    exp_rates: &Bound<'_, PyAny>,
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    base_month_peaks: Vec<f64>,
    max_load: f64,
) -> PyResult<(Vec<f64>, Vec<f64>)> {
    if win_flags.len() < 624 || base_month_peaks.len() < 13 {
        return Err(PyValueError::new_err("Invalid win_flags or base_month_peaks length"));
    }
    let dk = extract_u32_vec(day_keys)?;
    let wk = extract_u8_vec(weekends)?;
    let mo = extract_u8_vec(months)?;
    let hr = extract_u8_vec(hours)?;
    let pv = extract_f64_vec(pv_kw)?;
    let ld = extract_f64_vec(load_kw)?;
    let ir = extract_f64_vec(imp_rates)?;
    let er = extract_f64_vec(exp_rates)?;
    let n = pv.len();
    if dk.len() != n || wk.len() != n || mo.len() != n || hr.len() != n || ld.len() != n || ir.len() != n || er.len() != n {
        return Err(PyValueError::new_err("Series length mismatch"));
    }
    validate_bess_common(dt, rte, soc_min_f, soc_max_f, soc_init_f, reserve_f, &mo, &hr)?;
    validate_hardware_pair(bess_kwh, pcs_kw)?;
    let wf = win_flags.to_vec();
    let (a, b, c, d, e, f, g, h, i, j, k, l, m, peaks) = py.allow_threads(|| {
        run_tou_peak_shaving_core(
            dt, &dk, &wk, &mo, &hr, &pv, &ld, &ir, &er, has_load, bess_kwh, pcs_kw,
            soc_min_f, soc_max_f, soc_init_f, reserve_f, rte, allow_grid_ch,
            peak_limit_cfg, max_daily_cycles, margin, has_dc, sc_ratio_no_load,
            &wf, &base_month_peaks, max_load,
        )
    });
    Ok((vec![a, b, c, d, e, f, g, h, i, j, k, l, m], peaks))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_candidate_fast_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    imp_rates: &Bound<'_, PyAny>,
    exp_rates: &Bound<'_, PyAny>,
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    strat_code: u8,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    rte: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    has_dc: bool,
    sc_ratio_no_load: f64,
    ch_mask: &[u8],
    dis_mask: &[u8],
    no_charge_hours: bool,
    base_month_peaks: Vec<f64>,
    max_load: f64,
) -> PyResult<(Vec<f64>, Vec<f64>)> {
    if ch_mask.len() < 24 || dis_mask.len() < 24 || base_month_peaks.len() < 13 {
        return Err(PyValueError::new_err("Invalid mask or base_month_peaks length"));
    }
    let dk = extract_u32_vec(day_keys)?;
    let mo = extract_u8_vec(months)?;
    let hr = extract_u8_vec(hours)?;
    let pv = extract_f64_vec(pv_kw)?;
    let ld = extract_f64_vec(load_kw)?;
    let ir = extract_f64_vec(imp_rates)?;
    let er = extract_f64_vec(exp_rates)?;
    let n = pv.len();
    if dk.len() != n || mo.len() != n || hr.len() != n || ld.len() != n || ir.len() != n || er.len() != n {
        return Err(PyValueError::new_err("Series length mismatch"));
    }
    if strat_code > 2 {
        return Err(PyValueError::new_err(format!("Invalid strat_code {strat_code} (expected 0..=2)")));
    }
    validate_bess_common(dt, rte, soc_min_f, soc_max_f, soc_init_f, soc_min_f, &mo, &hr)?;
    validate_hardware_pair(bess_kwh, pcs_kw)?;
    let cm = ch_mask.to_vec();
    let dm = dis_mask.to_vec();
    let (a, b, c, d, e, f, g, h, i, j, k, peaks) = py.allow_threads(|| {
        run_candidate_fast_core(
            dt, &dk, &mo, &hr, &pv, &ld, &ir, &er, has_load, bess_kwh, pcs_kw,
            strat_code, soc_min_f, soc_max_f, soc_init_f, rte, allow_grid_ch,
            peak_limit_cfg, max_daily_cycles, has_dc, sc_ratio_no_load,
            &cm, &dm, no_charge_hours, &base_month_peaks, max_load,
        )
    });
    Ok((vec![a, b, c, d, e, f, g, h, i, j, k], peaks))
}

/// Evaluate a batch of `(bess_kwh, pcs_kw, strat_code, allow_grid_ch)` candidates in parallel
/// across all CPU cores using `rayon`, sharing a single copy of the time-series arrays.
///
/// `strat_code`: 0 = self_consumption, 1 = peak_shaving, 2 = tou_arbitrage, 3 = tou_peak_shaving.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn sweep_bess_batch_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    weekends: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    imp_rates: &Bound<'_, PyAny>,
    exp_rates: &Bound<'_, PyAny>,
    has_load: bool,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    ch_mask: &[u8],
    dis_mask: &[u8],
    no_charge_hours: bool,
    base_month_peaks: Vec<f64>,
    max_load: f64,
    candidates: Vec<(f64, f64, u8, bool)>,
) -> PyResult<Vec<(Vec<f64>, Vec<f64>)>> {
    if win_flags.len() < 624 || ch_mask.len() < 24 || dis_mask.len() < 24 || base_month_peaks.len() < 13 {
        return Err(PyValueError::new_err("Invalid mask/window/peaks length"));
    }
    let dk = extract_u32_vec(day_keys)?;
    let wk = extract_u8_vec(weekends)?;
    let mo = extract_u8_vec(months)?;
    let hr = extract_u8_vec(hours)?;
    let pv = extract_f64_vec(pv_kw)?;
    let ld = extract_f64_vec(load_kw)?;
    let ir = extract_f64_vec(imp_rates)?;
    let er = extract_f64_vec(exp_rates)?;
    let n = pv.len();
    if dk.len() != n || wk.len() != n || mo.len() != n || hr.len() != n || ld.len() != n || ir.len() != n || er.len() != n {
        return Err(PyValueError::new_err("Series length mismatch"));
    }
    validate_bess_common(dt, rte, soc_min_f, soc_max_f, soc_init_f, reserve_f, &mo, &hr)?;
    for &(b_kwh, p_kw, s, _) in &candidates {
        validate_hardware_pair(b_kwh, p_kw)?;
        if s > 3 {
            return Err(PyValueError::new_err(format!("Invalid strat_code {s} (expected 0..=3)")));
        }
    }
    let wf = win_flags.to_vec();
    let cm = ch_mask.to_vec();
    let dm = dis_mask.to_vec();

    Ok(py.allow_threads(|| {
        candidates
            .par_iter()
            .map(|&(bess_kwh, pcs_kw, strat_code, allow_grid_ch)| {
                if strat_code == 3 {
                    let (a, b, c, d, e, f, g, h, i, j, k, l, m, peaks) = run_tou_peak_shaving_core(
                        dt, &dk, &wk, &mo, &hr, &pv, &ld, &ir, &er, has_load, bess_kwh, pcs_kw,
                        soc_min_f, soc_max_f, soc_init_f, reserve_f, rte, allow_grid_ch,
                        peak_limit_cfg, max_daily_cycles, margin, has_dc, sc_ratio_no_load,
                        &wf, &base_month_peaks, max_load,
                    );
                    (vec![a, b, c, d, e, f, g, h, i, j, k, l, m], peaks)
                } else {
                    let (
                        pv_exp, g_imp, sc, bch, bdis, bdis_dc, g2b, gcost, erev, bbill, abill, peaks,
                    ) = run_candidate_fast_core(
                        dt, &dk, &mo, &hr, &pv, &ld, &ir, &er, has_load, bess_kwh, pcs_kw,
                        strat_code, soc_min_f, soc_max_f, soc_init_f, rte, allow_grid_ch,
                        peak_limit_cfg, max_daily_cycles, has_dc, sc_ratio_no_load,
                        &cm, &dm, no_charge_hours, &base_month_peaks, max_load,
                    );
                    (
                        vec![
                            pv_exp, g_imp, sc, bch, bdis, bdis_dc, 0.0, g2b, gcost, erev, bbill,
                            abill, 0.0,
                        ],
                        peaks,
                    )
                }
            })
            .collect()
    }))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_dc_coupled_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    weekends: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    clipped_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    imp_rates: &Bound<'_, PyAny>,
    exp_rates: &Bound<'_, PyAny>,
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    dc_dc_eff: f64,
    inv_eff: f64,
    ac_limit_kw: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    base_month_peaks: Vec<f64>,
    max_load: f64,
    strat_code: u8,
) -> PyResult<(Vec<f64>, Vec<f64>)> {
    if win_flags.len() < 624 || base_month_peaks.len() < 13 {
        return Err(PyValueError::new_err("Invalid win_flags or base_month_peaks length"));
    }
    if strat_code > 3 {
        return Err(PyValueError::new_err("strat_code must be in 0..=3"));
    }
    if !dc_dc_eff.is_finite() || !(0.5..=1.0).contains(&dc_dc_eff)
        || !inv_eff.is_finite() || !(0.5..=1.0).contains(&inv_eff)
        || !ac_limit_kw.is_finite() || ac_limit_kw < 0.0
        || !margin.is_finite() || margin <= 0.0
        || !sc_ratio_no_load.is_finite() || !(0.0..=1.0).contains(&sc_ratio_no_load)
        || !max_load.is_finite() || max_load < 0.0
    {
        return Err(PyValueError::new_err("Scalar control parameters must be finite and in valid bounds"));
    }
    if let Some(pl) = peak_limit_cfg {
        if !pl.is_finite() || pl < 0.0 {
            return Err(PyValueError::new_err("peak_limit_cfg must be finite and >= 0"));
        }
    }
    if let Some(mdc) = max_daily_cycles {
        if !mdc.is_finite() || mdc <= 0.0 {
            return Err(PyValueError::new_err("max_daily_cycles must be finite and > 0"));
        }
    }
    if base_month_peaks.iter().any(|v| !v.is_finite() || *v < 0.0) {
        return Err(PyValueError::new_err("base_month_peaks must contain finite non-negative numbers"));
    }
    let dk = extract_u32_vec(day_keys)?;
    let wk = extract_u8_vec(weekends)?;
    let mo = extract_u8_vec(months)?;
    let hr = extract_u8_vec(hours)?;
    let pv = extract_f64_vec(pv_kw)?;
    let cl = extract_f64_vec(clipped_kw)?;
    let ld = extract_f64_vec(load_kw)?;
    let ir = extract_f64_vec(imp_rates)?;
    let er = extract_f64_vec(exp_rates)?;
    let n = pv.len();
    if dk.len() != n || wk.len() != n || mo.len() != n || hr.len() != n
        || cl.len() != n || ld.len() != n || ir.len() != n || er.len() != n
    {
        return Err(PyValueError::new_err("Series length mismatch"));
    }
    if pv.iter().any(|v| !v.is_finite() || *v < 0.0)
        || cl.iter().any(|v| !v.is_finite() || *v < 0.0)
        || ld.iter().any(|v| !v.is_finite() || *v < 0.0)
        || ir.iter().any(|v| !v.is_finite())
        || er.iter().any(|v| !v.is_finite())
    {
        return Err(PyValueError::new_err("Input series arrays must contain finite values (and non-negative power)"));
    }
    validate_bess_common(dt, rte, soc_min_f, soc_max_f, soc_init_f, reserve_f, &mo, &hr)?;
    validate_hardware_pair(bess_kwh, pcs_kw)?;
    let wf = win_flags.to_vec();

    Ok(py.allow_threads(move || {
        let eta_bat = rte.sqrt();
        let eta_dc_ch = dc_dc_eff * eta_bat;
        let eta_dc_dis = eta_bat * dc_dc_eff * inv_eff;
        let eta_grid_ch = inv_eff * dc_dc_eff * eta_bat;

        let e_min = bess_kwh * soc_min_f;
        let e_max = bess_kwh * soc_max_f;
        let usable_kwh = (e_max - e_min).max(0.0);
        let reserve_kwh = bess_kwh * reserve_f;
        let mut soc_kwh = (bess_kwh * soc_init_f).max(e_min).min(e_max);
        let mut soc_pv_kwh = 0.0f64;

        let peak_limit = match peak_limit_cfg {
            Some(v) => v,
            None => if has_load && max_load > 0.0 { (max_load - 0.5 * pcs_kw).max(0.0) } else { 0.0 },
        };
        let daily_dis_cap = match max_daily_cycles {
            Some(c) if usable_kwh > 0.0 => c * usable_kwh,
            _ => f64::INFINITY,
        };

        let mut pv_export_kwh = 0.0f64;
        let mut grid_import_kwh = 0.0f64;
        let mut self_cons_kwh = 0.0f64;
        let mut bat_ch_dc_kwh = 0.0f64;
        let mut bat_dis_ac_kwh = 0.0f64;
        let mut bat_dis_dc_kwh = 0.0f64;
        let mut pv_to_bat_kwh = 0.0f64;
        let mut clipping_recovered_kwh = 0.0f64;
        let mut baseline_clipped_kwh = 0.0f64;
        let mut grid_to_bat_kwh = 0.0f64;
        let mut grid_charge_cost = 0.0f64;
        let mut export_rev = 0.0f64;
        let mut baseline_bill = 0.0f64;
        let mut actual_bill = 0.0f64;
        let mut max_day_dis_kwh = 0.0f64;
        let mut act_month_peaks = [0.0f64; 13];
        let mut cur_day: i64 = -1;
        let mut day_dis_kwh = 0.0f64;
        let use_tou = strat_code == 1 || strat_code == 3;
        let use_peak = strat_code == 2 || strat_code == 3;

        for i in 0..n {
            let d = dk[i] as i64;
            if d != cur_day {
                if day_dis_kwh > max_day_dis_kwh {
                    max_day_dis_kwh = day_dis_kwh;
                }
                cur_day = d;
                day_dis_kwh = 0.0;
            }
            let m = mo[i] as usize;
            let h = hr[i] as usize;
            let flag = wf[m * 48 + (if wk[i] != 0 { 24 } else { 0 }) + h];
            let in_ch_win = (flag & 1) != 0;
            let in_dis_win = (flag & 2) != 0;

            let pv_ac_raw = pv[i];
            let clip_dc_raw = cl[i];
            let l_kw = if has_load { ld[i] } else { 0.0 };
            let imp_r = ir[i];
            let exp_r = er[i];

            // Enforce shared hybrid inverter forward AC ceiling; route excess PV DC into clipping pool,
            // and route any recoverable DC through available inverter headroom before clipping recovery.
            let (mut pv_ac, mut clip_dc) = if pv_ac_raw > ac_limit_kw {
                (ac_limit_kw, clip_dc_raw + (pv_ac_raw - ac_limit_kw) / inv_eff)
            } else {
                (pv_ac_raw, clip_dc_raw)
            };
            if clip_dc > 0.0 && pv_ac < ac_limit_kw {
                let dc_to_ac = clip_dc.min((ac_limit_kw - pv_ac) / inv_eff);
                pv_ac += dc_to_ac * inv_eff;
                clip_dc -= dc_to_ac;
            }
            baseline_clipped_kwh += clip_dc * dt;

            let direct_pv = if has_load { pv_ac.min(l_kw) } else { 0.0 };
            let surplus_ac = (pv_ac - direct_pv).max(0.0);
            let net_load = (l_kw - direct_pv).max(0.0);

            let mut p_clip_dc = 0.0f64;
            let mut p_pv_dc = 0.0f64;
            let mut p_grid_ac = 0.0f64;
            let mut p_dis_ac = 0.0f64;
            let mut pv_dis_ac = 0.0f64;
            let mut export_ac = surplus_ac;

            if bess_kwh > 0.0 && pcs_kw > 0.0 {
                if clip_dc > 0.0 && soc_kwh < e_max {
                    let room_dc_kw = (e_max - soc_kwh) / (dt * eta_dc_ch);
                    p_clip_dc = clip_dc.min(pcs_kw).min(room_dc_kw);
                    let added_e = p_clip_dc * dt * eta_dc_ch;
                    soc_kwh = (soc_kwh + added_e).min(e_max);
                    soc_pv_kwh = (soc_pv_kwh + added_e).min(soc_kwh);
                }
                let mut rem_pcs = (pcs_kw - p_clip_dc).max(0.0);

                let want_pv_ch = (surplus_ac > 0.0) && ((!use_tou) || in_ch_win || (has_load && !in_dis_win));
                if want_pv_ch && rem_pcs > 0.0 && soc_kwh < e_max {
                    let surplus_dc = surplus_ac / inv_eff;
                    let room_dc_kw = (e_max - soc_kwh) / (dt * eta_dc_ch);
                    p_pv_dc = surplus_dc.min(rem_pcs).min(room_dc_kw);
                    let added_e = p_pv_dc * dt * eta_dc_ch;
                    soc_kwh = (soc_kwh + added_e).min(e_max);
                    soc_pv_kwh = (soc_pv_kwh + added_e).min(soc_kwh);
                    rem_pcs = (rem_pcs - p_pv_dc).max(0.0);
                }

                let pv_ac_after_ch = (pv_ac - p_pv_dc * inv_eff).max(0.0);
                export_ac = (surplus_ac - p_pv_dc * inv_eff).max(0.0);

                if use_tou && allow_grid_ch && in_ch_win && rem_pcs > 0.0 && soc_kwh < e_max
                    && p_pv_dc <= 1e-9 && p_clip_dc <= 1e-9 && pv_ac_after_ch <= 1e-9
                {
                    let room_ac_kw = (e_max - soc_kwh) / (dt * eta_grid_ch);
                    let mut max_g_kw = rem_pcs.min(ac_limit_kw).min(room_ac_kw);
                    if has_load && (has_dc || peak_limit_cfg.is_some()) {
                        let base_pk = base_month_peaks[m];
                        let eff_ceil = dc_charge_ceiling(base_pk, margin, has_dc, peak_limit_cfg);
                        let headroom = (eff_ceil - net_load).max(0.0);
                        max_g_kw = max_g_kw.min(headroom);
                    }
                    if max_g_kw > 0.0 {
                        p_grid_ac = max_g_kw;
                        soc_kwh = (soc_kwh + p_grid_ac * dt * eta_grid_ch).min(e_max);
                    }
                }

                if p_grid_ac <= 1e-9 && p_pv_dc <= 1e-9 && p_clip_dc <= 1e-9
                    && soc_kwh > e_min && day_dis_kwh < daily_dis_cap
                {
                    let inv_headroom = (ac_limit_kw - pv_ac_after_ch).max(0.0);
                    let cyc_ac_cap = if daily_dis_cap.is_finite() {
                        ((daily_dis_cap - day_dis_kwh) * eta_dc_dis / dt).max(0.0)
                    } else {
                        pcs_kw
                    };
                    let max_dis_all = pcs_kw
                        .min(inv_headroom)
                        .min((soc_kwh - e_min) * eta_dc_dis / dt)
                        .min(cyc_ac_cap);
                    let max_dis_res = pcs_kw
                        .min(inv_headroom)
                        .min((soc_kwh - reserve_kwh).max(0.0) * eta_dc_dis / dt)
                        .min(cyc_ac_cap);

                    if has_load && net_load > 0.0 {
                        if use_peak && net_load > peak_limit {
                            let need_peak = net_load - peak_limit;
                            p_dis_ac = need_peak.min(max_dis_all);
                            if use_tou && in_dis_win && p_dis_ac < net_load {
                                let extra = (net_load - p_dis_ac).min((max_dis_res - p_dis_ac).max(0.0));
                                p_dis_ac += extra;
                            }
                        } else if (!use_peak) && ((!use_tou) || in_dis_win) {
                            p_dis_ac = net_load.min(max_dis_res);
                        } else if use_peak && use_tou && in_dis_win {
                            p_dis_ac = net_load.min(max_dis_res);
                        }
                    } else if (!has_load) && use_tou && in_dis_win {
                        p_dis_ac = max_dis_res;
                    }

                    if p_dis_ac > 0.0 {
                        let dis_bat_kwh = p_dis_ac * dt / eta_dc_dis;
                        let pv_frac = if soc_kwh > 1e-12 {
                            (soc_pv_kwh / soc_kwh).clamp(0.0, 1.0)
                        } else {
                            0.0
                        };
                        pv_dis_ac = p_dis_ac * pv_frac;
                        soc_kwh = (soc_kwh - dis_bat_kwh).max(e_min);
                        soc_pv_kwh = (soc_pv_kwh - dis_bat_kwh * pv_frac).max(0.0).min(soc_kwh);
                        day_dis_kwh += dis_bat_kwh;
                        bat_dis_dc_kwh += dis_bat_kwh;
                    }
                }
            }

            let import_ac = if !has_load {
                p_grid_ac
            } else {
                (net_load - p_dis_ac).max(0.0) + p_grid_ac
            };

            if import_ac > act_month_peaks[m] {
                act_month_peaks[m] = import_ac;
            }

            let e_imp = import_ac * dt;
            let (e_exp_pv, e_sc_pv, b_bill, a_bill, e_rev) = if has_load {
                (
                    export_ac * dt,
                    (direct_pv + net_load.min(pv_dis_ac)) * dt,
                    l_kw * dt * imp_r,
                    e_imp * imp_r,
                    export_ac * dt * exp_r,
                )
            } else {
                let pv_tot = (export_ac + pv_dis_ac) * dt;
                let grid_dis_tot = (p_dis_ac - pv_dis_ac).max(0.0) * dt;
                let sc_pv = pv_tot * sc_ratio_no_load;
                let exp_pv = pv_tot - sc_pv;
                (exp_pv, sc_pv, sc_pv * imp_r, e_imp * imp_r, (exp_pv + grid_dis_tot) * exp_r)
            };

            pv_export_kwh += e_exp_pv;
            grid_import_kwh += e_imp;
            self_cons_kwh += e_sc_pv;
            bat_ch_dc_kwh += (p_clip_dc + p_pv_dc) * dt + p_grid_ac * inv_eff * dt;
            bat_dis_ac_kwh += p_dis_ac * dt;
            pv_to_bat_kwh += (p_clip_dc + p_pv_dc) * dt;
            clipping_recovered_kwh += p_clip_dc * dt;
            let g2b_kwh = p_grid_ac * dt;
            grid_to_bat_kwh += g2b_kwh;
            grid_charge_cost += g2b_kwh * imp_r;
            baseline_bill += b_bill;
            actual_bill += a_bill;
            export_rev += e_rev;
        }
        if day_dis_kwh > max_day_dis_kwh {
            max_day_dis_kwh = day_dis_kwh;
        }

        (
            vec![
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
            ],
            act_month_peaks.to_vec(),
        )
    }))
}

#[inline]
fn dc_charge_ceiling(base_pk: f64, margin: f64, has_dc: bool, peak_limit_cfg: Option<f64>) -> f64 {
    let base_ceil = base_pk * margin;
    if has_dc && base_pk > 0.0 {
        peak_limit_cfg.map_or(base_ceil, |limit| limit.min(base_ceil))
    } else {
        peak_limit_cfg.unwrap_or(base_ceil)
    }
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    #[test]
    fn explicit_grid_charge_ceiling_is_not_scaled_by_demand_margin() {
        assert_eq!(dc_charge_ceiling(100.0, 0.8, true, Some(60.0)), 60.0);
        assert_eq!(dc_charge_ceiling(100.0, 0.8, true, Some(90.0)), 80.0);
        assert_eq!(dc_charge_ceiling(100.0, 0.8, false, Some(90.0)), 90.0);
        assert_eq!(dc_charge_ceiling(0.0, 0.8, true, Some(60.0)), 60.0);
        assert_eq!(dc_charge_ceiling(100.0, 0.8, true, None), 80.0);
    }
}
