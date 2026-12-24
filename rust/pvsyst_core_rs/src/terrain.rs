//! 3D DEM terrain Delaunay triangulation, spatial-grid surface sampling, and `.pvc` fixed-table orientation clustering.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};

#[inline]
fn circumcircle_contains(
    ax: f64,
    ay: f64,
    bx: f64,
    by: f64,
    cx: f64,
    cy: f64,
    px: f64,
    py: f64,
) -> bool {
    let cross = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
    if cross.abs() <= 1e-12 {
        return false;
    }
    let (bx, by, cx, cy) = if cross < 0.0 {
        (cx, cy, bx, by)
    } else {
        (bx, by, cx, cy)
    };
    let adx = ax - px;
    let ady = ay - py;
    let bdx = bx - px;
    let bdy = by - py;
    let cdx = cx - px;
    let cdy = cy - py;
    let ad2 = adx * adx + ady * ady;
    let bd2 = bdx * bdx + bdy * bdy;
    let cd2 = cdx * cdx + cdy * cdy;
    let det = adx * (bdy * cd2 - bd2 * cdy) - ady * (bdx * cd2 - bd2 * cdx)
        + ad2 * (bdx * cdy - bdy * cdx);
    det > 1e-10
}

#[derive(Clone, Copy)]
struct TriEntry {
    a: usize,
    b: usize,
    c: usize,
    cx: f64,
    cy: f64,
    r2: f64,
    valid_cc: bool,
}

#[inline]
fn make_tri_entry(coords: &[(f64, f64)], a: usize, b: usize, c: usize) -> TriEntry {
    let (ax, ay) = coords[a];
    let (bx, by) = coords[b];
    let (cx_p, cy_p) = coords[c];
    // Shift origin to vertex `a` to avoid catastrophic cancellation on large coordinates.
    let dbx = bx - ax;
    let dby = by - ay;
    let dcx = cx_p - ax;
    let dcy = cy_p - ay;
    let d = 2.0 * (dbx * dcy - dby * dcx);
    if d.abs() <= 1e-12 {
        return TriEntry {
            a,
            b,
            c,
            cx: 0.0,
            cy: 0.0,
            r2: f64::INFINITY,
            valid_cc: false,
        };
    }
    let b2 = dbx * dbx + dby * dby;
    let c2 = dcx * dcx + dcy * dcy;
    let ux_rel = (dcy * b2 - dby * c2) / d;
    let uy_rel = (dbx * c2 - dcx * b2) / d;
    let r2_raw = ux_rel * ux_rel + uy_rel * uy_rel;
    // Conservative error inflation so fast rejection never misses a true circumcircle interior point;
    // exact determinant predicate confirms inclusion.
    let r2 = r2_raw * (1.0 + 1e-5) + 1e-6;
    if !ux_rel.is_finite() || !uy_rel.is_finite() || !r2.is_finite() {
        return TriEntry {
            a,
            b,
            c,
            cx: 0.0,
            cy: 0.0,
            r2: f64::INFINITY,
            valid_cc: false,
        };
    }
    TriEntry {
        a,
        b,
        c,
        cx: ax + ux_rel,
        cy: ay + uy_rel,
        r2,
        valid_cc: true,
    }
}

/// Fast Bowyer-Watson 2D Delaunay triangulation returning CCW triangle index tuples.
#[pyfunction]
pub fn triangulate_2d_rs(
    py: Python<'_>,
    points: Vec<(f64, f64, f64)>,
) -> PyResult<Vec<(usize, usize, usize)>> {
    let n = points.len();
    if n < 3 {
        return Err(PyValueError::new_err(
            "Terrain triangulation requires at least 3 non-collinear points",
        ));
    }
    if points.iter().any(|&(x, y, z)| !x.is_finite() || !y.is_finite() || !z.is_finite()) {
        return Err(PyValueError::new_err("Terrain points must have finite coordinates"));
    }

    let result = py.allow_threads(move || -> Result<Vec<(usize, usize, usize)>, &'static str> {
        let mut min_x = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        for &(x, y, _) in &points {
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
        let delta = (max_x - min_x).max(max_y - min_y).max(1.0);
        let mid_x = 0.5 * (min_x + max_x);
        let mid_y = 0.5 * (min_y + max_y);

        // Translate coordinates to bbox midpoint (exact 2D isometry) so UTM-scale offsets
        // (e.g. 1e6 m) never suffer floating-point cancellation in circumcircle predicates.
        let mut coords: Vec<(f64, f64)> = Vec::with_capacity(n + 3);
        for &(x, y, _) in &points {
            coords.push((x - mid_x, y - mid_y));
        }
        coords.push((-20.0 * delta, -20.0 * delta));
        coords.push((20.0 * delta, -20.0 * delta));
        coords.push((0.0, 20.0 * delta));

        let mut triangles: Vec<TriEntry> = Vec::with_capacity(2 * n + 8);
        triangles.push(make_tri_entry(&coords, n, n + 1, n + 2));

        let mut bad: Vec<TriEntry> = Vec::with_capacity(32);
        let mut keep: Vec<TriEntry> = Vec::with_capacity(2 * n + 8);
        let mut edges: Vec<(usize, usize, usize, usize)> = Vec::with_capacity(96);

        for p_idx in 0..n {
            let (px, py) = coords[p_idx];
            bad.clear();
            keep.clear();

            for &tri in &triangles {
                let maybe_in = if tri.valid_cc {
                    let dx = px - tri.cx;
                    let dy = py - tri.cy;
                    dx * dx + dy * dy <= tri.r2
                } else {
                    true
                };
                if maybe_in
                    && circumcircle_contains(
                        coords[tri.a].0,
                        coords[tri.a].1,
                        coords[tri.b].0,
                        coords[tri.b].1,
                        coords[tri.c].0,
                        coords[tri.c].1,
                        px,
                        py,
                    )
                {
                    bad.push(tri);
                } else {
                    keep.push(tri);
                }
            }

            edges.clear();
            for tri in &bad {
                for (u, v) in [(tri.a, tri.b), (tri.b, tri.c), (tri.c, tri.a)] {
                    let (lo, hi) = if u < v { (u, v) } else { (v, u) };
                    edges.push((lo, hi, u, v));
                }
            }
            // Sort cavity edges to identify unique (boundary) edges without HashMap overhead.
            edges.sort_unstable_by_key(|&(lo, hi, _, _)| (lo, hi));

            std::mem::swap(&mut triangles, &mut keep);

            let m = edges.len();
            let mut idx = 0;
            while idx < m {
                let (lo, hi, u, v) = edges[idx];
                let mut end = idx + 1;
                while end < m && edges[end].0 == lo && edges[end].1 == hi {
                    end += 1;
                }
                if end - idx == 1 {
                    let (ux, uy) = coords[u];
                    let (vx, vy) = coords[v];
                    if (vx - ux) * (py - uy) - (vy - uy) * (px - ux) >= 0.0 {
                        triangles.push(make_tri_entry(&coords, u, v, p_idx));
                    } else {
                        triangles.push(make_tri_entry(&coords, v, u, p_idx));
                    }
                }
                idx = end;
            }
        }

        let mut final_tris: Vec<(usize, usize, usize)> = Vec::with_capacity(triangles.len());
        for tri in triangles {
            if tri.a >= n || tri.b >= n || tri.c >= n {
                continue;
            }
            let (ax, ay) = coords[tri.a];
            let (bx, by) = coords[tri.b];
            let (cx, cy) = coords[tri.c];
            let area2 = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
            let e_ab = (bx - ax) * (bx - ax) + (by - ay) * (by - ay);
            let e_bc = (cx - bx) * (cx - bx) + (cy - by) * (cy - by);
            let e_ca = (ax - cx) * (ax - cx) + (ay - cy) * (ay - cy);
            let max_edge_sq = e_ab.max(e_bc).max(e_ca);
            if area2.abs() <= 1e-8 || area2.abs() <= 1e-5 * max_edge_sq {
                continue;
            }
            if area2 > 0.0 {
                final_tris.push((tri.a, tri.b, tri.c));
            } else {
                final_tris.push((tri.a, tri.c, tri.b));
            }
        }
        if final_tris.is_empty() {
            return Err("Terrain points are collinear and cannot form a 3D surface");
        }
        Ok(final_tris)
    });

    result.map_err(PyValueError::new_err)
}

#[derive(Clone, Copy)]
struct TriGeom {
    va: (f64, f64, f64),
    vb: (f64, f64, f64),
    vc: (f64, f64, f64),
    min_x: f64,
    max_x: f64,
    min_y: f64,
    max_y: f64,
    denom: f64,
    normal: (f64, f64, f64),
    cent_x: f64,
    cent_y: f64,
    cent_z: f64,
}

/// Spatial-grid indexed 3D terrain mesh for O(1) barycentric elevation and normal sampling.
#[pyclass]
pub struct TerrainGridIndex {
    tris: Vec<TriGeom>,
    grid: Vec<Vec<usize>>,
    grid_nx: usize,
    grid_ny: usize,
    min_x: f64,
    min_y: f64,
    inv_cell_x: f64,
    inv_cell_y: f64,
}

impl TerrainGridIndex {
    #[inline]
    pub(crate) fn sample_inner(&self, x: f64, y: f64) -> (f64, (f64, f64, f64)) {
        let gx_f = (x - self.min_x) * self.inv_cell_x;
        let gy_f = (y - self.min_y) * self.inv_cell_y;
        if gx_f >= -1.0 && gy_f >= -1.0 {
            let gx = (gx_f.floor() as isize).clamp(0, self.grid_nx as isize - 1) as usize;
            let gy = (gy_f.floor() as isize).clamp(0, self.grid_ny as isize - 1) as usize;
            let cell = &self.grid[gy * self.grid_nx + gx];
            for &ti in cell {
                let t = &self.tris[ti];
                if x < t.min_x - 1e-6 || x > t.max_x + 1e-6 || y < t.min_y - 1e-6 || y > t.max_y + 1e-6
                {
                    continue;
                }
                if t.denom.abs() <= 1e-12 {
                    continue;
                }
                let w1 = ((t.vb.1 - t.vc.1) * (x - t.vc.0) + (t.vc.0 - t.vb.0) * (y - t.vc.1)) / t.denom;
                let w2 = ((t.vc.1 - t.va.1) * (x - t.vc.0) + (t.va.0 - t.vc.0) * (y - t.vc.1)) / t.denom;
                let w3 = 1.0 - w1 - w2;
                if w1 >= -1e-5 && w2 >= -1e-5 && w3 >= -1e-5 {
                    let z = w1 * t.va.2 + w2 * t.vb.2 + w3 * t.vc.2;
                    return (z, t.normal);
                }
            }
        }

        // Exact fallback matching Python: nearest triangle centroid.
        let mut best_dist2 = f64::INFINITY;
        let mut best_z = 0.0;
        let mut best_normal = (0.0, 0.0, 1.0);
        for t in &self.tris {
            let dx = x - t.cent_x;
            let dy = y - t.cent_y;
            let d2 = dx * dx + dy * dy;
            if d2 < best_dist2 {
                best_dist2 = d2;
                best_z = t.cent_z;
                best_normal = t.normal;
            }
        }
        (best_z, best_normal)
    }

    #[inline]
    pub(crate) fn slope_deg_along_direction_inner(
        &self,
        x: f64,
        y: f64,
        dx: f64,
        dy: f64,
        span_m: f64,
    ) -> f64 {
        let mag = dx.hypot(dy);
        if mag <= 1e-9 {
            return 0.0;
        }
        let ux = dx / mag;
        let uy = dy / mag;
        let half = (0.5 * span_m).max(0.5);
        let z0 = self.sample_inner(x - ux * half, y - uy * half).0;
        let z1 = self.sample_inner(x + ux * half, y + uy * half).0;
        (z1 - z0).atan2(2.0 * half).to_degrees()
    }
}

#[pymethods]
impl TerrainGridIndex {
    #[new]
    pub fn new(
        vertices: Vec<(f64, f64, f64)>,
        triangles: Vec<(usize, usize, usize)>,
    ) -> PyResult<Self> {
        let n_verts = vertices.len();
        if vertices.iter().any(|&(x, y, z)| !x.is_finite() || !y.is_finite() || !z.is_finite()) {
            return Err(PyValueError::new_err("Terrain vertices must have finite coordinates"));
        }
        for &(a, b, c) in &triangles {
            if a >= n_verts || b >= n_verts || c >= n_verts {
                return Err(PyValueError::new_err(format!(
                    "Triangle vertex index ({a}, {b}, {c}) out of bounds for {n_verts} vertices"
                )));
            }
        }
        let mut min_x = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        for &(x, y, _) in &vertices {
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
        let span_x = (max_x - min_x).max(1e-6);
        let span_y = (max_y - min_y).max(1e-6);
        let side = ((triangles.len() as f64).sqrt() as usize).clamp(4, 128);
        let grid_nx = side;
        let grid_ny = side;
        let inv_cell_x = (grid_nx as f64) / span_x;
        let inv_cell_y = (grid_ny as f64) / span_y;

        let mut tris = Vec::with_capacity(triangles.len());
        let mut grid: Vec<Vec<usize>> = vec![Vec::new(); grid_nx * grid_ny];

        for (ti, &(a, b, c)) in triangles.iter().enumerate() {
            let va = vertices[a];
            let vb = vertices[b];
            let vc = vertices[c];
            let ux = vb.0 - va.0;
            let uy = vb.1 - va.1;
            let uz = vb.2 - va.2;
            let vx = vc.0 - va.0;
            let vy = vc.1 - va.1;
            let vz = vc.2 - va.2;
            let mut nx = uy * vz - uz * vy;
            let mut ny = uz * vx - ux * vz;
            let mut nz = ux * vy - uy * vx;
            let norm = (nx * nx + ny * ny + nz * nz).sqrt();
            let inv_n = if norm > 0.0 { 1.0 / norm } else { 1.0 };
            nx *= inv_n;
            ny *= inv_n;
            nz *= inv_n;
            if nz < 0.0 {
                nx = -nx;
                ny = -ny;
                nz = -nz;
            }
            let tmin_x = va.0.min(vb.0).min(vc.0);
            let tmax_x = va.0.max(vb.0).max(vc.0);
            let tmin_y = va.1.min(vb.1).min(vc.1);
            let tmax_y = va.1.max(vb.1).max(vc.1);
            let denom = (vb.1 - vc.1) * (va.0 - vc.0) + (vc.0 - vb.0) * (va.1 - vc.1);
            tris.push(TriGeom {
                va,
                vb,
                vc,
                min_x: tmin_x,
                max_x: tmax_x,
                min_y: tmin_y,
                max_y: tmax_y,
                denom,
                normal: (nx, ny, nz),
                cent_x: (va.0 + vb.0 + vc.0) / 3.0,
                cent_y: (va.1 + vb.1 + vc.1) / 3.0,
                cent_z: (va.2 + vb.2 + vc.2) / 3.0,
            });

            let gx0 = (((tmin_x - 1e-6 - min_x) * inv_cell_x).floor() as isize)
                .clamp(0, grid_nx as isize - 1) as usize;
            let gx1 = (((tmax_x + 1e-6 - min_x) * inv_cell_x).floor() as isize)
                .clamp(0, grid_nx as isize - 1) as usize;
            let gy0 = (((tmin_y - 1e-6 - min_y) * inv_cell_y).floor() as isize)
                .clamp(0, grid_ny as isize - 1) as usize;
            let gy1 = (((tmax_y + 1e-6 - min_y) * inv_cell_y).floor() as isize)
                .clamp(0, grid_ny as isize - 1) as usize;
            for gy in gy0..=gy1 {
                let row_off = gy * grid_nx;
                for gx in gx0..=gx1 {
                    grid[row_off + gx].push(ti);
                }
            }
        }

        Ok(Self {
            tris,
            grid,
            grid_nx,
            grid_ny,
            min_x,
            min_y,
            inv_cell_x,
            inv_cell_y,
        })
    }

    pub fn sample(&self, x: f64, y: f64) -> PyResult<(f64, (f64, f64, f64))> {
        if !x.is_finite() || !y.is_finite() {
            return Err(PyValueError::new_err("Terrain sample coordinates must be finite"));
        }
        Ok(self.sample_inner(x, y))
    }

    pub fn sample_batch(&self, coords: Vec<(f64, f64)>) -> PyResult<Vec<(f64, (f64, f64, f64))>> {
        if coords.iter().any(|&(x, y)| !x.is_finite() || !y.is_finite()) {
            return Err(PyValueError::new_err("Terrain sample coordinates must be finite"));
        }
        Ok(coords.into_iter().map(|(x, y)| self.sample_inner(x, y)).collect())
    }
}

// ---------------------------------------------------------------------------
// Fixed .pvc orientation agglomerative clustering kernel
// ---------------------------------------------------------------------------

#[inline]
fn normalize_azimuth_deg(angle: f64) -> f64 {
    let val = (angle + 180.0).rem_euclid(360.0) - 180.0;
    if (val + 180.0).abs() < 1e-9 || (val - 180.0).abs() < 1e-9 {
        180.0
    } else if val.abs() < 1e-9 {
        0.0
    } else {
        val
    }
}

#[inline]
fn circular_azimuth_diff_deg(a1: f64, a2: f64) -> f64 {
    ((a1 - a2 + 180.0).rem_euclid(360.0) - 180.0).abs()
}

#[inline]
fn orientation_distance_deg(tilt1: f64, az1: f64, tilt2: f64, az2: f64) -> f64 {
    let dt = tilt1 - tilt2;
    let da = circular_azimuth_diff_deg(az1, az2);
    dt.hypot(da)
}

#[inline]
fn centroid_from_sums(
    w_sum: f64,
    tilt_wsum: f64,
    sin_wsum: f64,
    cos_wsum: f64,
    slope_wsum: f64,
    fallback_az: f64,
) -> (f64, f64, f64) {
    let inv_w = 1.0 / if w_sum != 0.0 { w_sum } else { 1.0 };
    let tilt = tilt_wsum * inv_w;
    let az = if sin_wsum.hypot(cos_wsum) > 1e-9 {
        normalize_azimuth_deg(sin_wsum.atan2(cos_wsum).to_degrees())
    } else {
        normalize_azimuth_deg(fallback_az)
    };
    let slope = (slope_wsum * inv_w).clamp(-45.0, 45.0);
    (tilt, az, slope)
}

#[derive(Clone, Copy)]
struct HeapPair {
    dist: f64,
    id_a: usize,
    id_b: usize,
}

impl PartialEq for HeapPair {
    fn eq(&self, other: &Self) -> bool {
        self.dist.to_bits() == other.dist.to_bits()
            && self.id_a == other.id_a
            && self.id_b == other.id_b
    }
}
impl Eq for HeapPair {}

impl PartialOrd for HeapPair {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for HeapPair {
    fn cmp(&self, other: &Self) -> Ordering {
        // Min-heap ordering: smallest (dist, id_a, id_b) popped first!
        other
            .dist
            .total_cmp(&self.dist)
            .then_with(|| other.id_a.cmp(&self.id_a))
            .then_with(|| other.id_b.cmp(&self.id_b))
    }
}

struct ClusterState {
    indices: Vec<usize>,
    w_sum: f64,
    tilt_wsum: f64,
    sin_wsum: f64,
    cos_wsum: f64,
    slope_wsum: f64,
    mods: i64,
    area: f64,
    fallback_az: f64,
    tilt: f64,
    az: f64,
    slope: f64,
    max_spread: f64,
    alive: bool,
}

/// Agglomerative orientation clustering matching `pvc_clustering.cluster_fixed_pvc_orientations`.
///
/// Returns `Vec<(indices, tilt, az, slope, mods, area, w_sum, max_spread)>`.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn cluster_pvc_orientations_rs(
    py: Python<'_>,
    tilts: Vec<f64>,
    azims: Vec<f64>,
    weights: Vec<f64>,
    slopes: Vec<f64>,
    mods_arr: Vec<i64>,
    areas_arr: Vec<f64>,
    tolerance_deg: f64,
) -> PyResult<Vec<(Vec<usize>, f64, f64, f64, i64, f64, f64, f64)>> {
    let n = tilts.len();
    if n == 0 {
        return Err(PyValueError::new_err(
            "Fixed .pvc clustering requires at least one table",
        ));
    }
    if azims.len() != n
        || weights.len() != n
        || slopes.len() != n
        || mods_arr.len() != n
        || areas_arr.len() != n
    {
        return Err(PyValueError::new_err(
            "All PVC clustering input arrays must have identical length",
        ));
    }
    if [&tilts, &azims, &weights, &slopes, &areas_arr]
        .iter()
        .any(|values| values.iter().any(|v| !v.is_finite()))
    {
        return Err(PyValueError::new_err("PVC clustering inputs must be finite"));
    }
    if !tolerance_deg.is_finite() || tolerance_deg < 0.0 {
        return Err(PyValueError::new_err("tolerance_deg must be a non-negative finite number"));
    }

    Ok(py.allow_threads(move || {
        let sin_az: Vec<f64> = weights
            .iter()
            .zip(azims.iter())
            .map(|(&w, &a)| w * a.to_radians().sin())
            .collect();
        let cos_az: Vec<f64> = weights
            .iter()
            .zip(azims.iter())
            .map(|(&w, &a)| w * a.to_radians().cos())
            .collect();

        // Order-independent canonical sorting of (round(t, 3), round(norm_az, 3)) bins
        // so XML table permutation never alters tie-breaking or cluster count.
        let mut bin_order: Vec<(i64, i64)> = Vec::new();
        let mut bins: HashMap<(i64, i64), Vec<usize>> = HashMap::new();
        for idx in 0..n {
            let kt = (tilts[idx] * 1000.0).round() as i64;
            let ka = (normalize_azimuth_deg(azims[idx]) * 1000.0).round() as i64;
            let key = (kt, ka);
            bins.entry(key)
                .or_insert_with(|| {
                    bin_order.push(key);
                    Vec::new()
                })
                .push(idx);
        }
        bin_order.sort_unstable();

        let mut clusters: Vec<ClusterState> = Vec::with_capacity(bin_order.len() * 2);
        let mut alive_ids: Vec<usize> = Vec::with_capacity(bin_order.len());

        for key in bin_order {
            let mut indices = bins.remove(&key).unwrap();
            indices.sort_by(|&a, &b| {
                tilts[a]
                    .total_cmp(&tilts[b])
                    .then_with(|| azims[a].total_cmp(&azims[b]))
                    .then_with(|| weights[a].total_cmp(&weights[b]))
                    .then_with(|| slopes[a].total_cmp(&slopes[b]))
                    .then_with(|| mods_arr[a].cmp(&mods_arr[b]))
                    .then_with(|| areas_arr[a].total_cmp(&areas_arr[b]))
            });
            let mut w_sum = 0.0;
            let mut tilt_wsum = 0.0;
            let mut sin_wsum = 0.0;
            let mut cos_wsum = 0.0;
            let mut slope_wsum = 0.0;
            let mut mods: i64 = 0;
            let mut area = 0.0;
            for &i in &indices {
                w_sum += weights[i];
                tilt_wsum += tilts[i] * weights[i];
                sin_wsum += sin_az[i];
                cos_wsum += cos_az[i];
                slope_wsum += slopes[i] * weights[i];
                mods += mods_arr[i];
                area += areas_arr[i];
            }
            let fallback_az = azims[indices[0]];
            let (ct, ca, cs) =
                centroid_from_sums(w_sum, tilt_wsum, sin_wsum, cos_wsum, slope_wsum, fallback_az);
            let mut max_spread = 0.0_f64;
            for &k in &indices {
                let d = orientation_distance_deg(tilts[k], azims[k], ct, ca);
                if d > max_spread {
                    max_spread = d;
                }
            }
            let id = clusters.len();
            clusters.push(ClusterState {
                indices,
                w_sum,
                tilt_wsum,
                sin_wsum,
                cos_wsum,
                slope_wsum,
                mods,
                area,
                fallback_az,
                tilt: ct,
                az: ca,
                slope: cs,
                max_spread,
                alive: true,
            });
            alive_ids.push(id);
        }

        let tol_lim = tolerance_deg + 1e-9;
        let mut heap: BinaryHeap<HeapPair> = BinaryHeap::new();
        let init_len = alive_ids.len();

        // Spatial 2D grid over (tilt, az) buckets; compute exact azimuth search radius `r_az`
        // so rounding `n_az_cells` up (making `az_cell_w < tol_lim`) never misses a valid merge.
        let cell = tol_lim.max(0.25);
        let n_az_cells = ((360.0 / cell).ceil() as isize).max(1);
        let az_cell_w = 360.0 / (n_az_cells as f64);
        let r_az = ((tol_lim / az_cell_w).ceil() as isize).max(1);
        let full_az_ring = 2 * r_az + 1 >= n_az_cells;
        let cell_of = |t: f64, a: f64| -> (isize, isize) {
            let ct = (t / cell).floor() as isize;
            let ca = (((a + 180.0).rem_euclid(360.0) / az_cell_w).floor() as isize)
                .rem_euclid(n_az_cells);
            (ct, ca)
        };

        let mut spatial: HashMap<(isize, isize), Vec<usize>> = HashMap::with_capacity(init_len);
        for &id in &alive_ids {
            let c = &clusters[id];
            spatial.entry(cell_of(c.tilt, c.az)).or_default().push(id);
        }

        for &id_a in &alive_ids {
            let ca = &clusters[id_a];
            let (bt, ba) = cell_of(ca.tilt, ca.az);
            for dt in -1..=1 {
                let az_start = if full_az_ring { 0 } else { -r_az };
                let az_end = if full_az_ring { n_az_cells - 1 } else { r_az };
                for da in az_start..=az_end {
                    let nb_az = if full_az_ring { da } else { (ba + da).rem_euclid(n_az_cells) };
                    let nb_key = (bt + dt, nb_az);
                    if let Some(bucket) = spatial.get(&nb_key) {
                        for &id_b in bucket {
                            if id_b <= id_a {
                                continue;
                            }
                            let cb = &clusters[id_b];
                            if (ca.tilt - cb.tilt).abs() > tol_lim {
                                continue;
                            }
                            let dist = orientation_distance_deg(ca.tilt, ca.az, cb.tilt, cb.az);
                            if dist <= tol_lim {
                                heap.push(HeapPair { dist, id_a, id_b });
                            }
                        }
                    }
                }
            }
        }

        let mut alive_count = init_len;
        while alive_count > 1 {
            let Some(pair) = heap.pop() else {
                break;
            };
            let id_a = pair.id_a;
            let id_b = pair.id_b;
            if !clusters[id_a].alive || !clusters[id_b].alive {
                continue;
            }
            let w_sum = clusters[id_a].w_sum + clusters[id_b].w_sum;
            let tilt_wsum = clusters[id_a].tilt_wsum + clusters[id_b].tilt_wsum;
            let sin_wsum = clusters[id_a].sin_wsum + clusters[id_b].sin_wsum;
            let cos_wsum = clusters[id_a].cos_wsum + clusters[id_b].cos_wsum;
            let slope_wsum = clusters[id_a].slope_wsum + clusters[id_b].slope_wsum;
            let fallback_az = clusters[id_a].fallback_az;
            let (mt, ma, ms) =
                centroid_from_sums(w_sum, tilt_wsum, sin_wsum, cos_wsum, slope_wsum, fallback_az);
            let shift_a = orientation_distance_deg(clusters[id_a].tilt, clusters[id_a].az, mt, ma);
            let shift_b = orientation_distance_deg(clusters[id_b].tilt, clusters[id_b].az, mt, ma);
            let ub = (clusters[id_a].max_spread + shift_a).max(clusters[id_b].max_spread + shift_b);

            let new_spread = if ub <= tol_lim {
                ub
            } else {
                let mut exact = 0.0_f64;
                for &k in clusters[id_a]
                    .indices
                    .iter()
                    .chain(clusters[id_b].indices.iter())
                {
                    let d = orientation_distance_deg(tilts[k], azims[k], mt, ma);
                    if d > exact {
                        exact = d;
                    }
                }
                if exact > tol_lim {
                    continue;
                }
                exact
            };

            clusters[id_a].alive = false;
            clusters[id_b].alive = false;
            alive_count -= 1;

            let mut merged_idx = std::mem::take(&mut clusters[id_a].indices);
            merged_idx.extend_from_slice(&clusters[id_b].indices);
            let merged_mods = clusters[id_a].mods + clusters[id_b].mods;
            let merged_area = clusters[id_a].area + clusters[id_b].area;

            let new_id = clusters.len();
            let (bt, ba) = cell_of(mt, ma);
            for dt in -1..=1 {
                let az_start = if full_az_ring { 0 } else { -r_az };
                let az_end = if full_az_ring { n_az_cells - 1 } else { r_az };
                for da in az_start..=az_end {
                    let nb_az = if full_az_ring { da } else { (ba + da).rem_euclid(n_az_cells) };
                    let nb_key = (bt + dt, nb_az);
                    if let Some(bucket) = spatial.get_mut(&nb_key) {
                        // Compact dead IDs lazily to keep neighbor scans tiny.
                        bucket.retain(|&oid| clusters[oid].alive);
                        for &oid in bucket.iter() {
                            let other = &clusters[oid];
                            if (other.tilt - mt).abs() <= tol_lim {
                                let d_new = orientation_distance_deg(other.tilt, other.az, mt, ma);
                                if d_new <= tol_lim {
                                    heap.push(HeapPair {
                                        dist: d_new,
                                        id_a: oid.min(new_id),
                                        id_b: oid.max(new_id),
                                    });
                                }
                            }
                        }
                    }
                }
            }

            clusters.push(ClusterState {
                indices: merged_idx,
                w_sum,
                tilt_wsum,
                sin_wsum,
                cos_wsum,
                slope_wsum,
                mods: merged_mods,
                area: merged_area,
                fallback_az,
                tilt: mt,
                az: ma,
                slope: ms,
                max_spread: new_spread,
                alive: true,
            });
            spatial.entry((bt, ba)).or_default().push(new_id);
        }

        clusters
            .into_iter()
            .filter(|c| c.alive)
            .map(|c| {
                (
                    c.indices,
                    c.tilt,
                    c.az,
                    c.slope,
                    c.mods,
                    c.area,
                    c.w_sum,
                    c.max_spread,
                )
            })
            .collect()
    }))
}
