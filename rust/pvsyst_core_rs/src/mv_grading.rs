//! Rayon-parallel 3D multi-transformer MV subfield zoning, exclusion-avoiding A* MV collection
//! routing, and 3D per-row terrain cut-and-fill grading & pile length optimization (v0.29.0).
//!
//! Zero new crate dependencies; designed for exact 1:1 parity with `_mv_collection.py` and
//! `_grading_piles.py` under `PVSYST_DISABLE_RUST=1`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::BinaryHeap;

type Pt2 = (f64, f64);
type Pt3 = (f64, f64, f64);

const EPS: f64 = 1e-9;

#[inline]
fn point_segment_dist(px: f64, py: f64, x1: f64, y1: f64, x2: f64, y2: f64) -> f64 {
    let dx = x2 - x1;
    let dy = y2 - y1;
    let l2 = dx * dx + dy * dy;
    if l2 <= EPS {
        return (px - x1).hypot(py - y1);
    }
    let t = (((px - x1) * dx + (py - y1) * dy) / l2).clamp(0.0, 1.0);
    (px - (x1 + t * dx)).hypot(py - (y1 + t * dy))
}

#[inline]
fn point_in_poly_or_near(x: f64, y: f64, poly: &[Pt2], clearance: f64) -> bool {
    let n = poly.len();
    if n < 3 {
        return false;
    }
    let mut inside = false;
    for i in 0..n {
        let (x1, y1) = poly[i];
        let (x2, y2) = poly[(i + 1) % n];
        if clearance > 0.0 && point_segment_dist(x, y, x1, y1, x2, y2) <= clearance {
            return true;
        }
        if ((y1 > y) != (y2 > y)) && (x < x1 + (y - y1) * (x2 - x1) / (y2 - y1)) {
            inside = !inside;
        }
    }
    inside
}

fn point_blocked(x: f64, y: f64, exclusions: &[Vec<Pt2>], bboxes: &[(f64, f64, f64, f64)], clearance: f64) -> bool {
    for (poly, &(x0, x1, y0, y1)) in exclusions.iter().zip(bboxes.iter()) {
        if x < x0 - clearance || x > x1 + clearance || y < y0 - clearance || y > y1 + clearance {
            continue;
        }
        if point_in_poly_or_near(x, y, poly, clearance) {
            return true;
        }
    }
    false
}

#[inline]
fn orient2d(a: Pt2, b: Pt2, c: Pt2) -> f64 {
    (b.0 - a.0) * (c.1 - a.1) - (b.1 - a.1) * (c.0 - a.0)
}

#[inline]
fn segments_dist(a: Pt2, b: Pt2, c: Pt2, d: Pt2) -> f64 {
    let o1 = orient2d(a, b, c);
    let o2 = orient2d(a, b, d);
    let o3 = orient2d(c, d, a);
    let o4 = orient2d(c, d, b);
    if ((o1 > EPS && o2 < -EPS) || (o1 < -EPS && o2 > EPS))
        && ((o3 > EPS && o4 < -EPS) || (o3 < -EPS && o4 > EPS))
    {
        return 0.0;
    }
    point_segment_dist(a.0, a.1, c.0, c.1, d.0, d.1)
        .min(point_segment_dist(b.0, b.1, c.0, c.1, d.0, d.1))
        .min(point_segment_dist(c.0, c.1, a.0, a.1, b.0, b.1))
        .min(point_segment_dist(d.0, d.1, a.0, a.1, b.0, b.1))
}

fn segment_blocked(
    a: Pt2,
    b: Pt2,
    exclusions: &[Vec<Pt2>],
    bboxes: &[(f64, f64, f64, f64)],
    clearance: f64,
) -> bool {
    let sx0 = a.0.min(b.0);
    let sx1 = a.0.max(b.0);
    let sy0 = a.1.min(b.1);
    let sy1 = a.1.max(b.1);
    let mid = (0.5 * (a.0 + b.0), 0.5 * (a.1 + b.1));
    for (poly, &(x0, x1, y0, y1)) in exclusions.iter().zip(bboxes.iter()) {
        if sx1 < x0 - clearance || sx0 > x1 + clearance || sy1 < y0 - clearance || sy0 > y1 + clearance {
            continue;
        }
        if point_in_poly_or_near(a.0, a.1, poly, clearance)
            || point_in_poly_or_near(b.0, b.1, poly, clearance)
            || point_in_poly_or_near(mid.0, mid.1, poly, clearance)
        {
            return true;
        }
        let n = poly.len();
        for i in 0..n {
            if segments_dist(a, b, poly[i], poly[(i + 1) % n]) <= clearance {
                return true;
            }
        }
    }
    false
}

fn pad_blocked(
    cx: f64,
    cy: f64,
    exclusions: &[Vec<Pt2>],
    bboxes: &[(f64, f64, f64, f64)],
    clearance: f64,
) -> bool {
    let corners = [
        (cx - 2.0, cy - 1.5),
        (cx + 2.0, cy - 1.5),
        (cx + 2.0, cy + 1.5),
        (cx - 2.0, cy + 1.5),
    ];
    if point_blocked(cx, cy, exclusions, bboxes, clearance) {
        return true;
    }
    for i in 0..4 {
        if segment_blocked(corners[i], corners[(i + 1) % 4], exclusions, bboxes, clearance) {
            return true;
        }
    }
    false
}

fn poly_bbox(poly: &[Pt2]) -> (f64, f64, f64, f64) {
    let (mut x0, mut x1, mut y0, mut y1) = (f64::INFINITY, f64::NEG_INFINITY, f64::INFINITY, f64::NEG_INFINITY);
    for &(x, y) in poly {
        if x < x0 { x0 = x; }
        if x > x1 { x1 = x; }
        if y < y0 { y0 = y; }
        if y > y1 { y1 = y; }
    }
    (x0, x1, y0, y1)
}

#[derive(Copy, Clone)]
struct AStarNode {
    f: f64,
    g: f64,
    idx: usize,
}

impl PartialEq for AStarNode {
    fn eq(&self, other: &Self) -> bool {
        self.idx == other.idx && self.f.to_bits() == other.f.to_bits()
    }
}
impl Eq for AStarNode {}
impl PartialOrd for AStarNode {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for AStarNode {
    fn cmp(&self, other: &Self) -> Ordering {
        // Min-heap by f, deterministic tie-break on idx
        other.f.total_cmp(&self.f).then_with(|| other.idx.cmp(&self.idx))
    }
}

#[allow(clippy::too_many_arguments)]
fn route_astar_2d(
    start: Pt3,
    goal: Pt3,
    blocked: &[bool],
    nx: usize,
    ny: usize,
    x0: f64,
    y0: f64,
    step: f64,
    exclusions: &[Vec<Pt2>],
    excl_bboxes: &[(f64, f64, f64, f64)],
    clearance: f64,
) -> (Vec<Pt3>, f64, bool) {
    let to_grid = |x: f64, y: f64| -> (usize, usize) {
        let gx = ((x - x0) / step).round_ties_even().clamp(0.0, (nx - 1) as f64) as usize;
        let gy = ((y - y0) / step).round_ties_even().clamp(0.0, (ny - 1) as f64) as usize;
        (gx, gy)
    };
    let (sx, sy) = to_grid(start.0, start.1);
    let (tx, ty) = to_grid(goal.0, goal.1);
    let s_idx = sy * nx + sx;
    let t_idx = ty * nx + tx;

    if s_idx == t_idx {
        if !exclusions.is_empty() && segment_blocked((start.0, start.1), (goal.0, goal.1), exclusions, excl_bboxes, clearance) {
            return (Vec::new(), 0.0, false);
        }
        let d = (goal.0 - start.0).hypot(goal.1 - start.1).hypot(goal.2 - start.2);
        return (vec![start, goal], d, true);
    }

    let n_cells = nx * ny;
    let mut g_score = vec![f64::INFINITY; n_cells];
    let mut came_from = vec![usize::MAX; n_cells];
    let mut closed = vec![false; n_cells];
    let mut heap = BinaryHeap::with_capacity(256);

    let heur = |cx: usize, cy: usize| -> f64 {
        let dx = (cx as f64 - tx as f64).abs();
        let dy = (cy as f64 - ty as f64).abs();
        (dx.max(dy) + (std::f64::consts::SQRT_2 - 1.0) * dx.min(dy)) * step
    };

    g_score[s_idx] = 0.0;
    heap.push(AStarNode { f: heur(sx, sy), g: 0.0, idx: s_idx });

    const DIRS: [(isize, isize, f64); 8] = [
        (1, 0, 1.0),
        (-1, 0, 1.0),
        (0, 1, 1.0),
        (0, -1, 1.0),
        (1, 1, std::f64::consts::SQRT_2),
        (1, -1, std::f64::consts::SQRT_2),
        (-1, 1, std::f64::consts::SQRT_2),
        (-1, -1, std::f64::consts::SQRT_2),
    ];

    let mut found = false;
    while let Some(cur) = heap.pop() {
        if closed[cur.idx] {
            continue;
        }
        closed[cur.idx] = true;
        if cur.idx == t_idx {
            found = true;
            break;
        }
        let cx = cur.idx % nx;
        let cy = cur.idx / nx;
        let cw = (x0 + (cx as f64) * step, y0 + (cy as f64) * step);
        for &(dx, dy, mult) in &DIRS {
            let nxi = cx as isize + dx;
            let nyi = cy as isize + dy;
            if nxi < 0 || nyi < 0 || nxi >= nx as isize || nyi >= ny as isize {
                continue;
            }
            let ux = nxi as usize;
            let uy = nyi as usize;
            let n_idx = uy * nx + ux;
            if closed[n_idx] {
                continue;
            }
            if n_idx != t_idx && blocked[n_idx] {
                continue;
            }
            if dx != 0 && dy != 0 {
                let adj1 = cy * nx + ux;
                let adj2 = uy * nx + cx;
                if (adj1 != t_idx && blocked[adj1]) || (adj2 != t_idx && blocked[adj2]) {
                    continue;
                }
            }
            if !exclusions.is_empty() {
                let uw = (x0 + (ux as f64) * step, y0 + (uy as f64) * step);
                if segment_blocked(cw, uw, exclusions, excl_bboxes, clearance) {
                    continue;
                }
            }
            let ng = cur.g + mult * step;
            if ng + 1e-9 < g_score[n_idx] {
                g_score[n_idx] = ng;
                came_from[n_idx] = cur.idx;
                heap.push(AStarNode {
                    f: ng + heur(ux, uy),
                    g: ng,
                    idx: n_idx,
                });
            }
        }
    }

    if !found {
        return (Vec::new(), 0.0, false);
    }

    let mut rev_cells: Vec<(usize, usize)> = Vec::new();
    let mut cur = t_idx;
    while cur != usize::MAX {
        rev_cells.push((cur % nx, cur / nx));
        if cur == s_idx {
            break;
        }
        cur = came_from[cur];
    }
    rev_cells.reverse();

    let mut simp: Vec<(usize, usize)> = Vec::with_capacity(rev_cells.len());
    for pt in rev_cells {
        if simp.len() >= 2 {
            let a = simp[simp.len() - 2];
            let b = simp[simp.len() - 1];
            let d1x = b.0 as isize - a.0 as isize;
            let d1y = b.1 as isize - a.1 as isize;
            let d2x = pt.0 as isize - b.0 as isize;
            let d2y = pt.1 as isize - b.1 as isize;
            if d1x * d2y == d1y * d2x {
                *simp.last_mut().unwrap() = pt;
                continue;
            }
        }
        simp.push(pt);
    }

    let n_s = simp.len();
    let mut pts: Vec<Pt3> = Vec::with_capacity(n_s + 2);
    pts.push(start);
    for (k, &(gx, gy)) in simp.iter().enumerate() {
        if k == 0 || k + 1 == n_s {
            continue;
        }
        let frac = (k as f64) / ((n_s - 1).max(1) as f64);
        let z = start.2 + frac * (goal.2 - start.2);
        pts.push((x0 + (gx as f64) * step, y0 + (gy as f64) * step, z));
    }
    pts.push(goal);

    if !exclusions.is_empty() {
        for w in pts.windows(2) {
            if segment_blocked((w[0].0, w[0].1), (w[1].0, w[1].1), exclusions, excl_bboxes, clearance) {
                return (Vec::new(), 0.0, false);
            }
        }
    }

    let mut total_len = 0.0;
    for w in pts.windows(2) {
        let dx = w[1].0 - w[0].0;
        let dy = w[1].1 - w[0].1;
        let dz = w[1].2 - w[0].2;
        total_len += (dx * dx + dy * dy + dz * dz).sqrt();
    }
    (pts, total_len, true)
}

/// Capacity-balanced MV subfield zoning + Weiszfeld obstacle-free transformer placement +
/// Rayon-parallel A* exclusion-avoiding MV collection routing.
#[pyfunction]
#[pyo3(signature = (inverters_xyz, inv_ac_kw, target_tx_ac_kw, n_subfields, substation_xyz, exclusions, topology_mode="daisy_chain", max_tx_per_feeder=4, obstacle_clearance_m=2.0))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn plan_mv_collection_network_rs(
    py: Python<'_>,
    inverters_xyz: Vec<Pt3>,
    inv_ac_kw: f64,
    target_tx_ac_kw: f64,
    n_subfields: Option<usize>,
    substation_xyz: Pt3,
    exclusions: Vec<Vec<Pt2>>,
    topology_mode: &str,
    max_tx_per_feeder: usize,
    obstacle_clearance_m: f64,
) -> PyResult<(
    Vec<usize>,
    Vec<(usize, f64, f64, f64, f64, usize, bool)>,
    Vec<(i32, i32, usize, Vec<Pt3>, f64, f64, bool)>,
)> {
    let n_inv = inverters_xyz.len();
    if n_inv == 0 || !inv_ac_kw.is_finite() || inv_ac_kw <= 0.0 || !target_tx_ac_kw.is_finite() || target_tx_ac_kw <= 0.0 {
        return Err(PyValueError::new_err("inverters_xyz must be non-empty with positive finite AC powers"));
    }
    if inverters_xyz.iter().any(|&(x, y, z)| !x.is_finite() || !y.is_finite() || !z.is_finite())
        || !substation_xyz.0.is_finite()
        || !substation_xyz.1.is_finite()
        || !substation_xyz.2.is_finite()
    {
        return Err(PyValueError::new_err("Inverter and substation coordinates must be finite"));
    }
    if !obstacle_clearance_m.is_finite() || obstacle_clearance_m < 0.0 {
        return Err(PyValueError::new_err("obstacle_clearance_m must be finite and >= 0"));
    }
    if max_tx_per_feeder < 1 {
        return Err(PyValueError::new_err("max_tx_per_feeder must be >= 1"));
    }
    if let Some(ns) = n_subfields {
        if ns < 1 {
            return Err(PyValueError::new_err("n_subfields must be >= 1"));
        }
    }
    if topology_mode != "radial" && topology_mode != "daisy_chain" {
        return Err(PyValueError::new_err("topology_mode must be 'radial' or 'daisy_chain'"));
    }
    let topo_daisy = topology_mode == "daisy_chain";
    let max_per_f = max_tx_per_feeder;
    let clearance = obstacle_clearance_m;

    let out = py.allow_threads(move || {
        let total_ac = (n_inv as f64) * inv_ac_kw;
        let m = match n_subfields {
            Some(k) if k >= 1 => k.min(n_inv),
            _ => ((total_ac / target_tx_ac_kw).ceil().max(1.0) as usize).min(n_inv),
        };

        // 1. Deterministic farthest-point seeding + Lloyd k-means + exact capacity balancing
        let mut first = 0usize;
        for i in 1..n_inv {
            if inverters_xyz[i].0 < inverters_xyz[first].0 - 1e-9
                || ((inverters_xyz[i].0 - inverters_xyz[first].0).abs() <= 1e-9
                    && inverters_xyz[i].1 < inverters_xyz[first].1 - 1e-9)
            {
                first = i;
            }
        }
        let mut centers: Vec<Pt2> = Vec::with_capacity(m);
        centers.push((inverters_xyz[first].0, inverters_xyz[first].1));
        let mut min_d2 = vec![f64::INFINITY; n_inv];
        for _ in 1..m {
            let lc = *centers.last().unwrap();
            let mut far_i = 0usize;
            let mut far_d = -1.0_f64;
            for i in 0..n_inv {
                let d2 = (inverters_xyz[i].0 - lc.0).powi(2) + (inverters_xyz[i].1 - lc.1).powi(2);
                if d2 < min_d2[i] {
                    min_d2[i] = d2;
                }
                if min_d2[i] > far_d + 1e-9 {
                    far_d = min_d2[i];
                    far_i = i;
                }
            }
            centers.push((inverters_xyz[far_i].0, inverters_xyz[far_i].1));
        }

        let mut assign = vec![0usize; n_inv];
        for _ in 0..20 {
            let mut changed = false;
            for i in 0..n_inv {
                let (x, y, _) = inverters_xyz[i];
                let mut bc = 0usize;
                let mut bd = f64::INFINITY;
                for c in 0..m {
                    let d2 = (x - centers[c].0).powi(2) + (y - centers[c].1).powi(2);
                    if d2 < bd - 1e-12 {
                        bd = d2;
                        bc = c;
                    }
                }
                if assign[i] != bc {
                    assign[i] = bc;
                    changed = true;
                }
            }
            let mut sx = vec![0.0_f64; m];
            let mut sy = vec![0.0_f64; m];
            let mut cnt = vec![0usize; m];
            for i in 0..n_inv {
                let c = assign[i];
                sx[c] += inverters_xyz[i].0;
                sy[c] += inverters_xyz[i].1;
                cnt[c] += 1;
            }
            for c in 0..m {
                if cnt[c] > 0 {
                    centers[c] = (sx[c] / (cnt[c] as f64), sy[c] / (cnt[c] as f64));
                }
            }
            if !changed {
                break;
            }
        }

        // Strict balanced cardinality: every subfield in [floor(n_inv/m), ceil(n_inv/m)]
        if m > 1 {
            let min_sz = n_inv / m;
            let max_sz = (n_inv + m - 1) / m;
            let mut cnt = vec![0usize; m];
            for &c in &assign {
                cnt[c] += 1;
            }
            for _ in 0..(n_inv * 2) {
                if let Some(over_c) = (0..m).find(|&c| cnt[c] > max_sz) {
                    let mut best: Option<(usize, usize, f64)> = None;
                    for i in 0..n_inv {
                        if assign[i] != over_c {
                            continue;
                        }
                        let (x, y, _) = inverters_xyz[i];
                        let d_cur = (x - centers[over_c].0).powi(2) + (y - centers[over_c].1).powi(2);
                        for tc in 0..m {
                            if tc == over_c || cnt[tc] >= max_sz {
                                continue;
                            }
                            let delta = (x - centers[tc].0).powi(2) + (y - centers[tc].1).powi(2) - d_cur;
                            if best.map_or(true, |b| delta < b.2 - 1e-12) {
                                best = Some((i, tc, delta));
                            }
                        }
                    }
                    if let Some((i, tc, _)) = best {
                        cnt[over_c] -= 1;
                        cnt[tc] += 1;
                        assign[i] = tc;
                        continue;
                    }
                }
                if let Some(under_c) = (0..m).find(|&c| cnt[c] < min_sz) {
                    let mut best: Option<(usize, usize, f64)> = None;
                    for i in 0..n_inv {
                        let sc = assign[i];
                        if sc == under_c || cnt[sc] <= min_sz {
                            continue;
                        }
                        let (x, y, _) = inverters_xyz[i];
                        let delta = ((x - centers[under_c].0).powi(2) + (y - centers[under_c].1).powi(2))
                            - ((x - centers[sc].0).powi(2) + (y - centers[sc].1).powi(2));
                        if best.map_or(true, |b| delta < b.2 - 1e-12) {
                            best = Some((i, sc, delta));
                        }
                    }
                    if let Some((i, sc, _)) = best {
                        cnt[sc] -= 1;
                        cnt[under_c] += 1;
                        assign[i] = under_c;
                        continue;
                    }
                }
                break;
            }
        }

        // Deterministic subfield relabeling sorted by (centroid_x, centroid_y)
        let mut raw_groups: Vec<(usize, f64, f64, f64, Vec<usize>)> = Vec::new();
        for c in 0..m {
            let members: Vec<usize> = (0..n_inv).filter(|&i| assign[i] == c).collect();
            if members.is_empty() {
                continue;
            }
            let nf = members.len() as f64;
            let cx = members.iter().map(|&i| inverters_xyz[i].0).sum::<f64>() / nf;
            let cy = members.iter().map(|&i| inverters_xyz[i].1).sum::<f64>() / nf;
            let cz = members.iter().map(|&i| inverters_xyz[i].2).sum::<f64>() / nf;
            raw_groups.push((c, cx, cy, cz, members));
        }
        raw_groups.sort_by(|a, b| a.1.total_cmp(&b.1).then_with(|| a.2.total_cmp(&b.2)));

        let excl_bboxes: Vec<(f64, f64, f64, f64)> = exclusions.iter().map(|p| poly_bbox(p)).collect();
        let mut final_assign = vec![0usize; n_inv];
        let mut transformers: Vec<(usize, f64, f64, f64, f64, usize, bool)> = Vec::with_capacity(raw_groups.len());

        // 2. Weiszfeld geometric median + exclusion-free full 4m x 3m pad snap per subfield
        for (new_id, (_, cx0, cy0, cz, members)) in raw_groups.into_iter().enumerate() {
            for &i in &members {
                final_assign[i] = new_id;
            }
            let (mut wx, mut wy) = (cx0, cy0);
            for _ in 0..15 {
                let (mut num_x, mut num_y, mut den) = (0.0, 0.0, 0.0);
                for &i in &members {
                    let (ix, iy, _) = inverters_xyz[i];
                    let d = (wx - ix).hypot(wy - iy).max(1e-3);
                    let w = 1.0 / d;
                    num_x += ix * w;
                    num_y += iy * w;
                    den += w;
                }
                if den > 1e-12 {
                    wx = num_x / den;
                    wy = num_y / den;
                }
            }
            let mut pad_valid = true;
            if !exclusions.is_empty() && pad_blocked(wx, wy, &exclusions, &excl_bboxes, clearance) {
                pad_valid = false;
                'outer: for ring in 1..=60 {
                    let rad = (ring as f64) * 4.0;
                    for k in 0..16 {
                        let ang = (k as f64) * std::f64::consts::TAU / 16.0;
                        let cx = wx + rad * ang.cos();
                        let cy = wy + rad * ang.sin();
                        if !pad_blocked(cx, cy, &exclusions, &excl_bboxes, clearance) {
                            wx = cx;
                            wy = cy;
                            pad_valid = true;
                            break 'outer;
                        }
                    }
                }
            }
            let ac_kw = (members.len() as f64) * inv_ac_kw;
            transformers.push((new_id, wx, wy, cz, ac_kw, members.len(), pad_valid));
        }

        // 3. Build obstacle-aware A* routing grid
        let mut min_x = substation_xyz.0;
        let mut max_x = substation_xyz.0;
        let mut min_y = substation_xyz.1;
        let mut max_y = substation_xyz.1;
        for &(_, tx, ty, _, _, _, _) in &transformers {
            min_x = min_x.min(tx);
            max_x = max_x.max(tx);
            min_y = min_y.min(ty);
            max_y = max_y.max(ty);
        }
        for &(x0, x1, y0, y1) in &excl_bboxes {
            min_x = min_x.min(x0);
            max_x = max_x.max(x1);
            min_y = min_y.min(y0);
            max_y = max_y.max(y1);
        }
        let pad = 20.0_f64.max(clearance * 3.0);
        min_x -= pad;
        max_x += pad;
        min_y -= pad;
        max_y += pad;
        let span = (max_x - min_x).max(max_y - min_y).max(20.0);
        let step = (span / 120.0).max(2.0);
        let nx = (((max_x - min_x) / step).ceil() as usize + 1).clamp(4, 160);
        let ny = (((max_y - min_y) / step).ceil() as usize + 1).clamp(4, 160);

        let mut blocked = vec![false; nx * ny];
        if !exclusions.is_empty() {
            for gy in 0..ny {
                let y = min_y + (gy as f64) * step;
                for gx in 0..nx {
                    let x = min_x + (gx as f64) * step;
                    if point_blocked(x, y, &exclusions, &excl_bboxes, clearance) {
                        blocked[gy * nx + gx] = true;
                    }
                }
            }
        }

        // 4. Build MV collector hop list: (from_tx_id, to_tx_id_or_-1_substation, feeder_id, start, goal, cum_ac_kw)
        let mut hops: Vec<(i32, i32, usize, Pt3, Pt3, f64)> = Vec::new();
        let n_tx = transformers.len();
        if !topo_daisy || n_tx <= 1 {
            for (f_idx, &(tid, tx, ty, tz, ac_kw, _, _)) in transformers.iter().enumerate() {
                hops.push((tid as i32, -1, f_idx, (tx, ty, tz), substation_xyz, ac_kw));
            }
        } else {
            let mut order: Vec<(usize, f64, f64)> = transformers
                .iter()
                .map(|&(tid, tx, ty, _, _, _, _)| {
                    let ang = (ty - substation_xyz.1).atan2(tx - substation_xyz.0);
                    let dist = (tx - substation_xyz.0).hypot(ty - substation_xyz.1);
                    (tid, ang, dist)
                })
                .collect();
            order.sort_by(|a, b| a.1.total_cmp(&b.1).then_with(|| b.2.total_cmp(&a.2)));

            for (f_idx, chunk) in order.chunks(max_per_f).enumerate() {
                let mut rem: Vec<usize> = chunk.iter().map(|x| x.0).collect();
                let mut cur_pos_idx = 0usize;
                let mut max_d = -1.0_f64;
                for (k, &tid) in rem.iter().enumerate() {
                    let (_, tx, ty, _, _, _, _) = transformers[tid];
                    let d = (tx - substation_xyz.0).hypot(ty - substation_xyz.1);
                    if d > max_d {
                        max_d = d;
                        cur_pos_idx = k;
                    }
                }
                let mut chain: Vec<usize> = Vec::with_capacity(rem.len());
                chain.push(rem.remove(cur_pos_idx));
                while !rem.is_empty() {
                    let prev = *chain.last().unwrap();
                    let (_, px, py, _, _, _, _) = transformers[prev];
                    let mut best_k = 0usize;
                    let mut best_d = f64::INFINITY;
                    for (k, &tid) in rem.iter().enumerate() {
                        let (_, tx, ty, _, _, _, _) = transformers[tid];
                        let d = (tx - px).hypot(ty - py);
                        if d < best_d - 1e-9 {
                            best_d = d;
                            best_k = k;
                        }
                    }
                    chain.push(rem.remove(best_k));
                }
                let mut cum_kw = 0.0_f64;
                for w_i in 0..chain.len() {
                    let u = chain[w_i];
                    let (_, ux, uy, uz, u_kw, _, _) = transformers[u];
                    cum_kw += u_kw;
                    if w_i + 1 < chain.len() {
                        let v = chain[w_i + 1];
                        let (_, vx, vy, vz, _, _, _) = transformers[v];
                        hops.push((u as i32, v as i32, f_idx, (ux, uy, uz), (vx, vy, vz), cum_kw));
                    } else {
                        hops.push((u as i32, -1, f_idx, (ux, uy, uz), substation_xyz, cum_kw));
                    }
                }
            }
        }

        // 5. Rayon-parallel A* routing for all MV hops with exact segment-vs-exclusion verification
        let routes: Vec<(i32, i32, usize, Vec<Pt3>, f64, f64, bool)> = hops
            .into_par_iter()
            .map(|(from_id, to_id, f_id, s_pt, g_pt, cum_kw)| {
                let (pts, len_m, routable) = route_astar_2d(
                    s_pt, g_pt, &blocked, nx, ny, min_x, min_y, step, &exclusions, &excl_bboxes, clearance,
                );
                (from_id, to_id, f_id, pts, len_m, cum_kw, routable)
            })
            .collect();

        (final_assign, transformers, routes)
    });

    Ok(out)
}

#[inline]
fn sample_tin_z(
    x: f64,
    y: f64,
    verts: &[Pt3],
    tris: &[(usize, usize, usize)],
    tri_boxes: &[(f64, f64, f64, f64)],
    default_z: f64,
) -> f64 {
    for (&(a, b, c), &(x0, x1, y0, y1)) in tris.iter().zip(tri_boxes.iter()) {
        if x < x0 - 1e-6 || x > x1 + 1e-6 || y < y0 - 1e-6 || y > y1 + 1e-6 {
            continue;
        }
        let (ax, ay, az) = verts[a];
        let (bx, by, bz) = verts[b];
        let (cx, cy, cz) = verts[c];
        let det = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy);
        if det.abs() < 1e-12 {
            continue;
        }
        let l1 = ((by - cy) * (x - cx) + (cx - bx) * (y - cy)) / det;
        let l2 = ((cy - ay) * (x - cx) + (ax - cx) * (y - cy)) / det;
        let l3 = 1.0 - l1 - l2;
        if l1 >= -1e-6 && l2 >= -1e-6 && l3 >= -1e-6 {
            return l1 * az + l2 * bz + l3 * cz;
        }
    }
    // Fallback: nearest terrain vertex
    let mut best_d2 = f64::INFINITY;
    let mut best_z = default_z;
    for &(vx, vy, vz) in verts {
        let d2 = (x - vx).powi(2) + (y - vy).powi(2);
        if d2 < best_d2 {
            best_d2 = d2;
            best_z = vz;
        }
    }
    best_z
}

/// Rayon-parallel 3D per-row terrain grading (Zero-Grading vs Balanced Cut-and-Fill) and pile
/// length BOM optimizer.
///
/// Each input row is `(x0, y0, x1, y1, band_width_m)`.
/// Returns per-row tuples:
/// `(n_piles, zero_max_reveal, zero_overlimit_piles, zero_steel_kg, cut_m3, fill_m3, graded_max_reveal, graded_steel_kg, mean_signed_grading_m)`
#[pyfunction]
#[pyo3(signature = (rows, terrain_verts, terrain_tris, pile_spacing_m=6.0, min_reveal_m=0.8, max_reveal_m=2.2, embedment_m=1.8, max_slope_deg=12.0, pile_steel_kg_per_m=18.5))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn optimize_terrain_grading_and_piles_rs(
    py: Python<'_>,
    rows: Vec<(f64, f64, f64, f64, f64)>,
    terrain_verts: Vec<Pt3>,
    terrain_tris: Vec<(usize, usize, usize)>,
    pile_spacing_m: f64,
    min_reveal_m: f64,
    max_reveal_m: f64,
    embedment_m: f64,
    max_slope_deg: f64,
    pile_steel_kg_per_m: f64,
) -> PyResult<Vec<((usize, usize, usize, usize, usize, usize), (f64, f64, f64, f64, f64, f64, f64))>> {
    if rows.iter().any(|&(x0, y0, x1, y1, w)| ![x0, y0, x1, y1, w].iter().all(|v| v.is_finite()))
        || terrain_verts.iter().any(|&(x, y, z)| !x.is_finite() || !y.is_finite() || !z.is_finite())
    {
        return Err(PyValueError::new_err("Row and terrain coordinates must be finite"));
    }
    if ![pile_spacing_m, min_reveal_m, max_reveal_m, embedment_m, max_slope_deg, pile_steel_kg_per_m]
        .iter()
        .all(|v| v.is_finite())
        || pile_spacing_m <= 0.5
        || min_reveal_m < 0.0
        || max_reveal_m <= min_reveal_m
        || embedment_m <= 0.0
        || max_slope_deg < 0.0
        || max_slope_deg > 45.0
        || pile_steel_kg_per_m <= 0.0
    {
        return Err(PyValueError::new_err("Invalid pile/grading parameters"));
    }
    if terrain_verts.is_empty() {
        return Err(PyValueError::new_err("terrain_verts must be non-empty"));
    }

    let out = py.allow_threads(move || {
        let default_z = terrain_verts.iter().map(|v| v.2).sum::<f64>() / (terrain_verts.len() as f64);
        let n_v = terrain_verts.len();
        let valid_tris: Vec<(usize, usize, usize)> = terrain_tris
            .into_iter()
            .filter(|&(a, b, c)| a < n_v && b < n_v && c < n_v)
            .collect();
        let tri_boxes: Vec<(f64, f64, f64, f64)> = valid_tris
            .iter()
            .map(|&(a, b, c)| {
                let pa = terrain_verts[a];
                let pb = terrain_verts[b];
                let pc = terrain_verts[c];
                (
                    pa.0.min(pb.0).min(pc.0),
                    pa.0.max(pb.0).max(pc.0),
                    pa.1.min(pb.1).min(pc.1),
                    pa.1.max(pb.1).max(pc.1),
                )
            })
            .collect();

        let max_tan = max_slope_deg.to_radians().tan();
        let n_slope_steps = 41usize;
        let slopes: Vec<f64> = if max_tan <= 1e-9 {
            vec![0.0]
        } else {
            (0..n_slope_steps)
                .map(|k| -max_tan + 2.0 * max_tan * (k as f64) / ((n_slope_steps - 1) as f64))
                .collect()
        };

        rows.par_iter()
            .map(|&(x0, y0, x1, y1, band_w)| {
                let raw_len = (x1 - x0).hypot(y1 - y0);
                let row_len = raw_len.max(1.0);
                let (ux, uy) = if raw_len > 1e-9 {
                    ((x1 - x0) / raw_len, (y1 - y0) / raw_len)
                } else {
                    (1.0, 0.0)
                };
                let (px, py) = (-uy, ux);
                let n_piles = ((row_len / pile_spacing_m).ceil() as usize + 1).max(2);
                let eff_sp = row_len / ((n_piles - 1) as f64);
                let eff_w = band_w.max(1.0);
                let cross_off = 0.4 * eff_w;

                let mut ss = Vec::with_capacity(n_piles);
                let mut zg = Vec::with_capacity(n_piles);
                let mut zg_band: Vec<[f64; 3]> = Vec::with_capacity(n_piles);
                for i in 0..n_piles {
                    let t = (i as f64) / ((n_piles - 1) as f64);
                    let x = x0 + t * (x1 - x0);
                    let y = y0 + t * (y1 - y0);
                    ss.push(t * row_len);
                    let zc = sample_tin_z(x, y, &terrain_verts, &valid_tris, &tri_boxes, default_z);
                    let zl = sample_tin_z(x - cross_off * px, y - cross_off * py, &terrain_verts, &valid_tris, &tri_boxes, zc);
                    let zr = sample_tin_z(x + cross_off * px, y + cross_off * py, &terrain_verts, &valid_tris, &tri_boxes, zc);
                    zg.push(zc);
                    zg_band.push([zl, zc, zr]);
                }

                let mut best_zg_max_rev = f64::INFINITY;
                let mut best_zg_a = 0.0_f64;
                let mut best_zg_b = 0.0_f64;
                for &b in &slopes {
                    let mut a_req = f64::NEG_INFINITY;
                    for i in 0..n_piles {
                        let v = zg[i] + min_reveal_m - b * ss[i];
                        if v > a_req {
                            a_req = v;
                        }
                    }
                    let mut max_rev = 0.0_f64;
                    for i in 0..n_piles {
                        let rev = (a_req + b * ss[i]) - zg[i];
                        if rev > max_rev {
                            max_rev = rev;
                        }
                    }
                    if max_rev < best_zg_max_rev - 1e-12 {
                        best_zg_max_rev = max_rev;
                        best_zg_a = a_req;
                        best_zg_b = b;
                    }
                }
                let mut zg_over = 0usize;
                let mut zg_steel = 0.0_f64;
                let (mut b0, mut b1, mut b2, mut b3) = (0usize, 0usize, 0usize, 0usize);
                for i in 0..n_piles {
                    let rev = (best_zg_a + best_zg_b * ss[i] - zg[i]).max(min_reveal_m);
                    if rev > max_reveal_m + 1e-6 {
                        zg_over += 1;
                    }
                    if rev <= 1.5 {
                        b0 += 1;
                    } else if rev <= 2.2 {
                        b1 += 1;
                    } else if rev <= 3.0 {
                        b2 += 1;
                    } else {
                        b3 += 1;
                    }
                    zg_steel += (rev + embedment_m) * pile_steel_kg_per_m;
                }

                let mut best_earth = f64::INFINITY;
                let mut best_cut = 0.0_f64;
                let mut best_fill = 0.0_f64;
                let mut best_gr_a = best_zg_a;
                let mut best_gr_b = best_zg_b;

                let mut cand_a: Vec<f64> = Vec::with_capacity(n_piles * 2 + 1);
                for &b in &slopes {
                    cand_a.clear();
                    let mut sum_mid = 0.0;
                    for i in 0..n_piles {
                        let lo = zg[i] + min_reveal_m - b * ss[i];
                        let hi = zg[i] + max_reveal_m - b * ss[i];
                        cand_a.push(lo);
                        cand_a.push(hi);
                        sum_mid += 0.5 * (lo + hi);
                    }
                    cand_a.push(sum_mid / (n_piles as f64));
                    for &a in &cand_a {
                        let mut cut_sum = 0.0_f64;
                        let mut fill_sum = 0.0_f64;
                        for i in 0..n_piles {
                            let zr = a + b * ss[i];
                            let z_max_g = zr - min_reveal_m;
                            let z_min_g = zr - max_reveal_m;
                            for &z_pt in &zg_band[i] {
                                if z_pt > z_max_g {
                                    cut_sum += z_pt - z_max_g;
                                } else if z_pt < z_min_g {
                                    fill_sum += z_min_g - z_pt;
                                }
                            }
                        }
                        let tot = cut_sum + fill_sum;
                        if tot < best_earth - 1e-12 {
                            best_earth = tot;
                            let cell_area = eff_sp * (eff_w / 3.0);
                            best_cut = cut_sum * cell_area;
                            best_fill = fill_sum * cell_area;
                            best_gr_a = a;
                            best_gr_b = b;
                        }
                    }
                }

                let mut gr_max_rev = 0.0_f64;
                let mut gr_steel = 0.0_f64;
                let mut signed_sum = 0.0_f64;
                for i in 0..n_piles {
                    let zr = best_gr_a + best_gr_b * ss[i];
                    let z_max_g = zr - min_reveal_m;
                    let z_min_g = zr - max_reveal_m;
                    for &z_pt in &zg_band[i] {
                        let z_graded_pt = z_pt.clamp(z_min_g, z_max_g);
                        signed_sum += z_pt - z_graded_pt;
                    }
                    let z_graded_c = zg[i].clamp(z_min_g, z_max_g);
                    let rev = (zr - z_graded_c).clamp(min_reveal_m, max_reveal_m);
                    if rev > gr_max_rev {
                        gr_max_rev = rev;
                    }
                    gr_steel += (rev + embedment_m) * pile_steel_kg_per_m;
                }
                let mean_signed = signed_sum / ((n_piles * 3) as f64);

                (
                    (n_piles, zg_over, b0, b1, b2, b3),
                    (
                        best_zg_max_rev,
                        zg_steel,
                        best_cut,
                        best_fill,
                        gr_max_rev,
                        gr_steel,
                        mean_signed,
                    ),
                )
            })
            .collect()
    });
    Ok(out)
}
