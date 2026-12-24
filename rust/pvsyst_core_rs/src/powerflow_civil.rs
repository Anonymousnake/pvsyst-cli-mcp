//! Rust 8,760h Dynamic Thermal Cable/TCO Power-Flow (IEC 60287 / 60287-3-2) &
//! DEM Slope-Constrained Site Access Roads / Perimeter Fence Civil Planner (v0.32.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact parity with pure-Python fallbacks.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::BinaryHeap;

const SQRT3: f64 = 1.7320508075688772;

// Standard IEC 60228 cross-sections (mm^2) with 40 C air ampacity (Cu, Al) and unit cost (USD/m)
const IEC_SECTIONS: [(f64, f64, f64, f64, f64); 17] = [
    (4.0, 44.0, 34.0, 0.95, 0.65),
    (6.0, 57.0, 44.0, 1.35, 0.85),
    (10.0, 79.0, 61.0, 2.15, 1.25),
    (16.0, 107.0, 83.0, 3.20, 1.80),
    (25.0, 142.0, 110.0, 4.85, 2.55),
    (35.0, 176.0, 136.0, 6.60, 3.35),
    (50.0, 219.0, 169.0, 9.20, 4.50),
    (70.0, 279.0, 215.0, 12.80, 6.10),
    (95.0, 338.0, 261.0, 17.20, 8.00),
    (120.0, 392.0, 303.0, 21.60, 9.90),
    (150.0, 449.0, 347.0, 26.80, 12.10),
    (185.0, 513.0, 396.0, 32.90, 14.80),
    (240.0, 603.0, 466.0, 42.50, 18.90),
    (300.0, 691.0, 534.0, 53.00, 23.40),
    (400.0, 815.0, 630.0, 70.50, 30.80),
    (500.0, 932.0, 720.0, 88.00, 38.20),
    (630.0, 1068.0, 825.0, 110.50, 47.80),
];

/// Feeder tuple input:
/// `(length_1way_m, i_rated_a, i_design_a, v_nom_v, is_three_phase, is_aluminium, parallel_runs,
///   power_factor, x_ohm_per_km, max_vdrop_pct, burial_mode, min_section_mm2)`
pub type FeederInput = (f64, f64, f64, f64, bool, bool, usize, f64, f64, f64, u8, f64);

/// Evaluated section metrics tuple:
/// `(section_mm2, annual_loss_kwh, max_vdrop_pct, max_temp_c, capex_usd, pv_loss_usd, tco_usd, overvoltage_hours, compliant)`
type SectionEval = (f64, f64, f64, f64, f64, f64, f64, usize, bool);

/// Per-feeder result tuple: `(baseline_eval, optimal_eval, tco_savings_usd)`
pub type FeederTcoResult = (SectionEval, SectionEval, f64);

#[inline]
fn ac_skin_prox_factor(mm2: f64, is_3ph: bool) -> f64 {
    if !is_3ph || mm2 < 120.0 {
        1.0
    } else if mm2 < 240.0 {
        1.015
    } else if mm2 < 400.0 {
        1.035
    } else {
        1.065
    }
}

#[inline]
fn eval_feeder_section(
    f: FeederInput,
    mm2: f64,
    base_amp_air: f64,
    unit_usd_m: f64,
    load_frac: &[f64],
    tamb: &[f64],
    ghi: &[f64],
    tamb_mean: f64,
    derating: f64,
    soil_rho_km_w: f64,
    annual_scale: f64,
    pv_factor_usd_per_kwh: f64,
) -> SectionEval {
    let (len_1w, i_rated, i_design_in, v_nom, is_3ph, is_al, par_raw, pf_raw, x_km, max_vd_pct, burial_mode, min_sec) = f;
    let par = par_raw.max(1) as f64;
    let rho_20 = if is_al { 0.028264 } else { 0.017241 };
    let alpha_20 = if is_al { 0.00403 } else { 0.00393 };
    let k_ph = if is_3ph { 3.0 } else { 2.0 };
    let conductors_total = if is_3ph { 3.0 * par } else { 2.0 * par };
    // Differentiate direct-buried ampacity & thermal resistivity vs open-air tray
    let soil_factor = if burial_mode == 1 { (soil_rho_km_w / 1.0).clamp(0.5, 3.0) } else { 1.0 };
    let install_amp_factor = if burial_mode == 1 { 0.88 / soil_factor.sqrt() } else { 1.0 };
    let iz_derated = (base_amp_air * install_amp_factor * derating * par).max(1e-3);
    let dt_max = 50.0_f64;
    // First-order thermal inertia step factor: 1 - exp(-1h / tau_h) (tau=0.4h air, 1.8h buried)
    let alpha_th = if burial_mode == 1 { 1.0 - (-1.0_f64 / 1.8).exp() } else { 1.0 - (-1.0_f64 / 0.4).exp() };

    let cos_phi = pf_raw.abs().clamp(0.5, 1.0);
    let sin_phi = (1.0 - cos_phi * cos_phi).max(0.0).sqrt() * if pf_raw < 0.0 { -1.0 } else { 1.0 };
    let x_total = (x_km * 1e-3) * len_1w / par;
    let k_ac = ac_skin_prox_factor(mm2, is_3ph);
    let r20_1way = rho_20 * k_ac * len_1w / (mm2 * par);

    let mut sample_loss_kwh = 0.0_f64;
    let mut max_vd_abs = 0.0_f64;
    let mut max_temp = -100.0_f64;
    let mut overv_hours = 0usize;
    let mut i_peak = 0.0_f64;
    let mut t_cond_state = if burial_mode == 1 {
        0.65 * tamb[0] + 0.35 * tamb_mean
    } else {
        tamb[0]
    };

    for h in 0..load_frac.len() {
        let lf = load_frac[h].max(0.0);
        let i_h = i_rated * lf;
        if i_h > i_peak {
            i_peak = i_h;
        }
        let ta = tamb[h];
        let g = ghi[h].max(0.0);
        let load_ratio = i_h / iz_derated;
        let t_ss = if burial_mode == 1 {
            let t_soil = 0.65 * ta + 0.35 * tamb_mean;
            // iz_derated already includes 1/sqrt(soil_factor).
            t_soil + dt_max * load_ratio * load_ratio
        } else {
            ta + 0.015 * g + dt_max * load_ratio * load_ratio
        };
        t_cond_state += (t_ss - t_cond_state) * alpha_th;
        if t_cond_state > max_temp {
            max_temp = t_cond_state;
        }
        if i_h <= 1e-9 {
            continue;
        }
        let r_h = r20_1way * (1.0 + alpha_20 * (t_cond_state - 20.0)).max(0.5);
        sample_loss_kwh += (k_ph * i_h * i_h * r_h) * 1e-3;
        let dv_signed = if is_3ph {
            100.0 * SQRT3 * i_h * (r_h * cos_phi + x_total * sin_phi) / v_nom
        } else {
            100.0 * 2.0 * i_h * r_h / v_nom
        };
        let vd_mag = dv_signed.abs();
        if vd_mag > max_vd_abs {
            max_vd_abs = vd_mag;
        }
        // Only count positive voltage RISE above threshold as overvoltage (never count capacitive voltage sag!)
        if dv_signed > max_vd_pct + 1e-9 {
            overv_hours += 1;
        }
    }

    let annual_loss_kwh = sample_loss_kwh * annual_scale;
    let i_design = i_design_in.max(i_peak.max(i_rated) * 1.25);
    let min_ok = mm2 + 1e-9 >= min_sec;
    let amp_ok = iz_derated >= i_design - 1e-9 && max_temp <= 90.0 + 1e-6;
    let vd_ok = max_vd_abs <= max_vd_pct + 1e-9;
    let compliant = min_ok && amp_ok && vd_ok;
    let capex_usd = unit_usd_m * len_1w * conductors_total;
    let pv_loss_usd = annual_loss_kwh * pv_factor_usd_per_kwh;
    let tco_usd = capex_usd + pv_loss_usd;
    (mm2, annual_loss_kwh, max_vd_abs, max_temp, capex_usd, pv_loss_usd, tco_usd, overv_hours, compliant)
}

/// Rayon-parallel 8,760h dynamic thermal cable power-flow & 25-year TCO economic cable optimizer.
#[pyfunction]
#[pyo3(signature = (feeders, load_frac, tamb, ghi, derating=0.80, soil_rho_km_w=1.2, electricity_price_usd_kwh=0.06, discount_rate=0.06, project_life_years=25, annual_degradation=0.004))]
#[allow(clippy::too_many_arguments)]
pub fn optimize_cable_tco_8760_rs(
    py: Python<'_>,
    feeders: Vec<FeederInput>,
    load_frac: Vec<f64>,
    tamb: Vec<f64>,
    ghi: Vec<f64>,
    derating: f64,
    soil_rho_km_w: f64,
    electricity_price_usd_kwh: f64,
    discount_rate: f64,
    project_life_years: usize,
    annual_degradation: f64,
) -> PyResult<Vec<FeederTcoResult>> {
    let n_h = load_frac.len();
    if n_h == 0 || tamb.len() != n_h || ghi.len() != n_h {
        return Err(PyValueError::new_err("load_frac, tamb, and ghi must have matching non-zero length"));
    }
    for h in 0..n_h {
        if !load_frac[h].is_finite() || !tamb[h].is_finite() || !ghi[h].is_finite() {
            return Err(PyValueError::new_err(format!("non-finite hourly sample at index {h}")));
        }
    }
    if !derating.is_finite() || !(0.2..=1.2).contains(&derating) {
        return Err(PyValueError::new_err("derating must be finite in [0.2, 1.2]"));
    }
    if !soil_rho_km_w.is_finite() || !(0.4..=3.5).contains(&soil_rho_km_w) {
        return Err(PyValueError::new_err("soil_rho_km_w must be finite in [0.4, 3.5]"));
    }
    if !electricity_price_usd_kwh.is_finite() || electricity_price_usd_kwh < 0.0 {
        return Err(PyValueError::new_err("electricity_price_usd_kwh must be finite >= 0"));
    }
    if !discount_rate.is_finite() || !(-0.05..=0.5).contains(&discount_rate) {
        return Err(PyValueError::new_err("discount_rate must be finite in [-0.05, 0.5]"));
    }
    if project_life_years == 0 || project_life_years > 50 {
        return Err(PyValueError::new_err("project_life_years must be in 1..=50"));
    }
    if !annual_degradation.is_finite() || !(0.0..=0.05).contains(&annual_degradation) {
        return Err(PyValueError::new_err("annual_degradation must be finite in [0, 0.05]"));
    }
    for (idx, f) in feeders.iter().enumerate() {
        let (len_1w, i_rated, i_des, v_nom, _, _, par, pf, x_km, max_vd, _, min_sec) = *f;
        if !len_1w.is_finite() || len_1w <= 0.0
            || !i_rated.is_finite() || i_rated <= 0.0
            || !i_des.is_finite() || i_des < 0.0
            || !v_nom.is_finite() || v_nom <= 0.0
            || par == 0
            || !pf.is_finite() || pf.abs() < 0.5 || pf.abs() > 1.0
            || !x_km.is_finite() || x_km < 0.0
            || !max_vd.is_finite() || max_vd <= 0.0
            || !min_sec.is_finite() || min_sec < 0.0
        {
            return Err(PyValueError::new_err(format!("feeders[{idx}] has invalid electrical parameters")));
        }
    }

    Ok(py.allow_threads(move || {
        let tamb_mean = tamb.iter().copied().sum::<f64>() / (n_h as f64);
        let annual_scale = 8760.0 / (n_h as f64);
        let mut pv_mult = 0.0_f64;
        for yr in 1..=project_life_years {
            let deg_f = (1.0 - annual_degradation).powi((yr - 1) as i32);
            pv_mult += (deg_f * deg_f) / (1.0 + discount_rate).powi(yr as i32);
        }
        let pv_factor = electricity_price_usd_kwh * pv_mult;

        feeders
            .par_iter()
            .map(|&f| {
                let is_al = f.5;
                let min_sec = f.11;
                let mut evals: Vec<SectionEval> = Vec::with_capacity(IEC_SECTIONS.len());
                for &(mm2, cu_a, al_a, cu_p, al_p) in &IEC_SECTIONS {
                    if mm2 + 1e-9 < min_sec {
                        continue;
                    }
                    evals.push(eval_feeder_section(
                        f, mm2, if is_al { al_a } else { cu_a }, if is_al { al_p } else { cu_p },
                        &load_frac, &tamb, &ghi, tamb_mean, derating, soil_rho_km_w, annual_scale, pv_factor,
                    ));
                }
                if evals.is_empty() {
                    let &(mm2, cu_a, al_a, cu_p, al_p) = IEC_SECTIONS.last().unwrap();
                    let ev = eval_feeder_section(
                        f, mm2, if is_al { al_a } else { cu_a }, if is_al { al_p } else { cu_p },
                        &load_frac, &tamb, &ghi, tamb_mean, derating, soil_rho_km_w, annual_scale, pv_factor,
                    );
                    return (ev, ev, 0.0);
                }
                let baseline = evals.iter().copied().find(|e| e.8).unwrap_or(*evals.last().unwrap());
                let any_ok = evals.iter().any(|e| e.8);
                let mut optimal = baseline;
                for &ev in &evals {
                    if any_ok && !ev.8 {
                        continue;
                    }
                    if ev.6 < optimal.6 - 1e-6 {
                        optimal = ev;
                    }
                }
                let savings = (baseline.6 - optimal.6).max(0.0);
                (baseline, optimal, savings)
            })
            .collect()
    }))
}

// --------------------------------------------------------------------- Civil Roads, Turning Pads & Perimeter Fence

#[derive(Clone, Copy)]
struct CivilTinTri {
    p0: [f64; 3],
    p1: [f64; 3],
    p2: [f64; 3],
    denom: f64,
    min_x: f64,
    max_x: f64,
    min_y: f64,
    max_y: f64,
}

struct CivilTinGrid {
    tris: Vec<CivilTinTri>,
    min_x: f64,
    min_y: f64,
    inv_cx: f64,
    inv_cy: f64,
    side: usize,
    cells: Vec<Vec<usize>>,
}

impl CivilTinGrid {
    fn build(verts: &[[f64; 3]], tris_in: &[[usize; 3]]) -> Option<Self> {
        let mut tris = Vec::with_capacity(tris_in.len());
        let (mut gx0, mut gx1, mut gy0, mut gy1) = (f64::INFINITY, f64::NEG_INFINITY, f64::INFINITY, f64::NEG_INFINITY);
        for &[a, b, c] in tris_in {
            if a >= verts.len() || b >= verts.len() || c >= verts.len() {
                continue;
            }
            let (p0, p1, p2) = (verts[a], verts[b], verts[c]);
            let denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1]);
            if denom.abs() <= 1e-12 {
                continue;
            }
            let min_x = p0[0].min(p1[0]).min(p2[0]);
            let max_x = p0[0].max(p1[0]).max(p2[0]);
            let min_y = p0[1].min(p1[1]).min(p2[1]);
            let max_y = p0[1].max(p1[1]).max(p2[1]);
            gx0 = gx0.min(min_x); gx1 = gx1.max(max_x);
            gy0 = gy0.min(min_y); gy1 = gy1.max(max_y);
            tris.push(CivilTinTri { p0, p1, p2, denom, min_x, max_x, min_y, max_y });
        }
        if tris.is_empty() {
            return None;
        }
        let side = ((tris.len() as f64).sqrt().ceil() as usize).clamp(4, 64);
        let inv_cx = (side as f64) / (gx1 - gx0).max(1e-3);
        let inv_cy = (side as f64) / (gy1 - gy0).max(1e-3);
        let mut cells = vec![Vec::new(); side * side];
        for (ti, t) in tris.iter().enumerate() {
            let ix0 = (((t.min_x - gx0) * inv_cx).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            let ix1 = (((t.max_x - gx0) * inv_cx).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            let iy0 = (((t.min_y - gy0) * inv_cy).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            let iy1 = (((t.max_y - gy0) * inv_cy).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            for iy in iy0..=iy1 {
                for ix in ix0..=ix1 {
                    cells[iy * side + ix].push(ti);
                }
            }
        }
        Some(Self { tris, min_x: gx0, min_y: gy0, inv_cx, inv_cy, side, cells })
    }

    #[inline]
    fn sample_z(&self, x: f64, y: f64) -> Option<f64> {
        let fx = (x - self.min_x) * self.inv_cx;
        let fy = (y - self.min_y) * self.inv_cy;
        if fx < -1e-4 || fy < -1e-4 || fx > (self.side as f64) + 1e-4 || fy > (self.side as f64) + 1e-4 {
            return None;
        }
        let ix = (fx.floor() as isize).clamp(0, (self.side - 1) as isize) as usize;
        let iy = (fy.floor() as isize).clamp(0, (self.side - 1) as isize) as usize;
        for &ti in &self.cells[iy * self.side + ix] {
            let t = &self.tris[ti];
            if x < t.min_x - 1e-4 || x > t.max_x + 1e-4 || y < t.min_y - 1e-4 || y > t.max_y + 1e-4 {
                continue;
            }
            let w1 = ((t.p1[1] - t.p2[1]) * (x - t.p2[0]) + (t.p2[0] - t.p1[0]) * (y - t.p2[1])) / t.denom;
            let w2 = ((t.p2[1] - t.p0[1]) * (x - t.p2[0]) + (t.p0[0] - t.p2[0]) * (y - t.p2[1])) / t.denom;
            let w3 = 1.0 - w1 - w2;
            if w1 >= -1e-4 && w2 >= -1e-4 && w3 >= -1e-4 {
                return Some(w1 * t.p0[2] + w2 * t.p1[2] + w3 * t.p2[2]);
            }
        }
        None
    }
}

#[inline]
fn point_in_poly(x: f64, y: f64, poly: &[[f64; 2]]) -> bool {
    let n = poly.len();
    if n < 3 {
        return false;
    }
    let mut inside = false;
    let mut j = n - 1;
    for i in 0..n {
        let (xi, yi) = (poly[i][0], poly[i][1]);
        let (xj, yj) = (poly[j][0], poly[j][1]);
        if ((yi > y) != (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi + 1e-18) + xi) {
            inside = !inside;
        }
        j = i;
    }
    inside
}

#[inline]
fn dist_pt_seg_sq(px: f64, py: f64, ax: f64, ay: f64, bx: f64, by: f64) -> f64 {
    let dx = bx - ax;
    let dy = by - ay;
    let l2 = dx * dx + dy * dy;
    if l2 <= 1e-12 {
        return (px - ax).powi(2) + (py - ay).powi(2);
    }
    let t = (((px - ax) * dx + (py - ay) * dy) / l2).clamp(0.0, 1.0);
    let qx = ax + t * dx;
    let qy = ay + t * dy;
    (px - qx).powi(2) + (py - qy).powi(2)
}

#[inline]
fn near_or_in_poly(x: f64, y: f64, poly: &[[f64; 2]], clearance: f64) -> bool {
    if point_in_poly(x, y, poly) {
        return true;
    }
    if clearance <= 0.0 || poly.len() < 3 {
        return false;
    }
    let c2 = clearance * clearance;
    let n = poly.len();
    for i in 0..n {
        let a = poly[i];
        let b = poly[(i + 1) % n];
        if dist_pt_seg_sq(x, y, a[0], a[1], b[0], b[1]) <= c2 {
            return true;
        }
    }
    false
}

/// Exact min-heap ordering matching Python `heapq` tuple `(f, g, idx)` 100% identically!
#[derive(Copy, Clone, PartialEq)]
struct AStarNode {
    f: f64,
    g: f64,
    idx: usize,
}
impl Eq for AStarNode {}
impl Ord for AStarNode {
    fn cmp(&self, other: &Self) -> Ordering {
        other.f.total_cmp(&self.f)
            .then_with(|| other.g.total_cmp(&self.g))
            .then_with(|| other.idx.cmp(&self.idx))
    }
}
impl PartialOrd for AStarNode {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

fn buffer_polyline_quads(pts: &[[f64; 3]], half_w: f64) -> Vec<Vec<[f64; 2]>> {
    let mut polys = Vec::new();
    for i in 0..pts.len().saturating_sub(1) {
        let a = pts[i];
        let b = pts[i + 1];
        let dx = b[0] - a[0];
        let dy = b[1] - a[1];
        let len = dx.hypot(dy);
        if len <= 1e-4 {
            continue;
        }
        let nx = -dy / len * half_w;
        let ny = dx / len * half_w;
        let ex = dx / len * (half_w * 0.45);
        let ey = dy / len * (half_w * 0.45);
        polys.push(vec![
            [a[0] - ex + nx, a[1] - ey + ny],
            [b[0] + ex + nx, b[1] + ey + ny],
            [b[0] + ex - nx, b[1] + ey - ny],
            [a[0] - ex - nx, a[1] - ey - ny],
        ]);
    }
    polys
}

/// Road & perimeter fence civil planner return tuple:
/// `(road_segments_3d, corridor_polys, turning_pad_polys, fence_poly,
///   (total_road_m, main_road_m, branch_road_m, max_grade_pct, earthwork_m3, fence_length_m, all_slope_compliant))`
#[allow(clippy::type_complexity)]
pub type CivilRoadsResult = (
    Vec<(bool, Vec<[f64; 3]>, f64, f64, bool)>,
    Vec<Vec<[f64; 2]>>,
    Vec<Vec<[f64; 2]>>,
    Vec<[f64; 2]>,
    (f64, f64, f64, f64, f64, f64, bool),
);

/// Sub-sampled segment check for site containment, exclusion clearance, and intermediate DEM ridge grade.
#[inline]
fn eval_segment_clearance_and_grade(
    ax: f64,
    ay: f64,
    bx: f64,
    by: f64,
    half_w: f64,
    site_poly: &[[f64; 2]],
    exclusions: &[Vec<[f64; 2]>],
    tin: Option<&CivilTinGrid>,
) -> (bool, bool, f64, f64) {
    let hd = (bx - ax).hypot(by - ay);
    if hd <= 1e-6 {
        let z_opt = tin.map_or(Some(0.0), |g| g.sample_z(ax, ay));
        let in_site = near_or_in_poly(ax, ay, site_poly, 0.25);
        let hits_ex = exclusions.iter().any(|ez| near_or_in_poly(ax, ay, ez, half_w));
        return (in_site && !hits_ex, z_opt.is_some(), 0.0, 0.0);
    }
    let n_sub = ((hd / 1.5).ceil() as usize).max(1);
    let sub_h = hd / (n_sub as f64);
    let mut prev_z = tin.map_or(Some(0.0), |g| g.sample_z(ax, ay));
    let mut all_survey = prev_z.is_some();
    let mut clear_ok = true;
    let mut max_tan = 0.0_f64;
    let mut d3_len = 0.0_f64;
    for s in 0..=n_sub {
        let t = (s as f64) / (n_sub as f64);
        let x = ax + (bx - ax) * t;
        let y = ay + (by - ay) * t;
        if !near_or_in_poly(x, y, site_poly, 0.25) || exclusions.iter().any(|ez| near_or_in_poly(x, y, ez, half_w)) {
            clear_ok = false;
        }
        let cur_z = tin.map_or(Some(0.0), |g| g.sample_z(x, y));
        if cur_z.is_none() {
            all_survey = false;
        }
        if s > 0 {
            let dz = (cur_z.unwrap_or(0.0) - prev_z.unwrap_or(0.0)).abs();
            let st = dz / sub_h;
            if st > max_tan {
                max_tan = st;
            }
            d3_len += sub_h.hypot(dz);
        }
        prev_z = cur_z;
    }
    (clear_ok, all_survey, max_tan, d3_len)
}

/// DEM slope-constrained A* site access road network, turning pads, corridor exclusion buffers, and perimeter fence planner.
#[pyfunction]
#[pyo3(signature = (site_polygon, exclusion_zones, terrain_verts, terrain_tris, substation_pt, pad_points, main_road_width_m=5.0, branch_road_width_m=4.0, max_road_slope_deg=7.0, grid_step_m=6.0, fence_setback_m=0.5, turning_pad_half_m=6.0))]
#[allow(clippy::too_many_arguments)]
pub fn plan_site_roads_and_fence_rs(
    py: Python<'_>,
    site_polygon: Vec<[f64; 2]>,
    exclusion_zones: Vec<Vec<[f64; 2]>>,
    terrain_verts: Vec<[f64; 3]>,
    terrain_tris: Vec<[usize; 3]>,
    substation_pt: [f64; 2],
    pad_points: Vec<[f64; 2]>,
    main_road_width_m: f64,
    branch_road_width_m: f64,
    max_road_slope_deg: f64,
    grid_step_m: f64,
    fence_setback_m: f64,
    turning_pad_half_m: f64,
) -> PyResult<CivilRoadsResult> {
    if site_polygon.len() < 3 {
        return Err(PyValueError::new_err("site_polygon must have at least 3 vertices"));
    }
    if site_polygon.iter().chain(exclusion_zones.iter().flatten()).chain(&pad_points)
        .flatten()
        .chain(&substation_pt)
        .chain(terrain_verts.iter().flatten())
        .any(|v| !v.is_finite())
    {
        return Err(PyValueError::new_err("Road, fence and terrain coordinates must be finite"));
    }
    if !main_road_width_m.is_finite() || main_road_width_m <= 0.0
        || !branch_road_width_m.is_finite() || branch_road_width_m <= 0.0
        || !max_road_slope_deg.is_finite() || !(1.0..=35.0).contains(&max_road_slope_deg)
        || !grid_step_m.is_finite() || grid_step_m <= 0.5
        || !fence_setback_m.is_finite() || fence_setback_m < 0.0
        || !turning_pad_half_m.is_finite() || turning_pad_half_m < 0.0
    {
        return Err(PyValueError::new_err("Invalid civil road/fence parameters"));
    }

    Ok(py.allow_threads(move || {
        let tin = CivilTinGrid::build(&terrain_verts, &terrain_tris);
        let tin_ref = tin.as_ref();
        let sample_z_opt = |x: f64, y: f64| -> Option<f64> { tin_ref.map_or(Some(0.0), |g| g.sample_z(x, y)) };

        let (mut x0, mut x1, mut y0, mut y1) = (substation_pt[0], substation_pt[0], substation_pt[1], substation_pt[1]);
        for p in &site_polygon {
            x0 = x0.min(p[0]); x1 = x1.max(p[0]); y0 = y0.min(p[1]); y1 = y1.max(p[1]);
        }
        for p in &pad_points {
            x0 = x0.min(p[0]); x1 = x1.max(p[0]); y0 = y0.min(p[1]); y1 = y1.max(p[1]);
        }
        let span_x = (x1 - x0).max(grid_step_m * 2.0);
        let span_y = (y1 - y0).max(grid_step_m * 2.0);
        let step = grid_step_m.max(span_x.max(span_y) / 150.0);
        let nx = ((span_x / step).ceil() as usize + 3).clamp(4, 165);
        let ny = ((span_y / step).ceil() as usize + 3).clamp(4, 165);
        let ox = x0 - step;
        let oy = y0 - step;
        let n_cells = nx * ny;

        // Cell metadata: (z_opt, in_site, min_clearance_blocked_branch)
        let cell_xy = |idx: usize| -> (f64, f64) {
            (ox + ((idx % nx) as f64) * step, oy + ((idx / nx) as f64) * step)
        };
        let cell_info: Vec<(Option<f64>, bool)> = (0..n_cells)
            .into_par_iter()
            .map(|idx| {
                let (cx, cy) = cell_xy(idx);
                let z = sample_z_opt(cx, cy);
                let in_site = near_or_in_poly(cx, cy, &site_polygon, 0.25);
                (z, in_site)
            })
            .collect();

        let to_cell = |p: [f64; 2]| -> usize {
            let ix = (((p[0] - ox) / step).round_ties_even() as isize).clamp(0, (nx - 1) as isize) as usize;
            let iy = (((p[1] - oy) / step).round_ties_even() as isize).clamp(0, (ny - 1) as isize) as usize;
            iy * nx + ix
        };

        let max_slope_tan = (max_road_slope_deg * std::f64::consts::PI / 180.0).tan();
        let dirs: [(isize, isize, f64); 8] = [
            (1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
            (1, 1, std::f64::consts::SQRT_2), (1, -1, std::f64::consts::SQRT_2),
            (-1, 1, std::f64::consts::SQRT_2), (-1, -1, std::f64::consts::SQRT_2),
        ];

        let route_astar = |network_cells: &[usize], goal_idx: usize, half_w: f64, hard_slope: bool| -> Option<Vec<usize>> {
            let gx = (goal_idx % nx) as f64;
            let gy = (goal_idx / nx) as f64;
            let mut g_score = vec![f64::INFINITY; n_cells];
            let mut parent = vec![usize::MAX; n_cells];
            let mut heap = BinaryHeap::new();
            for &s in network_cells {
                let sx = (s % nx) as f64;
                let sy = (s / nx) as f64;
                let h = (gx - sx).hypot(gy - sy) * step;
                g_score[s] = 0.0;
                heap.push(AStarNode { f: h, g: 0.0, idx: s });
            }
            while let Some(cur) = heap.pop() {
                if cur.idx == goal_idx {
                    let mut path = vec![goal_idx];
                    let mut p = parent[goal_idx];
                    while p != usize::MAX {
                        path.push(p);
                        p = parent[p];
                    }
                    path.reverse();
                    return Some(path);
                }
                if cur.g > g_score[cur.idx] + 1e-9 {
                    continue;
                }
                let cx = (cur.idx % nx) as isize;
                let cy = (cur.idx / nx) as isize;
                let (ax, ay) = cell_xy(cur.idx);
                for &(dx, dy, dm) in &dirs {
                    let nx_i = cx + dx;
                    let ny_i = cy + dy;
                    if nx_i < 0 || ny_i < 0 || nx_i >= nx as isize || ny_i >= ny as isize {
                        continue;
                    }
                    let nb = (ny_i as usize) * nx + (nx_i as usize);
                    if !cell_info[nb].1 {
                        continue;
                    }
                    let (bx, by) = cell_xy(nb);
                    let (seg_clear, seg_survey, seg_max_tan, _) = eval_segment_clearance_and_grade(
                        ax, ay, bx, by, half_w, &site_polygon, &exclusion_zones, tin_ref,
                    );
                    if !seg_clear {
                        continue;
                    }
                    if hard_slope && (!seg_survey || seg_max_tan > max_slope_tan + 1e-6) {
                        continue;
                    }
                    let horiz = dm * step;
                    let slope_pen = if !seg_survey {
                        25.0
                    } else if seg_max_tan > max_slope_tan {
                        1.0 + 18.0 * (seg_max_tan - max_slope_tan)
                    } else {
                        1.0 + 1.5 * seg_max_tan
                    };
                    let ng = cur.g + horiz * slope_pen;
                    if ng < g_score[nb] - 1e-9 {
                        g_score[nb] = ng;
                        parent[nb] = cur.idx;
                        let h = (gx - nx_i as f64).hypot(gy - ny_i as f64) * step;
                        heap.push(AStarNode { f: ng + h, g: ng, idx: nb });
                    }
                }
            }
            None
        };

        let mut ordered_pads: Vec<(usize, [f64; 2])> = pad_points.into_iter().enumerate().collect();
        ordered_pads.sort_by(|a, b| {
            let da = (a.1[0] - substation_pt[0]).hypot(a.1[1] - substation_pt[1]);
            let db = (b.1[0] - substation_pt[0]).hypot(b.1[1] - substation_pt[1]);
            da.total_cmp(&db).then_with(|| a.0.cmp(&b.0))
        });

        let sub_cell = to_cell(substation_pt);
        let mut network_cells: Vec<usize> = vec![sub_cell];
        let mut network_pts: Vec<[f64; 2]> = vec![substation_pt];
        let mut road_segments: Vec<(bool, Vec<[f64; 3]>, f64, f64, bool)> = Vec::new();
        let mut corridor_polys: Vec<Vec<[f64; 2]>> = Vec::new();
        let mut turning_pad_polys: Vec<Vec<[f64; 2]>> = Vec::new();
        let mut total_road_m = 0.0_f64;
        let mut main_road_m = 0.0_f64;
        let mut branch_road_m = 0.0_f64;
        let mut max_grade_pct = 0.0_f64;
        let mut earthwork_m3 = 0.0_f64;
        let mut all_ok = true;

        for (p_ord, (_, pad)) in ordered_pads.into_iter().enumerate() {
            let is_main = p_ord == 0;
            let rw = if is_main { main_road_width_m } else { branch_road_width_m };
            let half_w = 0.5 * rw;
            let goal_cell = to_cell(pad);

            // Check goal pad clearance before accepting
            let pad_clear = near_or_in_poly(pad[0], pad[1], &site_polygon, 0.25)
                && !exclusion_zones.iter().any(|ez| near_or_in_poly(pad[0], pad[1], ez, half_w));

            let (path_opt, used_hard) = if !pad_clear {
                (None, false)
            } else {
                match route_astar(&network_cells, goal_cell, half_w, true) {
                    Some(p) => (Some(p), true),
                    None => (route_astar(&network_cells, goal_cell, half_w, false), false),
                }
            };

            let mut pts3: Vec<[f64; 3]> = Vec::new();
            let mut routed = false;
            if let Some(cells_p) = path_opt {
                routed = true;
                if cells_p.len() == 1 {
                    // Distinct pad snapped to an already-connected cell -> connect from nearest existing network point
                    let nearest = network_pts
                        .iter()
                        .copied()
                        .min_by(|a, b| {
                            (a[0] - pad[0]).hypot(a[1] - pad[1]).total_cmp(&(b[0] - pad[0]).hypot(b[1] - pad[1]))
                        })
                        .unwrap_or(substation_pt);
                    pts3.push([nearest[0], nearest[1], sample_z_opt(nearest[0], nearest[1]).unwrap_or(0.0)]);
                    pts3.push([pad[0], pad[1], sample_z_opt(pad[0], pad[1]).unwrap_or(0.0)]);
                } else {
                    for &c in &cells_p {
                        if !network_cells.contains(&c) {
                            network_cells.push(c);
                        }
                        let (x, y) = cell_xy(c);
                        pts3.push([x, y, sample_z_opt(x, y).unwrap_or(0.0)]);
                    }
                    if cells_p[0] == sub_cell {
                        pts3[0] = [substation_pt[0], substation_pt[1], sample_z_opt(substation_pt[0], substation_pt[1]).unwrap_or(0.0)];
                    }
                    if let Some(last) = pts3.last_mut() {
                        *last = [pad[0], pad[1], sample_z_opt(pad[0], pad[1]).unwrap_or(0.0)];
                    }
                }
                network_pts.push(pad);
            }

            let mut seg_len = 0.0_f64;
            let mut seg_max_grade = 0.0_f64;
            let mut seg_clear_all = routed && pad_clear;
            let mut seg_survey_all = routed;
            for i in 0..pts3.len().saturating_sub(1) {
                let a = pts3[i];
                let b = pts3[i + 1];
                let (c_ok, s_ok, m_tan, d3) = eval_segment_clearance_and_grade(
                    a[0], a[1], b[0], b[1], half_w, &site_polygon, &exclusion_zones, tin_ref,
                );
                seg_clear_all = seg_clear_all && c_ok;
                seg_survey_all = seg_survey_all && s_ok;
                seg_len += d3;
                let g_pct = m_tan * 100.0;
                if g_pct > seg_max_grade {
                    seg_max_grade = g_pct;
                }
                let hd = (b[0] - a[0]).hypot(b[1] - a[1]);
                if hd > 1e-4 {
                    let mx = 0.5 * (a[0] + b[0]);
                    let my = 0.5 * (a[1] + b[1]);
                    let nx_u = -(b[1] - a[1]) / hd;
                    let ny_u = (b[0] - a[0]) / hd;
                    let z_l = sample_z_opt(mx + nx_u * half_w, my + ny_u * half_w).unwrap_or(0.0);
                    let z_r = sample_z_opt(mx - nx_u * half_w, my - ny_u * half_w).unwrap_or(0.0);
                    earthwork_m3 += (0.25 * rw * (z_l - z_r).abs() + 0.15 * rw) * hd;
                }
            }

            let turning_ok = if turning_pad_half_m > 0.0 && routed {
                let h = turning_pad_half_m;
                let corners = [[pad[0] - h, pad[1] - h], [pad[0] + h, pad[1] - h], [pad[0] + h, pad[1] + h], [pad[0] - h, pad[1] + h]];
                corners.iter().all(|c| !exclusion_zones.iter().any(|ez| near_or_in_poly(c[0], c[1], ez, 0.0)))
            } else {
                true
            };
            let seg_ok = routed && used_hard && seg_clear_all && seg_survey_all && turning_ok
                && seg_max_grade <= (max_slope_tan * 100.0 + 0.25);
            if !seg_ok {
                all_ok = false;
            }
            if seg_max_grade > max_grade_pct {
                max_grade_pct = seg_max_grade;
            }
            total_road_m += seg_len;
            if is_main { main_road_m += seg_len; } else { branch_road_m += seg_len; }
            if routed {
                corridor_polys.extend(buffer_polyline_quads(&pts3, half_w));
                if turning_pad_half_m > 0.0 {
                    let h = turning_pad_half_m;
                    turning_pad_polys.push(vec![
                        [pad[0] - h, pad[1] - h],
                        [pad[0] + h, pad[1] - h],
                        [pad[0] + h, pad[1] + h],
                        [pad[0] - h, pad[1] + h],
                    ]);
                }
            }
            road_segments.push((is_main, pts3, seg_len, seg_max_grade, seg_ok));
        }

        // Perimeter fence polygon
        let n_sp = site_polygon.len();
        let cx = site_polygon.iter().map(|p| p[0]).sum::<f64>() / (n_sp as f64);
        let cy = site_polygon.iter().map(|p| p[1]).sum::<f64>() / (n_sp as f64);
        let fence_poly: Vec<[f64; 2]> = site_polygon
            .iter()
            .map(|p| {
                let dx = cx - p[0];
                let dy = cy - p[1];
                let d = dx.hypot(dy);
                if d > fence_setback_m * 2.0 && fence_setback_m > 0.0 {
                    [p[0] + dx / d * fence_setback_m, p[1] + dy / d * fence_setback_m]
                } else {
                    *p
                }
            })
            .collect();
        let mut fence_len = 0.0_f64;
        for i in 0..fence_poly.len() {
            let a = fence_poly[i];
            let b = fence_poly[(i + 1) % fence_poly.len()];
            let za = sample_z_opt(a[0], a[1]).unwrap_or(0.0);
            let zb = sample_z_opt(b[0], b[1]).unwrap_or(0.0);
            fence_len += (b[0] - a[0]).hypot(b[1] - a[1]).hypot(zb - za);
        }
        (
            road_segments,
            corridor_polys,
            turning_pad_polys,
            fence_poly,
            (total_road_m, main_road_m, branch_road_m, max_grade_pct, earthwork_m3, fence_len, all_ok),
        )
    }))
}

#[test]
fn buried_thermal_rise_scales_linearly_with_soil_resistivity() {
    let f = (50.0, 20.0, 0.0, 800.0, false, false, 1, 1.0, 0.0, 2.0, 1, 4.0);
    let rise = |rho| {
        eval_feeder_section(
            f, 16.0, 100.0, 1.0, &[1.0], &[25.0], &[0.0], 25.0, 0.8, rho, 1.0, 1.0,
        ).3 - 25.0
    };
    assert!(rise(1.0) > 0.0);
    assert!((rise(2.0) - 2.0 * rise(1.0)).abs() < 1e-10);
}
