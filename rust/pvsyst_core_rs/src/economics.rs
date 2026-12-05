//! High-speed Year-1 TOU/demand settlement and rayon-parallel Monte-Carlo financial engine.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use rayon::prelude::*;

/// Howard Hinnant's civil-from-days algorithm returning `(month 1..=12, is_weekend)`.
/// `day_offset` is days since 1970-01-01 (Thursday).
#[inline]
fn calendar_from_day_offset(day_offset: i64) -> (usize, usize) {
    let z = day_offset + 719_468;
    let era = z.div_euclid(146_097);
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as usize;
    // 1970-01-01 was Thursday (3 in Mon=0..Sun=6); Sat=5, Sun=6
    let weekday = (day_offset + 3).rem_euclid(7);
    let is_weekend = if weekday >= 5 { 1usize } else { 0usize };
    (month, is_weekend)
}

#[inline]
fn read_f64_ne(buf: &[u8], idx: usize) -> f64 {
    let off = idx * 8;
    let arr: [u8; 8] = buf[off..off + 8].try_into().unwrap();
    f64::from_ne_bytes(arr)
}

fn validate_col_buf<'a>(
    opt: Option<&'a Bound<'_, PyBytes>>,
    expected_bytes: usize,
    name: &str,
) -> PyResult<Option<&'a [u8]>> {
    match opt {
        Some(b) => {
            let s = b.as_bytes();
            if s.len() != expected_bytes {
                return Err(PyValueError::new_err(format!(
                    "{name} byte length mismatch: expected {expected_bytes}, got {}",
                    s.len()
                )));
            }
            Ok(Some(s))
        }
        None => Ok(None),
    }
}

/// Fast Rust Year-1 columnar TOU + demand settlement for a single SFI CSV reader.
///
/// Returns `None` only when `has_load && has_import && has_solar && solar_scale.is_none()`
/// encounters a non-finite `EFrGrid` cell so Python can lazily resolve `E_Solar` units with
/// identical error semantics.
#[pyfunction]
#[pyo3(signature = (
    n_rows,
    start_sec,
    step_sec,
    dt_hours,
    weight,
    tar_sc_ratio,
    rate_period_ids,
    period_imp_rates,
    period_exp_rates,
    exp_bytes,
    exp_scale,
    same_exp_egrid,
    imp_bytes,
    imp_scale,
    egrid_bytes,
    egrid_scale,
    user_bytes,
    user_scale,
    solar_bytes,
    solar_scale,
    bch_bytes,
    bch_scale,
    bdis_bytes,
    bdis_scale,
    has_storage
))]
#[allow(clippy::too_many_arguments)]
pub fn settle_columnar_single_rs(
    py: Python<'_>,
    n_rows: usize,
    start_sec: i64,
    step_sec: i64,
    dt_hours: f64,
    weight: f64,
    tar_sc_ratio: f64,
    rate_period_ids: Vec<u16>,
    period_imp_rates: Vec<f64>,
    period_exp_rates: Vec<f64>,
    exp_bytes: &Bound<'_, PyBytes>,
    exp_scale: f64,
    same_exp_egrid: bool,
    imp_bytes: Option<&Bound<'_, PyBytes>>,
    imp_scale: f64,
    egrid_bytes: Option<&Bound<'_, PyBytes>>,
    egrid_scale: f64,
    user_bytes: Option<&Bound<'_, PyBytes>>,
    user_scale: f64,
    solar_bytes: Option<&Bound<'_, PyBytes>>,
    solar_scale: Option<f64>,
    bch_bytes: Option<&Bound<'_, PyBytes>>,
    bch_scale: f64,
    bdis_bytes: Option<&Bound<'_, PyBytes>>,
    bdis_scale: f64,
    has_storage: bool,
) -> PyResult<Option<Py<PyDict>>> {
    if rate_period_ids.len() != 624 {
        return Err(PyValueError::new_err(
            "rate_period_ids must have length 624",
        ));
    }
    let n_periods = period_imp_rates.len();
    if n_periods == 0 || period_exp_rates.len() != n_periods {
        return Err(PyValueError::new_err(
            "period_imp_rates and period_exp_rates must be non-empty and equal length",
        ));
    }
    for &pid in &rate_period_ids {
        if usize::from(pid) >= n_periods {
            return Err(PyValueError::new_err("rate_period_ids contains out-of-range index"));
        }
    }
    if !dt_hours.is_finite()
        || dt_hours < 0.0
        || !weight.is_finite()
        || weight < 0.0
        || !tar_sc_ratio.is_finite()
        || !exp_scale.is_finite()
        || !imp_scale.is_finite()
        || !egrid_scale.is_finite()
        || !user_scale.is_finite()
        || !bch_scale.is_finite()
        || !bdis_scale.is_finite()
        || solar_scale.is_some_and(|v| !v.is_finite())
        || period_imp_rates.iter().any(|v| !v.is_finite())
        || period_exp_rates.iter().any(|v| !v.is_finite())
    {
        return Err(PyValueError::new_err("settlement scalar parameters and rates must be finite"));
    }
    let expected_bytes = n_rows
        .checked_mul(8)
        .ok_or_else(|| PyValueError::new_err("n_rows overflow"))?;
    let exp_buf = exp_bytes.as_bytes();
    if exp_buf.len() != expected_bytes {
        return Err(PyValueError::new_err("exp_bytes length mismatch"));
    }
    let imp_buf = validate_col_buf(imp_bytes, expected_bytes, "imp_bytes")?;
    let egrid_buf = validate_col_buf(egrid_bytes, expected_bytes, "egrid_bytes")?;
    let user_buf = validate_col_buf(user_bytes, expected_bytes, "user_bytes")?;
    let solar_buf = validate_col_buf(solar_bytes, expected_bytes, "solar_bytes")?;
    let bch_buf = validate_col_buf(bch_bytes, expected_bytes, "bch_bytes")?;
    let bdis_buf = validate_col_buf(bdis_bytes, expected_bytes, "bdis_bytes")?;

    let has_import = imp_buf.is_some();
    let has_signed_net = egrid_buf.is_some();
    let has_load = user_buf.is_some();
    let has_solar = solar_buf.is_some();
    let has_bch = bch_buf.is_some();
    let has_bdis = bdis_buf.is_some();

    let mut m_e_grid = [0.0f64; 13];
    let mut m_e_user = [0.0f64; 13];
    let mut m_e_from_grid = [0.0f64; 13];
    let mut m_e_bat_ch = [0.0f64; 13];
    let mut m_e_bat_dis = [0.0f64; 13];
    let mut m_export_rev = [0.0f64; 13];
    let mut m_baseline_bill = [0.0f64; 13];
    let mut m_import_cost = [0.0f64; 13];
    let mut m_self_cons = [0.0f64; 13];
    let mut m_base_peak = [0.0f64; 13];
    let mut m_act_peak = [0.0f64; 13];
    let mut m_uninferable = [false; 13];
    let mut m_verified_load = [false; 13];

    let mut h_count = [0u64; 24];
    let mut h_e_grid = [0.0f64; 24];
    let mut h_e_user = [0.0f64; 24];
    let mut h_e_from_grid = [0.0f64; 24];
    let mut h_e_bat_ch = [0.0f64; 24];
    let mut h_e_bat_dis = [0.0f64; 24];
    let mut h_imp_rate_sum = [0.0f64; 24];
    let mut h_exp_rate_sum = [0.0f64; 24];

    // Per-period accumulators: [hours, export_kwh, import_kwh, self_cons, bat_ch, bat_dis, export_rev, avoided]
    let mut p_seen = vec![false; n_periods];
    let mut p_order: Vec<usize> = Vec::with_capacity(n_periods);
    let mut p_acc = vec![[0.0f64; 8]; n_periods];

    let mut tot_pv_exp = 0.0f64;
    let mut tot_gross_exp = 0.0f64;
    let mut tot_net_grid = 0.0f64;
    let mut tot_night_aux = 0.0f64;
    let mut tot_grid_imp = 0.0f64;
    let mut tot_load = 0.0f64;
    let mut tot_self_cons = 0.0f64;
    let mut tot_bat_ch = 0.0f64;
    let mut tot_bat_dis = 0.0f64;
    let mut tot_export_rev = 0.0f64;
    let mut tot_base_bill = 0.0f64;
    let mut tot_act_bill = 0.0f64;
    let mut tot_avoided = 0.0f64;

    let mut miss_exp = 0u64;
    let mut miss_imp = 0u64;
    let mut miss_egrid = 0u64;
    let mut miss_user = 0u64;
    let mut miss_solar = 0u64;
    let mut miss_bch = 0u64;
    let mut miss_bdis = 0u64;

    let mut any_uninferable_load = has_load && !has_import && !has_solar && !has_signed_net;
    let inv_dt = if dt_hours > 0.0 { 1.0 / dt_hours } else { 0.0 };

    let mut cur_sec = start_sec;
    let mut last_day_offset = i64::MIN;
    let mut cur_month = 1usize;
    let mut cur_wknd = 0usize;

    for i in 0..n_rows {
        let day_offset = cur_sec.div_euclid(86_400);
        let rem = cur_sec.rem_euclid(86_400);
        if day_offset != last_day_offset {
            last_day_offset = day_offset;
            let (m, w_flag) = calendar_from_day_offset(day_offset);
            cur_month = m;
            cur_wknd = w_flag;
        }
        let h = (rem / 3600) as usize;
        cur_sec = cur_sec.wrapping_add(step_sec);

        let slot = cur_month * 48 + cur_wknd * 24 + h;
        let pid = usize::from(rate_period_ids[slot]);
        let imp_rate = period_imp_rates[pid];
        let exp_rate = period_exp_rates[pid];

        let raw_v = read_f64_ne(exp_buf, i);
        let raw_v_finite = raw_v.is_finite();
        let raw_eg = if raw_v_finite {
            raw_v * exp_scale
        } else {
            miss_exp += 1;
            0.0
        };

        let (imp_opt, e_fr_k) = if let Some(buf) = imp_buf {
            let v = read_f64_ne(buf, i);
            if v.is_finite() {
                let val = v * imp_scale;
                (Some(val), if val > 0.0 { val } else { 0.0 })
            } else {
                miss_imp += 1;
                (None, 0.0)
            }
        } else {
            (None, 0.0)
        };

        let (egrid_opt, e_grid_k) = if same_exp_egrid {
            (if raw_v_finite { Some(raw_eg) } else { None }, raw_eg)
        } else if let Some(buf) = egrid_buf {
            let v = read_f64_ne(buf, i);
            if v.is_finite() {
                let val = v * egrid_scale;
                (Some(val), val)
            } else {
                miss_egrid += 1;
                (None, 0.0)
            }
        } else {
            (None, raw_eg)
        };

        let pos_raw_eg = if raw_eg > 0.0 { raw_eg } else { 0.0 };
        let signed_eg = if has_import && (e_fr_k > 0.0 || !has_signed_net) {
            pos_raw_eg - e_fr_k
        } else if has_signed_net {
            e_grid_k
        } else {
            raw_eg
        };

        let mut e_exp = weight * pos_raw_eg;
        let gross_exp = e_exp;
        let net_grid = weight * signed_eg;
        let mut night_aux = 0.0f64;
        let mut self_cons = 0.0f64;
        let mut inferred_self_cons = 0.0f64;
        let mut billable_load = 0.0f64;
        let e_imp: f64;
        let e_user: f64;

        if let Some(u_buf) = user_buf {
            let v_u = read_f64_ne(u_buf, i);
            let e_user_k = if v_u.is_finite() {
                let eu = v_u * user_scale;
                if eu > 0.0 { eu } else { 0.0 }
            } else {
                miss_user += 1;
                0.0
            };
            e_user = weight * e_user_k;

            let mut sol_opt: Option<f64> = None;
            if let Some(s_buf) = solar_buf {
                if !has_import {
                    let v_sol = read_f64_ne(s_buf, i);
                    if !v_sol.is_finite() {
                        miss_solar += 1;
                    } else if let Some(sc) = solar_scale {
                        sol_opt = Some(v_sol * sc);
                    }
                }
            }

            let (e_imp_k, e_sc_k, step_ok) = if let Some(imp_val) = imp_opt {
                let imp_pos = if imp_val > 0.0 { imp_val } else { 0.0 };
                let sc_diff = e_user_k - imp_pos;
                (imp_pos, if sc_diff > 0.0 { sc_diff } else { 0.0 }, true)
            } else if let Some(s_buf) = solar_buf {
                if has_import {
                    let Some(sc) = solar_scale else {
                        // Defer to Python for lazy E_Solar unit validation on NaN EFrGrid row.
                        return Ok(None);
                    };
                    let v_sol = read_f64_ne(s_buf, i);
                    sol_opt = if v_sol.is_finite() { Some(v_sol * sc) } else { None };
                }
                if let Some(s_val) = sol_opt {
                    let s_pos = if s_val > 0.0 { s_val } else { 0.0 };
                    let imp_diff = e_user_k - s_pos;
                    let imp_pos = if imp_diff > 0.0 { imp_diff } else { 0.0 };
                    let sc_diff = e_user_k - imp_pos;
                    (imp_pos, if sc_diff > 0.0 { sc_diff } else { 0.0 }, true)
                } else if let Some(eg_val) = egrid_opt {
                    let imp_pos = if eg_val < 0.0 { -eg_val } else { 0.0 };
                    let sc_diff = e_user_k - imp_pos;
                    (imp_pos, if sc_diff > 0.0 { sc_diff } else { 0.0 }, true)
                } else {
                    (0.0, 0.0, false)
                }
            } else if let Some(eg_val) = egrid_opt {
                let imp_pos = if eg_val < 0.0 { -eg_val } else { 0.0 };
                let sc_diff = e_user_k - imp_pos;
                (imp_pos, if sc_diff > 0.0 { sc_diff } else { 0.0 }, true)
            } else {
                (0.0, 0.0, false)
            };

            if step_ok {
                self_cons = weight * e_sc_k;
                e_imp = weight * e_imp_k;
                billable_load = e_user;
                m_verified_load[cur_month] = true;
            } else {
                e_imp = 0.0;
                any_uninferable_load = true;
                m_uninferable[cur_month] = true;
            }
        } else {
            e_user = 0.0;
            let aux_k = if has_import {
                e_fr_k
            } else if signed_eg < 0.0 {
                -signed_eg
            } else {
                0.0
            };
            e_imp = weight * aux_k;
            if !has_storage && ((has_signed_net && signed_eg < 0.0) || (has_import && raw_eg <= 0.0)) {
                night_aux = e_imp;
            }
            if tar_sc_ratio != 0.0 {
                let inferred = e_exp * tar_sc_ratio;
                inferred_self_cons = inferred;
                self_cons = inferred;
                e_exp -= inferred;
            }
        }

        let e_bat_ch = if let Some(buf) = bch_buf {
            let v = read_f64_ne(buf, i);
            if v.is_finite() {
                let bc = v * bch_scale;
                weight * if bc > 0.0 { bc } else { 0.0 }
            } else {
                miss_bch += 1;
                0.0
            }
        } else {
            0.0
        };

        let e_bat_dis = if let Some(buf) = bdis_buf {
            let v = read_f64_ne(buf, i);
            if v.is_finite() {
                let bd = v * bdis_scale;
                weight * if bd > 0.0 { bd } else { 0.0 }
            } else {
                miss_bdis += 1;
                0.0
            }
        } else {
            0.0
        };

        let baseline_bill = (billable_load + inferred_self_cons) * imp_rate;
        let import_cost = e_imp * imp_rate;
        let export_rev = e_exp * exp_rate;
        let avoided = baseline_bill - import_cost;

        tot_pv_exp += e_exp;
        tot_gross_exp += gross_exp;
        tot_net_grid += net_grid;
        tot_night_aux += night_aux;
        tot_grid_imp += e_imp;
        tot_load += e_user;
        tot_self_cons += self_cons;
        tot_bat_ch += e_bat_ch;
        tot_bat_dis += e_bat_dis;
        tot_export_rev += export_rev;
        tot_base_bill += baseline_bill;
        tot_act_bill += import_cost;
        tot_avoided += avoided;

        if !p_seen[pid] {
            p_seen[pid] = true;
            p_order.push(pid);
        }
        let pa = &mut p_acc[pid];
        pa[0] += dt_hours;
        pa[1] += e_exp;
        pa[2] += e_imp;
        pa[3] += self_cons;
        pa[4] += e_bat_ch;
        pa[5] += e_bat_dis;
        pa[6] += export_rev;
        pa[7] += avoided;

        let pv_util = e_exp + self_cons;
        m_e_grid[cur_month] += pv_util;
        m_e_user[cur_month] += e_user;
        m_e_from_grid[cur_month] += e_imp;
        m_e_bat_ch[cur_month] += e_bat_ch;
        m_e_bat_dis[cur_month] += e_bat_dis;
        m_export_rev[cur_month] += export_rev;
        m_baseline_bill[cur_month] += baseline_bill;
        m_import_cost[cur_month] += import_cost;
        m_self_cons[cur_month] += self_cons;
        if inv_dt > 0.0 {
            let u_kw = e_user * inv_dt;
            let i_kw = e_imp * inv_dt;
            if u_kw > m_base_peak[cur_month] {
                m_base_peak[cur_month] = u_kw;
            }
            if i_kw > m_act_peak[cur_month] {
                m_act_peak[cur_month] = i_kw;
            }
        }

        h_count[h] += 1;
        h_e_grid[h] += pv_util * inv_dt;
        h_e_user[h] += e_user * inv_dt;
        h_e_from_grid[h] += e_imp * inv_dt;
        h_e_bat_ch[h] += e_bat_ch * inv_dt;
        h_e_bat_dis[h] += e_bat_dis * inv_dt;
        h_imp_rate_sum[h] += imp_rate;
        h_exp_rate_sum[h] += exp_rate;
    }

    let out = PyDict::new(py);
    out.set_item("m_e_grid", m_e_grid.to_vec())?;
    out.set_item("m_e_user", m_e_user.to_vec())?;
    out.set_item("m_e_from_grid", m_e_from_grid.to_vec())?;
    out.set_item("m_e_bat_ch", m_e_bat_ch.to_vec())?;
    out.set_item("m_e_bat_dis", m_e_bat_dis.to_vec())?;
    out.set_item("m_export_rev", m_export_rev.to_vec())?;
    out.set_item("m_baseline_bill", m_baseline_bill.to_vec())?;
    out.set_item("m_import_cost", m_import_cost.to_vec())?;
    out.set_item("m_self_cons", m_self_cons.to_vec())?;
    out.set_item("m_base_peak", m_base_peak.to_vec())?;
    out.set_item("m_act_peak", m_act_peak.to_vec())?;
    out.set_item("m_uninferable", m_uninferable.to_vec())?;
    out.set_item("m_verified_load", m_verified_load.to_vec())?;

    out.set_item("h_count", h_count.to_vec())?;
    out.set_item("h_e_grid", h_e_grid.to_vec())?;
    out.set_item("h_e_user", h_e_user.to_vec())?;
    out.set_item("h_e_from_grid", h_e_from_grid.to_vec())?;
    out.set_item("h_e_bat_ch", h_e_bat_ch.to_vec())?;
    out.set_item("h_e_bat_dis", h_e_bat_dis.to_vec())?;
    out.set_item("h_imp_rate_sum", h_imp_rate_sum.to_vec())?;
    out.set_item("h_exp_rate_sum", h_exp_rate_sum.to_vec())?;

    let p_rows: Vec<(usize, Vec<f64>)> = p_order
        .into_iter()
        .map(|pid| (pid, p_acc[pid].to_vec()))
        .collect();
    out.set_item("period_rows", p_rows)?;

    out.set_item(
        "totals",
        vec![
            tot_pv_exp,
            tot_gross_exp,
            tot_net_grid,
            tot_night_aux,
            tot_grid_imp,
            tot_load,
            tot_self_cons,
            tot_bat_ch,
            tot_bat_dis,
            tot_export_rev,
            tot_base_bill,
            tot_act_bill,
            tot_avoided,
        ],
    )?;
    out.set_item(
        "missing_counts",
        vec![
            miss_exp, miss_imp, miss_egrid, miss_user, miss_solar, miss_bch, miss_bdis,
        ],
    )?;
    out.set_item("any_uninferable_load", any_uninferable_load)?;
    out.set_item("has_bch", has_bch)?;
    out.set_item("has_bdis", has_bdis)?;
    Ok(Some(out.unbind()))
}

// ---------------------------------------------------------------------------
// Deterministic SplitMix64 + Box-Muller + Multi-Core Rayon Monte-Carlo Engine
// ---------------------------------------------------------------------------

#[inline]
fn splitmix64(state: &mut u64) -> u64 {
    *state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = *state;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

/// Uniform float in `(0, 1)` using top 53 bits, identical to Python `(u >> 11) + 0.5) / 2^53`.
#[inline]
fn uniform_open01(state: &mut u64) -> f64 {
    let bits = splitmix64(state) >> 11;
    ((bits as f64) + 0.5) * (1.0 / 9_007_199_254_740_992.0) // 2^-53
}

#[inline]
fn normal_pair(state: &mut u64) -> (f64, f64) {
    let u1 = uniform_open01(state);
    let u2 = uniform_open01(state);
    let r = (-2.0 * u1.ln()).sqrt();
    let theta = std::f64::consts::TAU * u2;
    (r * theta.cos(), r * theta.sin())
}

/// Symmetric triangular sample with mean 0 and standard deviation `std` (half-width = sqrt(6) * std).
#[inline]
fn triangular_zero_mean(state: &mut u64, std: f64) -> f64 {
    if std <= 0.0 {
        return 0.0;
    }
    let u = uniform_open01(state);
    let a = std * 6.0_f64.sqrt();
    if u < 0.5 {
        a * ((2.0 * u).sqrt() - 1.0)
    } else {
        a * (1.0 - (2.0 * (1.0 - u)).sqrt())
    }
}

#[inline]
fn eval_npv_and_deriv_scaled(scaled: &[f64], rate: f64) -> (f64, f64) {
    let base = 1.0 + rate;
    if base <= 0.0 {
        return (f64::NAN, f64::NAN);
    }
    let inv = 1.0 / base;
    let mut pow_inv = 1.0f64;
    let mut total = 0.0f64;
    let mut deriv = 0.0f64;
    for (t, &cf) in scaled.iter().enumerate() {
        total += cf * pow_inv;
        if t > 0 {
            deriv -= (t as f64) * cf * pow_inv * inv;
        }
        pow_inv *= inv;
    }
    (total, deriv)
}

#[inline]
fn bisect_npv_root(scaled: &[f64], mut lo: f64, mut hi: f64, mut f_lo: f64, zero_tol: f64) -> f64 {
    for _ in 0..100 {
        let mid = 0.5 * (lo + hi);
        let f_mid = eval_npv_scaled(scaled, mid);
        if !f_mid.is_finite() || f_mid.abs() <= zero_tol || (hi - lo).abs() < 1e-11 {
            return mid;
        }
        if (f_lo > 0.0 && f_mid > 0.0) || (f_lo < 0.0 && f_mid < 0.0) {
            lo = mid;
            f_lo = f_mid;
        } else {
            hi = mid;
        }
    }
    0.5 * (lo + hi)
}

#[inline]
fn eval_npv_scaled(scaled: &[f64], rate: f64) -> f64 {
    let base = 1.0 + rate;
    if base <= 0.0 {
        return f64::NAN;
    }
    let inv = 1.0 / base;
    let mut pow_inv = 1.0f64;
    let mut total = 0.0f64;
    for &cf in scaled {
        total += cf * pow_inv;
        pow_inv *= inv;
    }
    total
}

/// Fast IRR solver matching `resolve_irr` semantics (returns `None` when unsolvable or multi-root).
fn resolve_irr_fast(cashflows: &[f64]) -> Option<f64> {
    if cashflows.len() < 2 {
        return None;
    }
    let mut has_neg = false;
    let mut has_pos = false;
    let mut max_abs = 0.0f64;
    for &c in cashflows {
        if !c.is_finite() {
            return None;
        }
        if c < 0.0 {
            has_neg = true;
        } else if c > 0.0 {
            has_pos = true;
        }
        let a = c.abs();
        if a > max_abs {
            max_abs = a;
        }
    }
    if !has_neg || !has_pos || max_abs <= 0.0 {
        return None;
    }
    let scaled: Vec<f64> = cashflows.iter().map(|&c| c / max_abs).collect();
    let zero_tol = 1e-11;

    // Count sign changes (ignoring zeros) to apply Descartes' Rule of Signs fast path.
    let mut sign_changes = 0usize;
    let mut prev_sign = 0i8;
    for &c in &scaled {
        let s = if c > 0.0 {
            1
        } else if c < 0.0 {
            -1
        } else {
            0
        };
        if s != 0 {
            if prev_sign != 0 && s != prev_sign {
                sign_changes += 1;
            }
            prev_sign = s;
        }
    }

    if sign_changes == 1 {
        let mut lo = -0.99f64;
        let mut hi = 10.0f64;
        let mut f_lo = eval_npv_scaled(&scaled, lo);
        let f_hi = eval_npv_scaled(&scaled, hi);
        if !f_lo.is_finite() || !f_hi.is_finite() {
            return None;
        }
        if f_lo.abs() <= zero_tol {
            return Some(lo);
        }
        if f_hi.abs() <= zero_tol {
            return Some(hi);
        }
        if (f_lo > 0.0 && f_hi > 0.0) || (f_lo < 0.0 && f_hi < 0.0) {
            return None;
        }
        for _ in 0..100 {
            let mid = 0.5 * (lo + hi);
            let f_mid = eval_npv_scaled(&scaled, mid);
            if !f_mid.is_finite() || f_mid.abs() <= zero_tol || (hi - lo).abs() < 1e-11 {
                return Some(mid);
            }
            if (f_lo > 0.0 && f_mid > 0.0) || (f_lo < 0.0 && f_mid < 0.0) {
                lo = mid;
                f_lo = f_mid;
            } else {
                hi = mid;
            }
        }
        return Some(0.5 * (lo + hi));
    }

    // General multi-sign-change grid scan matching `_IRR_GRID` in `_economics_helpers.py`.
    let mut grid = Vec::with_capacity(408);
    for i in 0..50 {
        grid.push((-0.99 + 0.01 * (i as f64)).clamp(-0.99, 10.0));
    }
    for i in 1..201 {
        grid.push(-0.50 + 0.005 * (i as f64));
    }
    for i in 1..76 {
        grid.push(0.50 + 0.02 * (i as f64));
    }
    for i in 1..81 {
        grid.push(2.0 + 0.1 * (i as f64));
    }

    let mut roots: Vec<f64> = Vec::with_capacity(4);
    fn record_root(roots: &mut Vec<f64>, r: f64) {
        if !r.is_finite() {
            return;
        }
        for &prev in roots.iter() {
            if (prev - r).abs() < 1e-4 {
                return;
            }
        }
        roots.push(r);
    }

    let mut prev_r = grid[0];
    let (mut prev_v, mut prev_d) = eval_npv_and_deriv_scaled(&scaled, prev_r);
    if prev_v.is_finite() && prev_v.abs() <= zero_tol {
        record_root(&mut roots, prev_r);
    }
    for &r in &grid[1..] {
        let (v, d) = eval_npv_and_deriv_scaled(&scaled, r);
        if !v.is_finite() {
            prev_r = r;
            prev_v = v;
            prev_d = d;
            continue;
        }
        if v.abs() <= zero_tol {
            record_root(&mut roots, r);
        } else if prev_v.is_finite()
            && prev_v.abs() > zero_tol
            && ((prev_v > 0.0 && v < 0.0) || (prev_v < 0.0 && v > 0.0))
        {
            let root = bisect_npv_root(&scaled, prev_r, r, prev_v, zero_tol);
            record_root(&mut roots, root);
        }
        if prev_v.is_finite()
            && prev_d.is_finite()
            && d.is_finite()
            && ((prev_d > 0.0 && d < 0.0) || (prev_d < 0.0 && d > 0.0))
        {
            // Rolle's theorem: derivative sign change inside [prev_r, r] may hide close roots
            // (including when an endpoint is itself a root).
            let mut d_lo = prev_r;
            let mut d_hi = r;
            let mut fd_lo = prev_d;
            for _ in 0..80 {
                let mid = 0.5 * (d_lo + d_hi);
                let (_, fd_mid) = eval_npv_and_deriv_scaled(&scaled, mid);
                if !fd_mid.is_finite() || fd_mid.abs() <= 1e-13 || (d_hi - d_lo).abs() < 1e-11 {
                    d_lo = mid;
                    d_hi = mid;
                    break;
                }
                if (fd_lo > 0.0 && fd_mid > 0.0) || (fd_lo < 0.0 && fd_mid < 0.0) {
                    d_lo = mid;
                    fd_lo = fd_mid;
                } else {
                    d_hi = mid;
                }
            }
            let r_ext = 0.5 * (d_lo + d_hi);
            let v_ext = eval_npv_scaled(&scaled, r_ext);
            if v_ext.is_finite() {
                if v_ext.abs() <= zero_tol {
                    record_root(&mut roots, r_ext);
                } else {
                    if prev_v.abs() > zero_tol
                        && ((prev_v > 0.0 && v_ext < 0.0) || (prev_v < 0.0 && v_ext > 0.0))
                    {
                        record_root(&mut roots, bisect_npv_root(&scaled, prev_r, r_ext, prev_v, zero_tol));
                    }
                    if v.abs() > zero_tol
                        && ((v_ext > 0.0 && v < 0.0) || (v_ext < 0.0 && v > 0.0))
                    {
                        record_root(&mut roots, bisect_npv_root(&scaled, r_ext, r, v_ext, zero_tol));
                    }
                }
            }
        }
        if roots.len() > 1 {
            return None;
        }
        prev_r = r;
        prev_v = v;
        prev_d = d;
    }
    if roots.len() == 1 {
        Some(roots[0])
    } else {
        None
    }
}

fn apply_loss_carryforward(ebt: f64, year: usize, carry_years: usize, losses: &mut Vec<(usize, f64)>) -> f64 {
    if carry_years == 0 {
        losses.clear();
        return ebt.max(0.0);
    }
    while let Some(&(y0, _)) = losses.first() {
        if year.saturating_sub(y0) > carry_years {
            losses.remove(0);
        } else {
            break;
        }
    }
    if ebt < 0.0 {
        losses.push((year, -ebt));
        return 0.0;
    }
    let mut rem = ebt;
    while rem > 0.0 && !losses.is_empty() {
        let used = losses[0].1.min(rem);
        rem -= used;
        losses[0].1 -= used;
        if losses[0].1 <= 1e-9 {
            losses.remove(0);
        }
    }
    rem.max(0.0)
}

#[derive(Clone)]
struct OpexTierRs {
    start_year: usize,
    end_year: usize,
    has_override: bool,
    annual_opex: f64,
    opex_per_kw_year: f64,
    opex_pct_capex: f64,
    extra_annual_opex: f64,
    escalate: bool,
}

#[inline]
fn resolve_year_opex_rs(
    year: usize,
    base_annual_opex: f64,
    opex_esc: f64,
    tiers: &[OpexTierRs],
    capex_total: f64,
    dc_kw: f64,
    opex_mult: f64,
) -> f64 {
    let esc_factor = (1.0 + opex_esc).powi((year - 1) as i32);
    let mut base_override: Option<f64> = None;
    let mut extra_sum = 0.0f64;
    for t in tiers {
        if year < t.start_year || year > t.end_year {
            continue;
        }
        let tier_esc = if t.escalate { esc_factor } else { 1.0 };
        if t.has_override {
            let mut amt = t.annual_opex;
            if t.opex_per_kw_year > 0.0 {
                amt += dc_kw * t.opex_per_kw_year;
            }
            if t.opex_pct_capex > 0.0 {
                amt += capex_total * (t.opex_pct_capex / 100.0);
            }
            base_override = Some(amt * tier_esc);
        }
        if t.extra_annual_opex != 0.0 {
            extra_sum += t.extra_annual_opex * tier_esc;
        }
    }
    let raw = match base_override {
        Some(v) => v + extra_sum,
        None => base_annual_opex * esc_factor + extra_sum,
    };
    raw * opex_mult
}

#[derive(Clone, Copy)]
struct TrialOutcome {
    npv: f64,
    irr_pct: f64,       // NaN if unsolvable/multi-root
    lcoe: f64,          // NaN if pv_energy <= 0
    simple_pb: f64,     // NaN if never paid back
    disc_pb: f64,       // NaN if never paid back
    eq_irr_pct: f64,    // NaN if no financing or unsolvable
    min_dscr: f64,      // NaN if no financing / no debt service
    // Sampled factor values for Tornado rank correlation / conditional P10-P90:
    f_yield: f64,
    f_capex: f64,
    f_tariff: f64,
    f_opex: f64,
    f_deg: f64,
    f_disc: f64,
}

fn percentile_sorted(sorted: &[f64], q: f64) -> f64 {
    let n = sorted.len();
    if n == 0 {
        return f64::NAN;
    }
    if n == 1 {
        return sorted[0];
    }
    let pos = q.clamp(0.0, 1.0) * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    if lo == hi {
        sorted[lo]
    } else {
        let frac = pos - (lo as f64);
        sorted[lo] * (1.0 - frac) + sorted[hi] * frac
    }
}

fn summarize_metric(values: &[f64]) -> (usize, f64, f64, f64, f64, f64, f64, f64, f64, f64) {
    let mut valid: Vec<f64> = values.iter().copied().filter(|v| v.is_finite()).collect();
    let n = valid.len();
    if n == 0 {
        return (0, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN);
    }
    valid.sort_by(|a, b| a.total_cmp(b));
    let mean = valid.iter().sum::<f64>() / (n as f64);
    let var = valid.iter().map(|&v| { let d = v - mean; d * d }).sum::<f64>() / (n as f64);
    let std = var.sqrt();
    (
        n,
        mean,
        std,
        percentile_sorted(&valid, 0.05),
        percentile_sorted(&valid, 0.10),
        percentile_sorted(&valid, 0.25),
        percentile_sorted(&valid, 0.50),
        percentile_sorted(&valid, 0.75),
        percentile_sorted(&valid, 0.90),
        percentile_sorted(&valid, 0.95),
    )
}

fn average_ranks(vals: &[f64]) -> Vec<f64> {
    let n = vals.len();
    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by(|&a, &b| vals[a].total_cmp(&vals[b]));
    let mut ranks = vec![0.0f64; n];
    let mut i = 0;
    while i < n {
        let mut j = i + 1;
        while j < n && vals[order[j]] == vals[order[i]] {
            j += 1;
        }
        let avg_rank = 0.5 * ((i + j - 1) as f64) + 1.0;
        for &idx in &order[i..j] {
            ranks[idx] = avg_rank;
        }
        i = j;
    }
    ranks
}

fn spearman_and_decile_npv(factor_vals: &[f64], npv_vals: &[f64], npv_ranks: &[f64]) -> (f64, f64, f64) {
    let n = factor_vals.len();
    if n < 2 {
        return (0.0, f64::NAN, f64::NAN);
    }
    let f_min = factor_vals.iter().copied().fold(f64::INFINITY, f64::min);
    let f_max = factor_vals.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    if (f_max - f_min).abs() <= 1e-15 {
        let mean_npv = npv_vals.iter().sum::<f64>() / (n as f64);
        return (0.0, mean_npv, mean_npv);
    }

    let f_ranks = average_ranks(factor_vals);
    let mean_r = 0.5 * ((n + 1) as f64);
    let mut num = 0.0f64;
    let mut den_f = 0.0f64;
    let mut den_y = 0.0f64;
    for i in 0..n {
        let df = f_ranks[i] - mean_r;
        let dy = npv_ranks[i] - mean_r;
        num += df * dy;
        den_f += df * df;
        den_y += dy * dy;
    }
    let rho = if den_f > 0.0 && den_y > 0.0 {
        (num / (den_f * den_y).sqrt()).clamp(-1.0, 1.0)
    } else {
        0.0
    };

    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by(|&a, &b| factor_vals[a].total_cmp(&factor_vals[b]));
    let decile = (n / 10).max(1);
    let low_mean = order[..decile].iter().map(|&idx| npv_vals[idx]).sum::<f64>() / (decile as f64);
    let high_mean = order[n - decile..].iter().map(|&idx| npv_vals[idx]).sum::<f64>() / (decile as f64);
    (rho, low_mean, high_mean)
}

/// Multi-core `rayon` Monte-Carlo + Tornado sensitivity simulation matching `_compute_cashflow_metrics`.
#[pyfunction]
#[pyo3(signature = (
    trials,
    seed,
    use_triangular,
    yield_std_pct,
    capex_std_pct,
    tariff_std_pct,
    opex_std_pct,
    degradation_std_pp,
    discount_rate_std_pp,
    hurdle_irr_pct,
    min_dscr_threshold,
    life,
    discount_rate_pct,
    deg1_pct,
    deg_ann_pct,
    opex_esc_pct,
    tariff_esc_pct,
    salvage_pct,
    upfront_opex,
    year1_energy_kwh,
    year1_energy_benefit,
    year1_demand_savings,
    capex_total,
    base_fixed_opex,
    base_opex_pct_capex,
    dc_kw,
    replacement_by_year,
    yearly_deg_factors,
    opex_tiers,
    has_vat,
    vat_rate_pct,
    vat_tariff_includes,
    vat_fixed_credit,
    vat_deductible_share,
    vat_surtax_pct,
    opex_input_vat_pct,
    has_cit,
    cit_rate_pct,
    cit_exempt_years,
    cit_half_years,
    cit_dep_years,
    cit_residual_pct,
    cit_carry_years,
    has_financing,
    eq_ratio_pct,
    loan_tenor,
    loan_grace,
    loan_rate_pct,
    equal_payment,
    eq_disc_rate_pct,
    extra_fixed_rev_by_year = None,
    extra_energy_rev_by_year = None,
    covered_merch_rev_by_year = None,
    covered_strike_rev_by_year = None
))]
#[allow(clippy::too_many_arguments)]
pub fn run_monte_carlo_economics_rs(
    py: Python<'_>,
    trials: usize,
    seed: u64,
    use_triangular: bool,
    yield_std_pct: f64,
    capex_std_pct: f64,
    tariff_std_pct: f64,
    opex_std_pct: f64,
    degradation_std_pp: f64,
    discount_rate_std_pp: f64,
    hurdle_irr_pct: Option<f64>,
    min_dscr_threshold: f64,
    life: usize,
    discount_rate_pct: f64,
    deg1_pct: f64,
    deg_ann_pct: f64,
    opex_esc_pct: f64,
    tariff_esc_pct: f64,
    salvage_pct: f64,
    upfront_opex: f64,
    year1_energy_kwh: f64,
    year1_energy_benefit: f64,
    year1_demand_savings: f64,
    capex_total: f64,
    base_fixed_opex: f64,
    base_opex_pct_capex: f64,
    dc_kw: f64,
    replacement_by_year: Vec<f64>,
    yearly_deg_factors: Option<Vec<f64>>,
    opex_tiers: Vec<(usize, usize, bool, f64, f64, f64, f64, bool)>,
    has_vat: bool,
    vat_rate_pct: f64,
    vat_tariff_includes: bool,
    vat_fixed_credit: Option<f64>,
    vat_deductible_share: Option<f64>,
    vat_surtax_pct: f64,
    opex_input_vat_pct: f64,
    has_cit: bool,
    cit_rate_pct: f64,
    cit_exempt_years: usize,
    cit_half_years: usize,
    cit_dep_years: usize,
    cit_residual_pct: f64,
    cit_carry_years: usize,
    has_financing: bool,
    eq_ratio_pct: f64,
    loan_tenor: usize,
    loan_grace: usize,
    loan_rate_pct: f64,
    equal_payment: bool,
    eq_disc_rate_pct: Option<f64>,
    extra_fixed_rev_by_year: Option<Vec<f64>>,
    extra_energy_rev_by_year: Option<Vec<f64>>,
    covered_merch_rev_by_year: Option<Vec<f64>>,
    covered_strike_rev_by_year: Option<Vec<f64>>,
) -> PyResult<Py<PyDict>> {
    if trials == 0 || trials > 100_000 {
        return Err(PyValueError::new_err("trials must be in 1..=100000"));
    }
    if life == 0 || life > 100 {
        return Err(PyValueError::new_err("life must be in 1..=100"));
    }
    if replacement_by_year.len() != life + 1 {
        return Err(PyValueError::new_err(
            "replacement_by_year must have length life + 1",
        ));
    }
    if let Some(ref ydf) = yearly_deg_factors {
        if ydf.len() != life + 1 {
            return Err(PyValueError::new_err(
                "yearly_deg_factors must have length life + 1",
            ));
        }
        if ydf.iter().any(|v| !v.is_finite()) {
            return Err(PyValueError::new_err("yearly_deg_factors must be finite"));
        }
    }
    if let Some(ref ef) = extra_fixed_rev_by_year {
        if ef.len() != life + 1 || ef.iter().any(|v| !v.is_finite()) {
            return Err(PyValueError::new_err(
                "extra_fixed_rev_by_year must have length life + 1 and be finite",
            ));
        }
    }
    if let Some(ref ee) = extra_energy_rev_by_year {
        if ee.len() != life + 1 || ee.iter().any(|v| !v.is_finite()) {
            return Err(PyValueError::new_err(
                "extra_energy_rev_by_year must have length life + 1 and be finite",
            ));
        }
    }
    if let Some(ref cm) = covered_merch_rev_by_year {
        if cm.len() != life + 1 || cm.iter().any(|v| !v.is_finite()) {
            return Err(PyValueError::new_err(
                "covered_merch_rev_by_year must have length life + 1 and be finite",
            ));
        }
    }
    if let Some(ref cs) = covered_strike_rev_by_year {
        if cs.len() != life + 1 || cs.iter().any(|v| !v.is_finite()) {
            return Err(PyValueError::new_err(
                "covered_strike_rev_by_year must have length life + 1 and be finite",
            ));
        }
    }
    let scalars_ok = [
        yield_std_pct,
        capex_std_pct,
        tariff_std_pct,
        opex_std_pct,
        degradation_std_pp,
        discount_rate_std_pp,
        min_dscr_threshold,
        discount_rate_pct,
        deg1_pct,
        deg_ann_pct,
        opex_esc_pct,
        tariff_esc_pct,
        salvage_pct,
        upfront_opex,
        year1_energy_kwh,
        year1_energy_benefit,
        year1_demand_savings,
        capex_total,
        base_fixed_opex,
        base_opex_pct_capex,
        dc_kw,
        vat_rate_pct,
        vat_surtax_pct,
        opex_input_vat_pct,
        cit_rate_pct,
        cit_residual_pct,
        eq_ratio_pct,
        loan_rate_pct,
    ]
    .iter()
    .all(|v| v.is_finite())
        && hurdle_irr_pct.is_none_or(|v| v.is_finite())
        && vat_fixed_credit.is_none_or(|v| v.is_finite())
        && vat_deductible_share.is_none_or(|v| v.is_finite())
        && eq_disc_rate_pct.is_none_or(|v| v.is_finite())
        && replacement_by_year.iter().all(|v| v.is_finite());
    if !scalars_ok {
        return Err(PyValueError::new_err("all numeric Monte-Carlo inputs must be finite"));
    }

    let tiers_rs: Vec<OpexTierRs> = opex_tiers
        .into_iter()
        .map(|t| OpexTierRs {
            start_year: t.0,
            end_year: t.1,
            has_override: t.2,
            annual_opex: t.3,
            opex_per_kw_year: t.4,
            opex_pct_capex: t.5,
            extra_annual_opex: t.6,
            escalate: t.7,
        })
        .collect();

    let deg1 = deg1_pct / 100.0;
    let deg_ann_base = deg_ann_pct / 100.0;
    let opex_esc = opex_esc_pct / 100.0;
    let tariff_esc = tariff_esc_pct / 100.0;
    let salvage_r = salvage_pct / 100.0;
    let vat_r = if has_vat { vat_rate_pct / 100.0 } else { 0.0 };
    let vat_surtax_r = if has_vat { vat_surtax_pct / 100.0 } else { 0.0 };
    let opex_vat_r = if has_vat { opex_input_vat_pct / 100.0 } else { 0.0 };
    let cit_r = if has_cit { cit_rate_pct / 100.0 } else { 0.0 };
    let cit_res_r = if has_cit { cit_residual_pct / 100.0 } else { 0.0 };
    let eq_ratio = eq_ratio_pct / 100.0;
    let loan_r = loan_rate_pct / 100.0;
    let repay_years = loan_tenor.saturating_sub(loan_grace).max(1);

    let y_std = yield_std_pct / 100.0;
    let c_std = capex_std_pct / 100.0;
    let t_std = tariff_std_pct / 100.0;
    let o_std = opex_std_pct / 100.0;
    let d_std = degradation_std_pp / 100.0;
    let r_std = discount_rate_std_pp / 100.0;

    let outcomes: Vec<TrialOutcome> = py.allow_threads(|| {
        (0..trials)
            .into_par_iter()
            .map(|trial_idx| {
                // Strictly disjoint 16-draw SplitMix64 blocks per trial (each trial uses <= 6 draws).
                let mut state = seed.wrapping_add(
                    (trial_idx as u64)
                        .wrapping_mul(16)
                        .wrapping_mul(0x9E37_79B9_7F4A_7C15),
                );

                let (z_yield, z_capex, z_tariff, z_opex, z_deg, z_disc) = if use_triangular {
                    (
                        triangular_zero_mean(&mut state, y_std),
                        triangular_zero_mean(&mut state, c_std),
                        triangular_zero_mean(&mut state, t_std),
                        triangular_zero_mean(&mut state, o_std),
                        triangular_zero_mean(&mut state, d_std),
                        triangular_zero_mean(&mut state, r_std),
                    )
                } else {
                    let (n0, n1) = normal_pair(&mut state);
                    let (n2, n3) = normal_pair(&mut state);
                    let (n4, n5) = normal_pair(&mut state);
                    (
                        n0 * y_std,
                        n1 * c_std,
                        n2 * t_std,
                        n3 * o_std,
                        n4 * d_std,
                        n5 * r_std,
                    )
                };

                let yield_mult = (1.0 + z_yield).max(0.1);
                let capex_mult = (1.0 + z_capex).max(0.1);
                let tariff_mult = (1.0 + z_tariff).max(0.1);
                let opex_mult = (1.0 + z_opex).max(0.1);
                let deg_ann = (deg_ann_base + z_deg).clamp(0.0, 0.25);
                let disc_r = ((discount_rate_pct / 100.0) + z_disc).clamp(-0.5, 1.0);
                let eq_disc_r = match eq_disc_rate_pct {
                    Some(v) => ((v / 100.0) + z_disc).clamp(-0.5, 1.0),
                    None => disc_r,
                };
                let _ = eq_disc_r; // reserved for future equity NPV reporting

                let capex_t = capex_total * capex_mult;
                let base_annual_opex_t = base_fixed_opex + capex_t * (base_opex_pct_capex / 100.0);
                let y1_energy_t = year1_energy_kwh * yield_mult;
                let y1_energy_ben_t = year1_energy_benefit * yield_mult * tariff_mult;
                let y1_demand_t = year1_demand_savings * tariff_mult;

                let initial_input_vat_credit = if !has_vat {
                    0.0
                } else if let Some(fc) = vat_fixed_credit {
                    fc * capex_mult
                } else if let Some(share) = vat_deductible_share {
                    if vat_r > 0.0 {
                        capex_t * share * (vat_r / (1.0 + vat_r))
                    } else {
                        0.0
                    }
                } else {
                    0.0
                };
                let mut vat_credit_rem = initial_input_vat_credit;
                let depreciable_base = (capex_t - initial_input_vat_credit).max(0.0);
                let annual_dep = if has_cit && cit_dep_years > 0 {
                    depreciable_base * (1.0 - cit_res_r) / (cit_dep_years as f64)
                } else {
                    0.0
                };

                let mut proj_losses: Vec<(usize, f64)> = Vec::new();
                let mut eq_losses: Vec<(usize, f64)> = Vec::new();

                let (debt_principal_init, equity_investment, level_annuity, mut debt_balance) =
                    if has_financing {
                        let dp = capex_t * (1.0 - eq_ratio);
                        let eq_inv = capex_t * eq_ratio + upfront_opex * opex_mult;
                        let ann = if equal_payment && dp > 0.0 {
                            if loan_r > 0.0 {
                                dp * loan_r / (1.0 - (1.0 + loan_r).powi(-(repay_years as i32)))
                            } else {
                                dp / (repay_years as f64)
                            }
                        } else {
                            0.0
                        };
                        (dp, eq_inv, ann, dp)
                    } else {
                        (0.0, 0.0, 0.0, 0.0)
                    };

                let initial_outflow = capex_t + upfront_opex * opex_mult;
                let mut primary_cfs = Vec::with_capacity(life + 1);
                primary_cfs.push(-initial_outflow);
                let mut equity_cfs = Vec::with_capacity(if has_financing { life + 1 } else { 0 });
                if has_financing {
                    equity_cfs.push(-equity_investment);
                }

                let mut cum_nom = -initial_outflow;
                let mut cum_disc = -initial_outflow;
                let mut simple_pb = if initial_outflow == 0.0 { 0.0 } else { f64::NAN };
                let mut disc_pb = if initial_outflow == 0.0 { 0.0 } else { f64::NAN };
                let mut pv_costs = initial_outflow;
                let mut pv_energy = 0.0f64;
                let mut npv = -initial_outflow;
                let mut min_dscr = f64::INFINITY;
                let mut has_dscr = false;

                for year in 1..=life {
                    let deg_factor = match yearly_deg_factors {
                        Some(ref ydf) => {
                            let base_f = ydf[year];
                            if z_deg != 0.0 && year > 1 {
                                let ratio = ((1.0 - deg_ann) / (1.0 - deg_ann_base).max(1e-9))
                                    .powi((year - 1) as i32);
                                (base_f * ratio).clamp(0.0, 1.5)
                            } else {
                                base_f
                            }
                        }
                        None => (1.0 - deg1) * (1.0 - deg_ann).powi((year - 1) as i32),
                    };

                    let energy_y = y1_energy_t * deg_factor;
                    let base_deg_factor = match yearly_deg_factors {
                        Some(ref ydf) => ydf[year],
                        None => (1.0 - deg1) * (1.0 - deg_ann_base).powi((year - 1) as i32),
                    };
                    let deg_ratio = if base_deg_factor > 1e-12 {
                        deg_factor / base_deg_factor
                    } else {
                        0.0
                    };
                    let esc_m = (1.0 + tariff_esc).powi((year - 1) as i32);
                    let extra_fix_y = extra_fixed_rev_by_year.as_ref().map_or(0.0, |v| v[year]);
                    let extra_eng_y = extra_energy_rev_by_year.as_ref().map_or(0.0, |v| {
                        v[year] * yield_mult * deg_ratio
                    });
                    let cfd_hedge_y = match (&covered_merch_rev_by_year, &covered_strike_rev_by_year) {
                        (Some(cm), Some(cs)) => (cs[year] - cm[year] * tariff_mult * esc_m) * yield_mult * deg_ratio,
                        _ => 0.0,
                    };
                    let gross_y = (y1_energy_ben_t * deg_factor + y1_demand_t) * esc_m
                        + extra_fix_y
                        + extra_eng_y
                        + cfd_hedge_y;
                    let opex_y = resolve_year_opex_rs(
                        year,
                        base_annual_opex_t,
                        opex_esc,
                        &tiers_rs,
                        capex_t,
                        dc_kw,
                        opex_mult,
                    );
                    let rep_y = replacement_by_year[year] * capex_mult;
                    let salvage_y = if year == life { capex_t * salvage_r } else { 0.0 };

                    let (rev_ex_vat, opex_ex_vat, vat_payable, vat_surtax, cash_in_y) = if has_vat {
                        let (rev_ex, out_vat) = if vat_tariff_includes {
                            let r_ex = gross_y / (1.0 + vat_r);
                            (r_ex, gross_y - r_ex)
                        } else {
                            (gross_y, gross_y * vat_r)
                        };
                        let opex_in_vat = if opex_vat_r > 0.0 {
                            opex_y * (opex_vat_r / (1.0 + opex_vat_r))
                        } else {
                            0.0
                        };
                        let opex_ex = opex_y - opex_in_vat;
                        let net_vat_before = out_vat - opex_in_vat;
                        let vat_pay = if net_vat_before > 0.0 {
                            let used = vat_credit_rem.min(net_vat_before);
                            vat_credit_rem = (vat_credit_rem - used).max(0.0);
                            net_vat_before - used
                        } else {
                            vat_credit_rem += -net_vat_before;
                            0.0
                        };
                        (rev_ex, opex_ex, vat_pay, vat_pay * vat_surtax_r, rev_ex + out_vat)
                    } else {
                        (gross_y, opex_y, 0.0, 0.0, gross_y)
                    };

                    let (interest_y, debt_service_y) = if has_financing
                        && year <= loan_tenor
                        && debt_balance > 1e-9
                    {
                        let intr = debt_balance * loan_r;
                        let princ = if year == life {
                            debt_balance
                        } else if year <= loan_grace {
                            0.0
                        } else if !equal_payment {
                            debt_balance.min(debt_principal_init / (repay_years as f64))
                        } else {
                            debt_balance.min((level_annuity - intr).max(0.0))
                        };
                        debt_balance = (debt_balance - princ).max(0.0);
                        (intr, princ + intr)
                    } else {
                        (0.0, 0.0)
                    };

                    let dep_y = if has_cit && year <= cit_dep_years {
                        annual_dep
                    } else {
                        0.0
                    };
                    let (cit_proj_y, cit_eq_y) = if has_cit {
                        let eff_r = if year <= cit_exempt_years {
                            0.0
                        } else if year <= cit_exempt_years + cit_half_years {
                            0.5 * cit_r
                        } else {
                            cit_r
                        };
                        let ebit_proj = rev_ex_vat - opex_ex_vat - vat_surtax - dep_y;
                        let cp = apply_loss_carryforward(ebit_proj, year, cit_carry_years, &mut proj_losses)
                            * eff_r;
                        let ce = if has_financing {
                            apply_loss_carryforward(
                                ebit_proj - interest_y,
                                year,
                                cit_carry_years,
                                &mut eq_losses,
                            ) * eff_r
                        } else {
                            cp
                        };
                        (cp, ce)
                    } else {
                        (0.0, 0.0)
                    };

                    let pre_tax_y = cash_in_y - opex_y - vat_payable - vat_surtax - rep_y + salvage_y;
                    let net_y = if has_cit { pre_tax_y - cit_proj_y } else { pre_tax_y };

                    let disc_factor = 1.0 / (1.0 + disc_r).powi(year as i32);
                    let disc_net_y = net_y * disc_factor;
                    let prev_nom = cum_nom;
                    let prev_disc = cum_disc;
                    cum_nom += net_y;
                    cum_disc += disc_net_y;
                    npv += disc_net_y;

                    if simple_pb.is_nan() && prev_nom < 0.0 && cum_nom >= 0.0 && net_y > 0.0 {
                        simple_pb = ((year - 1) as f64) + (-prev_nom / net_y);
                    }
                    if disc_pb.is_nan() && prev_disc < 0.0 && cum_disc >= 0.0 && disc_net_y > 0.0 {
                        disc_pb = ((year - 1) as f64) + (-prev_disc / disc_net_y);
                    }
                    pv_costs += (opex_y + rep_y - salvage_y) * disc_factor;
                    pv_energy += energy_y * disc_factor;
                    primary_cfs.push(net_y);

                    if has_financing {
                        let cfads_y = pre_tax_y - cit_eq_y;
                        equity_cfs.push(cfads_y - debt_service_y);
                        if debt_service_y > 1e-9 {
                            let d = cfads_y / debt_service_y;
                            if d < min_dscr {
                                min_dscr = d;
                            }
                            has_dscr = true;
                        }
                    }
                }

                let irr_pct = resolve_irr_fast(&primary_cfs)
                    .map(|v| v * 100.0)
                    .unwrap_or(f64::NAN);
                let lcoe = if pv_energy > 0.0 {
                    pv_costs / pv_energy
                } else {
                    f64::NAN
                };
                let eq_irr_pct = if has_financing {
                    resolve_irr_fast(&equity_cfs)
                        .map(|v| v * 100.0)
                        .unwrap_or(f64::NAN)
                } else {
                    f64::NAN
                };

                TrialOutcome {
                    npv,
                    irr_pct,
                    lcoe,
                    simple_pb,
                    disc_pb,
                    eq_irr_pct,
                    min_dscr: if has_dscr { min_dscr } else { f64::NAN },
                    f_yield: yield_mult,
                    f_capex: capex_mult,
                    f_tariff: tariff_mult,
                    f_opex: opex_mult,
                    f_deg: deg_ann * 100.0,
                    f_disc: disc_r * 100.0,
                }
            })
            .collect()
    });

    let npvs: Vec<f64> = outcomes.iter().map(|o| o.npv).collect();
    let irrs: Vec<f64> = outcomes.iter().map(|o| o.irr_pct).collect();
    let lcoes: Vec<f64> = outcomes.iter().map(|o| o.lcoe).collect();
    let spbs: Vec<f64> = outcomes.iter().map(|o| o.simple_pb).collect();
    let dpbs: Vec<f64> = outcomes.iter().map(|o| o.disc_pb).collect();
    let eq_irrs: Vec<f64> = outcomes.iter().map(|o| o.eq_irr_pct).collect();
    let dscrs: Vec<f64> = outcomes.iter().map(|o| o.min_dscr).collect();

    let n_f = trials as f64;
    let npv_pos_pct = (npvs.iter().filter(|&&v| v > 0.0).count() as f64) * 100.0 / n_f;
    let irr_above_disc_pct = (outcomes
        .iter()
        .filter(|o| o.irr_pct.is_finite() && o.irr_pct > o.f_disc + 1e-6)
        .count() as f64)
        * 100.0
        / n_f;
    let irr_above_hurdle_pct = hurdle_irr_pct.map(|h| {
        (irrs.iter().filter(|&&v| v.is_finite() && v >= h - 1e-6).count() as f64) * 100.0 / n_f
    });
    let dscr_ok_pct = if has_financing {
        let valid_cnt = dscrs.iter().filter(|&&v| v.is_finite()).count();
        if valid_cnt > 0 {
            Some(
                (dscrs
                    .iter()
                    .filter(|&&v| v.is_finite() && v >= min_dscr_threshold - 1e-6)
                    .count() as f64)
                    * 100.0
                    / (valid_cnt as f64),
            )
        } else {
            None
        }
    } else {
        None
    };

    let npv_ranks = average_ranks(&npvs);
    let factor_series: [(&str, Vec<f64>); 6] = [
        ("yield", outcomes.iter().map(|o| o.f_yield).collect()),
        ("capex", outcomes.iter().map(|o| o.f_capex).collect()),
        ("tariff", outcomes.iter().map(|o| o.f_tariff).collect()),
        ("opex", outcomes.iter().map(|o| o.f_opex).collect()),
        ("degradation", outcomes.iter().map(|o| o.f_deg).collect()),
        ("discount_rate", outcomes.iter().map(|o| o.f_disc).collect()),
    ];

    let mut raw_tornado: Vec<(&str, f64, f64, f64)> = Vec::with_capacity(6);
    let mut sq_sum = 0.0f64;
    for (name, series) in &factor_series {
        let (rho, low_m, high_m) = spearman_and_decile_npv(series, &npvs, &npv_ranks);
        sq_sum += rho * rho;
        raw_tornado.push((name, rho, low_m, high_m));
    }
    raw_tornado.sort_by(|a, b| b.1.abs().total_cmp(&a.1.abs()));

    let tornado_list: Vec<(String, f64, f64, f64, f64)> = raw_tornado
        .into_iter()
        .map(|(name, rho, low_m, high_m)| {
            let share = if sq_sum > 1e-15 {
                (rho * rho / sq_sum) * 100.0
            } else {
                0.0
            };
            (name.to_string(), rho, share, low_m, high_m)
        })
        .collect();

    let out = PyDict::new(py);
    out.set_item("npv", summarize_metric(&npvs))?;
    out.set_item("irr_pct", summarize_metric(&irrs))?;
    out.set_item("lcoe", summarize_metric(&lcoes))?;
    out.set_item("simple_payback_years", summarize_metric(&spbs))?;
    out.set_item("discounted_payback_years", summarize_metric(&dpbs))?;
    if has_financing {
        out.set_item("equity_irr_pct", summarize_metric(&eq_irrs))?;
        out.set_item("min_dscr", summarize_metric(&dscrs))?;
    }
    out.set_item("npv_positive_pct", npv_pos_pct)?;
    out.set_item("irr_above_discount_rate_pct", irr_above_disc_pct)?;
    out.set_item("irr_above_hurdle_pct", irr_above_hurdle_pct)?;
    out.set_item("min_dscr_above_threshold_pct", dscr_ok_pct)?;
    out.set_item("tornado_npv", tornado_list)?;
    Ok(out.unbind())
}
