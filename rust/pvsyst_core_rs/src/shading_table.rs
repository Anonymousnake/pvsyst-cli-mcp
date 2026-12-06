//! Rust PVsyst-Grade Full-Sun-Trajectory 2D Shading Factor Table (`altitude x azimuth`)
//! & Fast 8,760h Bilinear Interpolation Evaluator (v0.33.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact parity with pure-Python fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::f64::consts::PI;

const DEG2RAD: f64 = PI / 180.0;
const RAD2DEG: f64 = 180.0 / PI;

#[derive(Clone, Copy)]
struct V3([f64; 3]);
impl V3 {
    #[inline] fn new(x: f64, y: f64, z: f64) -> Self { Self([x, y, z]) }
    #[inline] fn add(self, o: Self) -> Self { Self([self.0[0] + o.0[0], self.0[1] + o.0[1], self.0[2] + o.0[2]]) }
    #[inline] fn sub(self, o: Self) -> Self { Self([self.0[0] - o.0[0], self.0[1] - o.0[1], self.0[2] - o.0[2]]) }
    #[inline] fn scale(self, s: f64) -> Self { Self([self.0[0] * s, self.0[1] * s, self.0[2] * s]) }
    #[inline] fn dot(self, o: Self) -> f64 { self.0[0] * o.0[0] + self.0[1] * o.0[1] + self.0[2] * o.0[2] }
    #[inline] fn cross(self, o: Self) -> Self {
        Self([
            self.0[1] * o.0[2] - self.0[2] * o.0[1],
            self.0[2] * o.0[0] - self.0[0] * o.0[2],
            self.0[0] * o.0[1] - self.0[1] * o.0[0],
        ])
    }
    #[inline] fn len(self) -> f64 { self.dot(self).sqrt() }
}

#[derive(Clone, Copy)]
struct Aabb { min: V3, max: V3 }
impl Aabb {
    #[inline] fn empty() -> Self { Self { min: V3([f64::INFINITY; 3]), max: V3([f64::NEG_INFINITY; 3]) } }
    #[inline] fn expand_pt(&mut self, p: V3) {
        for k in 0..3 { self.min.0[k] = self.min.0[k].min(p.0[k]); self.max.0[k] = self.max.0[k].max(p.0[k]); }
    }
    #[inline] fn expand_box(&mut self, b: &Self) {
        for k in 0..3 { self.min.0[k] = self.min.0[k].min(b.min.0[k]); self.max.0[k] = self.max.0[k].max(b.max.0[k]); }
    }
    #[inline] fn area(&self) -> f64 {
        let d = self.max.sub(self.min);
        if d.0[0] < 0.0 || d.0[1] < 0.0 || d.0[2] < 0.0 { 0.0 }
        else { 2.0 * (d.0[0] * d.0[1] + d.0[1] * d.0[2] + d.0[2] * d.0[0]) }
    }
    #[inline] fn hit(&self, orig: V3, inv_d: V3, max_t: f64) -> bool {
        let mut tmin = 1e-4_f64;
        let mut tmax = max_t;
        for k in 0..3 {
            let t0 = (self.min.0[k] - orig.0[k]) * inv_d.0[k];
            let t1 = (self.max.0[k] - orig.0[k]) * inv_d.0[k];
            let (lo, hi) = if t0 < t1 { (t0, t1) } else { (t1, t0) };
            tmin = tmin.max(lo);
            tmax = tmax.min(hi);
            if tmax < tmin { return false; }
        }
        true
    }
}

#[derive(Clone, Copy)]
struct Tri { v0: V3, e1: V3, e2: V3, centroid: V3, bounds: Aabb, oid: i32 }
impl Tri {
    #[inline] fn new(a: V3, b: V3, c: V3, oid: i32) -> Self {
        let mut bb = Aabb::empty();
        bb.expand_pt(a); bb.expand_pt(b); bb.expand_pt(c);
        Self { v0: a, e1: b.sub(a), e2: c.sub(a), centroid: a.add(b).add(c).scale(1.0 / 3.0), bounds: bb, oid }
    }
    #[inline] fn hit(&self, orig: V3, dir: V3, excl: i32, max_t: f64) -> bool {
        if excl >= 0 && self.oid == excl { return false; }
        let p = dir.cross(self.e2);
        let det = self.e1.dot(p);
        if det.abs() < 1e-12 { return false; }
        let inv = 1.0 / det;
        let tv = orig.sub(self.v0);
        let u = tv.dot(p) * inv;
        if !(-1e-7..=1.0 + 1e-7).contains(&u) { return false; }
        let q = tv.cross(self.e1);
        let v = dir.dot(q) * inv;
        if v < -1e-7 || u + v > 1.0 + 1e-7 { return false; }
        let t = self.e2.dot(q) * inv;
        t > 1e-4 && t < max_t
    }
}

struct BvhNode { bounds: Aabb, left_first: u32, count: u32 }
struct Bvh { tris: Vec<Tri>, nodes: Vec<BvhNode> }
impl Bvh {
    fn build(mut tris: Vec<Tri>) -> Self {
        let n = tris.len();
        if n == 0 { return Self { tris, nodes: Vec::new() }; }
        let mut nodes = Vec::with_capacity(2 * n);
        let mut root = Aabb::empty();
        for t in &tris { root.expand_box(&t.bounds); }
        nodes.push(BvhNode { bounds: root, left_first: 0, count: n as u32 });
        Self::subdivide(&mut tris, &mut nodes, 0, 0);
        Self { tris, nodes }
    }
    fn subdivide(tris: &mut [Tri], nodes: &mut Vec<BvhNode>, ni: usize, depth: usize) {
        let first = nodes[ni].left_first as usize;
        let count = nodes[ni].count as usize;
        if count <= 4 || depth >= 28 { return; }
        let mut cb = Aabb::empty();
        for t in &tris[first..first + count] { cb.expand_pt(t.centroid); }
        let ext = cb.max.sub(cb.min);
        let mut best_cost = (count as f64) * nodes[ni].bounds.area();
        let mut best_axis = 0usize;
        let mut best_split = 0.0;
        let mut found = false;
        const BINS: usize = 8;
        for ax in 0..3 {
            let span = ext.0[ax];
            if span <= 1e-9 { continue; }
            let mut bbs = [Aabb::empty(); BINS];
            let mut cnts = [0usize; BINS];
            let sc = (BINS as f64) / span;
            let cmin = cb.min.0[ax];
            for t in &tris[first..first + count] {
                let bi = (((t.centroid.0[ax] - cmin) * sc) as usize).min(BINS - 1);
                cnts[bi] += 1;
                bbs[bi].expand_box(&t.bounds);
            }
            let mut l_area = [0.0; BINS - 1];
            let mut l_cnt = [0usize; BINS - 1];
            let (mut lb, mut lc) = (Aabb::empty(), 0usize);
            for i in 0..BINS - 1 { lb.expand_box(&bbs[i]); lc += cnts[i]; l_area[i] = lb.area(); l_cnt[i] = lc; }
            let (mut rb, mut rc) = (Aabb::empty(), 0usize);
            for i in (1..BINS).rev() {
                rb.expand_box(&bbs[i]); rc += cnts[i];
                let lc_i = l_cnt[i - 1];
                if lc_i == 0 || rc == 0 { continue; }
                let cost = (lc_i as f64) * l_area[i - 1] + (rc as f64) * rb.area();
                if cost < best_cost {
                    best_cost = cost; best_axis = ax;
                    best_split = cmin + (i as f64) * (span / (BINS as f64));
                    found = true;
                }
            }
        }
        if !found { return; }
        let mut i = first;
        let mut j = first + count;
        while i < j {
            if tris[i].centroid.0[best_axis] < best_split { i += 1; }
            else { j -= 1; tris.swap(i, j); }
        }
        let lc = i - first;
        if lc == 0 || lc == count { return; }
        let (mut lbb, mut rbb) = (Aabb::empty(), Aabb::empty());
        for t in &tris[first..i] { lbb.expand_box(&t.bounds); }
        for t in &tris[i..first + count] { rbb.expand_box(&t.bounds); }
        let li = nodes.len();
        nodes.push(BvhNode { bounds: lbb, left_first: first as u32, count: lc as u32 });
        nodes.push(BvhNode { bounds: rbb, left_first: i as u32, count: (count - lc) as u32 });
        nodes[ni].left_first = li as u32;
        nodes[ni].count = 0;
        Self::subdivide(tris, nodes, li, depth + 1);
        Self::subdivide(tris, nodes, li + 1, depth + 1);
    }
    #[inline] fn any_hit(&self, orig: V3, dir: V3, excl: i32, max_t: f64) -> bool {
        if self.nodes.is_empty() || max_t <= 1e-4 { return false; }
        let inv = V3::new(
            if dir.0[0].abs() > 1e-12 { 1.0 / dir.0[0] } else { 1e12_f64.copysign(dir.0[0]) },
            if dir.0[1].abs() > 1e-12 { 1.0 / dir.0[1] } else { 1e12_f64.copysign(dir.0[1]) },
            if dir.0[2].abs() > 1e-12 { 1.0 / dir.0[2] } else { 1e12_f64.copysign(dir.0[2]) },
        );
        let mut stack = [0usize; 64];
        let mut sp = 1usize;
        while sp > 0 {
            sp -= 1;
            let nd = &self.nodes[stack[sp]];
            if !nd.bounds.hit(orig, inv, max_t) { continue; }
            if nd.count > 0 {
                let s = nd.left_first as usize;
                for t in &self.tris[s..s + nd.count as usize] {
                    if t.hit(orig, dir, excl, max_t) { return true; }
                }
            } else {
                let li = nd.left_first as usize;
                if sp + 2 <= 64 { stack[sp] = li; stack[sp + 1] = li + 1; sp += 2; }
            }
        }
        false
    }
}

/// Pure-beam 3-bypass-diode module electrical shading loss fraction in [0, 1]
/// (physical 3-shared-diode pairing for half-cut 2x3; worst-half per strip for full-cell).
#[inline]
fn module_elec_beam_loss(sub_shd: [f64; 6], half_cut: bool) -> f64 {
    let mut subs = if half_cut {
        [
            0.5 * ((1.0 - sub_shd[0]) + (1.0 - sub_shd[3])),
            0.5 * ((1.0 - sub_shd[1]) + (1.0 - sub_shd[4])),
            0.5 * ((1.0 - sub_shd[2]) + (1.0 - sub_shd[5])),
        ]
    } else {
        [
            1.0 - sub_shd[0].max(sub_shd[3]),
            1.0 - sub_shd[1].max(sub_shd[4]),
            1.0 - sub_shd[2].max(sub_shd[5]),
        ]
    };
    subs.sort_by(|a, b| b.total_cmp(a));
    let v_diode = 0.045_f64;
    let mut best_p = 0.0_f64;
    for m in 1..=3usize {
        let i_cur = subs[m - 1];
        if i_cur <= 1e-6 { break; }
        let v_eff = (m as f64) - ((3 - m) as f64) * v_diode;
        if v_eff > 0.0 {
            let p = i_cur * (v_eff / 3.0);
            if p > best_p { best_p = p; }
        }
    }
    (1.0 - best_p).clamp(0.0, 1.0)
}

/// Convert PVsyst solar (altitude_deg, azimuth_deg: 0=South, -90=East, +90=West) to ENU unit vector.
#[inline]
fn pvsyst_alt_az_to_enu(alt_deg: f64, az_deg: f64) -> V3 {
    let alt_r = alt_deg * DEG2RAD;
    let az_r = az_deg * DEG2RAD;
    let ca = alt_r.cos();
    V3::new(-ca * az_r.sin(), -ca * az_r.cos(), alt_r.sin())
}

/// Hourly solar vector in ENU `(sun_enu, sin_alt, g_ext)` matching `_solar_vec_py` (with EOT).
#[inline]
fn solar_vector_hour(lat_rad: f64, h: usize) -> (V3, f64, f64) {
    let day = ((h / 24) % 365) as f64 + 1.0;
    let hod = (h % 24) as f64 + 0.5;
    let b = 2.0 * PI * (day - 81.0) / 365.0;
    let decl = 23.45 * DEG2RAD * (2.0 * PI * (284.0 + day) / 365.0).sin();
    let eot = 9.87 * (2.0 * b).sin() - 7.53 * b.cos() - 1.5 * b.sin();
    let ha = ((hod - 12.0) * 15.0 + eot * 0.25) * DEG2RAD;
    let sin_alt = (lat_rad.sin() * decl.sin() + lat_rad.cos() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let cos_alt = (1.0 - sin_alt * sin_alt).max(0.0).sqrt();
    let sx = -decl.cos() * ha.sin();
    let sy = (lat_rad.cos() * decl.sin() - lat_rad.sin() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let lxy = sx.hypot(sy);
    let (nx, ny) = if lxy > 1e-12 { (sx * cos_alt / lxy, sy * cos_alt / lxy) } else { (0.0, 0.0) };
    let g_ext = 1367.0 * (1.0 + 0.033 * (2.0 * PI * day / 365.0).cos());
    (V3::new(nx, ny, sin_alt), sin_alt, g_ext)
}

/// Return type for `compute_shading_factor_table_rs`:
/// `(linear_table_2d, electrical_table_2d, diffuse_shading_factor, albedo_shading_factor, total_area_m2)`
#[allow(clippy::type_complexity)]
pub type ShadingTableResult = (Vec<Vec<f64>>, Vec<Vec<f64>>, f64, f64, f64);

/// Rayon-parallel PVsyst-grade 2D `(altitude x azimuth)` linear & 3-bypass-diode electrical shading table generator.
#[pyfunction]
#[pyo3(signature = (table_quads, obstacle_tris, altitudes_deg, azimuths_deg, cell_layout="half_cut", pvsyst_frame=true))]
#[allow(clippy::type_complexity)]
pub fn compute_shading_factor_table_rs(
    py: Python<'_>,
    table_quads: Vec<([f64; 3], [f64; 3], [f64; 3], [f64; 3], i32)>,
    obstacle_tris: Vec<([f64; 3], [f64; 3], [f64; 3])>,
    altitudes_deg: Vec<f64>,
    azimuths_deg: Vec<f64>,
    cell_layout: &str,
    pvsyst_frame: bool,
) -> PyResult<ShadingTableResult> {
    if altitudes_deg.len() < 2 || azimuths_deg.len() < 2 {
        return Err(PyValueError::new_err("altitudes_deg and azimuths_deg must each have at least 2 sorted entries"));
    }
    for i in 0..altitudes_deg.len() {
        let a = altitudes_deg[i];
        if !a.is_finite() || !(0.0..=90.0).contains(&a) {
            return Err(PyValueError::new_err("altitudes_deg values must be finite in [0, 90]"));
        }
        if i > 0 && a <= altitudes_deg[i - 1] {
            return Err(PyValueError::new_err("altitudes_deg must be strictly increasing"));
        }
    }
    for i in 0..azimuths_deg.len() {
        let z = azimuths_deg[i];
        if !z.is_finite() || !(-180.0..=180.0).contains(&z) {
            return Err(PyValueError::new_err("azimuths_deg values must be finite in [-180, 180]"));
        }
        if i > 0 && z <= azimuths_deg[i - 1] {
            return Err(PyValueError::new_err("azimuths_deg must be strictly increasing"));
        }
    }
    let half_cut = match cell_layout {
        "half_cut" => true,
        "full_cell" => false,
        _ => return Err(PyValueError::new_err("cell_layout must be 'half_cut' or 'full_cell'")),
    };
    let n_alt = altitudes_deg.len();
    let n_az = azimuths_deg.len();
    if table_quads.is_empty() {
        return Ok((vec![vec![0.0; n_az]; n_alt], vec![vec![0.0; n_az]; n_alt], 0.0, 0.0, 0.0));
    }

    Ok(py.allow_threads(move || {
        let mut all_tris: Vec<Tri> = Vec::with_capacity(table_quads.len() * 2 + obstacle_tris.len());
        // Physical sub-cell UV coordinates inside each ~2.5m x 2.2m electrical partition:
        // s=0,1,2 = bottom half (3 bypass-diode columns along u); s=3,4,5 = top half.
        let part_uvs: [(f64, f64); 6] = [
            (1.0 / 6.0, 0.25), (0.5, 0.25), (5.0 / 6.0, 0.25),
            (1.0 / 6.0, 0.75), (0.5, 0.75), (5.0 / 6.0, 0.75),
        ];
        // Per table: (normal, area, oid, list of physical partitions [V3; 6], 2 diffuse/albedo sample pts)
        let mut tbl_geom: Vec<(V3, f64, i32, Vec<[V3; 6]>, [V3; 2])> = Vec::with_capacity(table_quads.len());
        let mut total_area = 0.0_f64;
        let mut min_tbl_z = f64::INFINITY;

        for &(c0, c1, c2, c3, oid) in &table_quads {
            let (p0, p1, p2, p3) = (V3(c0), V3(c1), V3(c2), V3(c3));
            min_tbl_z = min_tbl_z.min(p0.0[2]).min(p1.0[2]).min(p2.0[2]).min(p3.0[2]);
            all_tris.push(Tri::new(p0, p1, p2, oid));
            all_tris.push(Tri::new(p0, p2, p3, oid));
            let a1 = p1.sub(p0).cross(p2.sub(p0)).len() * 0.5;
            let a2 = p2.sub(p0).cross(p3.sub(p0)).len() * 0.5;
            let area = (a1 + a2).max(1e-6);
            total_area += area;
            let mut nr = p1.sub(p0).cross(p3.sub(p0));
            if nr.dot(nr) <= 1e-12 { nr = p2.sub(p0).cross(p3.sub(p0)); }
            let nl = nr.len();
            let mut nv = if nl > 1e-12 { nr.scale(1.0 / nl) } else { V3::new(0.0, 0.0, 1.0) };
            if nv.0[2] < 0.0 { nv = nv.scale(-1.0); }

            let len_u = 0.5 * (p1.sub(p0).len() + p2.sub(p3).len());
            let len_v = 0.5 * (p3.sub(p0).len() + p2.sub(p1).len());
            let n_u = ((len_u / 2.5).round() as usize).clamp(1, 8);
            let n_v = ((len_v / 2.2).round() as usize).clamp(1, 4);
            let mut parts: Vec<[V3; 6]> = Vec::with_capacity(n_u * n_v);
            let eval_uv = |u: f64, v: f64| -> V3 {
                let bot = p0.scale(1.0 - u).add(p1.scale(u));
                let top = p3.scale(1.0 - u).add(p2.scale(u));
                bot.scale(1.0 - v).add(top.scale(v)).add(nv.scale(2e-3))
            };
            for iv in 0..n_v {
                let v0 = (iv as f64) / (n_v as f64);
                let v1 = ((iv + 1) as f64) / (n_v as f64);
                for iu in 0..n_u {
                    let u0 = (iu as f64) / (n_u as f64);
                    let u1 = ((iu + 1) as f64) / (n_u as f64);
                    let mut pts = [V3::new(0.0, 0.0, 0.0); 6];
                    for s in 0..6 {
                        let (lu, lv) = part_uvs[s];
                        pts[s] = eval_uv(u0 + (u1 - u0) * lu, v0 + (v1 - v0) * lv);
                    }
                    parts.push(pts);
                }
            }
            let hemi_pts = [eval_uv(0.28, 0.50), eval_uv(0.72, 0.50)];
            tbl_geom.push((nv, area, oid, parts, hemi_pts));
        }
        for (a, b, c) in obstacle_tris {
            all_tris.push(Tri::new(V3(a), V3(b), V3(c), i32::MIN));
        }
        let bvh = Bvh::build(all_tris);
        let z_ground = if min_tbl_z.is_finite() {
            if min_tbl_z > 5.0 { min_tbl_z - 1.5 } else { min_tbl_z.min(0.0) }
        } else {
            0.0
        };

        // Evaluate all (alt_i, az_j) cells in parallel, weighted by projected beam irradiance (area * cos_inc)
        let cell_results: Vec<(f64, f64)> = (0..(n_alt * n_az))
            .into_par_iter()
            .map(|flat| {
                let ai = flat / n_az;
                let zi = flat % n_az;
                let sun_enu = pvsyst_alt_az_to_enu(altitudes_deg[ai], azimuths_deg[zi]);
                let sun_dir = if pvsyst_frame { V3::new(-sun_enu.0[0], -sun_enu.0[1], sun_enu.0[2]) } else { sun_enu };
                let mut w_sum = 0.0_f64;
                let mut lin_sum = 0.0_f64;
                let mut elec_sum = 0.0_f64;
                for (nv, area, oid, parts, _hemi_pts) in &tbl_geom {
                    let cos_inc = sun_dir.dot(*nv);
                    if cos_inc <= 1e-4 {
                        continue;
                    }
                    let mut t_lin = 0.0_f64;
                    let mut t_el = 0.0_f64;
                    for p_pts in parts {
                        let mut sub_shd = [0.0_f64; 6];
                        for s in 0..6 {
                            sub_shd[s] = if bvh.any_hit(p_pts[s], sun_dir, *oid, 1e12) { 1.0 } else { 0.0 };
                        }
                        t_lin += (sub_shd[0] + sub_shd[1] + sub_shd[2] + sub_shd[3] + sub_shd[4] + sub_shd[5]) / 6.0;
                        t_el += module_elec_beam_loss(sub_shd, half_cut);
                    }
                    let np = parts.len() as f64;
                    let w = (*area) * cos_inc;
                    w_sum += w;
                    lin_sum += w * (t_lin / np);
                    elec_sum += w * (t_el / np);
                }
                if w_sum <= 1e-9 {
                    (1.0, 1.0) // Sun behind all collector planes ("Behind plane")
                } else {
                    ((lin_sum / w_sum).clamp(0.0, 1.0), (elec_sum / w_sum).clamp(0.0, 1.0))
                }
            })
            .collect();

        let mut lin_table = vec![vec![0.0_f64; n_az]; n_alt];
        let mut elec_table = vec![vec![0.0_f64; n_az]; n_alt];
        for ai in 0..n_alt {
            for zi in 0..n_az {
                let (fl, fe) = cell_results[ai * n_az + zi];
                lin_table[ai][zi] = fl;
                elec_table[ai][zi] = fe;
            }
        }

        // Hemisphere diffuse sky shading view factor (6 alt rings x 24 azimuths = 144 sky patches, cosine-weighted)
        let sky_alts: [f64; 6] = [7.5, 22.5, 37.5, 52.5, 67.5, 82.5];
        let mut sky_dirs: Vec<(V3, f64)> = Vec::with_capacity(144);
        for &sa in &sky_alts {
            let dw = (sa * DEG2RAD).cos();
            for k in 0..24 {
                let az = -180.0 + (k as f64 + 0.5) * 15.0;
                let enu = pvsyst_alt_az_to_enu(sa, az);
                let sd = if pvsyst_frame { V3::new(-enu.0[0], -enu.0[1], enu.0[2]) } else { enu };
                sky_dirs.push((sd, dw));
            }
        }
        // Below-horizon ground-albedo view factor (5 negative altitude rings x 24 azimuths = 120 ground patches)
        let gnd_alts: [f64; 5] = [-7.5, -22.5, -37.5, -52.5, -67.5];
        let mut gnd_dirs: Vec<(V3, f64)> = Vec::with_capacity(120);
        for &ga in &gnd_alts {
            let dw = (ga * DEG2RAD).cos();
            for k in 0..24 {
                let az = -180.0 + (k as f64 + 0.5) * 15.0;
                let enu = pvsyst_alt_az_to_enu(ga, az);
                let sd = if pvsyst_frame { V3::new(-enu.0[0], -enu.0[1], enu.0[2]) } else { enu };
                gnd_dirs.push((sd, dw));
            }
        }

        let (diff_num, diff_den, alb_num, alb_den) = tbl_geom
            .par_iter()
            .map(|(nv, area, oid, _parts, hemi_pts)| {
                let mut dn = 0.0_f64;
                let mut dd = 0.0_f64;
                let mut an = 0.0_f64;
                let mut ad = 0.0_f64;
                for &(sd, dw) in &sky_dirs {
                    let cos_inc = sd.dot(*nv);
                    if cos_inc <= 1e-4 { continue; }
                    let w = (*area) * dw * cos_inc;
                    let h0 = usize::from(bvh.any_hit(hemi_pts[0], sd, *oid, 1e12));
                    let h1 = usize::from(bvh.any_hit(hemi_pts[1], sd, *oid, 1e12));
                    dn += w * ((h0 + h1) as f64) * 0.5;
                    dd += w;
                }
                for &(sd, dw) in &gnd_dirs {
                    let cos_inc = sd.dot(*nv);
                    if cos_inc <= 1e-4 || sd.0[2] >= -1e-6 { continue; }
                    let w = (*area) * dw * cos_inc;
                    let t0 = ((hemi_pts[0].0[2] - z_ground) / (-sd.0[2])).max(0.0);
                    let t1 = ((hemi_pts[1].0[2] - z_ground) / (-sd.0[2])).max(0.0);
                    let h0 = usize::from(bvh.any_hit(hemi_pts[0], sd, *oid, t0));
                    let h1 = usize::from(bvh.any_hit(hemi_pts[1], sd, *oid, t1));
                    an += w * ((h0 + h1) as f64) * 0.5;
                    ad += w;
                }
                (dn, dd, an, ad)
            })
            .reduce(|| (0.0, 0.0, 0.0, 0.0), |a, b| (a.0 + b.0, a.1 + b.1, a.2 + b.2, a.3 + b.3));

        let f_diff = if diff_den > 1e-9 { (diff_num / diff_den).clamp(0.0, 1.0) } else { 0.0 };
        let f_alb = if alb_den > 1e-9 { (alb_num / alb_den).clamp(0.0, 1.0) } else { 0.0 };
        (lin_table, elec_table, f_diff, f_alb, total_area)
    }))
}

#[inline]
fn bilinear_lookup(alts: &[f64], azs: &[f64], tbl: &[Vec<f64>], alt: f64, az: f64, pn: V3) -> f64 {
    let na = alts.len();
    let nz = azs.len();
    let alt_c = alt.clamp(alts[0], alts[na - 1]);
    let ia = match alts.binary_search_by(|x| x.total_cmp(&alt_c)) {
        Ok(i) => i.min(na - 2),
        Err(i) => i.saturating_sub(1).min(na - 2),
    };
    let ta = ((alt_c - alts[ia]) / (alts[ia + 1] - alts[ia]).max(1e-9)).clamp(0.0, 1.0);

    // Periodic azimuth wrap across due North (+/-180) when grid covers >= 180 deg without duplicate seam endpoint
    let seam_gap = (azs[0] + 360.0) - azs[nz - 1];
    let (iz0, iz1, tz) = if (az < azs[0] || az > azs[nz - 1]) && seam_gap > 1e-6 && seam_gap <= 180.0 {
        let delta = if az > azs[nz - 1] { az - azs[nz - 1] } else { (az + 360.0) - azs[nz - 1] };
        (nz - 1, 0, (delta / seam_gap).clamp(0.0, 1.0))
    } else {
        let az_c = az.clamp(azs[0], azs[nz - 1]);
        let iz = match azs.binary_search_by(|x| x.total_cmp(&az_c)) {
            Ok(i) => i.min(nz - 2),
            Err(i) => i.saturating_sub(1).min(nz - 2),
        };
        let t = ((az_c - azs[iz]) / (azs[iz + 1] - azs[iz]).max(1e-9)).clamp(0.0, 1.0);
        (iz, iz + 1, t)
    };

    // Mask behind-plane grid corners so "Behind plane" (1.0) entries never bleed phantom shading into front-facing hours
    let corners: [(usize, usize, f64); 4] = [
        (ia, iz0, (1.0 - ta) * (1.0 - tz)),
        (ia, iz1, (1.0 - ta) * tz),
        (ia + 1, iz0, ta * (1.0 - tz)),
        (ia + 1, iz1, ta * tz),
    ];
    let mut w_valid = 0.0_f64;
    let mut val_sum = 0.0_f64;
    for &(r, c, w) in &corners {
        if w <= 0.0 { continue; }
        let corner_sun = pvsyst_alt_az_to_enu(alts[r], azs[c]);
        if corner_sun.dot(pn) > 1e-4 {
            w_valid += w;
            val_sum += w * tbl[r][c];
        }
    }
    if w_valid > 1e-9 {
        (val_sum / w_valid).clamp(0.0, 1.0)
    } else {
        0.0
    }
}

/// Fast 8,760h shading evaluation via 2D bilinear interpolation on a precomputed Shading Factor Table.
///
/// Returns `(beam_lin_loss_pct, beam_elec_loss_pct, diff_loss_pct, total_lin_loss_pct, total_elec_loss_pct,
///           glob_inc_kwh_m2, glob_eff_lin_kwh_m2, glob_eff_elec_kwh_m2)`.
#[pyfunction]
#[pyo3(signature = (latitude_deg, tilt_deg, azimuth_deg, albedo, ghi, dhi, altitudes_deg, azimuths_deg, linear_table, elec_table, f_shd_diff, f_shd_albedo))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn evaluate_8760_from_shading_table_rs(
    latitude_deg: f64,
    tilt_deg: f64,
    azimuth_deg: f64,
    albedo: f64,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    altitudes_deg: Vec<f64>,
    azimuths_deg: Vec<f64>,
    linear_table: Vec<Vec<f64>>,
    elec_table: Vec<Vec<f64>>,
    f_shd_diff: f64,
    f_shd_albedo: f64,
) -> PyResult<(f64, f64, f64, f64, f64, f64, f64, f64)> {
    if !latitude_deg.is_finite() || !(-89.0..=89.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be finite in [-89, 89]"));
    }
    if !tilt_deg.is_finite() || !(0.0..=90.0).contains(&tilt_deg) {
        return Err(PyValueError::new_err("tilt_deg must be finite in [0, 90]"));
    }
    if !azimuth_deg.is_finite() || !(-180.0..=180.0).contains(&azimuth_deg) {
        return Err(PyValueError::new_err("azimuth_deg must be finite in [-180, 180]"));
    }
    if !albedo.is_finite() || !(0.0..=1.0).contains(&albedo) {
        return Err(PyValueError::new_err("albedo must be finite in [0, 1]"));
    }
    if !f_shd_diff.is_finite() || !(0.0..=1.0).contains(&f_shd_diff) || !f_shd_albedo.is_finite() || !(0.0..=1.0).contains(&f_shd_albedo) {
        return Err(PyValueError::new_err("f_shd_diff and f_shd_albedo must be finite in [0, 1]"));
    }
    let n = ghi.len();
    if n == 0 || dhi.len() != n {
        return Err(PyValueError::new_err("ghi and dhi must have matching non-zero length"));
    }
    for h in 0..n {
        if !ghi[h].is_finite() || !dhi[h].is_finite() {
            return Err(PyValueError::new_err(format!("non-finite weather sample at index {h}")));
        }
    }
    let na = altitudes_deg.len();
    let nz = azimuths_deg.len();
    if na < 2 || nz < 2 || linear_table.len() != na || elec_table.len() != na {
        return Err(PyValueError::new_err("Invalid shading table dimensions"));
    }
    for i in 0..na {
        let a = altitudes_deg[i];
        if !a.is_finite() || !(0.0..=90.0).contains(&a) || (i > 0 && a <= altitudes_deg[i - 1]) {
            return Err(PyValueError::new_err("altitudes_deg must be strictly increasing finite values in [0, 90]"));
        }
    }
    for i in 0..nz {
        let z = azimuths_deg[i];
        if !z.is_finite() || !(-180.0..=180.0).contains(&z) || (i > 0 && z <= azimuths_deg[i - 1]) {
            return Err(PyValueError::new_err("azimuths_deg must be strictly increasing finite values in [-180, 180]"));
        }
    }
    for r in 0..na {
        if linear_table[r].len() != nz || elec_table[r].len() != nz {
            return Err(PyValueError::new_err("Shading table row width mismatch"));
        }
        for c in 0..nz {
            if !linear_table[r][c].is_finite() || !elec_table[r][c].is_finite() {
                return Err(PyValueError::new_err("Shading table entries must be finite"));
            }
        }
    }

    let lat_r = latitude_deg * DEG2RAD;
    let tilt_r = tilt_deg * DEG2RAD;
    let az_r = azimuth_deg * DEG2RAD;
    let pn = V3::new(-az_r.sin() * tilt_r.sin(), -az_r.cos() * tilt_r.sin(), tilt_r.cos());
    let cos_beta = tilt_r.cos();
    let fd = f_shd_diff;
    let fa = f_shd_albedo;

    let mut beam_raw_wh = 0.0_f64;
    let mut beam_lin_loss_wh = 0.0_f64;
    let mut beam_elec_loss_wh = 0.0_f64;
    let mut diff_raw_wh = 0.0_f64;
    let mut diff_loss_wh = 0.0_f64;
    let mut glob_inc_wh = 0.0_f64;
    let mut glob_eff_lin_wh = 0.0_f64;
    let mut glob_eff_elec_wh = 0.0_f64;

    for h in 0..n {
        let g_hor = ghi[h].max(0.0);
        if g_hor <= 1.0 { continue; }
        let (sun_enu, sin_alt, g_ext) = solar_vector_hour(lat_r, h);
        if sin_alt <= 0.0175 { continue; }
        let d_hor = dhi[h].clamp(0.0, g_hor);
        let dni = ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0);
        let cos_aoi = sun_enu.dot(pn).clamp(0.0, 1.0);
        let alt_deg = sin_alt.asin() * RAD2DEG;
        let sun_az_deg = (-sun_enu.0[0]).atan2(-sun_enu.0[1]) * RAD2DEG;

        let f_lin = if cos_aoi > 1e-4 { bilinear_lookup(&altitudes_deg, &azimuths_deg, &linear_table, alt_deg, sun_az_deg, pn) } else { 0.0 };
        let f_el = if cos_aoi > 1e-4 { bilinear_lookup(&altitudes_deg, &azimuths_deg, &elec_table, alt_deg, sun_az_deg, pn) } else { 0.0 };

        let ai = (dni / g_ext.max(1000.0)).clamp(0.0, 1.0);
        let rb = (cos_aoi / sin_alt.max(0.087)).min(5.0);
        let gb_raw = dni * cos_aoi;
        let gd_circ = d_hor * ai * rb;
        let gd_iso = d_hor * (1.0 - ai) * 0.5 * (1.0 + cos_beta);
        let gd_alb = albedo * g_hor * 0.5 * (1.0 - cos_beta);
        let g_inc = gb_raw + gd_circ + gd_iso + gd_alb;
        let g_lin = (gb_raw + gd_circ) * (1.0 - f_lin) + gd_iso * (1.0 - fd) + gd_alb * (1.0 - fa);
        // Electrical mismatch applies to direct beam only; circumsolar diffuse retains linear shading factor.
        let g_el = (gb_raw * (1.0 - f_el) + gd_circ * (1.0 - f_lin) + gd_iso * (1.0 - fd) + gd_alb * (1.0 - fa)).clamp(0.0, g_lin);

        beam_raw_wh += gb_raw + gd_circ;
        beam_lin_loss_wh += (gb_raw + gd_circ) * f_lin;
        beam_elec_loss_wh += gb_raw * f_el + gd_circ * f_lin;
        diff_raw_wh += gd_iso + gd_alb;
        diff_loss_wh += gd_iso * fd + gd_alb * fa;
        glob_inc_wh += g_inc;
        glob_eff_lin_wh += g_lin;
        glob_eff_elec_wh += g_el;
    }

    let pct = |num: f64, den: f64| -> f64 { if den > 1.0 { (num / den * 100.0).clamp(0.0, 100.0) } else { 0.0 } };
    Ok((
        pct(beam_lin_loss_wh, beam_raw_wh),
        pct(beam_elec_loss_wh, beam_raw_wh),
        pct(diff_loss_wh, diff_raw_wh),
        pct(glob_inc_wh - glob_eff_lin_wh, glob_inc_wh),
        pct(glob_inc_wh - glob_eff_elec_wh, glob_inc_wh),
        glob_inc_wh / 1000.0,
        glob_eff_lin_wh / 1000.0,
        glob_eff_elec_wh / 1000.0,
    ))
}
