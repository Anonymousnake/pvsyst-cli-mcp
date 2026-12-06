//! Rust Full-Stack Pre-Design Multi-Objective Pareto Optimizer (v0.37.0).
//!
//! Evaluates hundreds to thousands of PV + BESS design candidates in parallel (`rayon`)
//! across 8,760h physics (Fixed Sheds / Single-Axis Tracker with backtracking & wind-stow /
//! East-West Dome with inter-dome shading + bifacial rear gain + Faiman cell thermal)
//! and multi-year (25y) pre-clipping PV degradation, inverter + grid clipping recovery,
//! BESS fade & augmentation, TOU/flat-tariff dispatch, and after-tax cash-flow economics
//! (LCOE / IRR / NPV / land utilization), extracting the exact non-dominated Pareto Front.
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact parity with pure-Python fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::f64::consts::PI;

const DEG2RAD: f64 = PI / 180.0;
const BESS_DEG_ANNUAL: f64 = 0.025;

#[inline]
fn solar_vector_hour(lat_rad: f64, h: usize, meridian_offset_deg: f64) -> ([f64; 3], f64, f64) {
    let day = ((h / 24) % 365) as f64 + 1.0;
    let hod = (h % 24) as f64 + 0.5;
    let b = 2.0 * PI * (day - 81.0) / 365.0;
    let decl = 23.45 * DEG2RAD * (2.0 * PI * (284.0 + day) / 365.0).sin();
    let eot = 9.87 * (2.0 * b).sin() - 7.53 * b.cos() - 1.5 * b.sin();
    let ha = ((hod - 12.0) * 15.0 + eot * 0.25 + meridian_offset_deg) * DEG2RAD;
    let sin_alt = (lat_rad.sin() * decl.sin() + lat_rad.cos() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let cos_alt = (1.0 - sin_alt * sin_alt).max(0.0).sqrt();
    let sx = -decl.cos() * ha.sin();
    let sy = (lat_rad.cos() * decl.sin() - lat_rad.sin() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let lxy = sx.hypot(sy);
    let (nx, ny) = if lxy > 1e-12 { (sx * cos_alt / lxy, sy * cos_alt / lxy) } else { (0.0, 0.0) };
    let g_ext = 1367.0 * (1.0 + 0.033 * (2.0 * PI * day / 365.0).cos());
    ([nx, ny, sin_alt], sin_alt, g_ext)
}

#[inline]
#[allow(clippy::too_many_arguments)]
fn hay_davies_plane(
    sun: [f64; 3],
    sin_alt: f64,
    g_ext: f64,
    g_hor: f64,
    d_hor: f64,
    dni: f64,
    pn: [f64; 3],
    cos_beta: f64,
    albedo: f64,
    f_beam_shd: f64,
    f_diff_shd: f64,
) -> f64 {
    let cos_aoi = (sun[0] * pn[0] + sun[1] * pn[1] + sun[2] * pn[2]).clamp(0.0, 1.0);
    let ai = (dni / g_ext.max(1000.0)).clamp(0.0, 1.0);
    let rb = (cos_aoi / sin_alt.max(0.087)).min(5.0);
    let gb = dni * cos_aoi;
    let gd_circ = d_hor * ai * rb;
    let gd_iso = d_hor * (1.0 - ai) * 0.5 * (1.0 + cos_beta) * (1.0 - f_diff_shd);
    let gd_alb = albedo * g_hor * 0.5 * (1.0 - cos_beta);
    ((gb + gd_circ) * (1.0 - f_beam_shd) + gd_iso + gd_alb).max(0.0)
}

/// Exact bracketed IRR solver on `[-0.90, +5.10]`, selecting the highest economically meaningful
/// root where NPV crosses from positive to negative (`dNPV/dr < 0`).
fn solve_irr(cashflows: &[f64], target_disc: f64) -> f64 {
    if cashflows.len() < 2 {
        return f64::NAN;
    }
    let npv_at = |r: f64| -> f64 {
        let mut s = 0.0_f64;
        let mut df = 1.0_f64;
        let inv = 1.0 / (1.0 + r);
        for &cf in cashflows {
            s += cf * df;
            df *= inv;
        }
        s
    };
    let mut falling_roots: Vec<f64> = Vec::new();
    let mut other_roots: Vec<f64> = Vec::new();
    let mut prev_r = -0.90_f64;
    let mut prev_v = npv_at(prev_r);
    if prev_v.is_finite() && prev_v.abs() < 1e-9 {
        other_roots.push(prev_r);
    }
    let steps = 120usize;
    for k in 1..=steps {
        let r = if k <= 60 {
            -0.90 + (k as f64) * 0.025 // -0.90 .. +0.60
        } else {
            0.60 + ((k - 60) as f64) * 0.075 // +0.60 .. +5.10
        };
        let v = npv_at(r);
        if prev_v.is_finite() && v.is_finite() {
            if v.abs() < 1e-9 {
                if prev_v > 0.0 {
                    falling_roots.push(r);
                } else {
                    other_roots.push(r);
                }
            } else if prev_v != 0.0 && (prev_v > 0.0) != (v > 0.0) {
                let is_falling = prev_v > 0.0 && v < 0.0;
                let (mut lo, mut hi, mut v_lo) = (prev_r, r, prev_v);
                for _ in 0..60 {
                    let mid = 0.5 * (lo + hi);
                    let vm = npv_at(mid);
                    if vm.abs() < 1e-9 || (hi - lo) < 1e-10 {
                        lo = mid;
                        hi = mid;
                        break;
                    }
                    if (v_lo > 0.0) == (vm > 0.0) {
                        lo = mid;
                        v_lo = vm;
                    } else {
                        hi = mid;
                    }
                }
                let root = 0.5 * (lo + hi);
                if is_falling {
                    falling_roots.push(root);
                } else {
                    other_roots.push(root);
                }
            }
        }
        prev_r = r;
        prev_v = v;
    }
    if let Some(&best) = falling_roots.last() {
        return best;
    }
    if !other_roots.is_empty() {
        return *other_roots
            .iter()
            .min_by(|a, b| (*a - target_disc).abs().total_cmp(&(*b - target_disc).abs()))
            .unwrap();
    }
    f64::NAN
}

/// Per-candidate metric tuple:
/// `(cand_idx, dc_kw, ac_kw, bess_kwh, y1_export_mwh, y1_clipped_mwh, specific_yield_kwh_kwp,
///   lcoe, irr_pct, npv, capex_total, pareto_rank)`
#[allow(clippy::type_complexity)]
pub type CandidateEvalRow = (usize, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, usize);

/// Return type: `(all_candidates_metrics, pareto_front_indices)`
#[allow(clippy::type_complexity)]
pub type ParetoOptResult = (Vec<CandidateEvalRow>, Vec<usize>);

/// Full-stack `rayon`-parallel 8,760h physics + multi-year BESS dispatch + 25y financial Pareto optimizer.
///
/// Each candidate tuple is:
/// `(arch_code [0=fixed,1=tracker,2=dome], tilt_deg, azimuth_deg, gcr, dc_ac_ratio,
///   bess_hours, bess_power_ratio, capex_per_kw_dc, opex_per_kw_yr)`.
#[pyfunction]
#[pyo3(signature = (
    candidates,
    latitude_deg,
    usable_site_area_m2,
    ghi, dhi, tamb, wind_vel, tariff_hourly,
    longitude_deg=None,
    time_zone_hours=None,
    module_eff=0.215,
    bifaciality=0.75,
    albedo=0.22,
    dc_loss_frac=0.06,
    inv_eff=0.985,
    gamma_p_per_c=-0.0032,
    max_dc_kw=0.0,
    grid_export_limit_kw=0.0,
    v_stow_enter_ms=15.0,
    v_stow_exit_ms=12.0,
    bess_capex_per_kwh=180.0,
    bess_capex_per_kw=60.0,
    bess_opex_per_kwh_yr=4.0,
    bess_rte=0.88,
    bess_augment_year=12,
    bess_augment_frac=0.35,
    fixed_capex=0.0,
    project_life_years=25,
    discount_rate_pct=7.0,
    deg_y1_pct=1.0,
    deg_annual_pct=0.4,
    opex_escalation_pct=2.0,
    cit_rate_pct=25.0
))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn optimize_predesign_pareto_rs(
    py: Python<'_>,
    candidates: Vec<(u8, f64, f64, f64, f64, f64, f64, f64, f64)>,
    latitude_deg: f64,
    usable_site_area_m2: f64,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    tamb: Vec<f64>,
    wind_vel: Vec<f64>,
    tariff_hourly: Vec<f64>,
    longitude_deg: Option<f64>,
    time_zone_hours: Option<f64>,
    module_eff: f64,
    bifaciality: f64,
    albedo: f64,
    dc_loss_frac: f64,
    inv_eff: f64,
    gamma_p_per_c: f64,
    max_dc_kw: f64,
    grid_export_limit_kw: f64,
    v_stow_enter_ms: f64,
    v_stow_exit_ms: f64,
    bess_capex_per_kwh: f64,
    bess_capex_per_kw: f64,
    bess_opex_per_kwh_yr: f64,
    bess_rte: f64,
    bess_augment_year: usize,
    bess_augment_frac: f64,
    fixed_capex: f64,
    project_life_years: usize,
    discount_rate_pct: f64,
    deg_y1_pct: f64,
    deg_annual_pct: f64,
    opex_escalation_pct: f64,
    cit_rate_pct: f64,
) -> PyResult<ParetoOptResult> {
    if candidates.is_empty() {
        return Err(PyValueError::new_err("candidates must be non-empty"));
    }
    let n_h = ghi.len();
    if n_h == 0 || dhi.len() != n_h || tamb.len() != n_h || wind_vel.len() != n_h || tariff_hourly.len() != n_h {
        return Err(PyValueError::new_err("Weather and tariff arrays must have matching non-zero length"));
    }
    if !latitude_deg.is_finite() || !(-89.0..=89.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be finite in [-89, 89]"));
    }
    if longitude_deg.is_some() != time_zone_hours.is_some() {
        return Err(PyValueError::new_err("Provide both longitude_deg and time_zone_hours or omit both"));
    }
    let meridian_offset_deg = match (longitude_deg, time_zone_hours) {
        (Some(lon), Some(tz)) => {
            if !lon.is_finite() || !(-180.0..=180.0).contains(&lon) || !tz.is_finite() || !(-12.0..=14.0).contains(&tz) {
                return Err(PyValueError::new_err("Invalid longitude_deg or time_zone_hours"));
            }
            lon - 15.0 * tz
        }
        _ => 0.0,
    };
    if !(usable_site_area_m2.is_finite() && usable_site_area_m2 > 0.0
        && module_eff.is_finite() && (0.05..=0.45).contains(&module_eff)
        && bifaciality.is_finite() && (0.0..=1.0).contains(&bifaciality)
        && albedo.is_finite() && (0.0..=1.0).contains(&albedo)
        && dc_loss_frac.is_finite() && (0.0..=0.5).contains(&dc_loss_frac)
        && inv_eff.is_finite() && (0.7..=1.0).contains(&inv_eff)
        && gamma_p_per_c.is_finite() && (-0.01..=0.0).contains(&gamma_p_per_c)
        && max_dc_kw.is_finite() && max_dc_kw >= 0.0
        && grid_export_limit_kw.is_finite() && grid_export_limit_kw >= 0.0
        && v_stow_enter_ms.is_finite() && v_stow_exit_ms.is_finite() && v_stow_enter_ms > 0.0 && v_stow_exit_ms >= 0.0 && v_stow_exit_ms <= v_stow_enter_ms
        && bess_capex_per_kwh.is_finite() && bess_capex_per_kwh >= 0.0
        && bess_capex_per_kw.is_finite() && bess_capex_per_kw >= 0.0
        && bess_opex_per_kwh_yr.is_finite() && bess_opex_per_kwh_yr >= 0.0
        && bess_rte.is_finite() && (0.5..=1.0).contains(&bess_rte)
        && bess_augment_frac.is_finite() && (0.0..=1.0).contains(&bess_augment_frac)
        && fixed_capex.is_finite() && fixed_capex >= 0.0
        && (1..=50).contains(&project_life_years)
        && discount_rate_pct.is_finite() && (0.0..=50.0).contains(&discount_rate_pct)
        && deg_y1_pct.is_finite() && (0.0..=15.0).contains(&deg_y1_pct)
        && deg_annual_pct.is_finite() && (0.0..=10.0).contains(&deg_annual_pct)
        && opex_escalation_pct.is_finite() && (-10.0..=20.0).contains(&opex_escalation_pct)
        && cit_rate_pct.is_finite() && (0.0..=60.0).contains(&cit_rate_pct))
    {
        return Err(PyValueError::new_err("Invalid optimizer physical or financial parameter"));
    }
    for (ci, &(arch, tilt, az, gcr, dc_ac, bh, bpr, cpx, opx)) in candidates.iter().enumerate() {
        if arch > 2
            || !(tilt.is_finite() && (0.0..=85.0).contains(&tilt))
            || !(az.is_finite() && (-180.0..=180.0).contains(&az))
            || !(gcr.is_finite() && (0.10..=0.92).contains(&gcr))
            || !(dc_ac.is_finite() && (0.6..=3.0).contains(&dc_ac))
            || !(bh.is_finite() && (0.0..=12.0).contains(&bh))
            || !(bpr.is_finite() && (0.0..=2.0).contains(&bpr))
            || !(cpx.is_finite() && cpx > 0.0)
            || !(opx.is_finite() && opx >= 0.0)
        {
            return Err(PyValueError::new_err(format!("Invalid candidate specification at index {ci}")));
        }
    }
    for h in 0..n_h {
        if !(ghi[h].is_finite() && dhi[h].is_finite() && tamb[h].is_finite() && wind_vel[h].is_finite() && tariff_hourly[h].is_finite()) {
            return Err(PyValueError::new_err(format!("Non-finite weather or tariff value at hour {h}")));
        }
        if wind_vel[h] < 0.0 {
            return Err(PyValueError::new_err(format!("Negative wind_vel at hour {h}")));
        }
    }

    Ok(py.allow_threads(move || {
        let lat_r = latitude_deg * DEG2RAD;
        // Precompute hourly tracker stow flag with enter-priority hysteresis (no toggling when enter == exit)
        let mut stowed_arr = vec![false; n_h];
        let mut stowed = false;
        for h in 0..n_h {
            if wind_vel[h] >= v_stow_enter_ms {
                stowed = true;
            } else if wind_vel[h] <= v_stow_exit_ms {
                stowed = false;
            }
            stowed_arr[h] = stowed;
        }
        let solar: Vec<([f64; 3], f64, f64, f64, f64, f64, f64)> = (0..n_h)
            .into_par_iter()
            .map(|h| {
                let g_hor = ghi[h].max(0.0);
                let d_hor = dhi[h].clamp(0.0, g_hor);
                let (sun, sin_alt, g_ext) = solar_vector_hour(lat_r, h, meridian_offset_deg);
                let dni = if g_hor > 1.0 && sin_alt > 0.0175 {
                    ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0)
                } else {
                    0.0
                };
                let phi_true = if sin_alt > 0.0175 { sun[0].atan2(sun[2]) } else { 0.0 };
                (sun, sin_alt, g_ext, g_hor, d_hor, dni, phi_true)
            })
            .collect();

        // Precompute TOU charge/discharge thresholds supporting 2-tier, 3-tier, narrow peaks, and spot prices
        let mut sorted_tar = tariff_hourly.clone();
        sorted_tar.sort_by(|a, b| a.total_cmp(b));
        let inv_rte = 1.0 / bess_rte.max(0.5);
        let q_low = sorted_tar[(n_h * 18 / 100).min(n_h - 1)];
        let q_high = sorted_tar[(n_h * 82 / 100).min(n_h - 1)];
        let (p_low, p_high) = if q_high > q_low * inv_rte + 1e-6 && q_high > 0.0 {
            (q_low, q_high)
        } else {
            let p_min = sorted_tar[0];
            let p_max = sorted_tar[n_h - 1];
            let span = p_max - p_min;
            (p_min + 0.15 * span, p_max - 0.15 * span)
        };
        let has_tou_spread = p_high > 0.0 && p_high > p_low * inv_rte + 1e-6;
        let eta_one = bess_rte.sqrt();
        let annualize_scale = 8760.0 / (n_h as f64);

        let disc = discount_rate_pct / 100.0;
        let deg1 = deg_y1_pct / 100.0;
        let dega = deg_annual_pct / 100.0;
        let esc = opex_escalation_pct / 100.0;
        let cit = cit_rate_pct / 100.0;
        let phi_max_r = 55.0 * DEG2RAD;

        // Evaluate all candidates in parallel
        let mut rows: Vec<CandidateEvalRow> = candidates
            .par_iter()
            .enumerate()
            .map(|(ci, &(arch, tilt_deg, az_deg, gcr, dc_ac, bess_hrs, bess_pr, cpx_kw, opx_kw))| {
                // Installed DC capacity from usable area, GCR, and module power density
                let mut dc_kw = usable_site_area_m2 * gcr * module_eff;
                if max_dc_kw > 0.0 && dc_kw > max_dc_kw {
                    dc_kw = max_dc_kw;
                }
                let ac_kw = dc_kw / dc_ac;
                let grid_cap_kw = if grid_export_limit_kw > 0.0 {
                    ac_kw.min(grid_export_limit_kw)
                } else {
                    ac_kw
                };
                let (bess_pcs_kw, bess_kwh) = if bess_hrs > 1e-6 && bess_pr > 1e-6 {
                    let pcs = ac_kw * bess_pr;
                    let kwh = pcs * bess_hrs;
                    if kwh > 1e-3 && pcs > 1e-3 { (pcs, kwh) } else { (0.0, 0.0) }
                } else {
                    (0.0, 0.0)
                };
                let use_bess = bess_kwh > 1e-3 && bess_pcs_kw > 1e-3;

                let tilt_r = tilt_deg * DEG2RAD;
                let az_r = az_deg * DEG2RAD;
                let pn_fix = [-az_r.sin() * tilt_r.sin(), -az_r.cos() * tilt_r.sin(), tilt_r.cos()];
                let az_e = (az_deg - 90.0) * DEG2RAD;
                let az_w = (az_deg + 90.0) * DEG2RAD;
                let pn_east = [-az_e.sin() * tilt_r.sin(), -az_e.cos() * tilt_r.sin(), tilt_r.cos()];
                let pn_west = [-az_w.sin() * tilt_r.sin(), -az_w.cos() * tilt_r.sin(), tilt_r.cos()];
                let cos_b_fix = tilt_r.cos();
                let sin_b_fix = tilt_r.sin();

                // E-W dome neighbor-ridge horizontal clearance & horizon diffuse mask
                let d_ridge = (2.0 / gcr - cos_b_fix).max(cos_b_fix);
                let alpha_mask = (sin_b_fix / d_ridge).atan();
                let f_diff_dome = 0.5 * (1.0 - alpha_mask.cos());

                let bifi_factor = if arch == 2 {
                    bifaciality * albedo * 0.20 * (1.0 - gcr * 0.5).max(0.1)
                } else {
                    bifaciality * albedo * 0.55 * (1.0 - gcr * 0.65).max(0.15)
                };

                // Stage 1: Compute undegraded hourly AC-equivalent power before inverter/grid clipping ONCE
                let mut p_ac_unc_base = vec![0.0_f64; n_h];
                for h in 0..n_h {
                    let (sun, sin_alt, g_ext, g_hor, d_hor, dni, phi_true) = solar[h];
                    let g_poa = if g_hor > 1.0 && sin_alt > 0.0175 {
                        match arch {
                            0 => {
                                // Fixed sheds with 1D inter-row beam shading
                                let sun_proj = (-sun[0] * az_r.sin() - sun[1] * az_r.cos()).max(0.0);
                                let f_shd = if sun_proj > 1e-4 {
                                    let tan_prof = sin_alt / sun_proj;
                                    let shd_len = cos_b_fix + sin_b_fix / tan_prof.max(0.02);
                                    (1.0 - 1.0 / (gcr * shd_len).max(1e-6)).clamp(0.0, 1.0)
                                } else {
                                    0.0
                                };
                                hay_davies_plane(sun, sin_alt, g_ext, g_hor, d_hor, dni, pn_fix, cos_b_fix, albedo, f_shd, 0.0)
                            }
                            1 => {
                                // Single-axis tracker with backtracking + wind-stow
                                let phi_use = if stowed_arr[h] {
                                    0.0
                                } else {
                                    let mut phi = phi_true.clamp(-phi_max_r, phi_max_r);
                                    let cos_pt = phi_true.cos().abs();
                                    if cos_pt < gcr {
                                        let bt_d = (cos_pt / gcr).clamp(-1.0, 1.0).acos();
                                        let sgn = if phi_true >= 0.0 { 1.0 } else { -1.0 };
                                        phi = (phi_true - sgn * bt_d).clamp(-phi_max_r, phi_max_r);
                                    }
                                    phi
                                };
                                let pn_t = [phi_use.sin(), 0.0, phi_use.cos()];
                                hay_davies_plane(sun, sin_alt, g_ext, g_hor, d_hor, dni, pn_t, phi_use.cos(), albedo, 0.0, 0.0)
                            }
                            _ => {
                                // East-West symmetric dome with inter-dome neighbor-ridge beam + diffuse shading
                                let sp_e = (-sun[0] * az_e.sin() - sun[1] * az_e.cos()).max(0.0);
                                let f_shd_e = if sp_e > 1e-4 && tilt_r > 1e-6 {
                                    let tp = sin_alt / sp_e;
                                    ((sin_b_fix - d_ridge * tp) / (sin_b_fix + cos_b_fix * tp)).clamp(0.0, 1.0)
                                } else {
                                    0.0
                                };
                                let sp_w = (-sun[0] * az_w.sin() - sun[1] * az_w.cos()).max(0.0);
                                let f_shd_w = if sp_w > 1e-4 && tilt_r > 1e-6 {
                                    let tp = sin_alt / sp_w;
                                    ((sin_b_fix - d_ridge * tp) / (sin_b_fix + cos_b_fix * tp)).clamp(0.0, 1.0)
                                } else {
                                    0.0
                                };
                                let ge = hay_davies_plane(sun, sin_alt, g_ext, g_hor, d_hor, dni, pn_east, cos_b_fix, albedo, f_shd_e, f_diff_dome);
                                let gw = hay_davies_plane(sun, sin_alt, g_ext, g_hor, d_hor, dni, pn_west, cos_b_fix, albedo, f_shd_w, f_diff_dome);
                                0.5 * (ge + gw)
                            }
                        }
                    } else {
                        0.0
                    };

                    let g_eff = g_poa + g_hor * bifi_factor;
                    if g_eff > 1.0 {
                        let t_cell = tamb[h] + g_eff / (25.0 + 6.84 * wind_vel[h]);
                        let temp_f = (1.0 + gamma_p_per_c * (t_cell - 25.0)).clamp(0.6, 1.15);
                        p_ac_unc_base[h] = dc_kw * (g_eff / 1000.0) * temp_f * (1.0 - dc_loss_frac) * inv_eff;
                    }
                }

                // Stage 2: Exact multi-year pre-clipping PV degradation + BESS fade/augmentation + cash flows
                let capex_pv = dc_kw * cpx_kw + fixed_capex;
                let capex_bess = bess_kwh * bess_capex_per_kwh + bess_pcs_kw * bess_capex_per_kw;
                let capex_tot = capex_pv + capex_bess;
                let opex_y1 = dc_kw * opx_kw + bess_kwh * bess_opex_per_kwh_yr;
                let annual_depr = capex_tot / (project_life_years as f64);

                let mut cashflows = Vec::with_capacity(project_life_years + 1);
                cashflows.push(-capex_tot);
                let mut pv_cost = capex_tot;
                let mut pv_energy_kwh = 0.0_f64;
                let mut npv = -capex_tot;
                let mut y1_exp_kwh = 0.0_f64;
                let mut y1_clip_kwh = 0.0_f64;

                for yr in 1..=project_life_years {
                    let pv_deg_f = (1.0 - deg1) * (1.0 - dega).powi((yr - 1) as i32);
                    let mut exp_yr_kwh = 0.0_f64;
                    let mut clip_yr_kwh = 0.0_f64;
                    let mut rev_yr = 0.0_f64;

                    if !use_bess {
                        for h in 0..n_h {
                            let p_unc = p_ac_unc_base[h] * pv_deg_f;
                            if p_unc <= 0.0 {
                                continue;
                            }
                            let p_inv = p_unc.min(ac_kw);
                            let p_exp = p_inv.min(grid_cap_kw);
                            exp_yr_kwh += p_exp;
                            clip_yr_kwh += (p_unc - p_exp).max(0.0);
                            rev_yr += p_exp * tariff_hourly[h];
                        }
                    } else {
                        let base_soh = (1.0 - BESS_DEG_ANNUAL).powi((yr - 1) as i32);
                        let aug_soh = if bess_augment_year >= 1 && yr >= bess_augment_year && bess_augment_frac > 0.0 {
                            bess_augment_frac * (1.0 - BESS_DEG_ANNUAL).powi((yr - bess_augment_year) as i32)
                        } else {
                            0.0
                        };
                        let cap_yr = bess_kwh * (base_soh + aug_soh).min(1.0);
                        let soc_min = 0.10 * cap_yr;
                        let soc_max = 0.90 * cap_yr;
                        let mut soc = soc_min;

                        for h in 0..n_h {
                            let p_unc = p_ac_unc_base[h] * pv_deg_f;
                            let p_inv = p_unc.min(ac_kw);
                            let p_inv_clip = (p_unc - p_inv).max(0.0);
                            let mut p_exp = p_inv.min(grid_cap_kw);
                            let p_grid_curt = (p_inv - p_exp).max(0.0);
                            let p_avail_clip = p_inv_clip + p_grid_curt;
                            let mut p_clip_h = p_avail_clip;

                            let price = tariff_hourly[h];
                            let mut pcs_rem = bess_pcs_kw;
                            let mut charged_this_hour = false;

                            // 1. Recover inverter clipping + grid curtailment into BESS first
                            if p_avail_clip > 1e-6 && soc < soc_max {
                                let chg = p_avail_clip.min(pcs_rem).min((soc_max - soc) / eta_one);
                                if chg > 0.0 {
                                    soc += chg * eta_one;
                                    pcs_rem -= chg;
                                    p_clip_h = (p_clip_h - chg).max(0.0);
                                    charged_this_hour = true;
                                }
                            }
                            // 2. TOU arbitrage or flat-tariff discharge of recovered clipping
                            if has_tou_spread {
                                if price <= p_low && p_exp > 1e-6 && pcs_rem > 1e-6 && soc < soc_max {
                                    let chg = p_exp.min(pcs_rem).min((soc_max - soc) / eta_one);
                                    if chg > 0.0 {
                                        soc += chg * eta_one;
                                        p_exp -= chg;
                                    }
                                } else if !charged_this_hour && price >= p_high && price > 0.0 && soc > soc_min && p_exp < grid_cap_kw {
                                    let headroom = (grid_cap_kw - p_exp).min(pcs_rem);
                                    let dis_ac = headroom.min((soc - soc_min) * eta_one);
                                    if dis_ac > 0.0 {
                                        soc -= dis_ac / eta_one;
                                        p_exp += dis_ac;
                                    }
                                }
                            } else if !charged_this_hour && price > 0.0 && soc > soc_min && p_exp < grid_cap_kw {
                                let headroom = (grid_cap_kw - p_exp).min(pcs_rem);
                                let dis_ac = headroom.min((soc - soc_min) * eta_one);
                                if dis_ac > 0.0 {
                                    soc -= dis_ac / eta_one;
                                    p_exp += dis_ac;
                                }
                            }

                            exp_yr_kwh += p_exp;
                            clip_yr_kwh += p_clip_h;
                            rev_yr += p_exp * price;
                        }
                    }

                    exp_yr_kwh *= annualize_scale;
                    clip_yr_kwh *= annualize_scale;
                    rev_yr *= annualize_scale;
                    if yr == 1 {
                        y1_exp_kwh = exp_yr_kwh;
                        y1_clip_kwh = clip_yr_kwh;
                    }

                    let opex_yr = opex_y1 * (1.0 + esc).powi((yr - 1) as i32);
                    let aug_yr = if use_bess && bess_augment_year == yr && bess_augment_frac > 0.0 {
                        bess_augment_frac * bess_kwh * bess_capex_per_kwh
                    } else {
                        0.0
                    };
                    let ebt = rev_yr - opex_yr - annual_depr;
                    let tax = if ebt > 0.0 { ebt * cit } else { 0.0 };
                    let cf = rev_yr - opex_yr - tax - aug_yr;
                    let df = (1.0 + disc).powi(-(yr as i32));
                    pv_cost += (opex_yr + aug_yr) * df;
                    pv_energy_kwh += exp_yr_kwh * df;
                    npv += cf * df;
                    cashflows.push(cf);
                }

                let y1_export_mwh = y1_exp_kwh / 1000.0;
                let y1_clipped_mwh = y1_clip_kwh / 1000.0;
                let spec_yield = if dc_kw > 1e-6 { y1_exp_kwh / dc_kw } else { 0.0 };
                let lcoe = if pv_energy_kwh > 1e-6 { pv_cost / pv_energy_kwh } else { f64::INFINITY };
                let irr_raw = solve_irr(&cashflows, disc);
                let irr_pct = if irr_raw.is_finite() { irr_raw * 100.0 } else { -100.0 };

                (ci, dc_kw, ac_kw, bess_kwh, y1_export_mwh, y1_clipped_mwh, spec_yield, lcoe, irr_pct, npv, capex_tot, 1usize)
            })
            .collect();

        // Exact non-dominated Pareto Front extraction: minimize LCOE (7), maximize IRR (8), maximize NPV (9)
        let nc = rows.len();
        let mut front: Vec<usize> = Vec::new();
        for i in 0..nc {
            let mut dominated = false;
            let (li, ii, ni) = (rows[i].7, rows[i].8, rows[i].9);
            for j in 0..nc {
                if i == j { continue; }
                let (lj, ij, nj) = (rows[j].7, rows[j].8, rows[j].9);
                let no_worse = lj <= li + 1e-9 && ij >= ii - 1e-9 && nj >= ni - 1e-6;
                let strictly_better = lj < li - 1e-9 || ij > ii + 1e-9 || nj > ni + 1e-6;
                if no_worse && strictly_better {
                    dominated = true;
                    break;
                }
            }
            if !dominated {
                rows[i].11 = 0;
                front.push(i);
            }
        }
        // Sort Pareto front deterministically by ascending LCOE, then descending IRR
        front.sort_by(|&a, &b| {
            rows[a].7.total_cmp(&rows[b].7).then_with(|| rows[b].8.total_cmp(&rows[a].8)).then_with(|| a.cmp(&b))
        });

        (rows, front)
    }))
}
