//! Rust 3D Scene, CAD/GIS Geometry & Vector Rendering Kernels (v0.38.0).
//!
//! Accelerates the remaining pure-Python geometry, CAD `.PVC`, exclusion-polygon,
//! and 3D table-corner hot loops across `scene/` and `workflows/`:
//! - `triangulate_polygon_2d_rs`: CCW ear-clipping 2D polygon triangulation
//! - `batch_rect_overlaps_polygons_rs`: `rayon`-parallel AABB-pruned Sutherland-Hodgman overlap
//! - `check_polygons_self_intersecting_rs`: `rayon`-parallel O(V^2) self-intersection & fold-back check
//! - `batch_table_corners_3d_rs`: `rayon`-parallel 3D world corners (fixed / tracker / dome / DXF)
//! - `convex_hull_2d_rs`: Andrew's monotone chain 2D convex hull
//! - `extract_pvc_top_quads_rs`: `rayon`-parallel Collada `.PVC` affine transform + top-quad pose extraction
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact 1:1 parity with pure-Python fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::f64::consts::PI;

const DEG2RAD: f64 = PI / 180.0;
const EPS: f64 = 1e-9;

#[inline]
fn cross_2d(o: (f64, f64), a: (f64, f64), b: (f64, f64)) -> f64 {
    (a.0 - o.0) * (b.1 - o.1) - (a.1 - o.1) * (b.0 - o.0)
}

#[inline]
fn point_in_tri_2d(p: (f64, f64), a: (f64, f64), b: (f64, f64), c: (f64, f64)) -> bool {
    cross_2d(a, b, p) >= -1e-9 && cross_2d(b, c, p) >= -1e-9 && cross_2d(c, a, p) >= -1e-9
}

#[inline]
fn signed_area_2d(pts: &[(f64, f64)]) -> f64 {
    let n = pts.len();
    if n < 3 {
        return 0.0;
    }
    let mut acc = 0.0_f64;
    for i in 0..n {
        let (x1, y1) = pts[i];
        let (x2, y2) = pts[(i + 1) % n];
        acc += x1 * y2 - x2 * y1;
    }
    0.5 * acc
}

/// Exact CCW ear-clipping triangulation returning `(i0, i1, i2)` index triples.
#[pyfunction]
pub fn triangulate_polygon_2d_rs(pts: Vec<(f64, f64)>) -> PyResult<Vec<(usize, usize, usize)>> {
    let n = pts.len();
    if n < 3 {
        return Err(PyValueError::new_err("Roof polygon needs at least 3 distinct vertices"));
    }
    for (i, &(x, y)) in pts.iter().enumerate() {
        if !(x.is_finite() && y.is_finite()) {
            return Err(PyValueError::new_err(format!("Non-finite vertex at index {i}")));
        }
    }
    if signed_area_2d(&pts) < -1e-12 {
        return Err(PyValueError::new_err("Polygon must be counter-clockwise (call ensure_ccw first)"));
    }
    if n == 3 {
        return Ok(vec![(0, 1, 2)]);
    }

    let mut rem: Vec<usize> = (0..n).collect();
    let mut tris: Vec<(usize, usize, usize)> = Vec::with_capacity(n - 2);
    let mut guard = n * n * 2;
    let mut idx = 0usize;

    while rem.len() > 3 && guard > 0 {
        guard -= 1;
        let m = rem.len();
        let i_prev = rem[(idx + m - 1) % m];
        let i_cur = rem[idx % m];
        let i_next = rem[(idx + 1) % m];
        let (a, b, c) = (pts[i_prev], pts[i_cur], pts[i_next]);
        let cr = cross_2d(a, b, c);
        if cr > 1e-9 {
            let mut has_inside = false;
            for &k in &rem {
                if k != i_prev && k != i_cur && k != i_next && point_in_tri_2d(pts[k], a, b, c) {
                    has_inside = true;
                    break;
                }
            }
            if !has_inside {
                tris.push((i_prev, i_cur, i_next));
                rem.remove(idx % m);
                idx %= rem.len();
                continue;
            }
        }
        idx = (idx + 1) % m;
    }
    if rem.len() == 3 {
        tris.push((rem[0], rem[1], rem[2]));
    }
    if tris.len() < n - 2 {
        return Err(PyValueError::new_err(
            "Could not triangulate roof polygon; check for self-intersection or duplicate edges",
        ));
    }
    Ok(tris)
}

#[inline]
fn clip_half_plane_x(pts: &[(f64, f64)], xb: f64, keep_ge: bool) -> Vec<(f64, f64)> {
    let n = pts.len();
    if n == 0 {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(n + 2);
    let mut prev = pts[n - 1];
    let mut prev_in = if keep_ge { prev.0 >= xb } else { prev.0 <= xb };
    for &cur in pts {
        let cur_in = if keep_ge { cur.0 >= xb } else { cur.0 <= xb };
        if cur_in {
            if !prev_in {
                let dx = cur.0 - prev.0;
                let y = if dx.abs() <= 1e-18 {
                    prev.1
                } else {
                    let t = ((xb - prev.0) / dx).clamp(0.0, 1.0);
                    prev.1 + t * (cur.1 - prev.1)
                };
                out.push((xb, y));
            }
            out.push(cur);
        } else if prev_in {
            let dx = cur.0 - prev.0;
            let y = if dx.abs() <= 1e-18 {
                prev.1
            } else {
                let t = ((xb - prev.0) / dx).clamp(0.0, 1.0);
                prev.1 + t * (cur.1 - prev.1)
            };
            out.push((xb, y));
        }
        prev = cur;
        prev_in = cur_in;
    }
    out
}

#[inline]
fn clip_half_plane_y(pts: &[(f64, f64)], yb: f64, keep_ge: bool) -> Vec<(f64, f64)> {
    let n = pts.len();
    if n == 0 {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(n + 2);
    let mut prev = pts[n - 1];
    let mut prev_in = if keep_ge { prev.1 >= yb } else { prev.1 <= yb };
    for &cur in pts {
        let cur_in = if keep_ge { cur.1 >= yb } else { cur.1 <= yb };
        if cur_in {
            if !prev_in {
                let dy = cur.1 - prev.1;
                let x = if dy.abs() <= 1e-18 {
                    prev.0
                } else {
                    let t = ((yb - prev.1) / dy).clamp(0.0, 1.0);
                    prev.0 + t * (cur.0 - prev.0)
                };
                out.push((x, yb));
            }
            out.push(cur);
        } else if prev_in {
            let dy = cur.1 - prev.1;
            let x = if dy.abs() <= 1e-18 {
                prev.0
            } else {
                let t = ((yb - prev.1) / dy).clamp(0.0, 1.0);
                prev.0 + t * (cur.0 - prev.0)
            };
            out.push((x, yb));
        }
        prev = cur;
        prev_in = cur_in;
    }
    out
}

#[inline]
fn rect_overlaps_poly_exact(u0: f64, u1: f64, v0: f64, v1: f64, poly: &[(f64, f64)], tol: f64) -> bool {
    let w = u1 - u0;
    let h = v1 - v0;
    if w <= 0.0 || h <= 0.0 || poly.len() < 3 {
        return false;
    }
    let mut shifted: Vec<(f64, f64)> = Vec::with_capacity(poly.len());
    for &(px, py) in poly {
        shifted.push((px - u0, py - v0));
    }
    let c1 = clip_half_plane_x(&shifted, 0.0, true);
    let c2 = clip_half_plane_x(&c1, w, false);
    let c3 = clip_half_plane_y(&c2, 0.0, true);
    let c4 = clip_half_plane_y(&c3, h, false);
    if c4.len() < 3 {
        return false;
    }
    let area_tol = if tol > 0.0 {
        (tol * w.max(h).max(1.0) * 0.5).max(1e-12)
    } else {
        1e-12
    };
    signed_area_2d(&c4).abs() > area_tol
}

/// `rayon`-parallel AABB-pruned exact rectangle-vs-polygon positive-area overlap batch test.
#[pyfunction]
#[pyo3(signature = (rects, polys, tol=1e-7))]
pub fn batch_rect_overlaps_polygons_rs(
    py: Python<'_>,
    rects: Vec<(f64, f64, f64, f64)>,
    polys: Vec<Vec<(f64, f64)>>,
    tol: f64,
) -> PyResult<Vec<bool>> {
    if !tol.is_finite() || tol < 0.0 {
        return Err(PyValueError::new_err("tol must be finite and >= 0"));
    }
    for (i, &(u0, u1, v0, v1)) in rects.iter().enumerate() {
        if !(u0.is_finite() && u1.is_finite() && v0.is_finite() && v1.is_finite()) {
            return Err(PyValueError::new_err(format!("Non-finite rect at index {i}")));
        }
    }
    let mut poly_aabbs: Vec<(f64, f64, f64, f64)> = Vec::with_capacity(polys.len());
    for (pi, poly) in polys.iter().enumerate() {
        let mut min_x = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        for &(x, y) in poly {
            if !(x.is_finite() && y.is_finite()) {
                return Err(PyValueError::new_err(format!("Non-finite polygon vertex at polygon {pi}")));
            }
            if x < min_x { min_x = x; }
            if x > max_x { max_x = x; }
            if y < min_y { min_y = y; }
            if y > max_y { max_y = y; }
        }
        poly_aabbs.push((min_x, max_x, min_y, max_y));
    }

    Ok(py.allow_threads(move || {
        rects
            .par_iter()
            .map(|&(ru0, ru1, rv0, rv1)| {
                let (u0, u1) = if ru0 <= ru1 { (ru0, ru1) } else { (ru1, ru0) };
                let (v0, v1) = if rv0 <= rv1 { (rv0, rv1) } else { (rv1, rv0) };
                if u1 - u0 <= 0.0 || v1 - v0 <= 0.0 {
                    return false;
                }
                for (pi, poly) in polys.iter().enumerate() {
                    if poly.len() < 3 {
                        continue;
                    }
                    let (min_x, max_x, min_y, max_y) = poly_aabbs[pi];
                    if max_x <= u0 || min_x >= u1 || max_y <= v0 || min_y >= v1 {
                        continue;
                    }
                    if rect_overlaps_poly_exact(u0, u1, v0, v1, poly, tol) {
                        return true;
                    }
                }
                false
            })
            .collect()
    }))
}

#[inline]
fn point_segment_distance_2d(px: f64, py: f64, x1: f64, y1: f64, x2: f64, y2: f64) -> f64 {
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
#[allow(clippy::too_many_arguments)]
fn segments_intersect_2d(ax: f64, ay: f64, bx: f64, by: f64, cx: f64, cy: f64, dx: f64, dy: f64) -> bool {
    if ax.max(bx) < cx.min(dx) - EPS
        || cx.max(dx) < ax.min(bx) - EPS
        || ay.max(by) < cy.min(dy) - EPS
        || cy.max(dy) < ay.min(by) - EPS
    {
        return false;
    }
    let abx = bx - ax;
    let aby = by - ay;
    let cx_ = cx - ax;
    let cy_ = cy - ay;
    let dx_ = dx - ax;
    let dy_ = dy - ay;
    let c1 = abx * cy_ - aby * cx_;
    let c2 = abx * dy_ - aby * dx_;
    let cdx = dx_ - cx_;
    let cdy = dy_ - cy_;
    let c3 = cdx * (-cy_) - cdy * (-cx_);
    let c4 = cdx * (aby - cy_) - cdy * (abx - cx_);
    if ((c1 > 0.0 && c2 < 0.0) || (c1 < 0.0 && c2 > 0.0))
        && ((c3 > 0.0 && c4 < 0.0) || (c3 < 0.0 && c4 > 0.0))
    {
        return true;
    }
    point_segment_distance_2d(ax, ay, cx, cy, dx, dy) <= EPS
        || point_segment_distance_2d(bx, by, cx, cy, dx, dy) <= EPS
        || point_segment_distance_2d(cx, cy, ax, ay, bx, by) <= EPS
        || point_segment_distance_2d(dx, dy, ax, ay, bx, by) <= EPS
}

fn is_poly_self_intersecting(pts: &[(f64, f64)]) -> bool {
    let n = pts.len();
    if n < 3 {
        return false;
    }
    for i in 0..n {
        let p_prev = pts[(i + n - 1) % n];
        let p_cur = pts[i];
        let p_next = pts[(i + 1) % n];
        let ux = p_prev.0 - p_cur.0;
        let uy = p_prev.1 - p_cur.1;
        let vx = p_next.0 - p_cur.0;
        let vy = p_next.1 - p_cur.1;
        let lu = ux.hypot(uy);
        let lv = vx.hypot(vy);
        if lu <= EPS || lv <= EPS {
            return true;
        }
        if (ux * vy - uy * vx).abs() <= EPS * lu * lv && (ux * vx + uy * vy) > 0.0 {
            return true;
        }
    }
    for i in 0..n {
        let (ax, ay) = pts[i];
        let (bx, by) = pts[(i + 1) % n];
        for j in (i + 2)..n {
            if i == 0 && j == n - 1 {
                continue;
            }
            let (cx, cy) = pts[j];
            let (dx, dy) = pts[(j + 1) % n];
            if segments_intersect_2d(ax, ay, bx, by, cx, cy, dx, dy) {
                return true;
            }
        }
    }
    false
}

/// `rayon`-parallel batch polygon self-intersection & zero-length/fold-back validator.
#[pyfunction]
pub fn check_polygons_self_intersecting_rs(
    py: Python<'_>,
    polys: Vec<Vec<(f64, f64)>>,
) -> PyResult<Vec<bool>> {
    for (pi, poly) in polys.iter().enumerate() {
        for &(x, y) in poly {
            if !(x.is_finite() && y.is_finite()) {
                return Err(PyValueError::new_err(format!("Non-finite vertex in polygon {pi}")));
            }
        }
    }
    Ok(py.allow_threads(move || {
        polys.par_iter().map(|p| is_poly_self_intersecting(p)).collect()
    }))
}

#[inline]
fn rotate_local_to_world(ox: f64, oy: f64, du: f64, dv: f64, azim_deg: f64) -> (f64, f64) {
    let rad = azim_deg * DEG2RAD;
    let (s, c) = rad.sin_cos();
    (ox + du * c + dv * s, oy - du * s + dv * c)
}

/// Table spec tuple:
/// `(kind [0=fixed, 1=tracker, 2=dome, 3=dxf_center], ox, oy, oz, long_s, larg_s,
///   tilt_or_axis_tilt_deg, az_deg, base_slope_deg, type_origine, top_spacing_m, is_dome_back)`
#[allow(clippy::type_complexity)]
pub type TableCornerSpec = (u8, f64, f64, f64, f64, f64, f64, f64, f64, i32, f64, bool);

/// `rayon`-parallel 3D world-corner quad builder for Fixed, Tracker, Dome, and DXF tables.
#[pyfunction]
#[allow(clippy::type_complexity)]
pub fn batch_table_corners_3d_rs(
    py: Python<'_>,
    tables: Vec<TableCornerSpec>,
) -> PyResult<Vec<[(f64, f64, f64); 4]>> {
    for (i, &(kind, ox, oy, oz, long_s, larg_s, tilt, az, slope, _torig, top_sp, _back)) in tables.iter().enumerate() {
        if kind > 3
            || !(ox.is_finite() && oy.is_finite() && oz.is_finite()
                && long_s.is_finite() && long_s > 0.0
                && larg_s.is_finite() && larg_s > 0.0
                && tilt.is_finite() && az.is_finite() && slope.is_finite()
                && top_sp.is_finite() && top_sp >= 0.0)
        {
            return Err(PyValueError::new_err(format!("Invalid table corner spec at index {i}")));
        }
    }

    Ok(py.allow_threads(move || {
        tables
            .par_iter()
            .map(|&(kind, ox, oy, oz, long_s, larg_s, tilt, az, slope, type_orig, top_sp, is_back)| {
                match kind {
                    1 => {
                        // Single-axis tracker (report_layout._table_corners_3d)
                        let (sa, ca) = (tilt * DEG2RAD).sin_cos();
                        let (v0, v1) = if type_orig == 7 { (-0.5 * larg_s, 0.5 * larg_s) } else { (0.0, larg_s) };
                        let local = [(-0.5 * long_s, v0), (0.5 * long_s, v0), (0.5 * long_s, v1), (-0.5 * long_s, v1)];
                        let mut out = [(0.0, 0.0, 0.0); 4];
                        for (k, &(du, dv)) in local.iter().enumerate() {
                            let (wx, wy) = rotate_local_to_world(ox, oy, du, dv * ca, az);
                            out[k] = (wx, wy, oz + dv * sa);
                        }
                        out
                    }
                    2 => {
                        // East-West Dome (report_layout._table_corners_3d)
                        let (ss, cs) = (slope * DEG2RAD).sin_cos();
                        let (st, ct) = (tilt * DEG2RAD).sin_cos();
                        let proj_v = larg_s * ct;
                        let rise_z = larg_s * st;
                        let (v_lo, v_hi) = if is_back {
                            (-(proj_v + top_sp), -(2.0 * proj_v + top_sp))
                        } else {
                            (0.0, -proj_v)
                        };
                        let (dz_lo, dz_hi) = if is_back { (rise_z, 0.0) } else { (0.0, rise_z) };
                        let local = [
                            (-0.5 * long_s, v_lo, dz_lo),
                            (0.5 * long_s, v_lo, dz_lo),
                            (0.5 * long_s, v_hi, dz_hi),
                            (-0.5 * long_s, v_hi, dz_hi),
                        ];
                        let mut out = [(0.0, 0.0, 0.0); 4];
                        for (k, &(du0, dv0, dz0)) in local.iter().enumerate() {
                            let du1 = du0 * cs - dz0 * ss;
                            let dz1 = du0 * ss + dz0 * cs;
                            let (wx, wy) = rotate_local_to_world(ox, oy, du1, dv0, az);
                            out[k] = (wx, wy, oz + dz1);
                        }
                        out
                    }
                    3 => {
                        // Center-origin DXF table (dxf_export._table_3d_corners)
                        let (st, ct) = (tilt * DEG2RAD).sin_cos();
                        let (saz, caz) = (az * DEG2RAD).sin_cos();
                        let (ux, uy) = (caz, -saz);
                        let (vx, vy, vz) = (saz * ct, caz * ct, st);
                        let (hw, hl) = (0.5 * long_s, 0.5 * larg_s);
                        [
                            (ox - hw * ux - hl * vx, oy - hw * uy - hl * vy, oz - hl * vz),
                            (ox + hw * ux - hl * vx, oy + hw * uy - hl * vy, oz - hl * vz),
                            (ox + hw * ux + hl * vx, oy + hw * uy + hl * vy, oz + hl * vz),
                            (ox - hw * ux + hl * vx, oy - hw * uy + hl * vy, oz + hl * vz),
                        ]
                    }
                    _ => {
                        // Fixed table (report_layout._table_corners_3d)
                        let (ss, cs) = (slope * DEG2RAD).sin_cos();
                        let (st, ct) = (tilt * DEG2RAD).sin_cos();
                        let proj_v = larg_s * ct;
                        let rise_z = larg_s * st;
                        let (u0, u1) = if type_orig == 1 { (-long_s, 0.0) } else { (-0.5 * long_s, 0.5 * long_s) };
                        let (v0, v1) = if type_orig == 7 { (0.5 * proj_v, -0.5 * proj_v) } else { (0.0, -proj_v) };
                        let (dz0, dz1) = if type_orig == 7 { (-0.5 * rise_z, 0.5 * rise_z) } else { (0.0, rise_z) };
                        let local = [(u0, v0, dz0), (u1, v0, dz0), (u1, v1, dz1), (u0, v1, dz1)];
                        let mut out = [(0.0, 0.0, 0.0); 4];
                        for (k, &(du0, dv0, dz)) in local.iter().enumerate() {
                            let du1 = du0 * cs - dz * ss;
                            let dz1 = du0 * ss + dz * cs;
                            let (wx, wy) = rotate_local_to_world(ox, oy, du1, dv0, az);
                            out[k] = (wx, wy, oz + dz1);
                        }
                        out
                    }
                }
            })
            .collect()
    }))
}

/// Andrew's monotone chain 2D convex hull matching `report_layout._convex_hull_2d`.
#[pyfunction]
pub fn convex_hull_2d_rs(pts: Vec<(f64, f64)>) -> PyResult<Vec<(f64, f64)>> {
    for (i, &(x, y)) in pts.iter().enumerate() {
        if !(x.is_finite() && y.is_finite()) {
            return Err(PyValueError::new_err(format!("Non-finite point at index {i}")));
        }
    }
    let mut unique: Vec<(f64, f64)> = pts
        .into_iter()
        .map(|(x, y)| {
            let rx = (x * 1e6).round() / 1e6;
            let ry = (y * 1e6).round() / 1e6;
            // Normalize -0.0 -> +0.0 so total_cmp preserves numeric lexicographic order
            (if rx == 0.0 { 0.0 } else { rx }, if ry == 0.0 { 0.0 } else { ry })
        })
        .collect();
    unique.sort_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)));
    unique.dedup();
    if unique.len() <= 2 {
        return Ok(unique);
    }
    let mut lower: Vec<(f64, f64)> = Vec::with_capacity(unique.len());
    for &p in &unique {
        while lower.len() >= 2 && cross_2d(lower[lower.len() - 2], lower[lower.len() - 1], p) <= 0.0 {
            lower.pop();
        }
        lower.push(p);
    }
    let mut upper: Vec<(f64, f64)> = Vec::with_capacity(unique.len());
    for &p in unique.iter().rev() {
        while upper.len() >= 2 && cross_2d(upper[upper.len() - 2], upper[upper.len() - 1], p) <= 0.0 {
            upper.pop();
        }
        upper.push(p);
    }
    lower.pop();
    upper.pop();
    lower.extend(upper);
    Ok(lower)
}

#[inline]
fn v3_sub(a: (f64, f64, f64), b: (f64, f64, f64)) -> (f64, f64, f64) {
    (a.0 - b.0, a.1 - b.1, a.2 - b.2)
}

#[inline]
fn v3_dot(a: (f64, f64, f64), b: (f64, f64, f64)) -> f64 {
    a.0 * b.0 + a.1 * b.1 + a.2 * b.2
}

#[inline]
fn v3_cross(a: (f64, f64, f64), b: (f64, f64, f64)) -> (f64, f64, f64) {
    (a.1 * b.2 - a.2 * b.1, a.2 * b.0 - a.0 * b.2, a.0 * b.1 - a.1 * b.0)
}

#[inline]
fn v3_dist(a: (f64, f64, f64), b: (f64, f64, f64)) -> f64 {
    let dx = a.0 - b.0;
    let dy = a.1 - b.1;
    let dz = a.2 - b.2;
    (dx * dx + dy * dy + dz * dz).sqrt()
}

/// Shared geometry definition for Collada `.PVC`: `(local_points, triangle_indices)`.
#[allow(clippy::type_complexity)]
pub type PvcGeomTemplate = (Vec<(f64, f64, f64)>, Vec<(usize, usize, usize)>);

/// Output per Collada `.PVC` instance: `(ordered_top_quad_4pts, unit_upward_normal)`.
#[allow(clippy::type_complexity)]
pub type PvcTopQuadOutput = ([(f64, f64, f64); 4], (f64, f64, f64));

/// Strict 2D convex hull returning indices into `pts2` in CCW order, dropping interior and collinear edge points.
fn strict_hull_2d_indices(pts2: &[(f64, f64)]) -> Vec<usize> {
    let n = pts2.len();
    if n <= 3 {
        return (0..n).collect();
    }
    let mut max_span = 0.0_f64;
    let (mut min_u, mut max_u, mut min_v, mut max_v) = (f64::INFINITY, f64::NEG_INFINITY, f64::INFINITY, f64::NEG_INFINITY);
    for &(u, v) in pts2 {
        min_u = min_u.min(u);
        max_u = max_u.max(u);
        min_v = min_v.min(v);
        max_v = max_v.max(v);
    }
    max_span = max_span.max(max_u - min_u).max(max_v - min_v).max(1.0);
    let col_tol = 1e-6 * max_span * max_span;

    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by(|&a, &b| {
        let pa = pts2[a];
        let pb = pts2[b];
        let ax = if pa.0 == 0.0 { 0.0 } else { pa.0 };
        let bx = if pb.0 == 0.0 { 0.0 } else { pb.0 };
        let ay = if pa.1 == 0.0 { 0.0 } else { pa.1 };
        let by = if pb.1 == 0.0 { 0.0 } else { pb.1 };
        ax.total_cmp(&bx).then_with(|| ay.total_cmp(&by))
    });
    let mut lower: Vec<usize> = Vec::with_capacity(n);
    for &idx in &order {
        while lower.len() >= 2
            && cross_2d(pts2[lower[lower.len() - 2]], pts2[lower[lower.len() - 1]], pts2[idx]) <= col_tol
        {
            lower.pop();
        }
        lower.push(idx);
    }
    let mut upper: Vec<usize> = Vec::with_capacity(n);
    for &idx in order.iter().rev() {
        while upper.len() >= 2
            && cross_2d(pts2[upper[upper.len() - 2]], pts2[upper[upper.len() - 1]], pts2[idx]) <= col_tol
        {
            upper.pop();
        }
        upper.push(idx);
    }
    lower.pop();
    upper.pop();
    lower.extend(upper);
    lower
}

/// `rayon`-parallel Collada `.PVC` 4x4 affine transform + translation/subdivision-invariant top-quad extraction.
///
/// Accepts shared geometry templates `geoms` once plus per-instance `(geom_idx, row_major_4x4_matrix)`
/// to avoid duplicating repeated mesh vertex/triangle arrays in memory.
#[pyfunction]
#[allow(clippy::type_complexity)]
pub fn extract_pvc_top_quads_rs(
    py: Python<'_>,
    geoms: Vec<PvcGeomTemplate>,
    instances: Vec<(usize, [f64; 16])>,
) -> PyResult<Vec<PvcTopQuadOutput>> {
    for (gi, (pts, tris)) in geoms.iter().enumerate() {
        let np = pts.len();
        for &(x, y, z) in pts {
            if !(x.is_finite() && y.is_finite() && z.is_finite()) {
                return Err(PyValueError::new_err(format!("Non-finite vertex at geometry {gi}")));
            }
        }
        for &(a, b, c) in tris {
            if a >= np || b >= np || c >= np {
                return Err(PyValueError::new_err(format!("Out-of-bounds triangle index at geometry {gi}")));
            }
        }
    }
    for (ii, &(gi, ref mat)) in instances.iter().enumerate() {
        if gi >= geoms.len() {
            return Err(PyValueError::new_err(format!("Out-of-bounds geometry index {gi} at instance {ii}")));
        }
        for &mv in mat {
            if !mv.is_finite() {
                return Err(PyValueError::new_err(format!("Non-finite transform matrix at instance {ii}")));
            }
        }
    }

    py.allow_threads(move || {
        instances
            .par_iter()
            .enumerate()
            .map(|(ii, &(gi, ref m))| {
                let (pts, tris) = &geoms[gi];
                let wpts: Vec<(f64, f64, f64)> = pts
                    .iter()
                    .map(|&(x, y, z)| {
                        (
                            m[0] * x + m[1] * y + m[2] * z + m[3],
                            m[4] * x + m[5] * y + m[6] * z + m[7],
                            m[8] * x + m[9] * y + m[10] * z + m[11],
                        )
                    })
                    .collect();

                let mut best_n: Option<(f64, f64, f64)> = None;
                let mut best_area = 0.0_f64;
                for &(a, b, c) in tris {
                    let cr = v3_cross(v3_sub(wpts[b], wpts[a]), v3_sub(wpts[c], wpts[a]));
                    let area = v3_dot(cr, cr).sqrt();
                    if area > best_area && cr.2.abs() >= 0.05 * area {
                        best_area = area;
                        best_n = Some((cr.0 / area, cr.1 / area, cr.2 / area));
                    }
                }
                let mut n = best_n.ok_or_else(|| {
                    format!("PV frame geometry {ii} has no valid inclined or horizontal surface")
                })?;
                if n.2 < 0.0 {
                    n = (-n.0, -n.1, -n.2);
                }

                let ref_v = if n.0.abs() < 0.9 { (1.0, 0.0, 0.0) } else { (0.0, 1.0, 0.0) };
                let u_raw = v3_cross(n, ref_v);
                let u_len = v3_dot(u_raw, u_raw).sqrt();
                let u_ax = (u_raw.0 / u_len, u_raw.1 / u_len, u_raw.2 / u_len);
                let v_ax = v3_cross(n, u_ax);

                let dots: Vec<f64> = wpts.iter().map(|&p| v3_dot(p, n)).collect();
                let max_d = dots.iter().copied().fold(f64::NEG_INFINITY, f64::max);
                // Sort top-band candidates by descending normal projection so upper face always beats lower face
                let mut band: Vec<((f64, f64, f64), f64, f64, f64)> = wpts
                    .iter()
                    .zip(dots.iter())
                    .filter(|(_, &d)| d >= max_d - 0.01)
                    .map(|(&p, &d)| (p, d, v3_dot(p, u_ax), v3_dot(p, v_ax)))
                    .collect();
                band.sort_by(|a, b| b.1.total_cmp(&a.1).then_with(|| a.2.total_cmp(&b.2)).then_with(|| a.3.total_cmp(&b.3)));

                let mut top_pts: Vec<(f64, f64, f64)> = Vec::with_capacity(8);
                let mut top_uv: Vec<(f64, f64)> = Vec::with_capacity(8);
                for (p, _d, pu, pv) in band {
                    if !top_uv.iter().any(|&(qu, qv)| (pu - qu).hypot(pv - qv) <= 1e-3) {
                        top_pts.push(p);
                        top_uv.push((pu, pv));
                    }
                }
                if top_pts.len() < 4 {
                    let mut dedup: Vec<(f64, f64, f64)> = Vec::with_capacity(4);
                    for &p in &wpts {
                        if !dedup.iter().any(|&q| v3_dist(p, q) <= 1e-4) {
                            dedup.push(p);
                            if dedup.len() == 4 {
                                break;
                            }
                        }
                    }
                    top_pts = dedup;
                }
                if top_pts.len() < 4 {
                    return Err(format!("PV frame geometry {ii} requires at least 4 distinct vertices"));
                }

                let inv_len = 1.0 / (top_pts.len() as f64);
                let center = (
                    top_pts.iter().map(|p| p.0).sum::<f64>() * inv_len,
                    top_pts.iter().map(|p| p.1).sum::<f64>() * inv_len,
                    top_pts.iter().map(|p| p.2).sum::<f64>() * inv_len,
                );

                // Project onto tangent plane and compute strict 2D convex hull to drop collinear edge subdivisions
                let pts2: Vec<(f64, f64)> = top_pts
                    .iter()
                    .map(|&p| {
                        let d = v3_sub(p, center);
                        (v3_dot(d, u_ax), v3_dot(d, v_ax))
                    })
                    .collect();
                let mut hull_idx = strict_hull_2d_indices(&pts2);
                // Iteratively prune smallest-area sliver vertices (e.g. 0.1 mm rounded edge midpoints) down to 4 corners
                while hull_idx.len() > 4 {
                    let m = hull_idx.len();
                    let mut min_k = 0usize;
                    let mut min_area = f64::INFINITY;
                    for k in 0..m {
                        let a = pts2[hull_idx[(k + m - 1) % m]];
                        let b = pts2[hull_idx[k]];
                        let c = pts2[hull_idx[(k + 1) % m]];
                        let area2 = cross_2d(a, b, c).abs();
                        if area2 < min_area {
                            min_area = area2;
                            min_k = k;
                        }
                    }
                    hull_idx.remove(min_k);
                }
                let quad = if hull_idx.len() == 4 {
                    [top_pts[hull_idx[0]], top_pts[hull_idx[1]], top_pts[hull_idx[2]], top_pts[hull_idx[3]]]
                } else {
                    let mut keyed: Vec<(f64, (f64, f64, f64))> = top_pts
                        .iter()
                        .zip(pts2.iter())
                        .map(|(&p, &(u, v))| (v.atan2(u), p))
                        .collect();
                    keyed.sort_by(|a, b| a.0.total_cmp(&b.0));
                    let klen = keyed.len();
                    if klen > 4 {
                        [keyed[0].1, keyed[klen / 4].1, keyed[klen / 2].1, keyed[(3 * klen) / 4].1]
                    } else {
                        [keyed[0].1, keyed[1].1, keyed[2].1, keyed[3].1]
                    }
                };
                Ok((quad, n))
            })
            .collect::<Result<Vec<PvcTopQuadOutput>, String>>()
    })
    .map_err(PyValueError::new_err)
}
