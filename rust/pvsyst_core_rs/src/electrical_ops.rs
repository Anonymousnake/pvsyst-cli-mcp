//! Rust Electrical Physics & O&M Diagnostics Kernels (v0.39.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact 1:1 parity with pure-Python fallbacks:
//! 1. `solve_pan_stc_mpp_rs` & `evaluate_single_diode_matrix_rs`: PVsyst 3-point single-diode
//!    STC MPP solver & `rayon`-parallel `(G, T_cell)` IEC 61853 operating-point matrix evaluator.
//! 2. `simulate_transformer_thermal_ageing_rs`: IEC 60076-7:2018 analytical exponential
//!    top-oil & winding hot-spot thermal ageing, insulation life loss & overload headroom solver.
//! 3. `diagnose_scada_iec61724_rs`: `rayon`-parallel IEC 61724-1:2021 multi-inverter SCADA QA,
//!    temperature-corrected PR, irradiance-weighted availability, soiling drift & peer-MAD fault diagnosis.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const K_BOLTZMANN: f64 = 1.380649e-23;
const Q_ELECTRON: f64 = 1.602176634e-19;
const T_STC_K: f64 = 298.15;
const VT_CELL_STC: f64 = (K_BOLTZMANN * T_STC_K) / Q_ELECTRON;

/// Solve PVsyst's 3-point one-diode model at STC (1000 W/m^2, 25 C) for true `(vmp_stc, imp_stc, gamma)`.
/// Matches `energy/dc.py:_solve_pan_stc_mpp` to `< 1e-12`.
#[pyfunction]
pub fn solve_pan_stc_mpp_rs(
    isc: f64,
    voc: f64,
    imp: f64,
    vmp: f64,
    ncels: f64,
    rs: f64,
    rsh: f64,
) -> PyResult<Option<(f64, f64, f64)>> {
    if !(isc.is_finite()
        && voc.is_finite()
        && imp.is_finite()
        && vmp.is_finite()
        && ncels.is_finite()
        && rs.is_finite()
        && rsh.is_finite())
    {
        return Ok(None);
    }
    if ncels < 1.0 || !(imp > 0.0 && imp < isc) || !(vmp > 0.0 && vmp < voc) || rs < 0.0 || rsh <= 0.0 {
        return Ok(None);
    }

    let diode_eval = |gamma: f64| -> Option<(f64, f64, f64, f64)> {
        let vt = gamma * ncels * VT_CELL_STC;
        if vt <= 0.0 {
            return None;
        }
        let denom = (voc / vt).min(700.0).exp() - ((isc * rs) / vt).min(700.0).exp();
        if denom <= 0.0 {
            return None;
        }
        let i0 = (isc * (1.0 + rs / rsh) - voc / rsh) / denom;
        if i0 <= 0.0 || !i0.is_finite() {
            return None;
        }
        let il = i0 * ((voc / vt).min(700.0).exp() - 1.0) + voc / rsh;
        let res = il - i0 * (((vmp + imp * rs) / vt).min(700.0).exp() - 1.0) - (vmp + imp * rs) / rsh - imp;
        Some((res, i0, il, vt))
    };

    let (lo, hi, steps) = (0.4_f64, 3.5_f64, 120usize);
    let mut prev_g = lo;
    let mut prev = diode_eval(lo);
    let mut bracket: Option<(f64, f64, f64)> = None;
    for step in 1..=steps {
        let g = lo + (hi - lo) * ((step as f64) / (steps as f64));
        if let Some(cur) = diode_eval(g) {
            if let Some(p) = prev {
                if p.0 == 0.0 || (p.0 < 0.0) != (cur.0 < 0.0) {
                    bracket = Some((prev_g, g, p.0));
                    break;
                }
            }
            prev_g = g;
            prev = Some(cur);
        }
    }
    let (mut a, mut b, mut fa) = match bracket {
        Some(br) => br,
        None => return Ok(None),
    };
    for _ in 0..80 {
        let mid = 0.5 * (a + b);
        match diode_eval(mid) {
            None => break,
            Some(res) => {
                if res.0 == 0.0 {
                    a = mid;
                    b = mid;
                    break;
                }
                if (fa < 0.0) == (res.0 < 0.0) {
                    a = mid;
                    fa = res.0;
                } else {
                    b = mid;
                }
            }
        }
    }
    let gamma = 0.5 * (a + b);
    let (_, i0, il, vt) = match diode_eval(gamma) {
        Some(s) => s,
        None => return Ok(None),
    };

    let current_at = |v: f64| -> f64 {
        let mut i = (isc * (1.0 - (v / voc).max(0.0).powi(4))).max(0.0);
        for _ in 0..50 {
            let exp_val = ((v + i * rs) / vt).min(700.0).exp();
            let f = il - i0 * (exp_val - 1.0) - (v + i * rs) / rsh - i;
            let df = -i0 * exp_val * (rs / vt) - rs / rsh - 1.0;
            let step = f / df;
            i -= step;
            if step.abs() < 1e-12 {
                break;
            }
        }
        i.max(0.0)
    };

    let (v_lo, v_hi, scan_n) = (0.45 * voc, 0.98 * voc, 200usize);
    let mut best_idx = 0usize;
    let mut best_p = f64::NEG_INFINITY;
    for k in 0..=scan_n {
        let vk = v_lo + (v_hi - v_lo) * ((k as f64) / (scan_n as f64));
        let pk = vk * current_at(vk);
        if pk > best_p {
            best_p = pk;
            best_idx = k;
        }
    }
    let mut left = v_lo + (v_hi - v_lo) * ((best_idx.saturating_sub(2) as f64) / (scan_n as f64));
    let mut right = v_lo + (v_hi - v_lo) * (((best_idx + 2).min(scan_n) as f64) / (scan_n as f64));
    let phi = (5.0_f64.sqrt() - 1.0) * 0.5;
    let mut c = right - phi * (right - left);
    let mut d = left + phi * (right - left);
    let mut fc = c * current_at(c);
    let mut fd = d * current_at(d);
    for _ in 0..60 {
        if fc > fd {
            right = d;
            d = c;
            fd = fc;
            c = right - phi * (right - left);
            fc = c * current_at(c);
        } else {
            left = c;
            c = d;
            fc = fd;
            d = left + phi * (right - left);
            fd = d * current_at(d);
        }
    }
    let v_peak = 0.5 * (left + right);
    let i_peak = current_at(v_peak);
    if v_peak.is_finite() && i_peak.is_finite() && v_peak > 0.0 && i_peak > 0.0 {
        Ok(Some((v_peak, i_peak, gamma)))
    } else {
        Ok(None)
    }
}

/// `rayon`-parallel single-diode operating-point matrix evaluator over `(G_Wm2, T_cell_C)` pairs.
/// Uses PVsyst's irradiance-dependent exponential shunt resistance `Rp(G)` and constant silicon `E_g = 1.12 eV`.
/// Returns `(pmp_w, vmp_v, imp_a, voc_v, isc_a)` per condition.
#[pyfunction]
#[pyo3(signature = (
    isc_ref, voc_ref, rs, rsh, gamma, mu_isc_a_per_c, mu_gamma, ncels, conditions,
    rp_0=None, rp_exp=5.5
))]
#[allow(clippy::too_many_arguments)]
pub fn evaluate_single_diode_matrix_rs(
    py: Python<'_>,
    isc_ref: f64,
    voc_ref: f64,
    rs: f64,
    rsh: f64,
    gamma: f64,
    mu_isc_a_per_c: f64,
    mu_gamma: f64,
    ncels: f64,
    conditions: Vec<(f64, f64)>,
    rp_0: Option<f64>,
    rp_exp: f64,
) -> PyResult<Vec<(f64, f64, f64, f64, f64)>> {
    let rp0_val = rp_0.unwrap_or(rsh * 4.0);
    if !(isc_ref.is_finite() && isc_ref > 0.0
        && voc_ref.is_finite() && voc_ref > 0.0
        && rs.is_finite() && rs >= 0.0
        && rsh.is_finite() && rsh > 0.0
        && rp0_val.is_finite() && rp0_val >= rsh
        && rp_exp.is_finite() && (0.0..=20.0).contains(&rp_exp)
        && gamma.is_finite() && (0.4..=3.5).contains(&gamma)
        && mu_isc_a_per_c.is_finite()
        && mu_gamma.is_finite()
        && ncels.is_finite() && ncels >= 1.0)
    {
        return Err(PyValueError::new_err("Invalid single-diode reference parameters"));
    }
    for (ci, &(g, tc)) in conditions.iter().enumerate() {
        if !(g.is_finite() && g >= 0.0 && tc.is_finite() && (-80.0..=150.0).contains(&tc)) {
            return Err(PyValueError::new_err(format!("Invalid (G, T_cell) condition at index {ci}")));
        }
    }
    let vt_ref = gamma * ncels * VT_CELL_STC;
    let denom_ref = (voc_ref / vt_ref).min(700.0).exp() - ((isc_ref * rs) / vt_ref).min(700.0).exp();
    let i0_ref = (isc_ref * (1.0 + rs / rsh) - voc_ref / rsh) / denom_ref;
    if !(i0_ref.is_finite() && i0_ref > 0.0) {
        return Err(PyValueError::new_err("Inconsistent reference parameters: non-positive I0_ref"));
    }
    let il_ref = i0_ref * ((voc_ref / vt_ref).min(700.0).exp() - 1.0) + voc_ref / rsh;
    let flat_rp = rp_exp <= 1e-9;
    let rp_base = if flat_rp {
        rsh
    } else {
        (rsh - rp0_val * (-rp_exp).exp()) / (1.0 - (-rp_exp).exp())
    };

    Ok(py.allow_threads(move || {
        let phi = (5.0_f64.sqrt() - 1.0) * 0.5;
        conditions
            .par_iter()
            .map(|&(g, tc)| {
                if g <= 1e-3 {
                    return (0.0, 0.0, 0.0, 0.0, 0.0);
                }
                let t_k = tc + 273.15;
                let gamma_t = (gamma + mu_gamma * (tc - 25.0)).clamp(0.5, 3.0);
                let vt_t = gamma_t * ncels * (K_BOLTZMANN * t_k / Q_ELECTRON);
                // PVsyst documented constant silicon band gap Eg = 1.12 eV
                let eg_ev = 1.12_f64;
                let exp_arg = ((Q_ELECTRON * eg_ev) / (gamma_t * K_BOLTZMANN)) * (1.0 / T_STC_K - 1.0 / t_k);
                let i0_t = i0_ref * (t_k / T_STC_K).powi(3) * exp_arg.clamp(-700.0, 700.0).exp();
                let il_t = ((g / 1000.0) * (il_ref + mu_isc_a_per_c * (tc - 25.0))).max(0.0);
                if il_t <= 1e-12 || !i0_t.is_finite() || i0_t <= 0.0 {
                    return (0.0, 0.0, 0.0, 0.0, 0.0);
                }
                // PVsyst irradiance-dependent exponential shunt resistance Rp(G) (smooth above 1000 W/m^2, flat when rp_exp=0)
                let rsh_g = if flat_rp {
                    rsh
                } else {
                    (rp_base + (rp0_val - rp_base) * (-rp_exp * (g / 1000.0)).exp()).max(1e-3)
                };

                let mut v_lo = 0.0_f64;
                let mut v_hi = (voc_ref * 1.5).max(1.0);
                while il_t - i0_t * ((v_hi / vt_t).min(700.0).exp() - 1.0) - v_hi / rsh_g > 0.0 && v_hi < voc_ref * 4.0 {
                    v_hi *= 1.5;
                }
                for _ in 0..60 {
                    let vm = 0.5 * (v_lo + v_hi);
                    let fv = il_t - i0_t * ((vm / vt_t).min(700.0).exp() - 1.0) - vm / rsh_g;
                    if fv > 0.0 {
                        v_lo = vm;
                    } else {
                        v_hi = vm;
                    }
                    if v_hi - v_lo < 1e-9 {
                        break;
                    }
                }
                let voc_t = 0.5 * (v_lo + v_hi);
                if voc_t <= 1e-6 {
                    return (0.0, 0.0, 0.0, 0.0, 0.0);
                }

                let current_at = |v: f64| -> f64 {
                    let mut i = (il_t * (1.0 - (v / voc_t).max(0.0).powi(4))).max(0.0);
                    for _ in 0..45 {
                        let exp_val = ((v + i * rs) / vt_t).min(700.0).exp();
                        let f = il_t - i0_t * (exp_val - 1.0) - (v + i * rs) / rsh_g - i;
                        let df = -i0_t * exp_val * (rs / vt_t) - rs / rsh_g - 1.0;
                        let step = f / df;
                        i -= step;
                        if step.abs() < 1e-11 {
                            break;
                        }
                    }
                    i.max(0.0)
                };

                let isc_t = current_at(0.0);
                let scan_n = 60usize;
                let mut best_k = 0usize;
                let mut best_p = 0.0_f64;
                for k in 1..scan_n {
                    let vk = voc_t * ((k as f64) / (scan_n as f64));
                    let pk = vk * current_at(vk);
                    if pk > best_p {
                        best_p = pk;
                        best_k = k;
                    }
                }
                let mut left = voc_t * ((best_k.saturating_sub(2) as f64) / (scan_n as f64));
                let mut right = voc_t * (((best_k + 2).min(scan_n) as f64) / (scan_n as f64));
                let mut c = right - phi * (right - left);
                let mut d = left + phi * (right - left);
                let mut fc = c * current_at(c);
                let mut fd = d * current_at(d);
                for _ in 0..45 {
                    if fc > fd {
                        right = d;
                        d = c;
                        fd = fc;
                        c = right - phi * (right - left);
                        fc = c * current_at(c);
                    } else {
                        left = c;
                        c = d;
                        fc = fd;
                        d = left + phi * (right - left);
                        fd = d * current_at(d);
                    }
                }
                let vmp_t = 0.5 * (left + right);
                let imp_t = current_at(vmp_t);
                (vmp_t * imp_t, vmp_t, imp_t, voc_t, isc_t)
            })
            .collect()
    }))
}

/// IEC 60076-7:2018 Table 5 default thermal parameters:
/// `(x, y, k11, k21, k22, tau_o_min, tau_w_min, d_theta_or_k, h_gr_k)`
/// `0=ONAN (medium/large)`, `1=ONAF`, `2=OFAF`, `3=ODAF`, `4=ONAN_DIST (distribution <=2.5 MVA)`.
fn iec60076_7_defaults(cooling_mode: u8) -> (f64, f64, f64, f64, f64, f64, f64, f64, f64) {
    match cooling_mode {
        0 => (0.8, 1.3, 0.5, 2.0, 2.0, 210.0, 10.0, 52.0, 26.0), // ONAN medium/large
        1 => (0.8, 1.3, 0.5, 2.0, 2.0, 150.0, 7.0, 52.0, 26.0),  // ONAF
        2 => (1.0, 1.3, 1.0, 1.3, 1.0, 90.0, 7.0, 56.0, 22.0),   // OFAF
        3 => (1.0, 2.0, 1.0, 1.0, 1.0, 90.0, 7.0, 49.0, 29.0),   // ODAF
        _ => (0.8, 1.6, 1.0, 1.0, 2.0, 180.0, 4.0, 55.0, 23.0),  // ONAN_DIST (IEC Table 5 distribution)
    }
}

#[inline]
fn iec60076_7_ageing_rate(theta_h: f64, insulation_type: u8) -> f64 {
    if insulation_type == 0 {
        // Non-thermally-upgraded Kraft paper (IEC 60076-7 eq. 1): V = 2^((theta_h - 98) / 6)
        2.0_f64.powf(((theta_h - 98.0) / 6.0).clamp(-60.0, 60.0))
    } else {
        // Thermally upgraded paper (IEC 60076-7 eq. 2): V = exp(15000/383 - 15000/(theta_h + 273))
        let tk = (theta_h + 273.0).max(100.0);
        (15000.0 / 383.0 - 15000.0 / tk).clamp(-60.0, 60.0).exp()
    }
}

#[allow(clippy::too_many_arguments)]
fn run_tx_thermal_pass(
    load_kva: &[f64],
    tamb_c: &[f64],
    rated_kva: f64,
    scale_alpha: f64,
    dt_min: f64,
    loss_ratio_r: f64,
    x: f64,
    y: f64,
    k11: f64,
    k21: f64,
    k22: f64,
    tau_o: f64,
    tau_w: f64,
    d_theta_or: f64,
    h_gr: f64,
    insulation_type: u8,
    max_hotspot_limit_c: f64,
    record_series: bool,
) -> (f64, f64, f64, f64, f64, f64, f64, Vec<f64>, Vec<f64>) {
    let n = load_kva.len();
    // Sub-step to <= 5 min analytical exponential intervals across full dt_hours <= 24h range
    let n_sub = (dt_min / 5.0).ceil().clamp(1.0, 288.0) as usize;
    let sub_dt = dt_min / (n_sub as f64);
    let sub_dt_h = sub_dt / 60.0;
    let e_o = (-sub_dt / (k11 * tau_o)).exp();
    let e_h1 = (-sub_dt / (k22 * tau_w)).exp();
    let e_h2 = (-sub_dt / (tau_o / k22)).exp();

    let k0 = (load_kva[0].max(0.0) * scale_alpha) / rated_kva;
    let mut theta_o = tamb_c[0] + d_theta_or * ((1.0 + k0 * k0 * loss_ratio_r) / (1.0 + loss_ratio_r)).powf(x);
    let ky0 = k0.powf(y) * h_gr;
    let mut d_h1 = k21 * ky0;
    let mut d_h2 = (k21 - 1.0) * ky0;

    // Cadence-invariant 24-hour thermal warm-up (independent of 5-min vs 1-hr sampling)
    let warm_n = ((24.0 * 60.0 / dt_min).ceil() as usize).clamp(1, n);
    for idx in (n - warm_n)..n {
        let k = (load_kva[idx].max(0.0) * scale_alpha) / rated_kva;
        let d_ult = tamb_c[idx] + d_theta_or * ((1.0 + k * k * loss_ratio_r) / (1.0 + loss_ratio_r)).powf(x);
        let ky = k.powf(y) * h_gr;
        for _ in 0..n_sub {
            theta_o = d_ult + (theta_o - d_ult) * e_o;
            d_h1 = k21 * ky + (d_h1 - k21 * ky) * e_h1;
            d_h2 = (k21 - 1.0) * ky + (d_h2 - (k21 - 1.0) * ky) * e_h2;
        }
    }

    let mut top_oil_out = if record_series { Vec::with_capacity(n) } else { Vec::new() };
    let mut hotspot_out = if record_series { Vec::with_capacity(n) } else { Vec::new() };
    let mut peak_o = f64::NEG_INFINITY;
    let mut peak_h = f64::NEG_INFINITY;
    let mut sum_h = 0.0_f64;
    let mut peak_k = 0.0_f64;
    let mut hrs_110 = 0.0_f64;
    let mut hrs_lim = 0.0_f64;
    let mut sum_v = 0.0_f64;
    let total_sub = (n * n_sub) as f64;

    for idx in 0..n {
        let k = (load_kva[idx].max(0.0) * scale_alpha) / rated_kva;
        if k > peak_k {
            peak_k = k;
        }
        let d_ult = tamb_c[idx] + d_theta_or * ((1.0 + k * k * loss_ratio_r) / (1.0 + loss_ratio_r)).powf(x);
        let ky = k.powf(y) * h_gr;
        let mut theta_h_prev = theta_o + (d_h1 - d_h2);
        let mut theta_h = theta_h_prev;
        for _ in 0..n_sub {
            theta_o = d_ult + (theta_o - d_ult) * e_o;
            d_h1 = k21 * ky + (d_h1 - k21 * ky) * e_h1;
            d_h2 = (k21 - 1.0) * ky + (d_h2 - (k21 - 1.0) * ky) * e_h2;
            theta_h = theta_o + (d_h1 - d_h2);
            let theta_h_mid = 0.5 * (theta_h_prev + theta_h);
            if theta_o > peak_o { peak_o = theta_o; }
            if theta_h > peak_h { peak_h = theta_h; }
            sum_h += theta_h_mid;
            if theta_h_mid > 110.0 { hrs_110 += sub_dt_h; }
            if theta_h_mid > max_hotspot_limit_c { hrs_lim += sub_dt_h; }
            sum_v += iec60076_7_ageing_rate(theta_h_mid, insulation_type);
            theta_h_prev = theta_h;
        }

        if record_series {
            top_oil_out.push(theta_o);
            hotspot_out.push(theta_h);
        }
    }
    (peak_o, peak_h, sum_h / total_sub, peak_k, hrs_110, hrs_lim, sum_v / total_sub, top_oil_out, hotspot_out)
}

/// Return tuple for IEC 60076-7 transformer thermal ageing:
/// `(peak_top_oil_c, peak_hotspot_c, mean_hotspot_c, peak_load_pu, hours_above_110c,
///   hours_above_limit_c, annual_ageing_days, mean_ageing_rate, estimated_thermal_life_years,
///   overload_headroom_pu, top_oil_series_c, hotspot_series_c)`
#[allow(clippy::type_complexity)]
pub type TxThermalResult = (f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, Vec<f64>, Vec<f64>);

/// IEC 60076-7:2018 analytical exponential transformer top-oil & hot-spot thermal ageing simulator.
#[pyfunction]
#[pyo3(signature = (
    load_kva,
    tamb_c,
    rated_kva,
    dt_hours=1.0,
    cooling_mode=0,
    loss_ratio_r=6.0,
    insulation_type=1,
    design_life_years=30.0,
    max_hotspot_limit_c=120.0,
    max_top_oil_limit_c=105.0,
    max_current_pu=None,
    rated_top_oil_rise_k=None,
    rated_hotspot_gradient_k=None,
    k21_override=None,
    phases=3,
    return_series=false
))]
#[allow(clippy::too_many_arguments)]
pub fn simulate_transformer_thermal_ageing_rs(
    py: Python<'_>,
    load_kva: Vec<f64>,
    tamb_c: Vec<f64>,
    rated_kva: f64,
    dt_hours: f64,
    cooling_mode: u8,
    loss_ratio_r: f64,
    insulation_type: u8,
    design_life_years: f64,
    max_hotspot_limit_c: f64,
    max_top_oil_limit_c: f64,
    max_current_pu: Option<f64>,
    rated_top_oil_rise_k: Option<f64>,
    rated_hotspot_gradient_k: Option<f64>,
    k21_override: Option<f64>,
    phases: u8,
    return_series: bool,
) -> PyResult<TxThermalResult> {
    let n = load_kva.len();
    if n == 0 || tamb_c.len() != n {
        return Err(PyValueError::new_err("load_kva and tamb_c must have matching non-zero length"));
    }
    if phases != 1 && phases != 3 {
        return Err(PyValueError::new_err("phases must be 1 or 3"));
    }
    // IEC 60076-7 §3.3 & Table 3: large power transformer is >100 MVA (3-phase) or >33.33 MVA (1-phase)
    let large_cutoff_kva = if phases == 1 { 100_000.0 / 3.0 } else { 100_000.0 };
    let eff_max_cur = max_current_pu.unwrap_or(if rated_kva > large_cutoff_kva { 1.30 } else { 1.50 });
    if !(rated_kva.is_finite() && rated_kva > 0.0
        && dt_hours.is_finite() && dt_hours > 0.0 && dt_hours <= 24.0
        && cooling_mode <= 4
        && loss_ratio_r.is_finite() && loss_ratio_r > 0.0 && loss_ratio_r <= 50.0
        && insulation_type <= 1
        && design_life_years.is_finite() && design_life_years > 0.0 && design_life_years <= 100.0
        && max_hotspot_limit_c.is_finite() && (60.0..=180.0).contains(&max_hotspot_limit_c)
        && max_top_oil_limit_c.is_finite() && (50.0..=140.0).contains(&max_top_oil_limit_c)
        && eff_max_cur.is_finite() && (0.5..=2.5).contains(&eff_max_cur))
    {
        return Err(PyValueError::new_err("Invalid IEC 60076-7 transformer thermal parameter"));
    }
    if let Some(v) = rated_top_oil_rise_k {
        if !(v.is_finite() && (15.0..=90.0).contains(&v)) {
            return Err(PyValueError::new_err("rated_top_oil_rise_k must be in [15, 90] K"));
        }
    }
    if let Some(v) = rated_hotspot_gradient_k {
        if !(v.is_finite() && (5.0..=60.0).contains(&v)) {
            return Err(PyValueError::new_err("rated_hotspot_gradient_k must be in [5, 60] K"));
        }
    }
    if let Some(v) = k21_override {
        if !(v.is_finite() && (1.0..=5.0).contains(&v)) {
            return Err(PyValueError::new_err("k21_override must be in [1.0, 5.0]"));
        }
    }
    for i in 0..n {
        if !(load_kva[i].is_finite() && load_kva[i] >= 0.0) {
            return Err(PyValueError::new_err(format!("Invalid load_kva at step {i}")));
        }
        if !(tamb_c[i].is_finite() && (-80.0..=100.0).contains(&tamb_c[i])) {
            return Err(PyValueError::new_err(format!("Invalid tamb_c at step {i}")));
        }
    }

    Ok(py.allow_threads(move || {
        let (x, y, k11, k21_def, k22, tau_o, tau_w, d_or_def, h_gr_def) = iec60076_7_defaults(cooling_mode);
        let k21 = k21_override.unwrap_or(k21_def);
        let d_theta_or = rated_top_oil_rise_k.unwrap_or(d_or_def);
        let h_gr = rated_hotspot_gradient_k.unwrap_or(h_gr_def);
        let dt_min = dt_hours * 60.0;
        let (peak_o, peak_h, mean_h, peak_k, hrs_110, hrs_lim, mean_v, top_oil_s, hotspot_s) = run_tx_thermal_pass(
            &load_kva, &tamb_c, rated_kva, 1.0, dt_min, loss_ratio_r,
            x, y, k11, k21, k22, tau_o, tau_w, d_theta_or, h_gr, insulation_type, max_hotspot_limit_c, return_series,
        );
        let annual_ageing_days = mean_v * 365.0;
        let est_life = if annual_ageing_days > 1e-9 {
            (design_life_years * 365.0 / annual_ageing_days).min(100.0)
        } else {
            100.0
        };

        // Bisect overload headroom multiplier alpha satisfying ALL IEC 60076-7 compliance limits:
        // peak_top_oil <= max_top_oil_limit_c, peak_hotspot <= max_hotspot_limit_c,
        // peak_load_pu * alpha <= eff_max_cur, AND annual_ageing_days <= 365.0 (mean_v <= 1.0)
        let headroom = if peak_k <= 1e-9 {
            eff_max_cur
        } else {
            let alpha_cur_cap = (eff_max_cur / peak_k).min(5.0);
            let check_ok = |alpha: f64| -> bool {
                let (po, ph, _, _, _, _, mv, _, _) = run_tx_thermal_pass(
                    &load_kva, &tamb_c, rated_kva, alpha, dt_min, loss_ratio_r,
                    x, y, k11, k21, k22, tau_o, tau_w, d_theta_or, h_gr, insulation_type, max_hotspot_limit_c, false,
                );
                po <= max_top_oil_limit_c && ph <= max_hotspot_limit_c && mv <= 1.0
            };
            if !check_ok(0.0) {
                0.0
            } else if check_ok(alpha_cur_cap) {
                alpha_cur_cap
            } else {
                let (mut lo, mut hi) = (0.0_f64, alpha_cur_cap);
                for _ in 0..30 {
                    let mid = 0.5 * (lo + hi);
                    if check_ok(mid) {
                        lo = mid;
                    } else {
                        hi = mid;
                    }
                }
                lo
            }
        };

        let ann_scale = 8760.0 / ((n as f64) * dt_hours);
        (
            peak_o, peak_h, mean_h, peak_k,
            hrs_110 * ann_scale, hrs_lim * ann_scale,
            annual_ageing_days, mean_v, est_life, headroom,
            top_oil_s, hotspot_s,
        )
    }))
}

#[inline]
fn median_slice(vals: &mut [f64]) -> f64 {
    let n = vals.len();
    if n == 0 {
        return 0.0;
    }
    vals.sort_by(|a, b| a.total_cmp(b));
    if n % 2 == 1 {
        vals[n / 2]
    } else {
        0.5 * (vals[n / 2 - 1] + vals[n / 2])
    }
}

/// Per-inverter diagnostic row:
/// `(inv_idx, fault_code, [yield_kwh, specific_yield_kwh_kwp, raw_pr_pct, temp_corr_pr_pct,
///   availability_pct, completeness_pct, clipping_hours, outage_hours, missing_hours,
///   peer_energy_loss_kwh, soiling_rate_pct_per_day, z_score])`
/// Fault codes: `0=healthy`, `1=telemetry_dropout`, `2=outage_or_trip`, `3=severe_clipping`,
/// `4=string_fault_or_derate`, `5=soiling_drift`.
pub type ScadaInverterRow = (usize, u8, [f64; 12]);

/// Site-wide summary + per-inverter rows:
/// `(site_yield_mwh, site_raw_pr_pct, site_temp_corr_pr_pct, site_stc_pr_pct,
///   site_availability_pct, site_completeness_pct, t_mod_avg_c, total_peer_loss_mwh, inv_rows)`
#[allow(clippy::type_complexity)]
pub type ScadaDiagResult = (f64, f64, f64, f64, f64, f64, f64, f64, Vec<ScadaInverterRow>);

/// `rayon`-parallel IEC 61724-1:2021 multi-inverter SCADA QA, PR & automated fault diagnostics.
#[pyfunction]
#[pyo3(signature = (
    poa_wm2,
    tamb_c,
    inv_power_kw,
    inv_rated_dc_kw,
    inv_rated_ac_kw,
    tmod_c=None,
    dt_hours=1.0,
    gamma_p_per_c=-0.0035,
    poa_min_wm2=50.0,
    t_ref_c=None,
    curtailment_limit_kw=None
))]
#[allow(clippy::too_many_arguments)]
pub fn diagnose_scada_iec61724_rs(
    py: Python<'_>,
    poa_wm2: Vec<f64>,
    tamb_c: Vec<f64>,
    inv_power_kw: Vec<Vec<f64>>,
    inv_rated_dc_kw: Vec<f64>,
    inv_rated_ac_kw: Vec<f64>,
    tmod_c: Option<Vec<f64>>,
    dt_hours: f64,
    gamma_p_per_c: f64,
    poa_min_wm2: f64,
    t_ref_c: Option<f64>,
    curtailment_limit_kw: Option<f64>,
) -> PyResult<ScadaDiagResult> {
    let n_h = poa_wm2.len();
    let n_inv = inv_power_kw.len();
    if n_h == 0 || tamb_c.len() != n_h {
        return Err(PyValueError::new_err("poa_wm2 and tamb_c must have matching non-zero length"));
    }
    if n_inv == 0 || inv_rated_dc_kw.len() != n_inv || inv_rated_ac_kw.len() != n_inv {
        return Err(PyValueError::new_err("Inverter arrays must have matching non-zero count"));
    }
    let tref = t_ref_c.unwrap_or(25.0);
    if !(dt_hours.is_finite() && dt_hours > 0.0 && dt_hours <= 24.0
        && gamma_p_per_c.is_finite() && (-0.01..=0.0).contains(&gamma_p_per_c)
        && poa_min_wm2.is_finite() && poa_min_wm2 >= 0.0
        && tref.is_finite() && (-40.0..=85.0).contains(&tref))
    {
        return Err(PyValueError::new_err("Invalid SCADA diagnostic parameter"));
    }
    if let Some(cl) = curtailment_limit_kw {
        if !(cl.is_finite() && cl > 0.0) {
            return Err(PyValueError::new_err("curtailment_limit_kw must be finite and > 0"));
        }
    }
    if let Some(ref tm) = tmod_c {
        if tm.len() != n_h {
            return Err(PyValueError::new_err("tmod_c length must match poa_wm2"));
        }
        for (h, &v) in tm.iter().enumerate() {
            if !v.is_finite() {
                return Err(PyValueError::new_err(format!("Non-finite tmod_c at step {h}")));
            }
        }
    }
    for h in 0..n_h {
        if !(poa_wm2[h].is_finite() && poa_wm2[h] >= 0.0 && tamb_c[h].is_finite()) {
            return Err(PyValueError::new_err(format!("Invalid poa_wm2 or tamb_c at step {h}")));
        }
    }
    for m in 0..n_inv {
        if !(inv_rated_dc_kw[m].is_finite() && inv_rated_dc_kw[m] > 0.0
            && inv_rated_ac_kw[m].is_finite() && inv_rated_ac_kw[m] > 0.0)
        {
            return Err(PyValueError::new_err(format!("Invalid inverter rating at index {m}")));
        }
        if inv_power_kw[m].len() != n_h {
            return Err(PyValueError::new_err(format!("Inverter {m} power series length mismatch")));
        }
        for (h, &p) in inv_power_kw[m].iter().enumerate() {
            if p.is_infinite() {
                return Err(PyValueError::new_err(format!("Infinite power at inverter {m} step {h}")));
            }
        }
    }

    Ok(py.allow_threads(move || {
        // Compute module cell temperature and irradiance-weighted average cell temp T_mod_avg (IEC 61724-1)
        let tmod: Vec<f64> = match tmod_c {
            Some(tm) => tm,
            None => (0..n_h).map(|h| tamb_c[h] + poa_wm2[h] / 29.0).collect(),
        };
        let mut poa_day_sum = 0.0_f64;
        let mut poa_tmod_sum = 0.0_f64;
        let mut daytime_steps = 0usize;
        for h in 0..n_h {
            if poa_wm2[h] > 0.0 && poa_wm2[h] >= poa_min_wm2 {
                poa_day_sum += poa_wm2[h];
                poa_tmod_sum += poa_wm2[h] * tmod[h];
                daytime_steps += 1;
            }
        }
        let t_mod_avg = if poa_day_sum > 1e-6 { poa_tmod_sum / poa_day_sum } else { 25.0 };

        // Optional site-level grid curtailment flag (plant export ceiling below inverter nameplate)
        let site_curtailed: Vec<bool> = match curtailment_limit_kw {
            Some(lim) => (0..n_h)
                .map(|h| {
                    let mut sp = 0.0_f64;
                    for m in 0..n_inv {
                        let p = inv_power_kw[m][h];
                        if !p.is_nan() && p > 0.0 {
                            sp += p;
                        }
                    }
                    sp >= 0.985 * lim
                })
                .collect(),
            None => vec![false; n_h],
        };

        // Fleet peer median specific AC power (kW_ac / kWp_dc) at each daytime step in parallel
        let peer_med_spec: Vec<f64> = (0..n_h)
            .into_par_iter()
            .map(|h| {
                if poa_wm2[h] <= 0.0 || poa_wm2[h] < poa_min_wm2 {
                    return 0.0;
                }
                let mut specs: Vec<f64> = Vec::with_capacity(n_inv);
                for m in 0..n_inv {
                    let p = inv_power_kw[m][h];
                    if !p.is_nan() && p > 0.005 * inv_rated_ac_kw[m] {
                        specs.push(p / inv_rated_dc_kw[m]);
                    }
                }
                if specs.is_empty() { 0.0 } else { median_slice(&mut specs) }
            })
            .collect();

        // Precompute day index per step
        let day_idx: Vec<usize> = (0..n_h).map(|h| (((h as f64) * dt_hours) / 24.0).floor() as usize).collect();
        let max_days = day_idx.last().copied().unwrap_or(0) + 1;

        // Per-inverter parallel KPI + soiling drift computation
        let mut raw_rows: Vec<(usize, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64)> = (0..n_inv)
            .into_par_iter()
            .map(|m| {
                let p_dc = inv_rated_dc_kw[m];
                let p_ac_r = inv_rated_ac_kw[m];
                let series = &inv_power_kw[m];

                let mut e_ac_kwh = 0.0_f64;
                let mut e_ref_raw = 0.0_f64;
                let mut e_ref_tcorr = 0.0_f64;
                let mut e_ref_stc = 0.0_f64;
                let mut poa_avail = 0.0_f64;
                let mut poa_valid = 0.0_f64;
                let mut valid_day_cnt = 0usize;
                let mut clip_hrs = 0.0_f64;
                let mut outage_hrs = 0.0_f64;
                let mut missing_hrs = 0.0_f64;
                let mut peer_loss_kwh = 0.0_f64;

                let mut day_e = vec![0.0_f64; max_days];
                let mut day_ref = vec![0.0_f64; max_days];

                for h in 0..n_h {
                    let g = poa_wm2[h];
                    if g <= 0.0 || g < poa_min_wm2 {
                        continue;
                    }
                    let p_raw = series[h];
                    if p_raw.is_nan() {
                        missing_hrs += dt_hours;
                        continue;
                    }
                    valid_day_cnt += 1;
                    poa_valid += g;
                    let p_pos = p_raw.max(0.0);
                    let e_step = p_pos * dt_hours;
                    let tf_ref = (1.0 + gamma_p_per_c * (tmod[h] - tref)).max(0.2);
                    let tf_stc = (1.0 + gamma_p_per_c * (tmod[h] - 25.0)).max(0.2);
                    let ref_step = p_dc * (g / 1000.0) * dt_hours;

                    e_ac_kwh += e_step;
                    e_ref_raw += ref_step;
                    e_ref_tcorr += ref_step * tf_ref;
                    e_ref_stc += ref_step * tf_stc;

                    let is_clipped = p_pos >= 0.985 * p_ac_r;
                    if p_pos > 0.005 * p_ac_r {
                        poa_avail += g;
                    } else {
                        outage_hrs += dt_hours;
                    }
                    if is_clipped {
                        clip_hrs += dt_hours;
                    }
                    // Cap peer expected power at target inverter's physical AC rating
                    let peer_exp = (peer_med_spec[h] * p_dc).min(p_ac_r);
                    if peer_exp > p_pos {
                        peer_loss_kwh += (peer_exp - p_pos) * dt_hours;
                    }
                    // Exclude AC-clipped and grid-curtailed steps from daily soiling regression (IEC 61724-1 Annex C)
                    if g >= 400.0 && p_pos > 0.005 * p_ac_r && !is_clipped && !site_curtailed[h] {
                        let d = day_idx[h];
                        day_e[d] += e_step;
                        day_ref[d] += ref_step * tf_ref;
                    }
                }

                // Ordinary least squares slope of daily high-irradiance PR_corr (%/day)
                let mut n_d = 0.0_f64;
                let mut sx = 0.0_f64;
                let mut sy = 0.0_f64;
                let mut sxx = 0.0_f64;
                let mut sxy = 0.0_f64;
                for d in 0..max_days {
                    if day_ref[d] > 1e-3 {
                        let x = d as f64;
                        let y = 100.0 * (day_e[d] / day_ref[d]);
                        n_d += 1.0;
                        sx += x;
                        sy += y;
                        sxx += x * x;
                        sxy += x * y;
                    }
                }
                let soil_slope = if n_d >= 7.0 {
                    let denom = n_d * sxx - sx * sx;
                    if denom.abs() > 1e-9 { (n_d * sxy - sx * sy) / denom } else { 0.0 }
                } else {
                    0.0
                };

                let raw_pr = if e_ref_raw > 1e-6 { 100.0 * e_ac_kwh / e_ref_raw } else { 0.0 };
                let tcorr_pr = if e_ref_tcorr > 1e-6 { 100.0 * e_ac_kwh / e_ref_tcorr } else { 0.0 };
                let avail_pct = if poa_valid > 1e-6 { 100.0 * poa_avail / poa_valid } else { 0.0 };
                let comp_pct = if daytime_steps > 0 { 100.0 * (valid_day_cnt as f64) / (daytime_steps as f64) } else { 100.0 };
                let sy_kwh_kwp = e_ac_kwh / p_dc;

                (
                    m, e_ac_kwh, sy_kwh_kwp, raw_pr, tcorr_pr, avail_pct, comp_pct,
                    clip_hrs, outage_hrs, missing_hrs, peer_loss_kwh, soil_slope,
                    e_ref_raw, e_ref_tcorr, e_ref_stc,
                )
            })
            .collect();

        raw_rows.sort_by_key(|r| r.0);

        // Fleet-wide PR median & MAD for peer anomaly z-score
        let mut pr_vals: Vec<f64> = raw_rows.iter().filter(|r| r.6 >= 50.0).map(|r| r.4).collect();
        let fleet_med_pr = if pr_vals.is_empty() { 0.0 } else { median_slice(&mut pr_vals) };
        let mut abs_devs: Vec<f64> = raw_rows.iter().filter(|r| r.6 >= 50.0).map(|r| (r.4 - fleet_med_pr).abs()).collect();
        let mad = if abs_devs.is_empty() { 0.0 } else { median_slice(&mut abs_devs) };
        let robust_sigma = (1.4826 * mad).max(1.5);
        let daytime_hrs = (daytime_steps as f64) * dt_hours;

        let mut site_e_kwh = 0.0_f64;
        let mut site_ref_raw = 0.0_f64;
        let mut site_ref_tcorr = 0.0_f64;
        let mut site_ref_stc = 0.0_f64;
        let mut sum_avail_w = 0.0_f64;
        let mut sum_comp_w = 0.0_f64;
        let mut sum_dc_w = 0.0_f64;
        let mut total_loss_kwh = 0.0_f64;

        let mut inv_rows: Vec<ScadaInverterRow> = Vec::with_capacity(n_inv);
        for &(m, e_ac, sy_v, raw_pr, tcorr_pr, avail, comp, clip_h, out_h, miss_h, loss_kwh, soil, rr, rt, rs) in &raw_rows {
            let dc_w = inv_rated_dc_kw[m];
            site_e_kwh += e_ac;
            site_ref_raw += rr;
            site_ref_tcorr += rt;
            site_ref_stc += rs;
            sum_avail_w += avail * dc_w;
            sum_comp_w += comp * dc_w;
            sum_dc_w += dc_w;
            total_loss_kwh += loss_kwh;

            let z_score = (tcorr_pr - fleet_med_pr) / robust_sigma;
            let fault_code: u8 = if daytime_steps == 0 {
                6 // unassessed (no qualifying daylight observations)
            } else if comp < 85.0 {
                1 // telemetry_dropout
            } else if avail < 92.0 {
                2 // outage_or_trip
            } else if daytime_hrs > 1e-6 && (clip_h / daytime_hrs) > 0.25 && tcorr_pr < fleet_med_pr - 3.0 {
                3 // severe_clipping
            } else if soil < -0.05 && tcorr_pr > fleet_med_pr - 15.0 {
                5 // soiling_drift (progressive daily decline rather than sudden string outage)
            } else if z_score < -2.5 || tcorr_pr < fleet_med_pr - 6.0 {
                4 // string_fault_or_derate
            } else {
                0 // healthy
            };

            inv_rows.push((
                m,
                fault_code,
                [
                    e_ac, sy_v, raw_pr, tcorr_pr, avail, comp,
                    clip_h, out_h, miss_h, loss_kwh, soil, z_score,
                ],
            ));
        }

        let site_raw_pr = if site_ref_raw > 1e-6 { 100.0 * site_e_kwh / site_ref_raw } else { 0.0 };
        let site_tcorr_pr = if site_ref_tcorr > 1e-6 { 100.0 * site_e_kwh / site_ref_tcorr } else { 0.0 };
        let site_stc_pr = if site_ref_stc > 1e-6 { 100.0 * site_e_kwh / site_ref_stc } else { 0.0 };
        let site_avail = if sum_dc_w > 1e-6 { sum_avail_w / sum_dc_w } else { 0.0 };
        let site_comp = if sum_dc_w > 1e-6 { sum_comp_w / sum_dc_w } else { 0.0 };

        (
            site_e_kwh / 1000.0,
            site_raw_pr,
            site_tcorr_pr,
            site_stc_pr,
            site_avail,
            site_comp,
            t_mod_avg,
            total_loss_kwh / 1000.0,
            inv_rows,
        )
    }))
}
