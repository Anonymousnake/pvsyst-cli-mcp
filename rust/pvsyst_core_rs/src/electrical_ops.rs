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
