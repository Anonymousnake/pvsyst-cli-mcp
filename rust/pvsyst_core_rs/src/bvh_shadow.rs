//! Pure-Rust 3D SAH-BVH ray-cast shading & 8760h physical PV yield fast pre-screening surrogate.
//!
//! Zero external crates beyond existing `pyo3` + `rayon`.
//! Engineering authority rule: used strictly for fast coarse candidate pre-screening;
//! Top-K candidates always flow back to native `PVsystCLI.exe` for authoritative verification.

use std::f64::consts::PI;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const DEG2RAD: f64 = PI / 180.0;
const RAD2DEG: f64 = 180.0 / PI;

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

#[derive(Clone, Copy)]
struct CandidateSpec {
    tilt_deg: f64,
    pitch_m: f64,
    azimuth_deg: f64,
    collector_width_m: f64,
    dc_ac_ratio: f64,
    albedo: f64,
    soiling_frac: f64,
    is_tracker: bool,
    backtracking: bool,
    phi_max_deg: f64,
    dc_kw: f64,
    grid_limit_kw: f64,
}

/// Build a representative 5-row x 3-col local array patch around the center table (obj_id = center)
/// plus any user obstacle triangles, and run full 8760h SAH-BVH ray-cast + Hay + Faiman physics.
fn eval_candidate_bvh_8760(
    cand: CandidateSpec,
    sun_vecs: &[(Vec3, f64, f64)],
    ghi: &[f64],
    dhi: &[f64],
    tamb: &[f64],
    obstacle_tris: &[Tri],
) -> (f64, f64, f64, f64, f64, f64) {
    let n_hours = sun_vecs.len().min(ghi.len()).min(dhi.len()).min(tamb.len());
    if n_hours == 0 {
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0);
    }
    let pitch = cand.pitch_m.max(cand.collector_width_m * 1.02);
    let width = cand.collector_width_m.max(0.5);
    let table_len = (width * 4.0).clamp(6.0, 24.0);
    let gcr = (width / pitch).clamp(0.05, 0.98);
    let az_rad = cand.azimuth_deg * DEG2RAD;
    // PVsyst azimuth convention: 0 deg = facing South (-Y), +90 deg = West (-X), -90 deg = East (+X)
    // Facing direction in ENU: (-sin(az), -cos(az), 0)
    // Row axis (along table length, perpendicular to facing): (cos(az), -sin(az), 0)
    let face_x = -az_rad.sin();
    let face_y = -az_rad.cos();
    let row_x = az_rad.cos();
    let row_y = -az_rad.sin();

    // Diffuse sky view factor loss for shed/tracker geometry (analytical infinite-shed view factor)
    let beta_nom = if cand.is_tracker { 20.0 * DEG2RAD } else { cand.tilt_deg.clamp(0.0, 89.0) * DEG2RAD };
    let f_shd_diff = (0.5 * (1.0 - (1.0 - (gcr * beta_nom.sin()).min(0.95).powi(2)).sqrt()) * gcr).clamp(0.0, 0.35);

    // Build static SAH-BVH for fixed-tilt candidate ONCE (5 rows x 3 cols = 15 tables = 30 tris + obstacles)
    // For single-axis trackers, row-to-row shading uses exact analytical/ray geometry with tracking angle phi(t)
    // PLUS BVH raycast against static 3D obstacles!
    let mut static_bvh_tris: Vec<Tri> = Vec::with_capacity(obstacle_tris.len() + 36);
    static_bvh_tris.extend_from_slice(obstacle_tris);

    let mut sample_pts: Vec<(Vec3, i32)> = Vec::with_capacity(9);
    let center_id = 7_i32; // center of 5x3 grid

    if !cand.is_tracker {
        let tilt_rad = cand.tilt_deg.clamp(0.0, 89.0) * DEG2RAD;
        let cos_t = tilt_rad.cos();
        let sin_t = tilt_rad.sin();
        let n_vec = Vec3::new(face_x * sin_t, face_y * sin_t, cos_t);
        let z_hub = 1.0 + 0.5 * width * sin_t;

        let mut tid = 0_i32;
        for row_i in -2_i32..=2 {
            for col_j in -1_i32..=1 {
                let cx = (row_i as f64) * pitch * face_x + (col_j as f64) * (table_len + 0.5) * row_x;
                let cy = (row_i as f64) * pitch * face_y + (col_j as f64) * (table_len + 0.5) * row_y;
                let half_l = 0.5 * table_len;
                let half_w = 0.5 * width;
                // Upslope vector (from bottom edge to top edge of tilted table): (-face_x*cos_t, -face_y*cos_t, sin_t)
                let ux = -face_x * cos_t;
                let uy = -face_y * cos_t;
                let uz = sin_t;

                let corner = |sl: f64, sw: f64| -> Vec3 {
                    Vec3::new(
                        cx + sl * half_l * row_x + sw * half_w * ux,
                        cy + sl * half_l * row_y + sw * half_w * uy,
                        z_hub + sw * half_w * uz,
                    )
                };
                let c0 = corner(-1.0, -1.0);
                let c1 = corner(1.0, -1.0);
                let c2 = corner(1.0, 1.0);
                let c3 = corner(-1.0, 1.0);
                static_bvh_tris.push(Tri::new(c0, c1, c2, tid));
                static_bvh_tris.push(Tri::new(c0, c2, c3, tid));

                if tid == center_id {
                    for &sw in &[-0.75, 0.0, 0.75] {
                        for &sl in &[-0.6, 0.0, 0.6] {
                            let p = corner(sl, sw).add(n_vec.scale(2e-3));
                            sample_pts.push((p, center_id));
                        }
                    }
                }
                tid += 1;
            }
        }
    } else {
        // Tracker center sample points (3x3 along hub plane, lifted slightly) for obstacle BVH casting
        let z_hub = 1.6;
        for &sl in &[-0.6, 0.0, 0.6] {
            for &sw in &[-0.7, 0.0, 0.7] {
                let p = Vec3::new(
                    sw * 0.5 * width,
                    sl * 0.5 * table_len,
                    z_hub + 0.05,
                );
                sample_pts.push((p, -1));
            }
        }
    }

    let bvh = BvhTree::build(static_bvh_tris);
    let n_samples = sample_pts.len().max(1) as f64;
    let mut p_ac_cap = cand.dc_kw / cand.dc_ac_ratio.max(0.5);
    if cand.grid_limit_kw > 0.0 {
        p_ac_cap = p_ac_cap.min(cand.grid_limit_kw);
    }
    let eta_inv_nom = 0.982_f64;
    let eta_sys_other = 0.965_f64; // wiring + mismatch + LID + availability proxy
    let mu_pmp = -0.0032_f64; // -0.32%/degC
    let b0_iam = 0.05_f64;
    let phi_max_rad = cand.phi_max_deg.clamp(5.0, 85.0) * DEG2RAD;
    let tilt_fixed_rad = cand.tilt_deg.clamp(0.0, 89.0) * DEG2RAD;

    let mut e_grid_kwh = 0.0_f64;
    let mut e_array_kwh = 0.0_f64;
    let mut glob_inc_wh_m2 = 0.0_f64;
    let mut glob_eff_wh_m2 = 0.0_f64;
    let mut beam_unshaded_wh = 0.0_f64;
    let mut beam_shaded_loss_wh = 0.0_f64;

    for h in 0..n_hours {
        let g_hor = ghi[h].max(0.0);
        if g_hor <= 1.0 {
            continue;
        }
        let (sun_dir, sin_alt, g_ext) = sun_vecs[h];
        if sin_alt <= 0.0175 {
            // Sun below ~1 deg elevation
            continue;
        }
        let d_hor = dhi[h].clamp(0.0, g_hor);
        let dni = ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0);

        let (panel_n, cos_beta, f_shd_row) = if !cand.is_tracker {
            let ct = tilt_fixed_rad.cos();
            let st = tilt_fixed_rad.sin();
            (Vec3::new(face_x * st, face_y * st, ct), ct, 0.0)
        } else {
            // Single-axis N-S horizontal tracker (rotates about Y/North axis)
            let phi_true = sun_dir.0[0].atan2(sun_dir.0[2]);
            let mut phi = phi_true.clamp(-phi_max_rad, phi_max_rad);
            let mut row_shd = 0.0_f64;
            let cos_pt = phi_true.cos().abs();
            if cos_pt < gcr {
                if cand.backtracking {
                    let arg = (cos_pt / gcr).clamp(-1.0, 1.0);
                    let bt_delta = arg.acos();
                    phi = (phi_true - phi_true.signum() * bt_delta).clamp(-phi_max_rad, phi_max_rad);
                    row_shd = 0.0;
                } else {
                    // Symmetric east/west geometric non-backtracking inter-row shadow fraction
                    let tan_prof_abs = (sun_dir.0[0].abs() / sun_dir.0[2].max(1e-4)).min(50.0);
                    let proj_w = phi.cos().abs() + phi.sin().abs() * tan_prof_abs;
                    row_shd = ((gcr * proj_w - 1.0) / (gcr * proj_w).max(1e-6)).clamp(0.0, 1.0);
                }
            }
            let pn = Vec3::new(phi.sin(), 0.0, phi.cos());
            (pn, phi.cos().max(0.0), row_shd)
        };

        let cos_aoi = sun_dir.dot(panel_n).clamp(0.0, 1.0);
        let mut f_shd_bvh = 0.0_f64;
        if cos_aoi > 1e-4 && dni > 1.0 && !bvh.nodes.is_empty() {
            let mut hit_cnt = 0_usize;
            for &(pt, own_id) in &sample_pts {
                if bvh.any_hit(pt, sun_dir, own_id) {
                    hit_cnt += 1;
                }
            }
            f_shd_bvh = (hit_cnt as f64) / n_samples;
        }
        let f_shd_beam = (1.0 - (1.0 - f_shd_bvh) * (1.0 - f_shd_row)).clamp(0.0, 1.0);

        // Hay anisotropic transposition model
        let ai = (dni / g_ext.max(1000.0)).clamp(0.0, 1.0);
        let rb = (cos_aoi / sin_alt.max(0.087)).min(5.0);
        let g_beam_raw = dni * cos_aoi;
        let g_beam_eff = g_beam_raw * (1.0 - f_shd_beam);
        let g_diff_sky = d_hor * (ai * rb * (1.0 - f_shd_beam) + (1.0 - ai) * 0.5 * (1.0 + cos_beta) * (1.0 - f_shd_diff));
        let g_ground = cand.albedo * g_hor * 0.5 * (1.0 - cos_beta) * (1.0 - f_shd_diff);
        let g_poa_unshaded = g_beam_raw + d_hor * (ai * rb + (1.0 - ai) * 0.5 * (1.0 + cos_beta)) + cand.albedo * g_hor * 0.5 * (1.0 - cos_beta);
        glob_inc_wh_m2 += g_poa_unshaded;
        beam_unshaded_wh += g_beam_raw;
        beam_shaded_loss_wh += g_beam_raw * f_shd_beam;

        // ASHRAE IAM
        let iam_beam = if cos_aoi > 0.087 {
            (1.0 - b0_iam * (1.0 / cos_aoi - 1.0)).clamp(0.0, 1.0)
        } else {
            0.0
        };
        let g_eff = (g_beam_eff * iam_beam + (g_diff_sky + g_ground) * 0.95) * (1.0 - cand.soiling_frac);
        if g_eff <= 0.0 {
            continue;
        }
        glob_eff_wh_m2 += g_eff;
        // Faiman cell temperature model (u0=25, u1=6.84, v_wind=2.0 m/s)
        let t_cell = tamb[h] + g_eff / (25.0 + 6.84 * 2.0);
        let temp_factor = (1.0 + mu_pmp * (t_cell - 25.0)).clamp(0.5, 1.25);
        let p_dc = cand.dc_kw * (g_eff / 1000.0) * temp_factor * eta_sys_other;
        e_array_kwh += p_dc.max(0.0);
        let p_ac = (p_dc * eta_inv_nom).min(p_ac_cap).max(0.0);
        e_grid_kwh += p_ac;
    }

    let glob_inc_kwh_m2 = glob_inc_wh_m2 / 1000.0;
    let glob_eff_kwh_m2 = glob_eff_wh_m2 / 1000.0;
    let shd_loss_pct = if beam_unshaded_wh > 1.0 {
        (beam_shaded_loss_wh / beam_unshaded_wh) * 100.0
    } else {
        0.0
    };
    let pr = if cand.dc_kw > 0.0 && glob_inc_kwh_m2 > 1.0 {
        e_grid_kwh / (cand.dc_kw * glob_inc_kwh_m2)
    } else {
        0.0
    };
    (e_grid_kwh, e_array_kwh, glob_inc_kwh_m2, glob_eff_kwh_m2, shd_loss_pct, pr)
}

/// Rayon-parallel 8760h SAH-BVH physical PV candidate pre-screener.
///
/// `candidates`: `Vec<(tilt_deg, pitch_m, azimuth_deg, collector_width_m, dc_ac_ratio, albedo, soiling_pct, is_tracker, backtracking, phi_max_deg, dc_kw, grid_limit_kw)>`
/// Returns `Vec<(e_grid_kwh, e_array_kwh, glob_inc_kwh_m2, glob_eff_kwh_m2, shd_beam_loss_pct, pr)>` aligned 1:1 with `candidates`.
#[pyfunction]
#[allow(clippy::type_complexity)]
pub fn prescreen_pv_candidates_bvh_rs(
    py: Python<'_>,
    latitude_deg: f64,
    ghi_8760: Vec<f64>,
    dhi_8760: Vec<f64>,
    tamb_8760: Vec<f64>,
    obstacle_tris: Vec<([f64; 3], [f64; 3], [f64; 3])>,
    candidates: Vec<(f64, f64, f64, f64, f64, f64, f64, bool, bool, f64, f64, f64)>,
) -> PyResult<Vec<(f64, f64, f64, f64, f64, f64)>> {
    validate_finite(latitude_deg, "latitude_deg")?;
    if !(-89.0..=89.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be in [-89, 89]"));
    }
    let n = ghi_8760.len();
    if n == 0 || dhi_8760.len() != n || tamb_8760.len() != n {
        return Err(PyValueError::new_err("ghi_8760, dhi_8760, tamb_8760 must have matching non-zero length"));
    }
    for (v0, v1, v2) in &obstacle_tris {
        for v in [v0, v1, v2] {
            if !v[0].is_finite() || !v[1].is_finite() || !v[2].is_finite() {
                return Err(PyValueError::new_err("obstacle_tris contains non-finite coordinate"));
            }
        }
    }

    let mut specs = Vec::with_capacity(candidates.len());
    for (idx, c) in candidates.into_iter().enumerate() {
        let (tilt, pitch, az, cw, dc_ac, alb, soil, is_trk, bt, pmax, dc_kw, grid_lim) = c;
        for (lbl, v) in [
            ("tilt_deg", tilt), ("pitch_m", pitch), ("azimuth_deg", az),
            ("collector_width_m", cw), ("dc_ac_ratio", dc_ac), ("albedo", alb),
            ("soiling_pct", soil), ("phi_max_deg", pmax), ("dc_kw", dc_kw), ("grid_limit_kw", grid_lim),
        ] {
            if !v.is_finite() {
                return Err(PyValueError::new_err(format!("candidates[{idx}].{lbl} must be finite")));
            }
        }
        if pitch <= 0.0 || cw <= 0.0 || dc_ac <= 0.0 || dc_kw <= 0.0 || grid_lim < 0.0 {
            return Err(PyValueError::new_err(format!("candidates[{idx}] requires positive pitch, collector_width, dc_ac_ratio, dc_kw and non-negative grid_limit_kw")));
        }
        specs.push(CandidateSpec {
            tilt_deg: tilt,
            pitch_m: pitch,
            azimuth_deg: az,
            collector_width_m: cw,
            dc_ac_ratio: dc_ac,
            albedo: alb.clamp(0.0, 0.9),
            soiling_frac: (soil / 100.0).clamp(0.0, 0.5),
            is_tracker: is_trk,
            backtracking: bt,
            phi_max_deg: pmax,
            dc_kw,
            grid_limit_kw: grid_lim,
        });
    }

    Ok(py.allow_threads(|| {
        let lat_rad = latitude_deg * DEG2RAD;
        let sun_vecs: Vec<(Vec3, f64, f64)> = (0..n)
            .map(|h| solar_vector_hour(lat_rad, h))
            .collect();
        let obs_tris: Vec<Tri> = obstacle_tris
            .into_iter()
            .map(|(v0, v1, v2)| Tri::new(Vec3(v0), Vec3(v1), Vec3(v2), -2))
            .collect();
        let _ = RAD2DEG; // keep constant cleanly used

        specs
            .par_iter()
            .map(|&cand| eval_candidate_bvh_8760(cand, &sun_vecs, &ghi_8760, &dhi_8760, &tamb_8760, &obs_tris))
            .collect()
    }))
}
