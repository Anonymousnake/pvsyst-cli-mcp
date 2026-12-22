//! High-precision pure-Rust PVsyst 8.1.7 single-diode physics engine and
//! damped Levenberg-Marquardt IEC 61853 full-matrix parameter fitter.
//!
//! Zero external math/C crates required.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const Q_OVER_K: f64 = 11604.518121550082; // q / k_B in K/V
const T_REF_K: f64 = 298.15; // 25 degC
const VT_25C: f64 = 1.380649e-23 * 298.15 / 1.602176634e-19;
const EG_SI_EV: f64 = 1.12;
const PHI: f64 = 0.6180339887498949;

#[inline]
fn validate_pos_finite(v: f64, name: &str) -> PyResult<f64> {
    if !v.is_finite() || v <= 0.0 {
        return Err(PyValueError::new_err(format!("{name} must be a positive finite number")));
    }
    Ok(v)
}

#[inline]
fn validate_finite(v: f64, name: &str) -> PyResult<f64> {
    if !v.is_finite() {
        return Err(PyValueError::new_err(format!("{name} must be a finite number")));
    }
    Ok(v)
}

#[inline]
fn is_valid_rp_exp(v: f64) -> bool {
    v.is_finite() && v >= 0.0
}

#[inline]
fn validate_rp_exp(v: f64) -> PyResult<()> {
    if !is_valid_rp_exp(v) {
        return Err(PyValueError::new_err("rp_exp must be non-negative and finite"));
    }
    Ok(())
}

/// Solve implicit single-diode equation I = Iph - I0*(exp((V+I*Rs)/a) - 1) - (V+I*Rs)/Rsh
/// via damped Newton-Raphson (matches `_physics_calib.py:_eval_iv_current` to < 1e-11 A).
#[inline]
pub(crate) fn eval_iv_current_inner(v: f64, i_ph: f64, i_0: f64, a_mod: f64, rs: f64, r_sh: f64) -> f64 {
    if !i_ph.is_finite() {
        return 0.0;
    }
    if v < 0.0 {
        return i_ph;
    }
    let mut i_val = (i_ph - v / r_sh).max(0.0);
    if !i_val.is_finite() {
        return 0.0;
    }
    let inv_a = 1.0 / a_mod;
    let inv_rsh = 1.0 / r_sh;
    for _ in 0..30 {
        let arg = ((v + i_val * rs) * inv_a).min(700.0);
        let exp_term = arg.exp();
        let f = i_ph - i_0 * (exp_term - 1.0) - (v + i_val * rs) * inv_rsh - i_val;
        let df = -i_0 * (rs * inv_a) * exp_term - (rs * inv_rsh) - 1.0;
        if !f.is_finite() || !df.is_finite() || df.abs() < 1e-30 {
            // Do not turn an undefined Newton step into positive modeled power.
            return 0.0;
        }
        let step = f / df;
        let i_next = i_val - step;
        if !i_next.is_finite() {
            return 0.0;
        }
        if (i_next - i_val).abs() <= 1e-10 * i_val.abs().max(1.0) {
            return i_next;
        }
        i_val = i_next;
    }
    i_val
}

/// Exact PVsyst 8.1.7 single-diode MPP evaluator at `(g_wm2, temp_c)`.
/// Matches `_physics_calib.py:simulate_single_diode_pmp` to < 1e-9.
#[allow(clippy::too_many_arguments)]
pub(crate) fn simulate_single_diode_pmp_inner(
    g_wm2: f64,
    temp_c: f64,
    voc_stc: f64,
    isc_stc: f64,
    n_cells_s: usize,
    gamma_ref: f64,
    mu_gamma: f64,
    rs: f64,
    r_sh_stc: f64,
    rp_0: f64,
    rp_exp: f64,
    i_0_ref: f64,
    mu_isc_a_per_c: f64,
    eg_ev: f64,
) -> (f64, f64, f64) {
    let t_k = temp_c + 273.15;
    let dt = temp_c - 25.0;
    let g_ratio = (g_wm2 / 1000.0).max(1e-4);
    let gamma_t = (gamma_ref + mu_gamma * dt).max(0.5);
    let a_mod_t = gamma_t * (n_cells_s as f64) * (t_k / Q_OVER_K);
    let r_sh_g = if rp_exp.is_finite() && rp_exp >= 0.0 {
        let exp_1 = (-rp_exp).exp();
        let rp_base = if (1.0 - exp_1).abs() > 1e-9 {
            (r_sh_stc - rp_0 * exp_1) / (1.0 - exp_1)
        } else {
            r_sh_stc
        };
        let value = rp_base + (rp_0 - rp_base) * (-rp_exp * g_ratio).exp();
        if value.is_finite() { value } else { r_sh_stc }
    } else {
        r_sh_stc
    }.max(1e-3);
    let i_ph_ref = isc_stc * (1.0 + rs / r_sh_stc);
    let i_ph = g_ratio * (i_ph_ref + mu_isc_a_per_c * dt).max(1e-6);

    let exp_arg = ((Q_OVER_K * eg_ev / gamma_t) * (1.0 / T_REF_K - 1.0 / t_k)).clamp(-500.0, 500.0);
    let i_0_t = i_0_ref * (t_k / T_REF_K).powi(3) * exp_arg.exp();

    let mut v_hi = voc_stc * (1.0 + 0.004 * (-dt).max(0.0)) + 2.0;
    while v_hi > 0.5 && eval_iv_current_inner(v_hi, i_ph, i_0_t, a_mod_t, rs, r_sh_g) < 0.0 {
        if eval_iv_current_inner(0.5 * v_hi, i_ph, i_0_t, a_mod_t, rs, r_sh_g) < 0.0 {
            v_hi *= 0.5;
        } else {
            break;
        }
    }

    let mut a = 0.0_f64;
    let mut b = v_hi.max(1.0);
    let mut c = b - PHI * (b - a);
    let mut d = a + PHI * (b - a);
    let mut fc = c * eval_iv_current_inner(c, i_ph, i_0_t, a_mod_t, rs, r_sh_g).max(0.0);
    let mut fd = d * eval_iv_current_inner(d, i_ph, i_0_t, a_mod_t, rs, r_sh_g).max(0.0);
    for _ in 0..42 {
        if fc < fd {
            a = c;
            c = d;
            fc = fd;
            d = a + PHI * (b - a);
            fd = d * eval_iv_current_inner(d, i_ph, i_0_t, a_mod_t, rs, r_sh_g).max(0.0);
        } else {
            b = d;
            d = c;
            fd = fc;
            c = b - PHI * (b - a);
            fc = c * eval_iv_current_inner(c, i_ph, i_0_t, a_mod_t, rs, r_sh_g).max(0.0);
        }
    }
    let v_mp = 0.5 * (a + b);
    let i_mp = eval_iv_current_inner(v_mp, i_ph, i_0_t, a_mod_t, rs, r_sh_g).max(0.0);
    (v_mp * i_mp, v_mp, i_mp)
}

#[inline]
fn solve_rs_for_gamma_inner(
    voc: f64,
    isc: f64,
    vmp: f64,
    imp: f64,
    r_sh: f64,
    a_mod: f64,
) -> Option<(f64, f64, f64)> {
    let exp_voc = (voc / a_mod).min(700.0).exp();
    if exp_voc <= 1.0 + 1e-12 || isc <= voc / r_sh {
        return None;
    }
    let i_0 = (isc - voc / r_sh) / (exp_voc - 1.0);
    if i_0 <= 0.0 || !i_0.is_finite() {
        return None;
    }
    let rs_max = (0.95 * (voc - vmp) / imp).max(1e-4);
    let residual = |rs: f64| -> f64 {
        let i_l = isc * (1.0 + rs / r_sh);
        let arg = (vmp + imp * rs) / a_mod;
        if arg > 700.0 {
            -1e30
        } else {
            i_l - i_0 * (arg.exp() - 1.0) - (vmp + imp * rs) / r_sh - imp
        }
    };
    if residual(0.0) < 0.0 || residual(rs_max) > 0.0 {
        return None;
    }
    let mut lo = 0.0_f64;
    let mut hi = rs_max;
    for _ in 0..80 {
        let mid = 0.5 * (lo + hi);
        if residual(mid) > 0.0 {
            lo = mid;
        } else {
            hi = mid;
        }
        if hi - lo < 1e-9 {
            break;
        }
    }
    let rs = 0.5 * (lo + hi);
    Some((rs, isc * (1.0 + rs / r_sh), i_0))
}

#[inline]
fn compute_i0_ref(voc_stc: f64, isc_stc: f64, n_cells_s: usize, gamma_ref: f64, r_sh_stc: f64) -> Option<f64> {
    let a_mod = gamma_ref * (n_cells_s as f64) * VT_25C;
    let exp_voc = (voc_stc / a_mod).min(700.0).exp();
    if exp_voc <= 1.0 + 1e-12 || isc_stc <= voc_stc / r_sh_stc {
        return None;
    }
    let i_0 = (isc_stc - voc_stc / r_sh_stc) / (exp_voc - 1.0);
    if i_0 > 0.0 && i_0.is_finite() {
        Some(i_0)
    } else {
        None
    }
}

/// Solve 4x4 linear system `A x = b` via Gaussian elimination with partial pivoting.
fn solve_4x4(mut a: [[f64; 4]; 4], mut b: [f64; 4]) -> Option<[f64; 4]> {
    for col in 0..4 {
        let mut pivot_row = col;
        let mut max_val = a[col][col].abs();
        for row in (col + 1)..4 {
            let v = a[row][col].abs();
            if v > max_val {
                max_val = v;
                pivot_row = row;
            }
        }
        if max_val < 1e-18 || !max_val.is_finite() {
            return None;
        }
        if pivot_row != col {
            a.swap(col, pivot_row);
            b.swap(col, pivot_row);
        }
        let piv = a[col][col];
        for row in (col + 1)..4 {
            let factor = a[row][col] / piv;
            a[row][col] = 0.0;
            for k in (col + 1)..4 {
                a[row][k] -= factor * a[col][k];
            }
            b[row] -= factor * b[col];
        }
    }
    let mut x = [0.0_f64; 4];
    for i in (0..4).rev() {
        let mut sum = b[i];
        for k in (i + 1)..4 {
            sum -= a[i][k] * x[k];
        }
        let v = sum / a[i][i];
        if !v.is_finite() {
            return None;
        }
        x[i] = v;
    }
    Some(x)
}

#[derive(Clone, Copy)]
struct MatrixPoint {
    g_wm2: f64,
    temp_c: f64,
    pmp_w: f64,
    vmp_v: Option<f64>,
    imp_a: Option<f64>,
}

struct LmFitResult {
    rs: f64,
    r_sh: f64,
    rp_0: f64,
    rp_exp: f64,
    gamma: f64,
    mu_gamma: f64,
    i_0_ref: f64,
    rmse_pct: f64,
    max_abs_err_pct: f64,
    stc_pmp_err_pct: f64,
    iterations: usize,
    converged: bool,
    per_point_errors_pct: Vec<f64>,
}

#[allow(clippy::too_many_arguments)]
fn fit_iec61853_lm_inner(
    voc_stc: f64,
    isc_stc: f64,
    vmp_stc: f64,
    imp_stc: f64,
    n_cells_s: usize,
    mu_isc_a_per_c: f64,
    mu_pmp_pct_per_c: Option<f64>,
    r_sh_init: f64,
    gamma_init: f64,
    rs_init: f64,
    mu_gamma_init: f64,
    rp_exp: f64,
    eg_ev: f64,
    matrix: &[MatrixPoint],
    max_iter: usize,
    tol: f64,
) -> Result<LmFitResult, String> {
    let p_stc = vmp_stc * imp_stc;
    let rs_lo = 0.005_f64;
    let rs_hi = (0.90 * (voc_stc - vmp_stc) / imp_stc).max(0.05).max(rs_lo + 1e-4);
    let rsh_lo = (voc_stc / (0.85 * isc_stc)).max(50.0);
    let rsh_hi = 10000.0_f64.max(rsh_lo * 2.0);
    let g_lo = 0.80_f64;
    let g_hi = 1.50_f64;
    let mg_lo = -0.004_f64;
    let mg_hi = 0.004_f64;

    let lb = [rs_lo, rsh_lo, g_lo, mg_lo];
    let ub = [rs_hi, rsh_hi, g_hi, mg_hi];
    let step_h = [1e-5_f64, 1e-2_f64, 1e-5_f64, 1e-6_f64];

    // Check if matrix has thermal diversity (> 5 C spread); if not and mu_pmp_pct_per_c is provided,
    // include a thermal slope anchor residual so muGamma remains well-conditioned.
    let mut t_min = f64::INFINITY;
    let mut t_max = f64::NEG_INFINITY;
    for pt in matrix {
        t_min = t_min.min(pt.temp_c);
        t_max = t_max.max(pt.temp_c);
    }
    let use_mu_pmp_anchor = mu_pmp_pct_per_c.is_some() && (t_max - t_min) < 5.0;

    let eval_residuals = |x: &[f64; 4], out: &mut Vec<f64>| -> Option<f64> {
        out.clear();
        let rs = x[0];
        let r_sh = x[1];
        let gamma = x[2];
        let mu_gamma = x[3];
        let rp_0 = r_sh * 4.0;
        let i_0 = compute_i0_ref(voc_stc, isc_stc, n_cells_s, gamma, r_sh)?;

        // 1. STC anchor residuals (high weight = 3.0 to keep STC Vmp/Imp/Pmp physically locked)
        let (p_stc_s, v_stc_s, i_stc_s) = simulate_single_diode_pmp_inner(
            1000.0, 25.0, voc_stc, isc_stc, n_cells_s, gamma, mu_gamma, rs, r_sh, rp_0, rp_exp,
            i_0, mu_isc_a_per_c, eg_ev,
        );
        let w_stc = 3.0_f64;
        out.push(w_stc * (p_stc_s - p_stc) / p_stc);
        out.push(w_stc * (v_stc_s - vmp_stc) / vmp_stc);
        out.push(w_stc * (i_stc_s - imp_stc) / imp_stc);

        // 2. IEC 61853 matrix point residuals
        for pt in matrix {
            let (pmp_s, vmp_s, imp_s) = simulate_single_diode_pmp_inner(
                pt.g_wm2, pt.temp_c, voc_stc, isc_stc, n_cells_s, gamma, mu_gamma, rs, r_sh,
                rp_0, rp_exp, i_0, mu_isc_a_per_c, eg_ev,
            );
            out.push((pmp_s - pt.pmp_w) / pt.pmp_w.max(1e-6));
            if let Some(vm) = pt.vmp_v {
                out.push(0.5 * (vmp_s - vm) / vm.max(1e-6));
            }
            if let Some(im) = pt.imp_a {
                out.push(0.5 * (imp_s - im) / im.max(1e-6));
            }
        }

        // 3. Optional thermal slope anchor when matrix is isothermal
        if use_mu_pmp_anchor {
            if let Some(target_mu) = mu_pmp_pct_per_c {
                let (p50, _, _) = simulate_single_diode_pmp_inner(
                    1000.0, 50.0, voc_stc, isc_stc, n_cells_s, gamma, mu_gamma, rs, r_sh,
                    rp_0, rp_exp, i_0, mu_isc_a_per_c, eg_ev,
                );
                let sim_mu = ((p50 - p_stc_s) / (25.0 * p_stc_s.max(1e-6))) * 100.0;
                out.push((sim_mu - target_mu) / target_mu.abs().max(0.1));
            }
        }

        let cost: f64 = out.iter().map(|r| r * r).sum();
        if cost.is_finite() { Some(cost) } else { None }
    };

    let clamp_vec = |x: [f64; 4]| -> [f64; 4] {
        [
            x[0].clamp(lb[0], ub[0]),
            x[1].clamp(lb[1], ub[1]),
            x[2].clamp(lb[2], ub[2]),
            x[3].clamp(lb[3], ub[3]),
        ]
    };

    // Multi-start initial guesses (base STC solution + 2 bracketing Gamma starts)
    let starts = [
        clamp_vec([rs_init, r_sh_init, gamma_init, mu_gamma_init]),
        clamp_vec([rs_init * 0.85, (r_sh_init * 1.4).min(rsh_hi), (gamma_init - 0.05).max(g_lo), mu_gamma_init]),
        clamp_vec([rs_init * 1.15, (r_sh_init * 0.65).max(rsh_lo), (gamma_init + 0.05).min(g_hi), mu_gamma_init]),
    ];

    let global_best: Option<([f64; 4], f64, usize, bool)> = starts
        .par_iter()
        .filter_map(|&x0| {
            let mut r_cur = Vec::with_capacity(matrix.len() * 3 + 4);
            let mut r_try = Vec::with_capacity(matrix.len() * 3 + 4);
            let mut r_plus = Vec::with_capacity(matrix.len() * 3 + 4);
            let mut r_minus = Vec::with_capacity(matrix.len() * 3 + 4);
            let mut x = x0;
            let mut cost = eval_residuals(&x, &mut r_cur)?;
            let mut lambda = 1e-3_f64;
            let mut converged = false;
            let mut iters_done = 0_usize;

            for iter in 0..max_iter {
                iters_done = iter + 1;
                let m = r_cur.len();
                let mut jtj = [[0.0_f64; 4]; 4];
                let mut jtr = [0.0_f64; 4];
                let mut jac_cols = [vec![0.0_f64; m], vec![0.0_f64; m], vec![0.0_f64; m], vec![0.0_f64; m]];

                let mut jac_ok = true;
                for col in 0..4 {
                    let h = step_h[col];
                    let xp_val = (x[col] + h).min(ub[col]);
                    let xm_val = (x[col] - h).max(lb[col]);
                    let denom = xp_val - xm_val;
                    if denom <= 1e-15 {
                        continue;
                    }
                    let mut xp = x;
                    xp[col] = xp_val;
                    let mut xm = x;
                    xm[col] = xm_val;
                    let ok_p = eval_residuals(&xp, &mut r_plus).is_some();
                    let ok_m = eval_residuals(&xm, &mut r_minus).is_some();
                    if !ok_p || !ok_m || r_plus.len() != m || r_minus.len() != m {
                        jac_ok = false;
                        break;
                    }
                    for row in 0..m {
                        jac_cols[col][row] = (r_plus[row] - r_minus[row]) / denom;
                    }
                }
                if !jac_ok {
                    break;
                }

                for i in 0..4 {
                    let mut s_r = 0.0_f64;
                    for row in 0..m {
                        s_r += jac_cols[i][row] * r_cur[row];
                    }
                    jtr[i] = -s_r;
                    for j in i..4 {
                        let mut s_ij = 0.0_f64;
                        for row in 0..m {
                            s_ij += jac_cols[i][row] * jac_cols[j][row];
                        }
                        jtj[i][j] = s_ij;
                        jtj[j][i] = s_ij;
                    }
                }

                let grad_inf = jtr.iter().map(|v| v.abs()).fold(0.0_f64, f64::max);
                if grad_inf < tol {
                    converged = true;
                    break;
                }

                let mut accepted = false;
                for _ in 0..12 {
                    let mut a_mat = jtj;
                    for d in 0..4 {
                        a_mat[d][d] += lambda * (jtj[d][d].max(1e-6));
                    }
                    let Some(dx) = solve_4x4(a_mat, jtr) else {
                        lambda = (lambda * 10.0).min(1e12);
                        continue;
                    };
                    let x_new = clamp_vec([x[0] + dx[0], x[1] + dx[1], x[2] + dx[2], x[3] + dx[3]]);
                    let step_norm = (0..4)
                        .map(|k| ((x_new[k] - x[k]) / step_h[k].max(1e-9)).abs())
                        .fold(0.0_f64, f64::max);
                    if let Some(new_cost) = eval_residuals(&x_new, &mut r_try) {
                        if new_cost < cost {
                            let rel_improv = (cost - new_cost) / cost.max(1e-12);
                            x = x_new;
                            cost = new_cost;
                            std::mem::swap(&mut r_cur, &mut r_try);
                            lambda = (lambda * 0.33).max(1e-9);
                            accepted = true;
                            if rel_improv < tol || step_norm < 1e-4 {
                                converged = true;
                            }
                            break;
                        }
                    }
                    lambda = (lambda * 3.0).min(1e12);
                }
                if converged || !accepted {
                    if !accepted && cost < 1e-6 {
                        converged = true;
                    }
                    break;
                }
            }
            Some((x, cost, iters_done, converged))
        })
        .reduce_with(|a, b| if a.1 <= b.1 { a } else { b });

    let Some((x_best, _, iters_best, conv_best)) = global_best else {
        return Err("IEC 61853 Levenberg-Marquardt solver failed to find a valid physical solution".to_string());
    };

    let round_even = |v: f64, dec: i32| -> f64 {
        let f = 10_f64.powi(dec);
        (v * f).round_ties_even() / f
    };
    let rs = round_even(x_best[0], 4);
    let r_sh = round_even(x_best[1], 2);
    let rp_0 = round_even(r_sh * 4.0, 1);
    let rp_exp_r = round_even(rp_exp, 2);
    let gamma = round_even(x_best[2], 4);
    let mu_gamma = round_even(x_best[3], 5);
    let i_0_ref = compute_i0_ref(voc_stc, isc_stc, n_cells_s, gamma, r_sh)
        .ok_or_else(|| "Invalid I0Ref at fitted parameters".to_string())?;

    let (p_stc_sim, _, _) = simulate_single_diode_pmp_inner(
        1000.0, 25.0, voc_stc, isc_stc, n_cells_s, gamma, mu_gamma, rs, r_sh, rp_0, rp_exp_r,
        i_0_ref, mu_isc_a_per_c, eg_ev,
    );
    let stc_pmp_err_pct = ((p_stc_sim - p_stc) / p_stc) * 100.0;

    let mut per_pt = Vec::with_capacity(matrix.len());
    let mut sum_sq = 0.0_f64;
    let mut max_abs = 0.0_f64;
    for pt in matrix {
        let (pmp_s, _, _) = simulate_single_diode_pmp_inner(
            pt.g_wm2, pt.temp_c, voc_stc, isc_stc, n_cells_s, gamma, mu_gamma, rs, r_sh,
            rp_0, rp_exp_r, i_0_ref, mu_isc_a_per_c, eg_ev,
        );
        let err_pct = ((pmp_s - pt.pmp_w) / pt.pmp_w) * 100.0;
        sum_sq += err_pct * err_pct;
        max_abs = max_abs.max(err_pct.abs());
        per_pt.push(err_pct);
    }
    let rmse_pct = (sum_sq / (matrix.len().max(1) as f64)).sqrt();

    Ok(LmFitResult {
        rs,
        r_sh,
        rp_0,
        rp_exp: rp_exp_r,
        gamma,
        mu_gamma,
        i_0_ref,
        rmse_pct,
        max_abs_err_pct: max_abs,
        stc_pmp_err_pct,
        iterations: iters_best,
        converged: conv_best,
        per_point_errors_pct: per_pt,
    })
}

/// Rust-accelerated PVsyst single-diode MPP evaluator `(pmp_w, vmp_v, imp_a)`.
#[pyfunction]
#[pyo3(signature = (g_wm2, temp_c, voc_stc, isc_stc, n_cells_s, gamma_ref, mu_gamma, rs, r_sh_stc, rp_0, rp_exp, i_0_ref, mu_isc_a_per_c, eg_ev=EG_SI_EV))]
#[allow(clippy::too_many_arguments)]
pub fn simulate_single_diode_pmp_rs(
    g_wm2: f64,
    temp_c: f64,
    voc_stc: f64,
    isc_stc: f64,
    n_cells_s: usize,
    gamma_ref: f64,
    mu_gamma: f64,
    rs: f64,
    r_sh_stc: f64,
    rp_0: f64,
    rp_exp: f64,
    i_0_ref: f64,
    mu_isc_a_per_c: f64,
    eg_ev: f64,
) -> PyResult<(f64, f64, f64)> {
    validate_pos_finite(g_wm2, "g_wm2")?;
    validate_finite(temp_c, "temp_c")?;
    if temp_c <= -200.0 || temp_c >= 200.0 {
        return Err(PyValueError::new_err("temp_c must be in (-200, 200) degC"));
    }
    validate_pos_finite(voc_stc, "voc_stc")?;
    validate_pos_finite(isc_stc, "isc_stc")?;
    if n_cells_s == 0 || n_cells_s > 500 {
        return Err(PyValueError::new_err("n_cells_s must be in 1..500"));
    }
    validate_pos_finite(gamma_ref, "gamma_ref")?;
    validate_finite(mu_gamma, "mu_gamma")?;
    if !rs.is_finite() || rs < 0.0 {
        return Err(PyValueError::new_err("rs must be a non-negative finite number"));
    }
    validate_pos_finite(r_sh_stc, "r_sh_stc")?;
    validate_pos_finite(rp_0, "rp_0")?;
    validate_rp_exp(rp_exp)?;
    validate_pos_finite(i_0_ref, "i_0_ref")?;
    validate_finite(mu_isc_a_per_c, "mu_isc_a_per_c")?;
    validate_pos_finite(eg_ev, "eg_ev")?;

    Ok(simulate_single_diode_pmp_inner(
        g_wm2, temp_c, voc_stc, isc_stc, n_cells_s, gamma_ref, mu_gamma, rs, r_sh_stc, rp_0,
        rp_exp, i_0_ref, mu_isc_a_per_c, eg_ev,
    ))
}

/// Rust-accelerated `calibrate_low_light_200_rserie` exact parity kernel.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn calibrate_low_light_200_rs(
    py: Python<'_>,
    target_rel_eff_200_pct: f64,
    voc: f64,
    isc: f64,
    vmp: f64,
    imp: f64,
    n_cells_s: usize,
    r_sh: f64,
    rp_0: f64,
    rp_exp: f64,
    mu_isc_a_per_c: f64,
) -> PyResult<(f64, f64, f64, f64, f64)> {
    validate_finite(target_rel_eff_200_pct, "target_rel_eff_200_pct")?;
    if !(-15.0..=5.0).contains(&target_rel_eff_200_pct) {
        return Err(PyValueError::new_err(
            "low_light_200_rel_eff_pct must be in [-15.0, +5.0] % (e.g. -2.5 for -2.5% relative efficiency)",
        ));
    }
    validate_pos_finite(voc, "voc")?;
    validate_pos_finite(isc, "isc")?;
    validate_pos_finite(vmp, "vmp")?;
    validate_pos_finite(imp, "imp")?;
    if n_cells_s == 0 || n_cells_s > 500 {
        return Err(PyValueError::new_err("n_cells_s must be in 1..500"));
    }
    validate_pos_finite(r_sh, "r_sh")?;
    validate_pos_finite(rp_0, "rp_0")?;
    validate_rp_exp(rp_exp)?;
    validate_finite(mu_isc_a_per_c, "mu_isc_a_per_c")?;

    py.allow_threads(|| {
        let vt_mod = (n_cells_s as f64) * VT_25C;
        let p_stc_ref = vmp * imp;
        let eval_gamma = |g: f64| -> Option<(f64, f64, f64, f64)> {
            let a_mod = g * vt_mod;
            let (rs, _, i_0) = solve_rs_for_gamma_inner(voc, isc, vmp, imp, r_sh, a_mod)?;
            if rs <= 0.005 {
                return None;
            }
            let (p200, _, _) = simulate_single_diode_pmp_inner(
                200.0, 25.0, voc, isc, n_cells_s, g, -0.0004, rs, r_sh, rp_0, rp_exp, i_0,
                mu_isc_a_per_c, EG_SI_EV,
            );
            let rel_eff = ((p200 / (0.2 * p_stc_ref)) - 1.0) * 100.0;
            Some(((rel_eff - target_rel_eff_200_pct).abs(), rel_eff, rs, i_0))
        };

        let mut best: Option<(f64, f64, f64, f64, f64)> = None;
        for idx in 0..=100 {
            let g = 0.85 + 0.005 * (idx as f64);
            if let Some(cand) = eval_gamma(g) {
                if best.is_none_or(|b| cand.0 < b.0) {
                    best = Some((cand.0, cand.1, g, cand.2, cand.3));
                }
            }
        }
        let mut best = best.ok_or_else(|| {
            format!(
                "Requested low_light_200_rel_eff_pct={target_rel_eff_200_pct:.2}% has no valid single-diode solution (RSerie > 0.005 Ohm) for this STC curve"
            )
        })?;
        let lo_g = (best.2 - 0.006).max(0.82);
        let hi_g = (best.2 + 0.006).min(1.40);
        for k in 0..25 {
            let g = lo_g + (hi_g - lo_g) * ((k as f64) / 24.0);
            if let Some(cand) = eval_gamma(g) {
                if cand.0 < best.0 {
                    best = (cand.0, cand.1, g, cand.2, cand.3);
                }
            }
        }
        let (err, rel_eff_sim, gamma, rs, i_0) = best;
        if err > 0.5 {
            return Err(format!(
                "Requested low_light_200_rel_eff_pct={target_rel_eff_200_pct:.2}% is unreachable for this STC curve (closest achievable: {rel_eff_sim:.2}%, residual {err:.2} pp > 0.50 pp tolerance)"
            ));
        }
        Ok((gamma, rs, i_0, rel_eff_sim, err))
    })
    .map_err(PyValueError::new_err)
}

/// Rust-accelerated `calibrate_mu_gamma_for_pmp` exact parity kernel.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn calibrate_mu_gamma_rs(
    py: Python<'_>,
    target_mu_pmp_pct_per_c: f64,
    voc: f64,
    isc: f64,
    n_cells_s: usize,
    gamma_ref: f64,
    rs: f64,
    r_sh: f64,
    rp_0: f64,
    rp_exp: f64,
    i_0_ref: f64,
    mu_isc_a_per_c: f64,
) -> PyResult<(f64, f64)> {
    validate_finite(target_mu_pmp_pct_per_c, "target_mu_pmp_pct_per_c")?;
    validate_pos_finite(voc, "voc")?;
    validate_pos_finite(isc, "isc")?;
    if n_cells_s == 0 || n_cells_s > 500 {
        return Err(PyValueError::new_err("n_cells_s must be in 1..500"));
    }
    validate_pos_finite(gamma_ref, "gamma_ref")?;
    if !rs.is_finite() || rs < 0.0 {
        return Err(PyValueError::new_err("rs must be a non-negative finite number"));
    }
    validate_pos_finite(r_sh, "r_sh")?;
    validate_pos_finite(rp_0, "rp_0")?;
    validate_rp_exp(rp_exp)?;
    validate_pos_finite(i_0_ref, "i_0_ref")?;
    validate_finite(mu_isc_a_per_c, "mu_isc_a_per_c")?;

    Ok(py.allow_threads(|| {
        let (p25, _, _) = simulate_single_diode_pmp_inner(
            1000.0, 25.0, voc, isc, n_cells_s, gamma_ref, 0.0, rs, r_sh, rp_0, rp_exp, i_0_ref,
            mu_isc_a_per_c, EG_SI_EV,
        );
        if p25 <= 0.0 {
            return (-0.0004, target_mu_pmp_pct_per_c);
        }
        let sim_mu = |mg: f64| -> f64 {
            let (p50, _, _) = simulate_single_diode_pmp_inner(
                1000.0, 50.0, voc, isc, n_cells_s, gamma_ref, mg, rs, r_sh, rp_0, rp_exp, i_0_ref,
                mu_isc_a_per_c, EG_SI_EV,
            );
            ((p50 - p25) / (25.0 * p25)) * 100.0
        };
        let mut lo = -0.004_f64;
        let mut hi = 0.004_f64;
        let mut f_lo = sim_mu(lo) - target_mu_pmp_pct_per_c;
        let f_hi = sim_mu(hi) - target_mu_pmp_pct_per_c;
        if (f_lo > 0.0 && f_hi > 0.0) || (f_lo < 0.0 && f_hi < 0.0) {
            let chosen = if f_lo.abs() <= f_hi.abs() { lo } else { hi };
            return (chosen, sim_mu(chosen));
        }
        for _ in 0..32 {
            let mid = 0.5 * (lo + hi);
            let f_mid = sim_mu(mid) - target_mu_pmp_pct_per_c;
            if f_mid.abs() <= 1e-5 || (hi - lo).abs() <= 1e-6 {
                return (mid, target_mu_pmp_pct_per_c + f_mid);
            }
            if (f_lo > 0.0 && f_mid > 0.0) || (f_lo < 0.0 && f_mid < 0.0) {
                lo = mid;
                f_lo = f_mid;
            } else {
                hi = mid;
            }
        }
        let mid = 0.5 * (lo + hi);
        (mid, sim_mu(mid))
    }))
}

/// Damped Levenberg-Marquardt IEC 61853 full-matrix single-diode fitter.
/// Returns `((rs, r_sh, rp_0, rp_exp, gamma, mu_gamma, i_0_ref), (rmse_pct, max_abs_err_pct, stc_pmp_err_pct), iterations, converged, per_point_errors_pct)`.
#[pyfunction]
#[pyo3(signature = (voc_stc, isc_stc, vmp_stc, imp_stc, n_cells_s, mu_isc_a_per_c, matrix_points, mu_pmp_pct_per_c=None, r_sh_init=500.0, gamma_init=1.02, rs_init=0.25, mu_gamma_init=-0.0004, rp_exp=5.50, eg_ev=EG_SI_EV, max_iter=80, tol=1e-9))]
#[allow(clippy::too_many_arguments)]
#[allow(clippy::type_complexity)]
pub fn fit_single_diode_iec61853_lm_rs(
    py: Python<'_>,
    voc_stc: f64,
    isc_stc: f64,
    vmp_stc: f64,
    imp_stc: f64,
    n_cells_s: usize,
    mu_isc_a_per_c: f64,
    matrix_points: Vec<(f64, f64, f64, Option<f64>, Option<f64>)>,
    mu_pmp_pct_per_c: Option<f64>,
    r_sh_init: f64,
    gamma_init: f64,
    rs_init: f64,
    mu_gamma_init: f64,
    rp_exp: f64,
    eg_ev: f64,
    max_iter: usize,
    tol: f64,
) -> PyResult<((f64, f64, f64, f64, f64, f64, f64), (f64, f64, f64), usize, bool, Vec<f64>)> {
    validate_pos_finite(voc_stc, "voc_stc")?;
    validate_pos_finite(isc_stc, "isc_stc")?;
    validate_pos_finite(vmp_stc, "vmp_stc")?;
    validate_pos_finite(imp_stc, "imp_stc")?;
    if vmp_stc >= voc_stc || imp_stc >= isc_stc {
        return Err(PyValueError::new_err("Require Vmp < Voc and Imp < ISC at STC"));
    }
    if n_cells_s == 0 || n_cells_s > 500 {
        return Err(PyValueError::new_err("n_cells_s must be in 1..500"));
    }
    validate_finite(mu_isc_a_per_c, "mu_isc_a_per_c")?;
    if let Some(m) = mu_pmp_pct_per_c {
        validate_finite(m, "mu_pmp_pct_per_c")?;
    }
    validate_pos_finite(r_sh_init, "r_sh_init")?;
    validate_pos_finite(gamma_init, "gamma_init")?;
    validate_pos_finite(rs_init, "rs_init")?;
    validate_finite(mu_gamma_init, "mu_gamma_init")?;
    validate_rp_exp(rp_exp)?;
    validate_pos_finite(eg_ev, "eg_ev")?;
    if max_iter == 0 || max_iter > 500 {
        return Err(PyValueError::new_err("max_iter must be in 1..500"));
    }
    validate_pos_finite(tol, "tol")?;
    if matrix_points.is_empty() || matrix_points.len() > 200 {
        return Err(PyValueError::new_err("iec61853_matrix must contain 1..200 operating points"));
    }

    let mut pts = Vec::with_capacity(matrix_points.len());
    for (idx, (g, t, p, vo, io)) in matrix_points.into_iter().enumerate() {
        if !g.is_finite() || !(20.0..=1500.0).contains(&g) {
            return Err(PyValueError::new_err(format!("matrix[{idx}].g_wm2 must be in [20, 1500] W/m2")));
        }
        if !t.is_finite() || !(-40.0..=100.0).contains(&t) {
            return Err(PyValueError::new_err(format!("matrix[{idx}].temp_c must be in [-40, 100] degC")));
        }
        if !p.is_finite() || p <= 0.0 {
            return Err(PyValueError::new_err(format!("matrix[{idx}].pmp_w must be positive finite")));
        }
        if let Some(v) = vo {
            if !v.is_finite() || v <= 0.0 {
                return Err(PyValueError::new_err(format!("matrix[{idx}].vmp_v must be positive finite")));
            }
        }
        if let Some(i) = io {
            if !i.is_finite() || i <= 0.0 {
                return Err(PyValueError::new_err(format!("matrix[{idx}].imp_a must be positive finite")));
            }
        }
        pts.push(MatrixPoint {
            g_wm2: g,
            temp_c: t,
            pmp_w: p,
            vmp_v: vo,
            imp_a: io,
        });
    }

    let res = py
        .allow_threads(|| {
            fit_iec61853_lm_inner(
                voc_stc,
                isc_stc,
                vmp_stc,
                imp_stc,
                n_cells_s,
                mu_isc_a_per_c,
                mu_pmp_pct_per_c,
                r_sh_init,
                gamma_init,
                rs_init,
                mu_gamma_init,
                rp_exp,
                eg_ev,
                &pts,
                max_iter,
                tol,
            )
        })
        .map_err(PyValueError::new_err)?;

    Ok((
        (res.rs, res.r_sh, res.rp_0, res.rp_exp, res.gamma, res.mu_gamma, res.i_0_ref),
        (res.rmse_pct, res.max_abs_err_pct, res.stc_pmp_err_pct),
        res.iterations,
        res.converged,
        res.per_point_errors_pct,
    ))
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    #[test]
    fn overflowing_diode_current_remains_finite() {
        let i = eval_iv_current_inner(50.0, 10.0, f64::MAX, 1.0, 0.3, 500.0);
        assert!(i.is_finite());
        let (p, v, i) = simulate_single_diode_pmp_inner(1000.0, 50.0, 45.0, 10.0,
            60, 1.0, 0.0, 0.3, 500.0, 800.0, 5.5, f64::MAX, 0.0, EG_SI_EV);
        assert!(p.is_finite() && v.is_finite() && i.is_finite());
    }

    #[test]
    fn invalid_exponent_uses_stc_shunt_internally_and_is_rejected_at_boundary() {
        let simulate = |rp0, exp| simulate_single_diode_pmp_inner(200.0, 25.0, 45.0,
            10.0, 60, 1.0, 0.0, 0.3, 500.0, rp0, exp, 1e-10, 0.0, EG_SI_EV);
        let reference = simulate(500.0, 0.0);
        assert!(reference.0.is_finite() && reference.0 > 0.0);
        for exp in [-1.0, f64::NAN, f64::INFINITY] {
            assert_eq!(simulate(1000.0, exp), reference);
            assert!(!is_valid_rp_exp(exp));
        }
        assert!(is_valid_rp_exp(0.0));
        assert!(is_valid_rp_exp(5.5));
    }
}
