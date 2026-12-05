//! High-throughput Rust (`rayon`) 3D polygon layout, articulated DEM tracker draping,
//! cross-slope terrain audit, and 3D Manhattan terrain-sampled cable routing.
//!
//! Designed for exact parity (`< 1e-6`) with the pure-Python reference implementations
//! in `scene/reader.py`, `scene/tracker_layout.py`, `scene/exclusions.py`, and
//! `engineering/electrical_bom.py`.

use crate::terrain::TerrainGridIndex;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const EPS: f64 = 1e-9;

#[inline]
fn require_finite(v: f64, name: &str) -> PyResult<f64> {
    if v.is_finite() {
        Ok(v)
    } else {
        Err(PyValueError::new_err(format!("{name} must be finite")))
    }
}

#[inline]
fn require_pos_finite(v: f64, name: &str) -> PyResult<f64> {
    if v.is_finite() && v > 0.0 {
        Ok(v)
    } else {
        Err(PyValueError::new_err(format!("{name} must be finite and > 0")))
    }
}

#[inline]
fn check_poly_finite(poly: &[(f64, f64)], name: &str) -> PyResult<()> {
    if poly.iter().any(|&(x, y)| !x.is_finite() || !y.is_finite()) {
        return Err(PyValueError::new_err(format!("{name} coordinates must be finite")));
    }
    Ok(())
}

#[inline]
fn round_n(v: f64, scale: f64) -> f64 {
    (v * scale).round() / scale
}

#[inline]
fn rotate_2d(x: f64, y: f64, cos_a: f64, sin_a: f64) -> (f64, f64) {
    (x * cos_a - y * sin_a, x * sin_a + y * cos_a)
}

#[inline]
fn polygon_area(pts: &[(f64, f64)]) -> f64 {
    let n = pts.len();
    if n < 3 {
        return 0.0;
    }
    let mut sum = 0.0;
    for i in 0..n {
        let j = (i + 1) % n;
        sum += pts[i].0 * pts[j].1 - pts[j].0 * pts[i].1;
    }
    0.5 * sum.abs()
}

#[inline]
fn point_segment_distance(px: f64, py: f64, x1: f64, y1: f64, x2: f64, y2: f64) -> f64 {
    let dx = x2 - x1;
    let dy = y2 - y1;
    let len_sq = dx * dx + dy * dy;
    if len_sq <= EPS {
        return (px - x1).hypot(py - y1);
    }
    let t = (((px - x1) * dx + (py - y1) * dy) / len_sq).clamp(0.0, 1.0);
    (px - (x1 + t * dx)).hypot(py - (y1 + t * dy))
}

#[inline]
fn ray_cast_inside(x: f64, y: f64, poly: &[(f64, f64)]) -> bool {
    let mut inside = false;
    let n = poly.len();
    for i in 0..n {
        let (x1, y1) = poly[i];
        let (x2, y2) = poly[(i + 1) % n];
        if ((y1 > y) != (y2 > y)) && (x < x1 + (y - y1) * (x2 - x1) / (y2 - y1)) {
            inside = !inside;
        }
    }
    inside
}

#[inline]
fn point_in_polygon(x: f64, y: f64, poly: &[(f64, f64)]) -> bool {
    let n = poly.len();
    for i in 0..n {
        let (x1, y1) = poly[i];
        let (x2, y2) = poly[(i + 1) % n];
        if point_segment_distance(x, y, x1, y1, x2, y2) <= 1e-7 {
            return true;
        }
    }
    ray_cast_inside(x, y, poly)
}

#[inline]
fn min_edge_distance(x: f64, y: f64, poly: &[(f64, f64)]) -> f64 {
    let n = poly.len();
    let mut best = f64::INFINITY;
    for i in 0..n {
        let (x1, y1) = poly[i];
        let (x2, y2) = poly[(i + 1) % n];
        let d = point_segment_distance(x, y, x1, y1, x2, y2);
        if d < best {
            best = d;
        }
    }
    best
}

#[inline]
fn point_clear(x: f64, y: f64, poly: &[(f64, f64)], setback: f64) -> bool {
    point_in_polygon(x, y, poly) && !(setback > 0.0 && min_edge_distance(x, y, poly) < setback - 1e-7)
}

#[inline]
fn rect_inside_polygon(
    u0: f64,
    u1: f64,
    v0: f64,
    v1: f64,
    poly: &[(f64, f64)],
    setback: f64,
) -> bool {
    let um = 0.5 * (u0 + u1);
    let vm = 0.5 * (v0 + v1);
    let samples = [
        (u0, v0),
        (u1, v0),
        (u1, v1),
        (u0, v1),
        (um, v0),
        (um, v1),
        (u0, vm),
        (u1, vm),
        (um, vm),
    ];
    for (u, v) in samples {
        if !point_clear(u, v, poly, setback) {
            return false;
        }
    }
    for &(px, py) in poly {
        if px > u0 - setback && px < u1 + setback && py > v0 - setback && py < v1 + setback {
            if px >= u0 && px <= u1 && py >= v0 && py <= v1 {
                return false;
            }
            let cx = px.clamp(u0, u1);
            let cy = py.clamp(v0, v1);
            if (px - cx).hypot(py - cy) < setback - 1e-7 {
                return false;
            }
        }
    }
    true
}

#[inline]
fn scanline_intervals(y: f64, poly: &[(f64, f64)]) -> Vec<(f64, f64)> {
    let n = poly.len();
    let mut xs: Vec<f64> = Vec::with_capacity(8);
    for i in 0..n {
        let (x1, y1) = poly[i];
        let (x2, y2) = poly[(i + 1) % n];
        if (y1 <= y && y < y2) || (y2 <= y && y < y1) {
            xs.push(x1 + (y - y1) * (x2 - x1) / (y2 - y1));
        }
    }
    xs.sort_by(|a, b| a.total_cmp(b));
    let mut out = Vec::with_capacity(xs.len() / 2);
    let mut i = 0;
    while i + 1 < xs.len() {
        out.push((xs[i], xs[i + 1]));
        i += 2;
    }
    out
}

fn merge_intervals(intervals: &[(f64, f64)], eps: f64) -> Vec<(f64, f64)> {
    let mut valid: Vec<(f64, f64)> = intervals
        .iter()
        .copied()
        .filter(|&(lo, hi)| hi >= lo - eps)
        .collect();
    if valid.is_empty() {
        return Vec::new();
    }
    valid.sort_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)));
    let mut merged: Vec<(f64, f64)> = Vec::with_capacity(valid.len());
    merged.push((valid[0].0.min(valid[0].1), valid[0].0.max(valid[0].1)));
    for &(r_lo, r_hi) in &valid[1..] {
        let (lo, hi) = if r_lo <= r_hi { (r_lo, r_hi) } else { (r_hi, r_lo) };
        let last = merged.last_mut().unwrap();
        if lo <= last.1 + eps {
            if hi > last.1 {
                last.1 = hi;
            }
        } else {
            merged.push((lo, hi));
        }
    }
    merged
}

fn subtract_intervals(
    base: &[(f64, f64)],
    cutouts: &[(f64, f64)],
    min_length: f64,
) -> Vec<(f64, f64)> {
    if base.is_empty() {
        return Vec::new();
    }
    let merged_cuts = merge_intervals(cutouts, EPS);
    if merged_cuts.is_empty() {
        return base
            .iter()
            .copied()
            .filter(|&(lo, hi)| hi - lo >= min_length)
            .collect();
    }
    let mut surviving: Vec<(f64, f64)> = Vec::with_capacity(base.len() + 4);
    let mut pieces: Vec<(f64, f64)> = Vec::with_capacity(8);
    let mut next_pieces: Vec<(f64, f64)> = Vec::with_capacity(8);
    for &(seg_lo, seg_hi) in base {
        if seg_hi - seg_lo < min_length {
            continue;
        }
        pieces.clear();
        pieces.push((seg_lo, seg_hi));
        for &(cut_lo, cut_hi) in &merged_cuts {
            next_pieces.clear();
            for &(p_lo, p_hi) in &pieces {
                if cut_hi <= p_lo + EPS || cut_lo >= p_hi - EPS {
                    next_pieces.push((p_lo, p_hi));
                } else {
                    if cut_lo - p_lo >= min_length {
                        next_pieces.push((p_lo, cut_lo));
                    }
                    if p_hi - cut_hi >= min_length {
                        next_pieces.push((cut_hi, p_hi));
                    }
                }
            }
            std::mem::swap(&mut pieces, &mut next_pieces);
            if pieces.is_empty() {
                break;
            }
        }
        surviving.extend(pieces.iter().copied().filter(|&(lo, hi)| hi - lo >= min_length));
    }
    surviving
}

fn polygon_x_shadow_in_band(poly: &[(f64, f64)], mut y0: f64, mut y1: f64) -> Vec<(f64, f64)> {
    if poly.is_empty() {
        return Vec::new();
    }
    if y0 > y1 {
        std::mem::swap(&mut y0, &mut y1);
    }
    let mut min_py = f64::INFINITY;
    let mut max_py = f64::NEG_INFINITY;
    for &(_, py) in poly {
        if py < min_py {
            min_py = py;
        }
        if py > max_py {
            max_py = py;
        }
    }
    if max_py < y0 - EPS || min_py > y1 + EPS {
        return Vec::new();
    }
    let eps_y = EPS.max(1e-12 * 1.0_f64.max(y0.abs()).max(y1.abs()));
    let n = poly.len();
    if y1 - y0 <= eps_y {
        let ym = 0.5 * (y0 + y1);
        let mut xs: Vec<f64> = Vec::with_capacity(8);
        for i in 0..n {
            let (x1, y1_e) = poly[i];
            let (x2, y2_e) = poly[(i + 1) % n];
            if (y1_e <= ym && ym < y2_e) || (y2_e <= ym && ym < y1_e) {
                xs.push(x1 + (ym - y1_e) * (x2 - x1) / (y2_e - y1_e));
            }
        }
        xs.sort_by(|a, b| a.total_cmp(b));
        let mut pairs = Vec::with_capacity(xs.len() / 2);
        let mut i = 0;
        while i + 1 < xs.len() {
            pairs.push((xs[i], xs[i + 1]));
            i += 2;
        }
        return merge_intervals(&pairs, EPS);
    }

    let mut raw_ys: Vec<f64> = Vec::with_capacity(n + 2);
    raw_ys.push(y0);
    raw_ys.push(y1);
    for &(_, py) in poly {
        if py > y0 && py < y1 {
            raw_ys.push(py);
        }
    }
    raw_ys.sort_by(|a, b| a.total_cmp(b));
    let mut levels: Vec<f64> = Vec::with_capacity(raw_ys.len());
    levels.push(y0);
    for yv in raw_ys {
        if y1 - yv <= eps_y {
            continue;
        }
        if yv - *levels.last().unwrap() > eps_y {
            levels.push(yv);
        }
    }
    levels.push(y1);

    let mut shadows: Vec<(f64, f64)> = Vec::with_capacity(levels.len() * 2);
    let mut crossings: Vec<(f64, f64, f64)> = Vec::with_capacity(8);
    for s_idx in 0..levels.len() - 1 {
        let ya = levels[s_idx];
        let yb = levels[s_idx + 1];
        let ym = 0.5 * (ya + yb);
        crossings.clear();
        for i in 0..n {
            let (x1, y1_e) = poly[i];
            let (x2, y2_e) = poly[(i + 1) % n];
            if (y1_e <= ym && ym < y2_e) || (y2_e <= ym && ym < y1_e) {
                let inv_dy = (x2 - x1) / (y2_e - y1_e);
                let ya_c = ya.max(y1_e.min(y2_e));
                let yb_c = yb.min(y1_e.max(y2_e));
                crossings.push((
                    x1 + (ym - y1_e) * inv_dy,
                    x1 + (ya_c - y1_e) * inv_dy,
                    x1 + (yb_c - y1_e) * inv_dy,
                ));
            }
        }
        crossings.sort_by(|a, b| {
            a.0.total_cmp(&b.0)
                .then_with(|| a.1.min(a.2).total_cmp(&b.1.min(b.2)))
        });
        let mut i = 0;
        while i + 1 < crossings.len() {
            let (_, l1, l2) = crossings[i];
            let (_, r1, r2) = crossings[i + 1];
            shadows.push((l1.min(l2).min(r1).min(r2), l1.max(l2).max(r1).max(r2)));
            i += 2;
        }
    }
    merge_intervals(&shadows, EPS)
}

fn subtract_exclusions_from_intervals(
    intervals: &[(f64, f64)],
    exclusions: &[Vec<(f64, f64)>],
    y0: f64,
    y1: f64,
    min_length: f64,
) -> Vec<(f64, f64)> {
    if intervals.is_empty() {
        return Vec::new();
    }
    if exclusions.is_empty() {
        return intervals
            .iter()
            .copied()
            .filter(|&(lo, hi)| hi - lo >= min_length)
            .collect();
    }
    let mut cutouts: Vec<(f64, f64)> = Vec::new();
    for poly in exclusions {
        cutouts.extend(polygon_x_shadow_in_band(poly, y0, y1));
    }
    subtract_intervals(intervals, &cutouts, min_length)
}

fn clip_half_plane_x(pts: &[(f64, f64)], bound: f64, keep_ge: bool) -> Vec<(f64, f64)> {
    if pts.is_empty() {
        return Vec::new();
    }
    let mut out: Vec<(f64, f64)> = Vec::with_capacity(pts.len() + 2);
    let mut prev = *pts.last().unwrap();
    let mut prev_in = if keep_ge { prev.0 >= bound } else { prev.0 <= bound };
    for &cur in pts {
        let cur_in = if keep_ge { cur.0 >= bound } else { cur.0 <= bound };
        if cur_in {
            if !prev_in {
                let dx = cur.0 - prev.0;
                let y = if dx.abs() <= 1e-18 {
                    prev.1
                } else {
                    let t = ((bound - prev.0) / dx).clamp(0.0, 1.0);
                    prev.1 + t * (cur.1 - prev.1)
                };
                out.push((bound, y));
            }
            out.push(cur);
        } else if prev_in {
            let dx = cur.0 - prev.0;
            let y = if dx.abs() <= 1e-18 {
                prev.1
            } else {
                let t = ((bound - prev.0) / dx).clamp(0.0, 1.0);
                prev.1 + t * (cur.1 - prev.1)
            };
            out.push((bound, y));
        }
        prev = cur;
        prev_in = cur_in;
    }
    out
}

fn clip_half_plane_y(pts: &[(f64, f64)], bound: f64, keep_ge: bool) -> Vec<(f64, f64)> {
    if pts.is_empty() {
        return Vec::new();
    }
    let mut out: Vec<(f64, f64)> = Vec::with_capacity(pts.len() + 2);
    let mut prev = *pts.last().unwrap();
    let mut prev_in = if keep_ge { prev.1 >= bound } else { prev.1 <= bound };
    for &cur in pts {
        let cur_in = if keep_ge { cur.1 >= bound } else { cur.1 <= bound };
        if cur_in {
            if !prev_in {
                let dy = cur.1 - prev.1;
                let x = if dy.abs() <= 1e-18 {
                    prev.0
                } else {
                    let t = ((bound - prev.1) / dy).clamp(0.0, 1.0);
                    prev.0 + t * (cur.0 - prev.0)
                };
                out.push((x, bound));
            }
            out.push(cur);
        } else if prev_in {
            let dy = cur.1 - prev.1;
            let x = if dy.abs() <= 1e-18 {
                prev.0
            } else {
                let t = ((bound - prev.1) / dy).clamp(0.0, 1.0);
                prev.0 + t * (cur.0 - prev.0)
            };
            out.push((x, bound));
        }
        prev = cur;
        prev_in = cur_in;
    }
    out
}

#[inline]
fn rect_overlaps_polygon(
    mut u0: f64,
    mut u1: f64,
    mut v0: f64,
    mut v1: f64,
    poly: &[(f64, f64)],
) -> bool {
    if u0 > u1 {
        std::mem::swap(&mut u0, &mut u1);
    }
    if v0 > v1 {
        std::mem::swap(&mut v0, &mut v1);
    }
    let w = u1 - u0;
    let h = v1 - v0;
    if w <= 0.0 || h <= 0.0 || poly.len() < 3 {
        return false;
    }
    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for &(px, py) in poly {
        let sx = px - u0;
        let sy = py - v0;
        if sx < min_x {
            min_x = sx;
        }
        if sx > max_x {
            max_x = sx;
        }
        if sy < min_y {
            min_y = sy;
        }
        if sy > max_y {
            max_y = sy;
        }
    }
    if max_x <= 0.0 || min_x >= w || max_y <= 0.0 || min_y >= h {
        return false;
    }
    let shifted: Vec<(f64, f64)> = poly.iter().map(|&(px, py)| (px - u0, py - v0)).collect();
    let c1 = clip_half_plane_x(&shifted, 0.0, true);
    if c1.len() < 3 {
        return false;
    }
    let c2 = clip_half_plane_x(&c1, w, false);
    if c2.len() < 3 {
        return false;
    }
    let c3 = clip_half_plane_y(&c2, 0.0, true);
    if c3.len() < 3 {
        return false;
    }
    let c4 = clip_half_plane_y(&c3, h, false);
    if c4.len() < 3 {
        return false;
    }
    let area_tol = (1e-7 * w.max(h).max(1.0) * 0.5).max(1e-12);
    polygon_area(&c4) > area_tol
}

#[inline]
fn rect_overlaps_any_polygon(
    u0: f64,
    u1: f64,
    v0: f64,
    v1: f64,
    polys: &[Vec<(f64, f64)>],
) -> bool {
    polys.iter().any(|p| rect_overlaps_polygon(u0, u1, v0, v1, p))
}

/// Parallel fixed-tilt ground polygon layout returning `(row_index, table_in_row, fitted_cols, span_m, wx, wy)`.
#[pyfunction]
#[pyo3(signature = (poly_world, excl_world, azimuth_deg, pitch_m, cell_w, spacing_x_m, setback_m, proj_depth, base_slope_deg, rise_z, max_table_columns=None))]
#[allow(clippy::too_many_arguments)]
pub fn plan_ground_polygon_layout_rs(
    py: Python<'_>,
    poly_world: Vec<(f64, f64)>,
    excl_world: Vec<Vec<(f64, f64)>>,
    azimuth_deg: f64,
    pitch_m: f64,
    cell_w: f64,
    spacing_x_m: f64,
    setback_m: f64,
    proj_depth: f64,
    base_slope_deg: f64,
    rise_z: f64,
    max_table_columns: Option<usize>,
) -> PyResult<Vec<(usize, usize, usize, f64, f64, f64)>> {
    check_poly_finite(&poly_world, "poly_world")?;
    for ex in &excl_world {
        check_poly_finite(ex, "excl_world")?;
    }
    require_finite(azimuth_deg, "azimuth_deg")?;
    require_pos_finite(pitch_m, "pitch_m")?;
    require_pos_finite(cell_w, "cell_w")?;
    if !spacing_x_m.is_finite() || spacing_x_m < 0.0 {
        return Err(PyValueError::new_err("spacing_x_m must be finite and >= 0"));
    }
    if !setback_m.is_finite() || setback_m < 0.0 {
        return Err(PyValueError::new_err("setback_m must be finite and >= 0"));
    }
    require_pos_finite(proj_depth, "proj_depth")?;
    require_finite(base_slope_deg, "base_slope_deg")?;
    require_finite(rise_z, "rise_z")?;
    if !(-45.0..=45.0).contains(&base_slope_deg) {
        return Err(PyValueError::new_err("base_slope_deg must lie in -45..45"));
    }
    if max_table_columns == Some(0) {
        return Err(PyValueError::new_err("max_table_columns must be >= 1"));
    }
    if poly_world.len() < 3 {
        return Err(PyValueError::new_err("poly_world must have at least 3 vertices"));
    }
    Ok(py.allow_threads(move || {
        let col_step = cell_w + spacing_x_m;
        let rot_rad = azimuth_deg.to_radians();
        let (sin_r, cos_r) = rot_rad.sin_cos();
        let (sin_neg, cos_neg) = (-rot_rad).sin_cos();
        let (ss, cs) = base_slope_deg.to_radians().sin_cos();
        let slope_shift = (rise_z * ss).abs();
        let left_bias = (rise_z * ss).max(0.0);
        let min_width_u = cell_w * cs + slope_shift;

        let poly_rot: Vec<(f64, f64)> = poly_world
            .iter()
            .map(|&(x, y)| rotate_2d(x, y, cos_r, sin_r))
            .collect();
        let excl_rot: Vec<Vec<(f64, f64)>> = excl_world
            .iter()
            .map(|p| p.iter().map(|&(x, y)| rotate_2d(x, y, cos_r, sin_r)).collect())
            .collect();

        let mut min_v = f64::INFINITY;
        let mut max_v = f64::NEG_INFINITY;
        for &(_, y) in &poly_rot {
            if y < min_v {
                min_v = y;
            }
            if y > max_v {
                max_v = y;
            }
        }
        let mut v_coords: Vec<f64> = Vec::new();
        let mut v = min_v + setback_m;
        let v_max = max_v - setback_m;
        while v + proj_depth <= v_max + 1e-6 {
            v_coords.push(v);
            v += pitch_m;
        }

        let scan_offset = (1e-4_f64).min(0.5 * proj_depth);
        let gap_x = spacing_x_m.max(0.5);

        let per_row: Vec<Vec<(usize, f64, f64, f64)>> = v_coords
            .par_iter()
            .map(|&vr| {
                let front_iv = scanline_intervals(vr + scan_offset, &poly_rot);
                let back_iv = scanline_intervals(vr + proj_depth - scan_offset, &poly_rot);
                let mut overlaps: Vec<(f64, f64)> = Vec::new();
                for &(a0, a1) in &front_iv {
                    for &(b0, b1) in &back_iv {
                        let lo = a0.max(b0) + setback_m;
                        let hi = a1.min(b1) - setback_m;
                        if hi - lo >= min_width_u - 1e-6 {
                            overlaps.push((lo, hi));
                        }
                    }
                }
                if !excl_rot.is_empty() {
                    overlaps = subtract_exclusions_from_intervals(
                        &overlaps,
                        &excl_rot,
                        vr,
                        vr + proj_depth,
                        min_width_u - 1e-6,
                    );
                }
                let mut row_out: Vec<(usize, f64, f64, f64)> = Vec::new();
                for &(seg_lo, seg_hi) in &overlaps {
                    let mut u = seg_lo;
                    while u + min_width_u <= seg_hi + 1e-6 {
                        let avail_u = seg_hi - u - slope_shift + spacing_x_m * cs + 1e-6;
                        let mut max_avail = if avail_u > 0.0 {
                            (avail_u / (col_step * cs)).floor() as usize
                        } else {
                            0
                        };
                        if let Some(cap) = max_table_columns {
                            if max_avail > cap {
                                max_avail = cap;
                            }
                        }
                        let mut fitted = 0usize;
                        let mut k = max_avail;
                        while k >= 1 {
                            let span_u =
                                ((k as f64) * cell_w + ((k - 1) as f64) * spacing_x_m) * cs
                                    + slope_shift;
                            if rect_inside_polygon(u, u + span_u, vr, vr + proj_depth, &poly_rot, setback_m)
                                && (excl_rot.is_empty()
                                    || !rect_overlaps_any_polygon(u, u + span_u, vr, vr + proj_depth, &excl_rot))
                            {
                                fitted = k;
                                break;
                            }
                            k -= 1;
                        }
                        if fitted > 0 {
                            let span = (fitted as f64) * cell_w + ((fitted - 1) as f64) * spacing_x_m;
                            let (wx, wy) = rotate_2d(
                                u + 0.5 * span * cs + left_bias,
                                vr + proj_depth,
                                cos_neg,
                                sin_neg,
                            );
                            row_out.push((fitted, span, wx, wy));
                            u += span * cs + slope_shift + gap_x;
                        } else {
                            u += col_step * cs;
                        }
                    }
                }
                row_out
            })
            .collect();

        let mut out: Vec<(usize, usize, usize, f64, f64, f64)> = Vec::new();
        let mut row_idx = 0usize;
        for row_vec in per_row {
            if !row_vec.is_empty() {
                row_idx += 1;
                for (t_i, (fitted, span, wx, wy)) in row_vec.into_iter().enumerate() {
                    out.push((row_idx, t_i + 1, fitted, span, wx, wy));
                }
            }
        }
        out
    }))
}

/// Parallel N-S tracker polygon layout returning `(row_index, table_in_row, fitted_cols, span_m, wx, wy)`.
#[pyfunction]
#[pyo3(signature = (poly_world, excl_world, axis_azimuth_deg, pitch_ew_m, length_mod, spacing_x_m, setback_m, long_shed, col_quantum, max_table_columns=None))]
#[allow(clippy::too_many_arguments)]
pub fn plan_tracker_polygon_layout_rs(
    py: Python<'_>,
    poly_world: Vec<(f64, f64)>,
    excl_world: Vec<Vec<(f64, f64)>>,
    axis_azimuth_deg: f64,
    pitch_ew_m: f64,
    length_mod: f64,
    spacing_x_m: f64,
    setback_m: f64,
    long_shed: f64,
    col_quantum: usize,
    max_table_columns: Option<usize>,
) -> PyResult<Vec<(usize, usize, usize, f64, f64, f64)>> {
    check_poly_finite(&poly_world, "poly_world")?;
    for ex in &excl_world {
        check_poly_finite(ex, "excl_world")?;
    }
    require_finite(axis_azimuth_deg, "axis_azimuth_deg")?;
    require_pos_finite(pitch_ew_m, "pitch_ew_m")?;
    require_pos_finite(length_mod, "length_mod")?;
    require_pos_finite(long_shed, "long_shed")?;
    if !spacing_x_m.is_finite() || spacing_x_m < 0.0 {
        return Err(PyValueError::new_err("spacing_x_m must be finite and >= 0"));
    }
    if !setback_m.is_finite() || setback_m < 0.0 {
        return Err(PyValueError::new_err("setback_m must be finite and >= 0"));
    }
    if col_quantum == 0 {
        return Err(PyValueError::new_err("col_quantum must be >= 1"));
    }
    if max_table_columns == Some(0) {
        return Err(PyValueError::new_err("max_table_columns must be >= 1"));
    }
    if poly_world.len() < 3 {
        return Err(PyValueError::new_err("poly_world must have at least 3 vertices"));
    }
    Ok(py.allow_threads(move || {
        let len_step = length_mod + spacing_x_m;
        let min_span =
            (col_quantum as f64) * length_mod + ((col_quantum.saturating_sub(1)) as f64) * spacing_x_m;
        let rot_rad = axis_azimuth_deg.to_radians();
        let (sin_r, cos_r) = rot_rad.sin_cos();
        let (sin_neg, cos_neg) = (-rot_rad).sin_cos();

        let poly_rot: Vec<(f64, f64)> = poly_world
            .iter()
            .map(|&(x, y)| rotate_2d(x, y, cos_r, sin_r))
            .collect();
        let poly_uv_swapped: Vec<(f64, f64)> = poly_rot.iter().map(|&(x, y)| (y, x)).collect();
        let excl_rot: Vec<Vec<(f64, f64)>> = excl_world
            .iter()
            .map(|p| p.iter().map(|&(x, y)| rotate_2d(x, y, cos_r, sin_r)).collect())
            .collect();
        let excl_uv_swapped: Vec<Vec<(f64, f64)>> = excl_rot
            .iter()
            .map(|p| p.iter().map(|&(x, y)| (y, x)).collect())
            .collect();

        let mut min_u = f64::INFINITY;
        let mut max_u = f64::NEG_INFINITY;
        for &(x, _) in &poly_rot {
            if x < min_u {
                min_u = x;
            }
            if x > max_u {
                max_u = x;
            }
        }
        let mut u_coords: Vec<f64> = Vec::new();
        let mut u = min_u + setback_m;
        let u_max = max_u - setback_m;
        while u + long_shed <= u_max + 1e-6 {
            u_coords.push(u);
            u += pitch_ew_m;
        }

        let scan_eps = (1e-4_f64).min(0.5 * long_shed);
        let gap_v = spacing_x_m.max(1.0);

        let per_row: Vec<Vec<(usize, f64, f64, f64)>> = u_coords
            .par_iter()
            .map(|&ur| {
                let left_iv = scanline_intervals(ur + scan_eps, &poly_uv_swapped);
                let right_iv = scanline_intervals(ur + long_shed - scan_eps, &poly_uv_swapped);
                let mut overlaps: Vec<(f64, f64)> = Vec::new();
                for &(a0, a1) in &left_iv {
                    for &(b0, b1) in &right_iv {
                        let lo = a0.max(b0) + setback_m;
                        let hi = a1.min(b1) - setback_m;
                        if hi - lo >= min_span - 1e-6 {
                            overlaps.push((lo, hi));
                        }
                    }
                }
                if !excl_uv_swapped.is_empty() {
                    overlaps = subtract_exclusions_from_intervals(
                        &overlaps,
                        &excl_uv_swapped,
                        ur,
                        ur + long_shed,
                        min_span - 1e-6,
                    );
                }
                let mut row_out: Vec<(usize, f64, f64, f64)> = Vec::new();
                for &(seg_lo, seg_hi) in &overlaps {
                    let mut v = seg_lo;
                    while v + min_span <= seg_hi + 1e-6 {
                        let mut max_avail = ((seg_hi - v + spacing_x_m + 1e-6) / len_step).floor() as usize;
                        if let Some(cap) = max_table_columns {
                            if max_avail > cap {
                                max_avail = cap;
                            }
                        }
                        let max_mult = (max_avail / col_quantum) * col_quantum;
                        let mut fitted = 0usize;
                        let mut k = max_mult;
                        while k >= col_quantum {
                            let sp = (k as f64) * length_mod + ((k - 1) as f64) * spacing_x_m;
                            if rect_inside_polygon(ur, ur + long_shed, v, v + sp, &poly_rot, setback_m)
                                && (excl_rot.is_empty()
                                    || !rect_overlaps_any_polygon(ur, ur + long_shed, v, v + sp, &excl_rot))
                            {
                                fitted = k;
                                break;
                            }
                            if k < col_quantum {
                                break;
                            }
                            k -= col_quantum;
                        }
                        if fitted > 0 {
                            let span = (fitted as f64) * length_mod + ((fitted - 1) as f64) * spacing_x_m;
                            let (wx, wy) = rotate_2d(
                                ur + 0.5 * long_shed,
                                v + 0.5 * span,
                                cos_neg,
                                sin_neg,
                            );
                            row_out.push((fitted, span, wx, wy));
                            v += span + gap_v;
                        } else {
                            v += len_step;
                        }
                    }
                }
                row_out
            })
            .collect();

        let mut out: Vec<(usize, usize, usize, f64, f64, f64)> = Vec::new();
        let mut row_idx = 0usize;
        for row_vec in per_row {
            if !row_vec.is_empty() {
                row_idx += 1;
                for (t_i, (fitted, span, wx, wy)) in row_vec.into_iter().enumerate() {
                    out.push((row_idx, t_i + 1, fitted, span, wx, wy));
                }
            }
        }
        out
    }))
}

/// Output tuple for each draped tracker/segment (nested <= 12-arity for PyO3 `IntoPyObject`):
/// `((src_idx, seg_i, seg_cnt, mod_cols, mod_count), (larg_shed_m, ox, oy, oz, axis_tilt_deg, raw_slope_deg, joint_angle_deg, joint_z_start_m, joint_z_end_m, min_clearance_m), (ground_collision, slope_exceeded))`
type DrapedTrackerRow = (
    (usize, usize, usize, usize, usize),
    (f64, f64, f64, f64, f64, f64, f64, f64, f64, f64),
    (bool, bool),
);

/// Parallel batch 3D DEM tracker draping (single-segment & continuous articulated multi-segment)
/// operating directly on `TerrainGridIndex` with zero per-point PyO3 overhead.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn drape_tracker_tables_rs(
    py: Python<'_>,
    index: &TerrainGridIndex,
    // Each input tuple: (ox, oy, total_len_m, axis_azimuth_deg, init_axis_tilt_deg, mod_rows, mod_cols, mod_count)
    tables: Vec<(f64, f64, f64, f64, f64, usize, usize, usize)>,
    ground_clearance_m: f64,
    follow_slope: bool,
    max_axis_tilt_deg: f64,
    articulated_segments: usize,
    max_joint_angle_deg: f64,
    avoid_exceeding_slope: bool,
) -> PyResult<Vec<DrapedTrackerRow>> {
    if !ground_clearance_m.is_finite() || ground_clearance_m < 0.0 {
        return Err(PyValueError::new_err("ground_clearance_m must be finite and >= 0"));
    }
    if !max_axis_tilt_deg.is_finite() || !(0.0..=45.0).contains(&max_axis_tilt_deg) {
        return Err(PyValueError::new_err("max_axis_tilt_deg must be finite in 0..45"));
    }
    if !max_joint_angle_deg.is_finite() || !(0.1..=15.0).contains(&max_joint_angle_deg) {
        return Err(PyValueError::new_err("max_joint_angle_deg must be finite in 0.1..15"));
    }
    for &(ox, oy, total_len, axis_az, init_tilt, _, _, _) in &tables {
        if !(ox.is_finite() && oy.is_finite() && total_len.is_finite() && total_len > 0.0 && axis_az.is_finite() && init_tilt.is_finite()) {
            return Err(PyValueError::new_err("Tracker table coordinates, span (>0), azimuth, and tilt must be finite"));
        }
    }
    Ok(py.allow_threads(move || {
        let n_seg_req = articulated_segments.clamp(1, 8);
        let per_tbl: Vec<Vec<DrapedTrackerRow>> = tables
            .par_iter()
            .enumerate()
            .map(|(src_idx, &(ox, oy, total_len, axis_az, init_tilt, mod_rows, tot_cols, tot_mods))| {
                let (dx_a, dy_a) = axis_az.to_radians().sin_cos();

                if n_seg_req > 1 && follow_slope {
                    let n_seg = if tot_cols > 0 {
                        n_seg_req.min(tot_cols.max(1))
                    } else {
                        n_seg_req
                    };
                    let (col_q, col_r) = if tot_cols > 0 {
                        (tot_cols / n_seg, tot_cols % n_seg)
                    } else {
                        (0, 0)
                    };
                    let (mod_q, mod_r) = if tot_mods > 0 {
                        (tot_mods / n_seg, tot_mods % n_seg)
                    } else {
                        (0, 0)
                    };
                    let mut s_cur = -0.5 * total_len;
                    let start_x = ox + s_cur * dx_a;
                    let start_y = oy + s_cur * dy_a;
                    let mut z_joint = index.sample_inner(start_x, start_y).0 + ground_clearance_m;
                    let mut prev_tilt: Option<f64> = None;
                    let mut exceeded_any = false;
                    let mut segs: Vec<DrapedTrackerRow> = Vec::with_capacity(n_seg);

                    for s_i in 0..n_seg {
                        let scols = if tot_cols > 0 {
                            col_q + usize::from(s_i < col_r)
                        } else {
                            0
                        };
                        let sl = if tot_cols > 0 {
                            total_len * ((scols as f64) / (tot_cols as f64))
                        } else {
                            total_len / (n_seg as f64)
                        };
                        let s_end = s_cur + sl;
                        let s_mid = 0.5 * (s_cur + s_end);
                        let ex = ox + s_end * dx_a;
                        let ey = oy + s_end * dy_a;
                        let mx = ox + s_mid * dx_a;
                        let my = oy + s_mid * dy_a;
                        let zg_end = index.sample_inner(ex, ey).0;
                        let z_target_end = zg_end + ground_clearance_m;
                        let raw_tilt = (z_target_end - z_joint).atan2(sl.max(1e-6)).to_degrees();
                        if raw_tilt.abs() > max_axis_tilt_deg + 1e-6 {
                            exceeded_any = true;
                        }
                        let mut clamped_tilt = raw_tilt.clamp(-max_axis_tilt_deg, max_axis_tilt_deg);
                        let mut joint_deg = match prev_tilt {
                            Some(pt) => (clamped_tilt - pt).abs(),
                            None => 0.0,
                        };
                        if let Some(pt) = prev_tilt {
                            if joint_deg > max_joint_angle_deg {
                                clamped_tilt = pt + max_joint_angle_deg.copysign(clamped_tilt - pt);
                                joint_deg = max_joint_angle_deg;
                            }
                        }
                        let dz_seg = sl * clamped_tilt.to_radians().tan();
                        let z_mid = z_joint + 0.5 * dz_seg;
                        let z_joint_next = z_joint + dz_seg;

                        let mut min_clr = f64::INFINITY;
                        for k in 0..5 {
                            let frac = (k as f64) / 4.0;
                            let sk = s_cur + frac * sl;
                            let zg = index.sample_inner(ox + sk * dx_a, oy + sk * dy_a).0;
                            let clr = (z_joint + frac * dz_seg) - zg;
                            if clr < min_clr {
                                min_clr = clr;
                            }
                        }
                        let ground_collision = min_clr < 0.0;
                        if ground_collision {
                            exceeded_any = true;
                        }
                        prev_tilt = Some(clamped_tilt);
                        s_cur = s_end;

                        let smods = if tot_cols > 0 {
                            if tot_mods == tot_cols * mod_rows {
                                scols * mod_rows
                            } else {
                                mod_q + usize::from(s_i < mod_r)
                            }
                        } else if tot_mods > 0 {
                            mod_q + usize::from(s_i < mod_r)
                        } else {
                            0
                        };
                        let slope_exc = raw_tilt.abs() > max_axis_tilt_deg + 1e-6 || ground_collision;
                        segs.push((
                            (src_idx, s_i + 1, n_seg, scols, smods),
                            (sl, mx, my, z_mid, clamped_tilt, raw_tilt, joint_deg, z_joint, z_joint_next, min_clr),
                            (ground_collision, slope_exc),
                        ));
                        z_joint = z_joint_next;
                    }
                    if avoid_exceeding_slope && exceeded_any {
                        return Vec::new();
                    }
                    return segs;
                }

                let z_g = index.sample_inner(ox, oy).0;
                let oz = z_g + ground_clearance_m;
                let mut raw_slope = 0.0;
                let mut axis_tilt = init_tilt;
                if follow_slope {
                    raw_slope = index.slope_deg_along_direction_inner(ox, oy, dx_a, dy_a, total_len);
                    axis_tilt = raw_slope.clamp(-max_axis_tilt_deg, max_axis_tilt_deg);
                }
                let tan_t = axis_tilt.to_radians().tan();
                let mut min_clr = f64::INFINITY;
                for k in 0..5 {
                    let s_off = (-0.5 + (k as f64) / 4.0) * total_len;
                    let zg = index.sample_inner(ox + s_off * dx_a, oy + s_off * dy_a).0;
                    let clr = (oz + s_off * tan_t) - zg;
                    if clr < min_clr {
                        min_clr = clr;
                    }
                }
                let collision = min_clr < 0.0;
                let slope_exc = raw_slope.abs() > max_axis_tilt_deg + 1e-6 || collision;
                if avoid_exceeding_slope && slope_exc {
                    return Vec::new();
                }
                vec![(
                    (src_idx, 0, 1, tot_cols, tot_mods),
                    (total_len, ox, oy, oz, axis_tilt, raw_slope, 0.0, 0.0, 0.0, min_clr),
                    (collision, slope_exc),
                )]
            })
            .collect();

        let mut flat = Vec::with_capacity(tables.len() * n_seg_req);
        for v in per_tbl {
            flat.extend(v);
        }
        flat
    }))
}

/// Parallel NREL cross-slope terrain-following audit operating directly on `TerrainGridIndex`.
/// Returns `(exceed_cnt, max_abs_axis_tilt_deg, max_abs_cross_slope_deg)`.
#[pyfunction]
pub fn analyze_tracker_terrain_rs(
    py: Python<'_>,
    index: &TerrainGridIndex,
    // Each input tuple: (ox, oy, axis_azimuth_deg, span_m)
    tables: Vec<(f64, f64, f64, f64)>,
    est_pitch_m: f64,
    max_axis_tilt_deg: f64,
) -> PyResult<(usize, f64, f64)> {
    require_pos_finite(est_pitch_m, "est_pitch_m")?;
    if !max_axis_tilt_deg.is_finite() || max_axis_tilt_deg < 0.0 {
        return Err(PyValueError::new_err("max_axis_tilt_deg must be finite and >= 0"));
    }
    for &(ox, oy, az_deg, span) in &tables {
        if !(ox.is_finite() && oy.is_finite() && az_deg.is_finite() && span.is_finite() && span > 0.0) {
            return Err(PyValueError::new_err("Tracker audit coordinates, azimuth, and span (>0) must be finite"));
        }
    }
    Ok(py.allow_threads(move || {
        tables
            .par_iter()
            .map(|&(ox, oy, az_deg, span)| {
                let (s, c) = az_deg.to_radians().sin_cos();
                let raw_ax = index.slope_deg_along_direction_inner(ox, oy, s, c, span).abs();
                let cross = index.slope_deg_along_direction_inner(ox, oy, c, -s, est_pitch_m).abs();
                let exc = usize::from(raw_ax > max_axis_tilt_deg + 1e-6);
                (exc, raw_ax, cross)
            })
            .reduce(
                || (0usize, 0.0_f64, 0.0_f64),
                |a, b| (a.0 + b.0, a.1.max(b.1), a.2.max(b.2)),
            )
    }))
}

/// Batch 3D Manhattan terrain-sampled routing with zero per-point PyO3 overhead.
/// Input: `segments` = `Vec<(x0, y0, z0, x1, y1, z1, row_first)>`, optional `TerrainGridIndex`.
/// Output: `Vec<(pts_flat_2_or_3, geom_len_m)>` where each point is `(x, y, z)` rounded to 3 decimals.
#[pyfunction]
#[pyo3(signature = (segments, index=None))]
pub fn route_manhattan_3d_batch_rs(
    py: Python<'_>,
    segments: Vec<(f64, f64, f64, f64, f64, f64, bool)>,
    index: Option<&TerrainGridIndex>,
) -> PyResult<Vec<(Vec<(f64, f64, f64)>, f64)>> {
    for &(x0, y0, z0, x1, y1, z1, _) in &segments {
        if !(x0.is_finite() && y0.is_finite() && z0.is_finite() && x1.is_finite() && y1.is_finite() && z1.is_finite()) {
            return Err(PyValueError::new_err("Route segment coordinates must be finite"));
        }
    }
    Ok(py.allow_threads(move || {
        segments
            .par_iter()
            .map(|&(x0, y0, z0, x1, y1, z1, row_first)| {
                if (x1 - x0).abs() < 1e-6 || (y1 - y0).abs() < 1e-6 {
                    let pts = vec![
                        (round_n(x0, 1e3), round_n(y0, 1e3), round_n(z0, 1e3)),
                        (round_n(x1, 1e3), round_n(y1, 1e3), round_n(z1, 1e3)),
                    ];
                    let glen = ((x1 - x0).abs() + (y1 - y0).abs()).hypot(z1 - z0);
                    return (pts, glen);
                }
                let (mx, my) = if row_first { (x1, y0) } else { (x0, y1) };
                let mz = match index {
                    Some(idx) => {
                        let z = idx.sample_inner(mx, my).0;
                        if z.is_finite() { z } else { 0.5 * (z0 + z1) }
                    }
                    None => 0.5 * (z0 + z1),
                };
                let seg1 = ((mx - x0).powi(2) + (my - y0).powi(2) + (mz - z0).powi(2)).sqrt();
                let seg2 = ((x1 - mx).powi(2) + (y1 - my).powi(2) + (z1 - mz).powi(2)).sqrt();
                let pts = vec![
                    (round_n(x0, 1e3), round_n(y0, 1e3), round_n(z0, 1e3)),
                    (round_n(mx, 1e3), round_n(my, 1e3), round_n(mz, 1e3)),
                    (round_n(x1, 1e3), round_n(y1, 1e3), round_n(z1, 1e3)),
                ];
                (pts, seg1 + seg2)
            })
            .collect()
    }))
}
