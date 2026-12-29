use std::f64::consts::PI;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const DEG2RAD: f64 = PI / 180.0;

#[derive(Clone, Copy)]
struct Vec3([f64; 3]);

impl Vec3 {
    #[inline]
    fn new(x: f64, y: f64, z: f64) -> Self {
        Self([x, y, z])
    }
    #[inline]
    fn add(self, o: Self) -> Self {
        Self([self.0[0] + o.0[0], self.0[1] + o.0[1], self.0[2] + o.0[2]])
    }
    #[inline]
    fn sub(self, o: Self) -> Self {
        Self([self.0[0] - o.0[0], self.0[1] - o.0[1], self.0[2] - o.0[2]])
    }
    #[inline]
    fn scale(self, s: f64) -> Self {
        Self([self.0[0] * s, self.0[1] * s, self.0[2] * s])
    }
    #[inline]
    fn dot(self, o: Self) -> f64 {
        self.0[0] * o.0[0] + self.0[1] * o.0[1] + self.0[2] * o.0[2]
    }
    #[inline]
    fn cross(self, o: Self) -> Self {
        Self([
            self.0[1] * o.0[2] - self.0[2] * o.0[1],
            self.0[2] * o.0[0] - self.0[0] * o.0[2],
            self.0[0] * o.0[1] - self.0[1] * o.0[0],
        ])
    }
    #[inline]
    fn min(self, o: Self) -> Self {
        Self([
            self.0[0].min(o.0[0]),
            self.0[1].min(o.0[1]),
            self.0[2].min(o.0[2]),
        ])
    }
    #[inline]
    fn max(self, o: Self) -> Self {
        Self([
            self.0[0].max(o.0[0]),
            self.0[1].max(o.0[1]),
            self.0[2].max(o.0[2]),
        ])
    }
}

#[derive(Clone, Copy)]
struct Aabb {
    min: Vec3,
    max: Vec3,
}

impl Aabb {
    #[inline]
    fn empty() -> Self {
        Self {
            min: Vec3::new(f64::INFINITY, f64::INFINITY, f64::INFINITY),
            max: Vec3::new(f64::NEG_INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY),
        }
    }
    #[inline]
    fn expand_point(&mut self, p: Vec3) {
        self.min = self.min.min(p);
        self.max = self.max.max(p);
    }
    #[inline]
    fn expand_aabb(&mut self, b: &Aabb) {
        self.min = self.min.min(b.min);
        self.max = self.max.max(b.max);
    }
    #[inline]
    fn area(&self) -> f64 {
        let d = self.max.sub(self.min);
        if d.0[0] < 0.0 || d.0[1] < 0.0 || d.0[2] < 0.0 {
            return 0.0;
        }
        2.0 * (d.0[0] * d.0[1] + d.0[1] * d.0[2] + d.0[2] * d.0[0])
    }
    #[inline]
    fn intersect_ray(&self, origin: Vec3, dir: Vec3) -> bool {
        let mut tmin = 1e-4_f64;
        let mut tmax = 1e9_f64;
        for axis in 0..3 {
            let d = dir.0[axis];
            if d.abs() <= 1e-12 {
                if origin.0[axis] < self.min.0[axis] - 1e-9 || origin.0[axis] > self.max.0[axis] + 1e-9 {
                    return false;
                }
                continue;
            }
            let inv = 1.0 / d;
            let t1 = (self.min.0[axis] - origin.0[axis]) * inv;
            let t2 = (self.max.0[axis] - origin.0[axis]) * inv;
            let lo = t1.min(t2);
            let hi = t1.max(t2);
            tmin = tmin.max(lo);
            tmax = tmax.min(hi);
            if tmax < tmin {
                return false;
            }
        }
        true
    }
}

#[derive(Clone, Copy)]
struct Tri {
    v0: Vec3,
    e1: Vec3,
    e2: Vec3,
    centroid: Vec3,
    bounds: Aabb,
    obj_id: i32,
}

impl Tri {
    #[inline]
    fn new(v0: Vec3, v1: Vec3, v2: Vec3, obj_id: i32) -> Self {
        let mut bounds = Aabb::empty();
        bounds.expand_point(v0);
        bounds.expand_point(v1);
        bounds.expand_point(v2);
        let centroid = Vec3::new(
            (v0.0[0] + v1.0[0] + v2.0[0]) / 3.0,
            (v0.0[1] + v1.0[1] + v2.0[1]) / 3.0,
            (v0.0[2] + v1.0[2] + v2.0[2]) / 3.0,
        );
        Self {
            v0,
            e1: v1.sub(v0),
            e2: v2.sub(v0),
            centroid,
            bounds,
            obj_id,
        }
    }

    #[inline]
    fn hit(&self, origin: Vec3, dir: Vec3, exclude_obj_id: i32) -> bool {
        if exclude_obj_id >= 0 && self.obj_id == exclude_obj_id {
            return false;
        }
        let pvec = dir.cross(self.e2);
        let det = self.e1.dot(pvec);
        if det.abs() < 1e-12 {
            return false;
        }
        let inv_det = 1.0 / det;
        let tvec = origin.sub(self.v0);
        let u = tvec.dot(pvec) * inv_det;
        if !(-1e-7..=1.0 + 1e-7).contains(&u) {
            return false;
        }
        let qvec = tvec.cross(self.e1);
        let v = dir.dot(qvec) * inv_det;
        if v < -1e-7 || u + v > 1.0 + 1e-7 {
            return false;
        }
        let t = self.e2.dot(qvec) * inv_det;
        t > 1e-4
    }
}

struct BvhNode {
    bounds: Aabb,
    left_first: u32,
    tri_count: u32,
}

struct BvhTree {
    tris: Vec<Tri>,
    nodes: Vec<BvhNode>,
}

impl BvhTree {
    fn build(mut tris: Vec<Tri>) -> Self {
        let n = tris.len();
        if n == 0 {
            return Self {
                tris,
                nodes: Vec::new(),
            };
        }
        let mut nodes = Vec::with_capacity(2 * n);
        let mut root_bounds = Aabb::empty();
        for t in &tris {
            root_bounds.expand_aabb(&t.bounds);
        }
        nodes.push(BvhNode {
            bounds: root_bounds,
            left_first: 0,
            tri_count: n as u32,
        });
        Self::subdivide(&mut tris, &mut nodes, 0, 0);
        Self { tris, nodes }
    }

    fn subdivide(tris: &mut [Tri], nodes: &mut Vec<BvhNode>, node_idx: usize, depth: usize) {
        let first = nodes[node_idx].left_first as usize;
        let count = nodes[node_idx].tri_count as usize;
        if count <= 4 || depth >= 28 {
            return;
        }
        let mut cent_bounds = Aabb::empty();
        for t in &tris[first..first + count] {
            cent_bounds.expand_point(t.centroid);
        }
        let ext = cent_bounds.max.sub(cent_bounds.min);

        // 8-bin Surface Area Heuristic (SAH) across all 3 axes
        let parent_cost = (count as f64) * nodes[node_idx].bounds.area();
        let mut best_cost = parent_cost;
        let mut best_axis = 0_usize;
        let mut best_split = 0.0_f64;
        let mut found_split = false;

        const BINS: usize = 8;
        for axis in 0..3 {
            let span = ext.0[axis];
            if span <= 1e-9 {
                continue;
            }
            let mut bin_bounds = [Aabb::empty(); BINS];
            let mut bin_counts = [0_usize; BINS];
            let scale = (BINS as f64) / span;
            let cmin = cent_bounds.min.0[axis];
            for t in &tris[first..first + count] {
                let b = (((t.centroid.0[axis] - cmin) * scale) as usize).min(BINS - 1);
                bin_counts[b] += 1;
                bin_bounds[b].expand_aabb(&t.bounds);
            }
            let mut left_area = [0.0_f64; BINS - 1];
            let mut left_cnt = [0_usize; BINS - 1];
            let mut cur_b = Aabb::empty();
            let mut cur_c = 0_usize;
            for i in 0..(BINS - 1) {
                cur_c += bin_counts[i];
                cur_b.expand_aabb(&bin_bounds[i]);
                left_cnt[i] = cur_c;
                left_area[i] = cur_b.area();
            }
            let mut right_b = Aabb::empty();
            let mut right_c = 0_usize;
            for i in (0..(BINS - 1)).rev() {
                right_c += bin_counts[i + 1];
                right_b.expand_aabb(&bin_bounds[i + 1]);
                if left_cnt[i] > 0 && right_c > 0 {
                    let cost = (left_cnt[i] as f64) * left_area[i] + (right_c as f64) * right_b.area();
                    if cost < best_cost {
                        best_cost = cost;
                        best_axis = axis;
                        best_split = cmin + span * ((i + 1) as f64) / (BINS as f64);
                        found_split = true;
                    }
                }
            }
        }

        if !found_split {
            return;
        }

        // Partition tris[first..first+count] in-place around best_split
        let mut i = first;
        let mut j = first + count;
        while i < j {
            if tris[i].centroid.0[best_axis] < best_split {
                i += 1;
            } else {
                j -= 1;
                tris.swap(i, j);
            }
        }
        let left_count = i - first;
        if left_count == 0 || left_count == count {
            return;
        }

        let mut lb = Aabb::empty();
        for t in &tris[first..first + left_count] {
            lb.expand_aabb(&t.bounds);
        }
        let mut rb = Aabb::empty();
        for t in &tris[first + left_count..first + count] {
            rb.expand_aabb(&t.bounds);
        }

        let left_idx = nodes.len();
        nodes.push(BvhNode {
            bounds: lb,
            left_first: first as u32,
            tri_count: left_count as u32,
        });
        nodes.push(BvhNode {
            bounds: rb,
            left_first: (first + left_count) as u32,
            tri_count: (count - left_count) as u32,
        });
        nodes[node_idx].left_first = left_idx as u32;
        nodes[node_idx].tri_count = 0;

        Self::subdivide(tris, nodes, left_idx, depth + 1);
        Self::subdivide(tris, nodes, left_idx + 1, depth + 1);
    }

    #[inline]
    fn any_hit(&self, origin: Vec3, dir: Vec3, exclude_obj_id: i32) -> bool {
        if self.nodes.is_empty() {
            return false;
        }
        let mut stack = [0_usize; 64];
        let mut sp = 1_usize;
        stack[0] = 0;

        while sp > 0 {
            sp -= 1;
            let n = &self.nodes[stack[sp]];
            if !n.bounds.intersect_ray(origin, dir) {
                continue;
            }
            if n.tri_count > 0 {
                let first = n.left_first as usize;
                let end = first + n.tri_count as usize;
                for t in &self.tris[first..end] {
                    if t.hit(origin, dir, exclude_obj_id) {
                        return true;
                    }
                }
            } else {
                let left = n.left_first as usize;
                if sp + 2 <= 64 {
                    stack[sp] = left;
                    stack[sp + 1] = left + 1;
                    sp += 2;
                }
            }
        }
        false
    }
}

/// Analytical solar vector `(sx_east, sy_north, sz_up, sin_alt)` for hour `h` in `0..8760`
/// (solar time convention, compatible with PVsyst/NREL synthetic & TMY hourly arrays).
#[inline]
fn solar_vector_hour(lat_rad: f64, hour_idx: usize) -> (Vec3, f64, f64) {
    let day = ((hour_idx / 24) % 365) as f64 + 1.0;
    let hod = (hour_idx % 24) as f64 + 0.5;
    let b = 2.0 * PI * (day - 81.0) / 365.0;
    let decl = 23.45 * DEG2RAD * (2.0 * PI * (284.0 + day) / 365.0).sin();
    let eot_min = 9.87 * (2.0 * b).sin() - 7.53 * b.cos() - 1.5 * b.sin();
    let ha = ((hod - 12.0) * 15.0 + eot_min * 0.25) * DEG2RAD;

    let sin_alt = lat_rad.sin() * decl.sin() + lat_rad.cos() * decl.cos() * ha.cos();
    let sin_alt_clamped = sin_alt.clamp(-1.0, 1.0);
    let cos_alt = (1.0 - sin_alt_clamped * sin_alt_clamped).max(0.0).sqrt();
    // ENU vector: +X = East, +Y = North, +Z = Up
    let sx = -decl.cos() * ha.sin();
    let sy = (lat_rad.cos() * decl.sin() - lat_rad.sin() * decl.cos() * ha.cos())
        .clamp(-1.0, 1.0);
    let len_xy = (sx * sx + sy * sy).sqrt();
    let (nx, ny) = if len_xy > 1e-12 {
        (sx * cos_alt / len_xy, sy * cos_alt / len_xy)
    } else {
        (0.0, 0.0)
    };
    let g_ext = 1367.0 * (1.0 + 0.033 * (2.0 * PI * day / 365.0).cos());
    (Vec3::new(nx, ny, sin_alt_clamped), sin_alt_clamped, g_ext)
}

#[inline]
fn validate_finite(v: f64, name: &str) -> PyResult<f64> {
    if !v.is_finite() {
        return Err(PyValueError::new_err(format!("{name} must be finite")));
    }
    Ok(v)
}

/// General-purpose 3D SAH-BVH ray-cast shading evaluator (`rayon`-parallel over sun directions).
///
/// - `scene_tris`: `Vec<([f64; 3], [f64; 3], [f64; 3], i32)>` (v0, v1, v2, obj_id)
/// - `sample_points`: `Vec<([f64; 3], i32)>` (origin_xyz, own_obj_id)
/// - `sun_dirs`: `Vec<[f64; 3]>` (unit vectors toward sun; `z <= 0` returns shading `1.0`)
///
/// Returns hourly beam shading fraction `f_shd[h] in [0.0, 1.0]` for each sun direction.
#[pyfunction]
#[allow(clippy::type_complexity)]
pub fn raycast_bvh_shading_rs(
    py: Python<'_>,
    scene_tris: Vec<([f64; 3], [f64; 3], [f64; 3], i32)>,
    sample_points: Vec<([f64; 3], i32)>,
    sun_dirs: Vec<[f64; 3]>,
) -> PyResult<Vec<f64>> {
    if sample_points.is_empty() {
        return Err(PyValueError::new_err("sample_points must be non-empty"));
    }
    for (v0, v1, v2, _) in &scene_tris {
        for v in [v0, v1, v2] {
            if !v[0].is_finite() || !v[1].is_finite() || !v[2].is_finite() {
                return Err(PyValueError::new_err("scene_tris contains non-finite coordinate"));
            }
        }
    }
    for (pt, _) in &sample_points {
        if !pt[0].is_finite() || !pt[1].is_finite() || !pt[2].is_finite() {
            return Err(PyValueError::new_err("sample_points contains non-finite coordinate"));
        }
    }
    for d in &sun_dirs {
        if !d[0].is_finite() || !d[1].is_finite() || !d[2].is_finite() {
            return Err(PyValueError::new_err("sun_dirs contains non-finite component"));
        }
    }

    Ok(py.allow_threads(|| {
        let tris: Vec<Tri> = scene_tris
            .into_iter()
            .map(|(v0, v1, v2, id)| Tri::new(Vec3(v0), Vec3(v1), Vec3(v2), id))
            .collect();
        let bvh = BvhTree::build(tris);
        let n_pts = sample_points.len() as f64;

        sun_dirs
            .par_iter()
            .map(|&d| {
                if d[2] <= 1e-4 {
                    return 1.0;
                }
                let len = (d[0] * d[0] + d[1] * d[1] + d[2] * d[2]).sqrt();
                if len <= 1e-12 {
                    return 1.0;
                }
                let dir = Vec3::new(d[0] / len, d[1] / len, d[2] / len);
                let mut shaded = 0_usize;
                for &(pt, own_id) in &sample_points {
                    if bvh.any_hit(Vec3(pt), dir, own_id) {
                        shaded += 1;
                    }
                }
                (shaded as f64) / n_pts
            })
            .collect()
    }))
}

/// Rayon-parallel per-table 8760h SAH-BVH shading over real 3D tables, obstacles, and DEM TIN meshes.
///
/// `pvsyst_frame = true` interprets coordinates in PVsyst native frame (`+X West, +Y South, +Z Up`);
/// `pvsyst_frame = false` uses ENU (`+X East, +Y North, +Z Up`).
/// Returns `(annual_loss_pct_per_table, profiles_24d_per_table, overall_beam_loss_pct)`.
#[pyfunction]
#[pyo3(signature = (latitude_deg, ghi, dhi, table_quads, obstacle_tris, samples_per_table = 5, pvsyst_frame = true))]
#[allow(clippy::type_complexity)]
pub fn raycast_scene_annual_shading_rs(
    py: Python<'_>,
    latitude_deg: f64,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    table_quads: Vec<([f64; 3], [f64; 3], [f64; 3], [f64; 3], i32)>,
    obstacle_tris: Vec<([f64; 3], [f64; 3], [f64; 3])>,
    samples_per_table: usize,
    pvsyst_frame: bool,
) -> PyResult<(Vec<f64>, Vec<Vec<f64>>, f64)> {
    validate_finite(latitude_deg, "latitude_deg")?;
    if !(-89.0..=89.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be in [-89, 89]"));
    }
    let n_hours = ghi.len();
    if n_hours == 0 || dhi.len() != n_hours {
        return Err(PyValueError::new_err("ghi and dhi must have matching non-zero length"));
    }
    if ghi.iter().chain(&dhi).any(|sample| !sample.is_finite()) {
        return Err(PyValueError::new_err("ghi and dhi must contain finite samples"));
    }
    for (i, (c0, c1, c2, c3, _)) in table_quads.iter().enumerate() {
        for v in [c0, c1, c2, c3] {
            if !v[0].is_finite() || !v[1].is_finite() || !v[2].is_finite() {
                return Err(PyValueError::new_err(format!("table_quads[{i}] contains non-finite coordinate")));
            }
        }
    }
    for (i, (v0, v1, v2)) in obstacle_tris.iter().enumerate() {
        for v in [v0, v1, v2] {
            if !v[0].is_finite() || !v[1].is_finite() || !v[2].is_finite() {
                return Err(PyValueError::new_err(format!("obstacle_tris[{i}] contains non-finite coordinate")));
            }
        }
    }
    if table_quads.is_empty() {
        return Ok((Vec::new(), Vec::new(), 0.0));
    }

    let uv_grid: Vec<(f64, f64)> = match samples_per_table {
        0 | 1 => vec![(0.5, 0.5)],
        2..=6 => vec![(0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8)],
        _ => {
            let mut g = Vec::with_capacity(9);
            for &v in &[0.15, 0.5, 0.85] {
                for &u in &[0.15, 0.5, 0.85] {
                    g.push((u, v));
                }
            }
            g
        }
    };

    Ok(py.allow_threads(|| {
        let mut all_tris: Vec<Tri> = Vec::with_capacity(table_quads.len() * 2 + obstacle_tris.len());
        for &(c0, c1, c2, c3, oid) in &table_quads {
            let p0 = Vec3(c0);
            let p1 = Vec3(c1);
            let p2 = Vec3(c2);
            let p3 = Vec3(c3);
            all_tris.push(Tri::new(p0, p1, p2, oid));
            all_tris.push(Tri::new(p0, p2, p3, oid));
        }
        for (v0, v1, v2) in obstacle_tris {
            all_tris.push(Tri::new(Vec3(v0), Vec3(v1), Vec3(v2), i32::MIN));
        }
        let bvh = BvhTree::build(all_tris);

        let lat_rad = latitude_deg * DEG2RAD;
        let mut daylight: Vec<(usize, Vec3, f64)> = Vec::with_capacity(n_hours / 2 + 1);
        for h in 0..n_hours {
            let g_hor = ghi[h].max(0.0);
            if g_hor <= 1.0 {
                continue;
            }
            let (sun_enu, sin_alt, _) = solar_vector_hour(lat_rad, h);
            if sin_alt <= 0.0175 {
                continue;
            }
            let d_hor = dhi[h].clamp(0.0, g_hor);
            let dni = ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0);
            if dni <= 1.0 {
                continue;
            }
            let sun_scene = if pvsyst_frame {
                // PVsyst native frame: +X = West (-ENU_X), +Y = South (-ENU_Y), +Z = Up
                Vec3::new(-sun_enu.0[0], -sun_enu.0[1], sun_enu.0[2])
            } else {
                sun_enu
            };
            let day = (h / 24) % 365;
            let season = (day * 4 / 365).min(3);
            let slot = ((h % 24) / 4).min(5);
            daylight.push((season * 6 + slot, sun_scene, dni));
        }

        let n_samp = uv_grid.len() as f64;
        let per_table: Vec<(f64, Vec<f64>, f64, f64)> = table_quads
            .par_iter()
            .map(|&(c0, c1, c2, c3, oid)| {
                let p0 = Vec3(c0);
                let p1 = Vec3(c1);
                let p2 = Vec3(c2);
                let p3 = Vec3(c3);
                let mut n_raw = p1.sub(p0).cross(p3.sub(p0));
                if n_raw.dot(n_raw) <= 1e-12 {
                    n_raw = p2.sub(p0).cross(p3.sub(p0));
                }
                let n_len = n_raw.dot(n_raw).sqrt();
                let mut n_vec = if n_len > 1e-12 {
                    n_raw.scale(1.0 / n_len)
                } else {
                    Vec3::new(0.0, 0.0, 1.0)
                };
                if n_vec.0[2] < 0.0 {
                    n_vec = n_vec.scale(-1.0);
                }

                let pts_static: Vec<Vec3> = uv_grid
                    .iter()
                    .map(|&(u, v)| {
                        let bot = p0.scale(1.0 - u).add(p1.scale(u));
                        let top = p3.scale(1.0 - u).add(p2.scale(u));
                        bot.scale(1.0 - v).add(top.scale(v)).add(n_vec.scale(2e-3))
                    })
                    .collect();

                let mut beam_raw = 0.0_f64;
                let mut beam_shd = 0.0_f64;
                let mut bin_raw = [0.0_f64; 24];
                let mut bin_shd = [0.0_f64; 24];
                for &(bin, sun_dir, dni) in &daylight {
                    let cos_aoi = sun_dir.dot(n_vec);
                    if cos_aoi <= 1e-4 {
                        continue;
                    }
                    let gb = dni * cos_aoi;
                    let mut f_bvh = 0.0_f64;
                    if !bvh.nodes.is_empty() {
                        let mut hits = 0_usize;
                        for &pt in &pts_static {
                            if bvh.any_hit(pt, sun_dir, oid) {
                                hits += 1;
                            }
                        }
                        f_bvh = (hits as f64) / n_samp;
                    }
                    let shd = gb * f_bvh;
                    beam_raw += gb;
                    beam_shd += shd;
                    bin_raw[bin] += gb;
                    bin_shd[bin] += shd;
                }
                let loss_pct = if beam_raw > 1.0 { (beam_shd / beam_raw) * 100.0 } else { 0.0 };
                let mut prof = Vec::with_capacity(24);
                for b in 0..24 {
                    prof.push(if bin_raw[b] > 1.0 { bin_shd[b] / bin_raw[b] } else { 0.0 });
                }
                (loss_pct, prof, beam_raw, beam_shd)
            })
            .collect();

        let mut losses = Vec::with_capacity(per_table.len());
        let mut profiles = Vec::with_capacity(per_table.len());
        let mut tot_raw = 0.0_f64;
        let mut tot_shd = 0.0_f64;
        for (l_pct, prof, br, bs) in per_table {
            losses.push(l_pct);
            profiles.push(prof);
            tot_raw += br;
            tot_shd += bs;
        }
        let overall = if tot_raw > 1.0 { (tot_shd / tot_raw) * 100.0 } else { 0.0 };
        (losses, profiles, overall)
    }))
}
