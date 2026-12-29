use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::collections::{BTreeMap, HashMap, HashSet};

const EPS: f64 = 1e-9;
const PACK_EPS: f64 = 1e-6;
const MAX_GRID_CELLS: usize = 250_000;

type Pt2 = (f64, f64);
type Block5 = (f64, f64, usize, usize, usize);

#[inline]
fn polygon_area(pts: &[Pt2]) -> f64 {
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
fn ray_cast_inside(x: f64, y: f64, poly: &[Pt2]) -> bool {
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
fn point_in_polygon(x: f64, y: f64, poly: &[Pt2]) -> bool {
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
fn segments_intersect(
    ax: f64,
    ay: f64,
    bx: f64,
    by: f64,
    cx: f64,
    cy: f64,
    dx: f64,
    dy: f64,
) -> bool {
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
    point_segment_distance(ax, ay, cx, cy, dx, dy) <= EPS
        || point_segment_distance(bx, by, cx, cy, dx, dy) <= EPS
        || point_segment_distance(cx, cy, ax, ay, bx, by) <= EPS
        || point_segment_distance(dx, dy, ax, ay, bx, by) <= EPS
}

#[inline]
fn clip_half_plane<FIn, FInt>(pts: &[Pt2], inside_fn: FIn, intersect_fn: FInt, out: &mut Vec<Pt2>)
where
    FIn: Fn(Pt2) -> bool,
    FInt: Fn(Pt2, Pt2) -> Pt2,
{
    out.clear();
    if pts.is_empty() {
        return;
    }
    let mut prev = *pts.last().unwrap();
    let mut prev_in = inside_fn(prev);
    for &cur in pts {
        let cur_in = inside_fn(cur);
        if cur_in {
            if !prev_in {
                out.push(intersect_fn(prev, cur));
            }
            out.push(cur);
        } else if prev_in {
            out.push(intersect_fn(prev, cur));
        }
        prev = cur;
        prev_in = cur_in;
    }
}

#[inline]
fn lerp_x(xb: f64, a: Pt2, b: Pt2) -> Pt2 {
    let dx = b.0 - a.0;
    if dx.abs() <= 1e-18 {
        return (xb, a.1);
    }
    let t = ((xb - a.0) / dx).clamp(0.0, 1.0);
    (xb, a.1 + t * (b.1 - a.1))
}

#[inline]
fn lerp_y(yb: f64, a: Pt2, b: Pt2) -> Pt2 {
    let dy = b.1 - a.1;
    if dy.abs() <= 1e-18 {
        return (a.0, yb);
    }
    let t = ((yb - a.1) / dy).clamp(0.0, 1.0);
    (a.0 + t * (b.0 - a.0), yb)
}

fn rect_overlaps_polygon(
    mut u0: f64,
    mut u1: f64,
    mut v0: f64,
    mut v1: f64,
    poly: &[Pt2],
    bbox: (f64, f64, f64, f64),
    tol: f64,
    buf_a: &mut Vec<Pt2>,
    buf_b: &mut Vec<Pt2>,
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
    if bbox.1 <= u0 || bbox.0 >= u1 || bbox.3 <= v0 || bbox.2 >= v1 {
        return false;
    }
    buf_a.clear();
    for &(px, py) in poly {
        buf_a.push((px - u0, py - v0));
    }
    clip_half_plane(buf_a, |p| p.0 >= 0.0, |a, b| lerp_x(0.0, a, b), buf_b);
    clip_half_plane(buf_b, |p| p.0 <= w, |a, b| lerp_x(w, a, b), buf_a);
    clip_half_plane(buf_a, |p| p.1 >= 0.0, |a, b| lerp_y(0.0, a, b), buf_b);
    clip_half_plane(buf_b, |p| p.1 <= h, |a, b| lerp_y(h, a, b), buf_a);
    if buf_a.len() < 3 {
        return false;
    }
    let area_tol = if tol > 0.0 {
        (tol * w.max(h).max(1.0) * 0.5).max(1e-12)
    } else {
        1e-12
    };
    polygon_area(buf_a) > area_tol
}

fn poly_bbox(poly: &[Pt2]) -> (f64, f64, f64, f64) {
    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for &(x, y) in poly {
        if x < min_x {
            min_x = x;
        }
        if x > max_x {
            max_x = x;
        }
        if y < min_y {
            min_y = y;
        }
        if y > max_y {
            max_y = y;
        }
    }
    (min_x, max_x, min_y, max_y)
}

fn rect_inside_poly_with_setback(
    x0: f64,
    x1: f64,
    y0: f64,
    y1: f64,
    poly: &[Pt2],
    setback_m: f64,
) -> bool {
    let corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)];
    let cx = (x0 + x1) * 0.5;
    let cy = (y0 + y1) * 0.5;
    for &(px, py) in &corners {
        if !point_in_polygon(px, py, poly) {
            return false;
        }
    }
    if !point_in_polygon(cx, cy, poly) {
        return false;
    }
    let n = poly.len();
    if setback_m <= EPS {
        let inset = 1e-5_f64.min((x1 - x0) * 0.25).min((y1 - y0) * 0.25);
        let (rx0, rx1, ry0, ry1) = (x0 + inset, x1 - inset, y0 + inset, y1 - inset);
        let r_edges = [
            (rx0, ry0, rx1, ry0),
            (rx1, ry0, rx1, ry1),
            (rx1, ry1, rx0, ry1),
            (rx0, ry1, rx0, ry0),
        ];
        for i in 0..n {
            let (ax, ay) = poly[i];
            let (bx, by) = poly[(i + 1) % n];
            if ax >= rx0 && ax <= rx1 && ay >= ry0 && ay <= ry1 {
                return false;
            }
            for &(ex0, ey0, ex1, ey1) in &r_edges {
                if segments_intersect(ex0, ey0, ex1, ey1, ax, ay, bx, by) {
                    return false;
                }
            }
        }
        return true;
    }

    let r_edges = [
        (x0, y0, x1, y0),
        (x1, y0, x1, y1),
        (x1, y1, x0, y1),
        (x0, y1, x0, y0),
    ];
    let tol = setback_m - 1e-6;
    for i in 0..n {
        let (ax, ay) = poly[i];
        let (bx, by) = poly[(i + 1) % n];
        for &(px, py) in &corners {
            if point_segment_distance(px, py, ax, ay, bx, by) < tol {
                return false;
            }
        }
        for &(px, py) in &[(ax, ay), (bx, by)] {
            let dx = (x0 - px).max(0.0).max(px - x1);
            let dy = (y0 - py).max(0.0).max(py - y1);
            if dx.hypot(dy) < tol {
                return false;
            }
        }
        for &(ex0, ey0, ex1, ey1) in &r_edges {
            if segments_intersect(ex0, ey0, ex1, ey1, ax, ay, bx, by) {
                return false;
            }
        }
    }
    true
}

fn pack_roof_grid_inner(
    poly_2d: &[Pt2],
    cutouts: &[Vec<Pt2>],
    setback_m: f64,
    cell_w: f64,
    cell_along: f64,
    column_spacing_m: f64,
    row_pitch_m: f64,
    merge_rows: bool,
    max_table_columns: Option<usize>,
    max_tables: usize,
    u_offset: f64,
    v_offset: f64,
) -> Result<Vec<Block5>, String> {
    validate_parcel(poly_2d, setback_m, cutouts)?;
    if ![cell_w, cell_along, column_spacing_m, row_pitch_m, u_offset, v_offset]
        .iter()
        .all(|v| v.is_finite())
    {
        return Err("Roof packing parameters must be finite".to_string());
    }
    if poly_2d.len() < 3 {
        return Ok(Vec::new());
    }
    let (min_u, max_u, min_v, max_v) = poly_bbox(poly_2d);
    let u_min = min_u + setback_m + u_offset;
    let u_max = max_u - setback_m;
    let v_min = min_v + setback_m + v_offset;
    let v_max = max_v - setback_m;
    if u_max - u_min < cell_w - PACK_EPS || v_max - v_min < cell_along - PACK_EPS {
        return Ok(Vec::new());
    }
    let col_step = cell_w + column_spacing_m;
    if col_step <= EPS || row_pitch_m <= EPS {
        return Ok(Vec::new());
    }
    let n_cols_f = ((u_max - u_min + column_spacing_m + PACK_EPS) / col_step).floor();
    let n_rows_f = ((v_max - v_min + (row_pitch_m - cell_along) + PACK_EPS) / row_pitch_m).floor();
    if n_cols_f < 1.0 || n_rows_f < 1.0 {
        return Ok(Vec::new());
    }
    let n_cols = n_cols_f as usize;
    let n_rows = n_rows_f as usize;
    if n_cols.saturating_mul(n_rows) > MAX_GRID_CELLS {
        return Err(format!(
            "Roof auto_layout candidate grid ({n_cols} x {n_rows} = {}) exceeds safe planning budget ({MAX_GRID_CELLS}); split roof polygon or increase pitch",
            n_cols.saturating_mul(n_rows)
        ));
    }

    let cut_bboxes: Vec<(f64, f64, f64, f64)> = cutouts.iter().map(|c| poly_bbox(c)).collect();

    let eval_row = |r: usize| -> Vec<bool> {
        let mut row_ok = vec![false; n_cols];
        let mut buf_a: Vec<Pt2> = Vec::with_capacity(16);
        let mut buf_b: Vec<Pt2> = Vec::with_capacity(16);
        let v0 = v_min + (r as f64) * row_pitch_m;
        let v1 = v0 + cell_along;
        for c in 0..n_cols {
            let u0 = u_min + (c as f64) * col_step;
            let u1 = u0 + cell_w;
            if !rect_inside_poly_with_setback(u0, u1, v0, v1, poly_2d, setback_m) {
                continue;
            }
            let mut blocked = false;
            for (cut, &cb) in cutouts.iter().zip(cut_bboxes.iter()) {
                if rect_overlaps_polygon(u0, u1, v0, v1, cut, cb, 1e-7, &mut buf_a, &mut buf_b) {
                    blocked = true;
                    break;
                }
            }
            if !blocked {
                row_ok[c] = true;
            }
        }
        row_ok
    };

    let grid: Vec<Vec<bool>> = if n_rows >= 8 && n_rows * n_cols >= 256 {
        (0..n_rows).into_par_iter().map(eval_row).collect()
    } else {
        (0..n_rows).map(eval_row).collect()
    };

    let col_cap = max_table_columns.unwrap_or(n_cols).max(1);
    let mut runs_by_row: Vec<Vec<(usize, usize)>> = Vec::with_capacity(n_rows);
    for r in 0..n_rows {
        let mut runs: Vec<(usize, usize)> = Vec::new();
        let mut c = 0usize;
        while c < n_cols {
            if !grid[r][c] {
                c += 1;
                continue;
            }
            let start = c;
            while c < n_cols && grid[r][c] && (c - start) < col_cap {
                c += 1;
            }
            runs.push((start, c - 1));
        }
        runs_by_row.push(runs);
    }

    #[derive(Clone, Copy)]
    struct RawBlock {
        r0: usize,
        r1: usize,
        c0: usize,
        c1: usize,
    }
    let mut blocks: Vec<RawBlock> = Vec::new();
    if merge_rows {
        let mut active: BTreeMap<(usize, usize), RawBlock> = BTreeMap::new();
        for (r, runs) in runs_by_row.iter().enumerate() {
            let cur_set: HashSet<(usize, usize)> = runs.iter().copied().collect();
            let to_close: Vec<(usize, usize)> = active
                .keys()
                .copied()
                .filter(|k| !cur_set.contains(k))
                .collect();
            for k in to_close {
                if let Some(b) = active.remove(&k) {
                    blocks.push(b);
                }
            }
            let mut sorted_runs = runs.clone();
            sorted_runs.sort_unstable();
            for key in sorted_runs {
                if let Some(b) = active.get_mut(&key) {
                    b.r1 = r;
                } else {
                    active.insert(
                        key,
                        RawBlock {
                            r0: r,
                            r1: r,
                            c0: key.0,
                            c1: key.1,
                        },
                    );
                }
            }
        }
        for (_, b) in active {
            blocks.push(b);
        }
    } else {
        for (r, runs) in runs_by_row.iter().enumerate() {
            for &(c0, c1) in runs {
                blocks.push(RawBlock { r0: r, r1: r, c0, c1 });
            }
        }
    }

    blocks.sort_unstable_by_key(|b| (b.r0, b.c0));
    let mut out: Vec<Block5> = blocks
        .into_iter()
        .map(|b| {
            let rows = b.r1 - b.r0 + 1;
            let cols = b.c1 - b.c0 + 1;
            (
                u_min + (b.c0 as f64) * col_step,
                v_min + (b.r0 as f64) * row_pitch_m,
                rows,
                cols,
                rows * cols,
            )
        })
        .collect();

    if out.len() > max_tables {
        out.sort_by(|a, b| {
            b.4.cmp(&a.4)
                .then_with(|| a.1.total_cmp(&b.1))
                .then_with(|| a.0.total_cmp(&b.0))
        });
        out.truncate(max_tables);
        out.sort_by(|a, b| a.1.total_cmp(&b.1).then_with(|| a.0.total_cmp(&b.0)));
    }
    Ok(out)
}

#[pyfunction]
#[pyo3(signature = (poly_2d, cutouts, setback_m, cell_w, cell_along, column_spacing_m, row_pitch_m, merge_rows, max_table_columns, max_tables, u_offset=0.0, v_offset=0.0))]
pub fn pack_roof_grid_rs(
    py: Python<'_>,
    poly_2d: Vec<Pt2>,
    cutouts: Vec<Vec<Pt2>>,
    setback_m: f64,
    cell_w: f64,
    cell_along: f64,
    column_spacing_m: f64,
    row_pitch_m: f64,
    merge_rows: bool,
    max_table_columns: Option<usize>,
    max_tables: usize,
    u_offset: f64,
    v_offset: f64,
) -> PyResult<Vec<Block5>> {
    py.allow_threads(|| {
        pack_roof_grid_inner(
            &poly_2d,
            &cutouts,
            setback_m,
            cell_w,
            cell_along,
            column_spacing_m,
            row_pitch_m,
            merge_rows,
            max_table_columns,
            max_tables,
            u_offset,
            v_offset,
        )
    })
    .map_err(PyValueError::new_err)
}

fn rect_clear_parcel(
    x0: f64,
    y0: f64,
    x1: f64,
    y1: f64,
    poly: &[Pt2],
    setback_m: f64,
    exclusions: &[Vec<Pt2>],
    excl_bboxes: &[(f64, f64, f64, f64)],
    buf_a: &mut Vec<Pt2>,
    buf_b: &mut Vec<Pt2>,
) -> bool {
    if x1 - x0 < 0.5 || y1 - y0 < 0.5 {
        return false;
    }
    let cx = 0.5 * (x0 + x1);
    let cy = 0.5 * (y0 + y1);
    if !point_in_polygon(cx, cy, poly) {
        return false;
    }
    let corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)];
    for &(px, py) in &corners {
        if !point_in_polygon(px, py, poly) {
            return false;
        }
    }
    let n_p = poly.len();
    for i in 0..n_p {
        let (ax, ay) = poly[i];
        let (bx, by) = poly[(i + 1) % n_p];
        if ax.max(bx) >= x0 - setback_m
            && ax.min(bx) <= x1 + setback_m
            && ay.max(by) >= y0 - setback_m
            && ay.min(by) <= y1 + setback_m
        {
            for &(px, py) in &corners {
                if point_segment_distance(px, py, ax, ay, bx, by) < setback_m - 1e-6 {
                    return false;
                }
            }
            let inset = 1e-5_f64.max(setback_m - 1e-6);
            let (ix0, iy0, ix1, iy1) = (x0 + inset, y0 + inset, x1 - inset, y1 - inset);
            if ix0 >= ix1 || iy0 >= iy1 {
                return false;
            }
            for &(ex0, ey0, ex1, ey1) in &[
                (ix0, iy0, ix1, iy0),
                (ix1, iy0, ix1, iy1),
                (ix1, iy1, ix0, iy1),
                (ix0, iy1, ix0, iy0),
            ] {
                if segments_intersect(ax, ay, bx, by, ex0, ey0, ex1, ey1) {
                    return false;
                }
            }
            for &(vx, vy) in &[(ax, ay), (bx, by)] {
                if vx > ix0 && vx < ix1 && vy > iy0 && vy < iy1 {
                    return false;
                }
            }
        }
    }
    for (ex, &eb) in exclusions.iter().zip(excl_bboxes.iter()) {
        if rect_overlaps_polygon(x0, x1, y0, y1, ex, eb, 1e-7, buf_a, buf_b) {
            return false;
        }
    }
    true
}

#[inline]
fn round6(v: f64) -> f64 {
    (v * 1e6).round() / 1e6
}

fn is_axis_aligned_rect(poly: &[Pt2]) -> bool {
    if poly.len() != 4 {
        return false;
    }
    let mut xs: Vec<i64> = poly.iter().map(|p| (p.0 * 1e6).round() as i64).collect();
    let mut ys: Vec<i64> = poly.iter().map(|p| (p.1 * 1e6).round() as i64).collect();
    xs.sort_unstable();
    xs.dedup();
    ys.sort_unstable();
    ys.dedup();
    xs.len() == 2 && ys.len() == 2
}

fn validate_parcel(poly: &[Pt2], setback: f64, exclusions: &[Vec<Pt2>]) -> Result<(), String> {
    if !setback.is_finite() || setback < 0.0 {
        return Err("Parcel setback must be finite and non-negative".to_string());
    }
    let mut vertices = poly.iter().chain(exclusions.iter().flatten());
    if vertices.any(|point| !point.0.is_finite() || !point.1.is_finite()) {
        return Err("Parcel and exclusion coordinates must be finite".to_string());
    }
    Ok(())
}

#[pyfunction]
pub fn usable_rects_for_parcel_rs(
    poly: Vec<Pt2>,
    setback_m: f64,
    exclusions: Vec<Vec<Pt2>>,
    is_rect: bool,
) -> PyResult<Vec<(f64, f64, f64, f64)>> {
    validate_parcel(&poly, setback_m, &exclusions).map_err(PyValueError::new_err)?;
    if poly.len() < 3 {
        return Ok(Vec::new());
    }
    let (min_px, max_px, min_py, max_py) = poly_bbox(&poly);
    if is_rect && exclusions.is_empty() {
        let (x0, y0, x1, y1) = (
            min_px + setback_m,
            min_py + setback_m,
            max_px - setback_m,
            max_py - setback_m,
        );
        return if (x1 - x0) >= 0.5 && (y1 - y0) >= 0.5 {
            Ok(vec![(x0, y0, x1, y1)])
        } else {
            Ok(Vec::new())
        };
    }

    let mut raw_xs: Vec<f64> = Vec::with_capacity(poly.len() * 3 + exclusions.len() * 4);
    let mut raw_ys: Vec<f64> = Vec::with_capacity(poly.len() * 3 + exclusions.len() * 4);
    for &(px, py) in &poly {
        raw_xs.extend([px, px + setback_m, px - setback_m]);
        raw_ys.extend([py, py + setback_m, py - setback_m]);
    }
    let excl_bboxes: Vec<(f64, f64, f64, f64)> = exclusions.iter().map(|e| poly_bbox(e)).collect();
    for (ex, &eb) in exclusions.iter().zip(excl_bboxes.iter()) {
        if !is_axis_aligned_rect(ex) && exclusions.len() <= 32 {
            for &(qx, qy) in ex {
                raw_xs.push(qx);
                raw_ys.push(qy);
            }
        } else {
            raw_xs.extend([eb.0, eb.1]);
            raw_ys.extend([eb.2, eb.3]);
        }
    }
    let mut cxs: Vec<f64> = raw_xs
        .into_iter()
        .filter(|&v| v >= min_px && v <= max_px)
        .map(round6)
        .collect();
    cxs.sort_by(|a, b| a.total_cmp(b));
    cxs.dedup_by(|a, b| (*a - *b).abs() <= 1e-12);

    let mut cys: Vec<f64> = raw_ys
        .into_iter()
        .filter(|&v| v >= min_py && v <= max_py)
        .map(round6)
        .collect();
    cys.sort_by(|a, b| a.total_cmp(b));
    cys.dedup_by(|a, b| (*a - *b).abs() <= 1e-12);

    if cxs.len() < 2 || cys.len() < 2 {
        return Ok(Vec::new());
    }
    let nx = cxs.len() - 1;
    let ny = cys.len() - 1;
    let mut ok = vec![vec![false; ny]; nx];

    if is_rect {
        for i in 0..nx {
            let x_ok = cxs[i] >= min_px + setback_m - 1e-6 && cxs[i + 1] <= max_px - setback_m + 1e-6;
            if !x_ok {
                continue;
            }
            for j in 0..ny {
                ok[i][j] = cys[j] >= min_py + setback_m - 1e-6 && cys[j + 1] <= max_py - setback_m + 1e-6;
            }
        }
    } else {
        for i in 0..nx {
            let mx = 0.5 * (cxs[i] + cxs[i + 1]);
            for j in 0..ny {
                let my = 0.5 * (cys[j] + cys[j + 1]);
                ok[i][j] = point_in_polygon(mx, my, &poly);
            }
        }
        let mut buf_a = Vec::new();
        let mut buf_b = Vec::new();
        let n_p = poly.len();
        for idx_p in 0..n_p {
            let (ax, ay) = poly[idx_p];
            let (bx, by) = poly[(idx_p + 1) % n_p];
            let ilo = cxs
                .partition_point(|&v| v <= ax.min(bx) - setback_m - 1e-6)
                .saturating_sub(1);
            let ihi = cxs
                .partition_point(|&v| v < ax.max(bx) + setback_m + 1e-6)
                .min(nx - 1);
            let jlo = cys
                .partition_point(|&v| v <= ay.min(by) - setback_m - 1e-6)
                .saturating_sub(1);
            let jhi = cys
                .partition_point(|&v| v < ay.max(by) + setback_m + 1e-6)
                .min(ny - 1);
            for i in ilo..=ihi {
                for j in jlo..=jhi {
                    if ok[i][j] {
                        let mx = 0.5 * (cxs[i] + cxs[i + 1]);
                        let my = 0.5 * (cys[j] + cys[j + 1]);
                        if point_segment_distance(mx, my, ax, ay, bx, by) < setback_m - 1e-6
                            || !rect_clear_parcel(
                                cxs[i],
                                cys[j],
                                cxs[i + 1],
                                cys[j + 1],
                                &poly,
                                setback_m,
                                &[],
                                &[],
                                &mut buf_a,
                                &mut buf_b,
                            )
                        {
                            ok[i][j] = false;
                        }
                    }
                }
            }
        }
    }

    let mut buf_a = Vec::with_capacity(16);
    let mut buf_b = Vec::with_capacity(16);
    for (ex, &eb) in exclusions.iter().zip(excl_bboxes.iter()) {
        let (ex_x0, ex_x1, ex_y0, ex_y1) = eb;
        let is_ex_r = is_axis_aligned_rect(ex);
        let ilo = cxs.partition_point(|&v| v <= ex_x0 + 1e-6).saturating_sub(1);
        let ihi = cxs.partition_point(|&v| v < ex_x1 - 1e-6).min(nx - 1);
        let jlo = cys.partition_point(|&v| v <= ex_y0 + 1e-6).saturating_sub(1);
        let jhi = cys.partition_point(|&v| v < ex_y1 - 1e-6).min(ny - 1);
        for i in ilo..=ihi {
            if cxs[i + 1] <= ex_x0 + 1e-6 || cxs[i] >= ex_x1 - 1e-6 {
                continue;
            }
            for j in jlo..=jhi {
                if !ok[i][j] || cys[j + 1] <= ex_y0 + 1e-6 || cys[j] >= ex_y1 - 1e-6 {
                    continue;
                }
                if is_ex_r
                    || exclusions.len() > 32
                    || rect_overlaps_polygon(
                        cxs[i],
                        cxs[i + 1],
                        cys[j],
                        cys[j + 1],
                        ex,
                        eb,
                        1e-7,
                        &mut buf_a,
                        &mut buf_b,
                    )
                {
                    ok[i][j] = false;
                }
            }
        }
    }

    // O(nx * ny) maximal histogram sweep
    let mut heights = vec![0usize; nx];
    let mut candidates: HashMap<(u64, u64, u64, u64), ((f64, f64, f64, f64), f64)> = HashMap::new();
    let mut stack: Vec<(usize, usize)> = Vec::with_capacity(nx + 1);
    for j in 0..ny {
        for i in 0..nx {
            heights[i] = if ok[i][j] { heights[i] + 1 } else { 0 };
        }
        stack.clear();
        for i in 0..=nx {
            let cur_h = if i < nx { heights[i] } else { 0 };
            let mut start_i = i;
            while let Some(&(s_i, h)) = stack.last() {
                if h > cur_h {
                    stack.pop();
                    start_i = s_i;
                    if h > 0 {
                        let (rx0, ry0, rx1, ry1) = (cxs[s_i], cys[j + 1 - h], cxs[i], cys[j + 1]);
                        let rw = rx1 - rx0;
                        let rd = ry1 - ry0;
                        if rw >= 1.0 && rd >= 1.0 {
                            let key = (rx0.to_bits(), ry0.to_bits(), rx1.to_bits(), ry1.to_bits());
                            candidates.insert(key, ((rx0, ry0, rx1, ry1), rw * rd));
                        }
                    }
                } else {
                    break;
                }
            }
            if cur_h > 0 && stack.last().map_or(true, |&(_, lh)| lh < cur_h) {
                stack.push((start_i, cur_h));
            }
        }
    }

    let mut cand_list: Vec<((f64, f64, f64, f64), f64)> = candidates.into_values().collect();
    cand_list.sort_by(|a, b| {
        b.1.total_cmp(&a.1)
            .then_with(|| a.0 .0.total_cmp(&b.0 .0))
            .then_with(|| a.0 .1.total_cmp(&b.0 .1))
            .then_with(|| a.0 .2.total_cmp(&b.0 .2))
            .then_with(|| a.0 .3.total_cmp(&b.0 .3))
    });

    let mut verified: Vec<(f64, f64, f64, f64)> = Vec::with_capacity(64);
    for (rect, _) in cand_list {
        let (rx0, ry0, rx1, ry1) = rect;
        if verified.iter().any(|&(vx0, vy0, vx1, vy1)| {
            vx0 <= rx0 + 1e-6 && vy0 <= ry0 + 1e-6 && vx1 >= rx1 - 1e-6 && vy1 >= ry1 - 1e-6
        }) {
            continue;
        }
        if rect_clear_parcel(
            rx0,
            ry0,
            rx1,
            ry1,
            &poly,
            setback_m,
            &exclusions,
            &excl_bboxes,
            &mut buf_a,
            &mut buf_b,
        ) {
            verified.push(rect);
            if verified.len() >= 64 {
                break;
            }
        }
    }
    Ok(verified)
}
