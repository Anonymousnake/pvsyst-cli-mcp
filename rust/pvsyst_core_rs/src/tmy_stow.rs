//! Rust Multi-Year Bankable TMY Synthesis (Sandia-style Finkelstein-Schafer),
//! Measured Inter-Annual Variability (IAV / P50-P99), 50-Year Gumbel Extreme Wind Load,
//! and 8,760h Tracker Wind-Stow Hysteresis + Marion Snow-Shedding Loss Engine (v0.34.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact parity with pure-Python fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::collections::BTreeMap;
use std::f64::consts::PI;

const DEG2RAD: f64 = PI / 180.0;
const MONTH_DAYS: [usize; 12] = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
const EULER_MASCHERONI: f64 = 0.5772156649015329;
const GUMBEL_Y50: f64 = 3.901938658074888; // -ln(-ln(1 - 1/50))

#[inline]
fn is_leap_year(y: i32) -> bool {
    (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)
}

/// Neumaier compensated summation matching Python `math.fsum` precision on large annual totals.
#[inline]
fn neumaier_sum(vals: impl IntoIterator<Item = f64>) -> f64 {
    let mut sum = 0.0_f64;
    let mut c = 0.0_f64;
    for x in vals {
        let t = sum + x;
        if sum.abs() >= x.abs() {
            c += (sum - t) + x;
        } else {
            c += (x - t) + sum;
        }
        sum = t;
    }
    sum + c
}

/// Hourly solar vector in ENU `(sun_enu, sin_alt, g_ext)` with EOT & optional legal-time meridian offset.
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
fn lower_bound(sorted: &[f64], x: f64) -> usize {
    let mut lo = 0usize;
    let mut hi = sorted.len();
    while lo < hi {
        let mid = lo + (hi - lo) / 2;
        if sorted[mid] < x {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    lo
}

#[inline]
fn upper_bound(sorted: &[f64], x: f64) -> usize {
    let mut lo = 0usize;
    let mut hi = sorted.len();
    while lo < hi {
        let mid = lo + (hi - lo) / 2;
        if sorted[mid] <= x {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    lo
}

/// Tie-symmetric midpoint empirical CDF Finkelstein-Schafer statistic.
#[inline]
fn finkelstein_schafer(long_sorted: &[f64], cand_sorted: &[f64]) -> f64 {
    let n_long = long_sorted.len() as f64;
    let n_cand = cand_sorted.len() as f64;
    if n_long <= 0.0 || n_cand <= 0.0 {
        return 0.0;
    }
    let mut acc = 0.0_f64;
    for &x in cand_sorted {
        let f_long = 0.5 * ((lower_bound(long_sorted, x) + upper_bound(long_sorted, x)) as f64) / n_long;
        let f_cand = 0.5 * ((lower_bound(cand_sorted, x) + upper_bound(cand_sorted, x)) as f64) / n_cand;
        acc += (f_long - f_cand).abs();
    }
    acc / n_cand
}

fn cosine_smooth_seams(series: &mut [f64], seams: &[usize], half_window: usize) {
    let n = series.len();
    if n == 0 || half_window == 0 || seams.is_empty() {
        return;
    }
    let w = half_window.min(24);
    let orig = series.to_vec();
    for &b in seams {
        let left_end = (b + n - 1) % n;
        let right_start = b % n;
        let jump = orig[right_start] - orig[left_end];
        if jump.abs() <= 1e-12 {
            continue;
        }
        for k in 0..w {
            let frac = 0.5 * (1.0 - ((k as f64 + 0.5) / (w as f64) * PI).cos());
            let delta = 0.5 * jump * (1.0 - frac);
            let li = (b + n - 1 - k) % n;
            let ri = (b + k) % n;
            series[li] += delta;
            series[ri] -= delta;
        }
    }
}

/// Return type for `synthesize_tmy_multiyear_rs`:
/// `((ghi_8760, dhi_8760, tamb_8760, wind_8760), (selected_years_12, fs_scores_12),
///   (complete_years, annual_ghi_kwh), (mean_ghi, iav_pct, p50, p75, p90, p95, p99),
///   (v50_ms, q50_pa, max_obs_wind_ms, n_complete_years))`
#[allow(clippy::type_complexity)]
pub type TmySynthesisResult = (
    (Vec<f64>, Vec<f64>, Vec<f64>, Vec<f64>),
    (Vec<i32>, Vec<f64>),
    (Vec<i32>, Vec<f64>),
    (f64, f64, f64, f64, f64, f64, f64),
    (f64, f64, f64, usize),
);

/// Multi-year bankable TMY synthesis (Sandia-style weighted daily Finkelstein-Schafer),
/// measured IAV / P50-P99 exceedance, and 50-year Gumbel extreme wind pressure.
#[pyfunction]
#[pyo3(signature = (
    years, months, days, hours, ghi, dhi, tamb, wind_vel,
    weights=(0.50, 0.25, 0.15, 0.10),
    smooth_hours=6,
    smooth_wind=false,
    air_density_kg_m3=1.225
))]
#[allow(clippy::too_many_arguments)]
pub fn synthesize_tmy_multiyear_rs(
    py: Python<'_>,
    years: Vec<i32>,
    months: Vec<u8>,
    days: Vec<u8>,
    hours: Vec<u8>,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    tamb: Vec<f64>,
    wind_vel: Vec<f64>,
    weights: (f64, f64, f64, f64),
    smooth_hours: usize,
    smooth_wind: bool,
    air_density_kg_m3: f64,
) -> PyResult<TmySynthesisResult> {
    let n = years.len();
    if n == 0
        || months.len() != n
        || days.len() != n
        || hours.len() != n
        || ghi.len() != n
        || dhi.len() != n
        || tamb.len() != n
        || wind_vel.len() != n
    {
        return Err(PyValueError::new_err("All weather input columns must have matching non-zero length"));
    }
    let (wg, wd, wt, ww) = weights;
    if !(wg.is_finite() && wd.is_finite() && wt.is_finite() && ww.is_finite())
        || wg < 0.0 || wd < 0.0 || wt < 0.0 || ww < 0.0
        || (wg + wd + wt + ww) <= 1e-12
    {
        return Err(PyValueError::new_err("weights must be finite non-negative with positive sum"));
    }
    if smooth_hours > 24 {
        return Err(PyValueError::new_err("smooth_hours must be in 0..=24"));
    }
    if !air_density_kg_m3.is_finite() || !(0.5..=2.0).contains(&air_density_kg_m3) {
        return Err(PyValueError::new_err("air_density_kg_m3 must be finite in [0.5, 2.0]"));
    }
    for i in 0..n {
        let y = years[i];
        let m = months[i];
        let d = days[i];
        let h = hours[i];
        if !(1..=12).contains(&m) || h > 23 {
            return Err(PyValueError::new_err(format!("Invalid calendar timestamp at row {i}")));
        }
        let max_d = if m == 2 && is_leap_year(y) { 29 } else { MONTH_DAYS[(m - 1) as usize] as u8 };
        if d == 0 || d > max_d {
            return Err(PyValueError::new_err(format!("Invalid calendar date {y}-{m:02}-{d:02} at row {i}")));
        }
        let (g, dv, t, w) = (ghi[i], dhi[i], tamb[i], wind_vel[i]);
        if !(g.is_finite() && dv.is_finite() && t.is_finite() && w.is_finite()) {
            return Err(PyValueError::new_err(format!("Non-finite weather sample at row {i}")));
        }
        if g < 0.0 || dv < 0.0 || dv > g + 1e-6 || w < 0.0 || t <= -273.15 {
            return Err(PyValueError::new_err(format!("Out-of-range weather value at row {i}")));
        }
    }

    let w_sum = wg + wd + wt + ww;
    let w_norm = [wg / w_sum, wd / w_sum, wt / w_sum, ww / w_sum];

    py.allow_threads(move || {
        // Bucket validated hourly rows by (year, month); retain valid Feb 29 hours for February CDF & annual wind peak
        let mut month_slots: [BTreeMap<i32, Vec<Option<[f64; 4]>>>; 12] = std::array::from_fn(|_| BTreeMap::new());
        let mut feb29_slots: BTreeMap<i32, Vec<Option<[f64; 4]>>> = BTreeMap::new();
        let mut annual_max_wind: BTreeMap<i32, f64> = BTreeMap::new();
        let mut max_obs_wind = 0.0_f64;

        for i in 0..n {
            let y = years[i];
            let m_idx = (months[i] - 1) as usize;
            let day = days[i] as usize;
            let hr = hours[i] as usize;
            let wv = wind_vel[i];
            if wv > max_obs_wind {
                max_obs_wind = wv;
            }
            let e = annual_max_wind.entry(y).or_insert(0.0);
            if wv > *e {
                *e = wv;
            }
            let row = [ghi[i], dhi[i].min(ghi[i]), tamb[i], wv];
            if m_idx == 1 && day == 29 {
                let slots = feb29_slots.entry(y).or_insert_with(|| vec![None; 24]);
                slots[hr] = Some(row);
                continue;
            }
            let mdays = MONTH_DAYS[m_idx];
            let slot_idx = (day - 1) * 24 + hr;
            let slots = month_slots[m_idx].entry(y).or_insert_with(|| vec![None; mdays * 24]);
            slots[slot_idx] = Some(row);
        }

        // Complete candidate months per calendar month (exact 28-day Feb for 8,760h assembly + optional Feb 29 daily mean for CDF)
        let mut complete_by_month: Vec<Vec<(i32, Vec<[f64; 4]>, Option<[f64; 4]>)>> = Vec::with_capacity(12);
        let mut year_month_count: BTreeMap<i32, usize> = BTreeMap::new();
        let mut year_ghi_wh: BTreeMap<i32, Vec<f64>> = BTreeMap::new();
        for m_idx in 0..12 {
            let mut cands: Vec<(i32, Vec<[f64; 4]>, Option<[f64; 4]>)> = Vec::new();
            for (&y, slots) in &month_slots[m_idx] {
                if slots.iter().all(|s| s.is_some()) {
                    let vals: Vec<[f64; 4]> = slots.iter().map(|s| s.unwrap()).collect();
                    let m_ghi = neumaier_sum(vals.iter().map(|v| v[0]));
                    *year_month_count.entry(y).or_insert(0) += 1;
                    year_ghi_wh.entry(y).or_default().push(m_ghi);
                    let feb29_mean = if m_idx == 1 {
                        feb29_slots.get(&y).and_then(|f29| {
                            if f29.iter().all(|s| s.is_some()) {
                                let mut s = [0.0_f64; 4];
                                for r in f29.iter().map(|x| x.unwrap()) {
                                    for v in 0..4 { s[v] += r[v]; }
                                }
                                Some([s[0] / 24.0, s[1] / 24.0, s[2] / 24.0, s[3] / 24.0])
                            } else {
                                None
                            }
                        })
                    } else {
                        None
                    };
                    cands.push((y, vals, feb29_mean));
                }
            }
            if cands.is_empty() {
                return Err(PyValueError::new_err(format!(
                    "No complete candidate year available for calendar month {}",
                    m_idx + 1
                )));
            }
            complete_by_month.push(cands);
        }

        // Parallel weighted daily Finkelstein-Schafer selection across 12 months
        let selected_months: Vec<(i32, f64, Vec<[f64; 4]>)> = (0..12)
            .into_par_iter()
            .map(|m_idx| {
                let cands = &complete_by_month[m_idx];
                let d_cnt = MONTH_DAYS[m_idx];
                let n_cands = cands.len();
                let mut daily_by_cand: Vec<[Vec<f64>; 4]> = Vec::with_capacity(n_cands);
                let mut long_pools: [Vec<f64>; 4] = std::array::from_fn(|_| Vec::with_capacity(n_cands * (d_cnt + 1)));

                for (_y, hours_m, feb29_mean) in cands {
                    let mut d_vars: [Vec<f64>; 4] = std::array::from_fn(|_| Vec::with_capacity(d_cnt + 1));
                    for d in 0..d_cnt {
                        let base = d * 24;
                        let mut sums = [0.0_f64; 4];
                        for h in 0..24 {
                            let row = hours_m[base + h];
                            for v in 0..4 { sums[v] += row[v]; }
                        }
                        for v in 0..4 {
                            let mean_v = sums[v] / 24.0;
                            d_vars[v].push(mean_v);
                            long_pools[v].push(mean_v);
                        }
                    }
                    // Retain valid Feb 29 daily mean in the long-term February reference pool (NREL TMY2/3 convention)
                    if let Some(f29) = feb29_mean {
                        for v in 0..4 {
                            d_vars[v].push(f29[v]);
                            long_pools[v].push(f29[v]);
                        }
                    }
                    for v in 0..4 {
                        d_vars[v].sort_by(|a, b| a.total_cmp(b));
                    }
                    daily_by_cand.push(d_vars);
                }
                for v in 0..4 {
                    long_pools[v].sort_by(|a, b| a.total_cmp(b));
                }

                let mut best_idx = 0usize;
                let mut best_ws = f64::INFINITY;
                for ci in 0..n_cands {
                    let mut ws = 0.0_f64;
                    for v in 0..4 {
                        if w_norm[v] > 0.0 {
                            ws += w_norm[v] * finkelstein_schafer(&long_pools[v], &daily_by_cand[ci][v]);
                        }
                    }
                    if ws < best_ws - 1e-12 {
                        best_ws = ws;
                        best_idx = ci;
                    }
                }
                let (best_y, ref best_rows, _) = cands[best_idx];
                (best_y, best_ws, best_rows.clone())
            })
            .collect();

        let mut ghi_tmy = Vec::with_capacity(8760);
        let mut dhi_tmy = Vec::with_capacity(8760);
        let mut tamb_tmy = Vec::with_capacity(8760);
        let mut wind_tmy = Vec::with_capacity(8760);
        let mut selected_years = Vec::with_capacity(12);
        let mut fs_scores = Vec::with_capacity(12);
        let mut boundaries = Vec::with_capacity(12);

        for (y, ws, rows) in selected_months {
            boundaries.push(ghi_tmy.len());
            selected_years.push(y);
            fs_scores.push(ws);
            for r in rows {
                ghi_tmy.push(r[0]);
                dhi_tmy.push(r[1]);
                tamb_tmy.push(r[2]);
                wind_tmy.push(r[3]);
            }
        }

        // Smooth ONLY discontinuous year seams; skip contiguous months from the same source year!
        if smooth_hours > 0 {
            let mut discontinuous_seams: Vec<usize> = Vec::with_capacity(12);
            for m in 0..12 {
                let is_contiguous = if m == 0 {
                    selected_years[0] == selected_years[11] + 1
                } else {
                    selected_years[m] == selected_years[m - 1]
                };
                if !is_contiguous {
                    discontinuous_seams.push(boundaries[m]);
                }
            }
            cosine_smooth_seams(&mut tamb_tmy, &discontinuous_seams, smooth_hours);
            if smooth_wind {
                cosine_smooth_seams(&mut wind_tmy, &discontinuous_seams, smooth_hours);
                for w in &mut wind_tmy {
                    if *w < 0.0 { *w = 0.0; }
                }
            }
        }

        // Measured IAV, P50/P75/P90/P95/P99 annual GHI, and 50-year Gumbel extreme wind (requires >= 2 complete years)
        let mut complete_years: Vec<i32> = Vec::new();
        let mut annual_ghi_kwh: Vec<f64> = Vec::new();
        let mut annual_winds: Vec<f64> = Vec::new();
        for (&y, &mc) in &year_month_count {
            if mc == 12 {
                complete_years.push(y);
                let tot_wh = year_ghi_wh.get(&y).map(|v| neumaier_sum(v.iter().copied())).unwrap_or(0.0);
                annual_ghi_kwh.push(tot_wh / 1000.0);
                annual_winds.push(annual_max_wind.get(&y).copied().unwrap_or(0.0));
            }
        }
        let n_comp = complete_years.len();
        let (mean_ghi, iav_pct, p50, p75, p90, p95, p99) = if n_comp >= 2 {
            let mu = neumaier_sum(annual_ghi_kwh.iter().copied()) / (n_comp as f64);
            let var = neumaier_sum(annual_ghi_kwh.iter().map(|&x| (x - mu) * (x - mu))) / ((n_comp - 1) as f64);
            let sigma = var.max(0.0).sqrt();
            let iav = if mu > 1e-6 { sigma / mu * 100.0 } else { 0.0 };
            (
                mu,
                iav,
                mu,
                (mu - 0.6744897501960817 * sigma).max(0.0),
                (mu - 1.2815515655446004 * sigma).max(0.0),
                (mu - 1.6448536269514722 * sigma).max(0.0),
                (mu - 2.3263478740408408 * sigma).max(0.0),
            )
        } else {
            (f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN, f64::NAN)
        };

        let (v50_ms, q50_pa) = if annual_winds.len() >= 2 {
            let nw = annual_winds.len() as f64;
            let w_mean = neumaier_sum(annual_winds.iter().copied()) / nw;
            let w_var = neumaier_sum(annual_winds.iter().map(|&x| (x - w_mean) * (x - w_mean))) / (nw - 1.0);
            let w_std = w_var.max(0.0).sqrt();
            let beta = (6.0_f64.sqrt() / PI) * w_std;
            let mu_g = w_mean - EULER_MASCHERONI * beta;
            let v50 = (mu_g + GUMBEL_Y50 * beta).max(max_obs_wind);
            (v50, 0.5 * air_density_kg_m3 * v50 * v50)
        } else {
            (f64::NAN, f64::NAN)
        };

        Ok((
            (ghi_tmy, dhi_tmy, tamb_tmy, wind_tmy),
            (selected_years, fs_scores),
            (complete_years, annual_ghi_kwh),
            (mean_ghi, iav_pct, p50, p75, p90, p95, p99),
            (v50_ms, q50_pa, max_obs_wind, n_comp),
        ))
    })
}

/// Return type for `simulate_wind_stow_and_snow_rs`:
/// `((poa_normal_kwh, poa_stowed_kwh, poa_eff_kwh, wind_stow_loss_pct, snow_loss_pct, total_weather_loss_pct),
///   (stow_hours, daylight_stow_hours, stow_events, snow_covered_hours, max_snow_load_kn_m2),
///   hourly_effective_factor)`
#[allow(clippy::type_complexity)]
pub type WindStowSnowResult = (
    (f64, f64, f64, f64, f64, f64),
    (usize, usize, usize, usize, f64),
    Vec<f64>,
);

/// 8,760h Tracker Wind-Stow Hysteresis State Machine & Marion Tilt-Driven Snow-Shedding Loss Engine.
#[pyfunction]
#[pyo3(signature = (
    latitude_deg, ghi, dhi, tamb, wind_vel,
    longitude_deg=None, time_zone_hours=None,
    is_tracker=true, tilt_deg=20.0, azimuth_deg=0.0, albedo=0.2,
    gcr=0.35, phi_max_deg=55.0, backtracking=true,
    v_stow_enter_ms=15.0, v_stow_exit_ms=12.0, min_stow_hours=1, stow_angle_deg=0.0,
    snow_precip_mm=None, snow_depth_cm=None,
    snow_melt_temp_c=1.0, snow_slide_coeff=70.0, snow_density_kg_m3=250.0
))]
#[allow(clippy::too_many_arguments)]
pub fn simulate_wind_stow_and_snow_rs(
    py: Python<'_>,
    latitude_deg: f64,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    tamb: Vec<f64>,
    wind_vel: Vec<f64>,
    longitude_deg: Option<f64>,
    time_zone_hours: Option<f64>,
    is_tracker: bool,
    tilt_deg: f64,
    azimuth_deg: f64,
    albedo: f64,
    gcr: f64,
    phi_max_deg: f64,
    backtracking: bool,
    v_stow_enter_ms: f64,
    v_stow_exit_ms: f64,
    min_stow_hours: usize,
    stow_angle_deg: f64,
    snow_precip_mm: Option<Vec<f64>>,
    snow_depth_cm: Option<Vec<f64>>,
    snow_melt_temp_c: f64,
    snow_slide_coeff: f64,
    snow_density_kg_m3: f64,
) -> PyResult<WindStowSnowResult> {
    let n = ghi.len();
    if n == 0 || dhi.len() != n || tamb.len() != n || wind_vel.len() != n {
        return Err(PyValueError::new_err("ghi, dhi, tamb, wind_vel must have matching non-zero length"));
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
                return Err(PyValueError::new_err("longitude_deg must be in [-180, 180] and time_zone_hours in [-12, 14]"));
            }
            lon - 15.0 * tz
        }
        _ => 0.0,
    };
    if !tilt_deg.is_finite() || !(0.0..=90.0).contains(&tilt_deg) {
        return Err(PyValueError::new_err("tilt_deg must be finite in [0, 90]"));
    }
    if !azimuth_deg.is_finite() || !(-180.0..=180.0).contains(&azimuth_deg) {
        return Err(PyValueError::new_err("azimuth_deg must be finite in [-180, 180]"));
    }
    if !albedo.is_finite() || !(0.0..=1.0).contains(&albedo) {
        return Err(PyValueError::new_err("albedo must be finite in [0, 1]"));
    }
    if !gcr.is_finite() || !(0.05..=0.95).contains(&gcr) {
        return Err(PyValueError::new_err("gcr must be finite in [0.05, 0.95]"));
    }
    if !phi_max_deg.is_finite() || !(0.0..=89.0).contains(&phi_max_deg) {
        return Err(PyValueError::new_err("phi_max_deg must be finite in [0, 89]"));
    }
    if !v_stow_enter_ms.is_finite() || !v_stow_exit_ms.is_finite() || v_stow_enter_ms <= 0.0 || v_stow_exit_ms < 0.0 || v_stow_exit_ms > v_stow_enter_ms {
        return Err(PyValueError::new_err("Require 0 <= v_stow_exit_ms <= v_stow_enter_ms and v_stow_enter_ms > 0"));
    }
    if !stow_angle_deg.is_finite() || !(-89.0..=89.0).contains(&stow_angle_deg) {
        return Err(PyValueError::new_err("stow_angle_deg must be finite in [-89, 89]"));
    }
    if !snow_melt_temp_c.is_finite() || !snow_slide_coeff.is_finite() || snow_slide_coeff <= 0.0 || !snow_density_kg_m3.is_finite() || !(50.0..=900.0).contains(&snow_density_kg_m3) {
        return Err(PyValueError::new_err("Invalid snow physical parameters"));
    }
    if let Some(ref sp) = snow_precip_mm {
        if sp.len() != n {
            return Err(PyValueError::new_err("snow_precip_mm length mismatch"));
        }
        for (i, &v) in sp.iter().enumerate() {
            if !v.is_finite() || v < 0.0 {
                return Err(PyValueError::new_err(format!("Invalid snow_precip_mm at index {i}")));
            }
        }
    }
    if let Some(ref sd) = snow_depth_cm {
        if sd.len() != n {
            return Err(PyValueError::new_err("snow_depth_cm length mismatch"));
        }
        for (i, &v) in sd.iter().enumerate() {
            if !v.is_finite() || v < 0.0 {
                return Err(PyValueError::new_err(format!("Invalid snow_depth_cm at index {i}")));
            }
        }
    }
    for i in 0..n {
        if !(ghi[i].is_finite() && dhi[i].is_finite() && tamb[i].is_finite() && wind_vel[i].is_finite()) {
            return Err(PyValueError::new_err(format!("Non-finite weather sample at index {i}")));
        }
        if wind_vel[i] < 0.0 {
            return Err(PyValueError::new_err(format!("Negative wind_vel at index {i}")));
        }
    }

    Ok(py.allow_threads(move || {
        let lat_r = latitude_deg * DEG2RAD;
        let tilt_r = tilt_deg * DEG2RAD;
        let az_r = azimuth_deg * DEG2RAD;
        let pn_fixed = [-az_r.sin() * tilt_r.sin(), -az_r.cos() * tilt_r.sin(), tilt_r.cos()];
        let phi_max_r = phi_max_deg * DEG2RAD;
        let stow_r = stow_angle_deg * DEG2RAD;

        let solar_data: Vec<([f64; 3], f64, f64, f64, f64)> = (0..n)
            .into_par_iter()
            .map(|h| {
                let (sun, sin_alt, g_ext) = solar_vector_hour(lat_r, h, meridian_offset_deg);
                let (phi_true, phi_norm) = if is_tracker && sin_alt > 0.0175 {
                    let pt = sun[0].atan2(sun[2]);
                    let mut phi = pt.clamp(-phi_max_r, phi_max_r);
                    let cos_pt = pt.cos().abs();
                    if backtracking && cos_pt < gcr {
                        let bt_d = (cos_pt / gcr).clamp(-1.0, 1.0).acos();
                        let sign = if pt >= 0.0 { 1.0 } else { -1.0 };
                        phi = (pt - sign * bt_d).clamp(-phi_max_r, phi_max_r);
                    }
                    (pt, phi)
                } else {
                    (0.0, 0.0)
                };
                (sun, sin_alt, g_ext, phi_true, phi_norm)
            })
            .collect();

        let hay_davies_poa = |sun: [f64; 3], sin_alt: f64, g_ext: f64, g_hor: f64, d_hor: f64, phi_r: f64, phi_true: f64, apply_row_shd: bool| -> f64 {
            if g_hor <= 1.0 || sin_alt <= 0.0175 {
                return 0.0;
            }
            let dni = ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0);
            let (cos_aoi, cos_beta) = if is_tracker {
                let ca = (sun[0] * phi_r.sin() + sun[2] * phi_r.cos()).clamp(0.0, 1.0);
                (ca, phi_r.cos())
            } else {
                let ca = (sun[0] * pn_fixed[0] + sun[1] * pn_fixed[1] + sun[2] * pn_fixed[2]).clamp(0.0, 1.0);
                (ca, tilt_r.cos())
            };
            let f_row_shd = if is_tracker && apply_row_shd && cos_aoi > 1e-4 {
                let denom = gcr * (phi_r - phi_true).cos().abs();
                if denom > 1e-6 {
                    (1.0 - phi_true.cos().abs() / denom).clamp(0.0, 1.0)
                } else {
                    0.0
                }
            } else {
                0.0
            };
            let ai = (dni / g_ext.max(1000.0)).clamp(0.0, 1.0);
            let rb = (cos_aoi / sin_alt.max(0.087)).min(5.0);
            let gb = dni * cos_aoi;
            let gd_circ = d_hor * ai * rb;
            let gd_iso = d_hor * (1.0 - ai) * 0.5 * (1.0 + cos_beta);
            let gd_alb = albedo * g_hor * 0.5 * (1.0 - cos_beta);
            ((gb + gd_circ) * (1.0 - f_row_shd) + gd_iso + gd_alb).max(0.0)
        };

        let mut stowed = false;
        let mut hold_rem: usize = 0;
        let mut stow_hours: usize = 0;
        let mut daylight_stow_hours: usize = 0;
        let mut stow_events: usize = 0;

        let mut snow_cover = 0.0_f64;
        let mut snow_depth_m = 0.0_f64;
        let mut prev_ground_cm = 0.0_f64;
        let mut snow_covered_hours: usize = 0;
        let mut max_snow_load_kn_m2 = 0.0_f64;

        let mut poa_norm_vec = Vec::with_capacity(n);
        let mut poa_stow_vec = Vec::with_capacity(n);
        let mut poa_eff_vec = Vec::with_capacity(n);
        let mut hourly_factor = Vec::with_capacity(n);

        for h in 0..n {
            let g_hor = ghi[h].max(0.0);
            let d_hor = dhi[h].clamp(0.0, g_hor);
            let ta = tamb[h];
            let wv = wind_vel[h];
            let (sun, sin_alt, g_ext, phi_true, phi_norm) = solar_data[h];

            if is_tracker {
                if !stowed {
                    if wv >= v_stow_enter_ms {
                        stowed = true;
                        stow_events += 1;
                        hold_rem = min_stow_hours.saturating_sub(1);
                    }
                } else if wv >= v_stow_enter_ms {
                    hold_rem = min_stow_hours.saturating_sub(1);
                } else if hold_rem > 0 {
                    hold_rem -= 1;
                } else if wv <= v_stow_exit_ms {
                    stowed = false;
                }
            }
            let phi_use = if stowed { stow_r } else { phi_norm };
            if stowed {
                stow_hours += 1;
                if g_hor > 1.0 && sin_alt > 0.0175 {
                    daylight_stow_hours += 1;
                }
            }

            let poa_norm = hay_davies_poa(sun, sin_alt, g_ext, g_hor, d_hor, phi_norm, phi_true, !backtracking);
            let poa_stow = if stowed {
                hay_davies_poa(sun, sin_alt, g_ext, g_hor, d_hor, phi_use, phi_true, true)
            } else {
                poa_norm
            };

            // 2. Marion snow accumulation, peak structural load recording (before shedding), and tilt-driven sliding
            if let Some(ref sd_cm) = snow_depth_cm {
                let cur_cm = sd_cm[h];
                if cur_cm > prev_ground_cm + 0.5 && ta <= 1.5 {
                    snow_cover = 1.0;
                    snow_depth_m += (cur_cm - prev_ground_cm) * 0.01;
                } else if cur_cm <= 0.01 && ta > snow_melt_temp_c {
                    snow_cover = (snow_cover - 0.15).max(0.0);
                    snow_depth_m = (snow_depth_m - 0.02).max(0.0);
                }
                prev_ground_cm = cur_cm;
            } else if let Some(ref sp_mm) = snow_precip_mm {
                let p_mm = sp_mm[h];
                if p_mm > 0.2 && ta <= 0.5 {
                    snow_cover = (snow_cover + (p_mm / 2.0).min(1.0)).min(1.0);
                    snow_depth_m += (p_mm * 0.001) * (1000.0 / snow_density_kg_m3);
                }
            }

            let beta_r = if is_tracker { phi_use.abs() } else { tilt_r };
            let beta_deg = beta_r / DEG2RAD;
            if snow_depth_m > 1e-6 {
                // Record peak structural snow load BEFORE hourly sliding/melt reduces the pack
                let load_kn = snow_depth_m * snow_density_kg_m3 * 9.80665 / 1000.0 * beta_r.cos();
                if load_kn > max_snow_load_kn_m2 {
                    max_snow_load_kn_m2 = load_kn;
                }
            }
            if snow_cover > 1e-6 {
                // Standard Marion (2013) sliding rate: 0.10 * sin(tilt) per hour once T_amb > -POA / m_slide
                if beta_deg >= 5.0 && ta > -poa_stow / snow_slide_coeff {
                    let slide = (0.10 * beta_r.sin()).min(1.0);
                    snow_cover = (snow_cover - slide).max(0.0);
                    snow_depth_m = (snow_depth_m * (1.0 - slide)).max(0.0);
                }
                if ta > snow_melt_temp_c {
                    let melt = (0.04 * (ta - snow_melt_temp_c) + 0.0002 * poa_stow).min(1.0);
                    snow_cover = (snow_cover - melt).max(0.0);
                    snow_depth_m = (snow_depth_m - melt * 0.05).max(0.0);
                }
            }
            if snow_cover <= 1e-6 {
                snow_cover = 0.0;
                snow_depth_m = 0.0;
            } else {
                snow_covered_hours += 1;
            }

            let poa_eff = poa_stow * (1.0 - snow_cover * 0.90);
            poa_norm_vec.push(poa_norm);
            poa_stow_vec.push(poa_stow);
            poa_eff_vec.push(poa_eff);
            hourly_factor.push(if poa_norm > 1e-6 { (poa_eff / poa_norm).clamp(0.0, 2.0) } else { 1.0 });
        }

        let poa_norm_wh = neumaier_sum(poa_norm_vec);
        let poa_stow_wh = neumaier_sum(poa_stow_vec);
        let poa_eff_wh = neumaier_sum(poa_eff_vec);
        let wind_stow_loss_pct = if poa_norm_wh > 1.0 {
            (poa_norm_wh - poa_stow_wh) / poa_norm_wh * 100.0
        } else {
            0.0
        };
        let snow_loss_pct = if poa_stow_wh > 1.0 {
            (poa_stow_wh - poa_eff_wh) / poa_stow_wh * 100.0
        } else {
            0.0
        };
        let total_weather_loss_pct = if poa_norm_wh > 1.0 {
            (poa_norm_wh - poa_eff_wh) / poa_norm_wh * 100.0
        } else {
            0.0
        };

        (
            (
                poa_norm_wh / 1000.0,
                poa_stow_wh / 1000.0,
                poa_eff_wh / 1000.0,
                wind_stow_loss_pct,
                snow_loss_pct,
                total_weather_loss_pct,
            ),
            (
                stow_hours,
                daylight_stow_hours,
                stow_events,
                snow_covered_hours,
                max_snow_load_kn_m2,
            ),
            hourly_factor,
        )
    }))
}
