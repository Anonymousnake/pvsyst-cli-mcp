//! Rayon-parallel 3D Bifacial Ground-Shadow View-Factor Irradiance &
//! 3-Bypass-Diode (Full-Cell / Half-Cut 2x3) String Electrical Mismatch Engine (v0.30.0).
//!
//! Zero new crate dependencies; exact 1:1 parity with `_bifacial_vf.py` and `_shade_mismatch.py`
//! under `PVSYST_DISABLE_RUST=1`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::collections::BTreeMap;

const DEG2RAD: f64 = std::f64::consts::PI / 180.0;

#[derive(Copy, Clone)]
struct V3([f64; 3]);

impl V3 {
    #[inline]
    fn new(x: f64, y: f64, z: f64) -> Self { Self([x, y, z]) }
    #[inline]
    fn add(self, o: Self) -> Self { Self([self.0[0] + o.0[0], self.0[1] + o.0[1], self.0[2] + o.0[2]]) }
    #[inline]
    fn sub(self, o: Self) -> Self { Self([self.0[0] - o.0[0], self.0[1] - o.0[1], self.0[2] - o.0[2]]) }
    #[inline]
    fn scale(self, s: f64) -> Self { Self([self.0[0] * s, self.0[1] * s, self.0[2] * s]) }
    #[inline]
    fn dot(self, o: Self) -> f64 { self.0[0] * o.0[0] + self.0[1] * o.0[1] + self.0[2] * o.0[2] }
    #[inline]
    fn cross(self, o: Self) -> Self {
        Self([
            self.0[1] * o.0[2] - self.0[2] * o.0[1],
            self.0[2] * o.0[0] - self.0[0] * o.0[2],
            self.0[0] * o.0[1] - self.0[1] * o.0[0],
        ])
    }
}

#[derive(Copy, Clone)]
struct Aabb { min: [f64; 3], max: [f64; 3] }

impl Aabb {
    #[inline]
    fn empty() -> Self { Self { min: [f64::INFINITY; 3], max: [f64::NEG_INFINITY; 3] } }
    #[inline]
    fn grow_pt(&mut self, p: V3) {
        for i in 0..3 {
            if p.0[i] < self.min[i] { self.min[i] = p.0[i]; }
            if p.0[i] > self.max[i] { self.max[i] = p.0[i]; }
        }
    }
    #[inline]
    fn grow_box(&mut self, b: &Self) {
        for i in 0..3 {
            if b.min[i] < self.min[i] { self.min[i] = b.min[i]; }
            if b.max[i] > self.max[i] { self.max[i] = b.max[i]; }
        }
    }
    #[inline]
    fn hit(&self, orig: V3, inv_d: [f64; 3]) -> bool {
        let mut tmin = 1e-5_f64;
        let mut tmax = f64::INFINITY;
        for i in 0..3 {
            let t0 = (self.min[i] - orig.0[i]) * inv_d[i];
            let t1 = (self.max[i] - orig.0[i]) * inv_d[i];
            let (lo, hi) = if t0 <= t1 { (t0, t1) } else { (t1, t0) };
            if lo > tmin { tmin = lo; }
            if hi < tmax { tmax = hi; }
            if tmax < tmin { return false; }
        }
        true
    }
}

#[derive(Copy, Clone)]
struct Tri { v0: V3, e1: V3, e2: V3, oid: i32, bbox: Aabb, cen: [f64; 3] }

impl Tri {
    fn new(v0: V3, v1: V3, v2: V3, oid: i32) -> Self {
        let mut bbox = Aabb::empty();
        bbox.grow_pt(v0);
        bbox.grow_pt(v1);
        bbox.grow_pt(v2);
        let cen = [
            (v0.0[0] + v1.0[0] + v2.0[0]) / 3.0,
            (v0.0[1] + v1.0[1] + v2.0[1]) / 3.0,
            (v0.0[2] + v1.0[2] + v2.0[2]) / 3.0,
        ];
        Self { v0, e1: v1.sub(v0), e2: v2.sub(v0), oid, bbox, cen }
    }
    #[inline]
    fn hit(&self, orig: V3, dir: V3, exclude_oid: i32) -> bool {
        if self.oid == exclude_oid { return false; }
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
        self.e2.dot(q) * inv > 1e-4
    }
}

struct BvhNode { bbox: Aabb, left: u32, right: u32, start: u32, count: u32 }
struct Bvh { tris: Vec<Tri>, nodes: Vec<BvhNode> }

impl Bvh {
    fn build(mut tris: Vec<Tri>) -> Self {
        if tris.is_empty() { return Self { tris, nodes: Vec::new() }; }
        let mut nodes = Vec::with_capacity(tris.len() * 2);
        let n = tris.len();
        Self::build_rec(&mut tris, &mut nodes, 0, n);
        Self { tris, nodes }
    }
    fn build_rec(tris: &mut [Tri], nodes: &mut Vec<BvhNode>, start: usize, end: usize) -> u32 {
        let mut bbox = Aabb::empty();
        let mut cbox = Aabb::empty();
        for t in &tris[start..end] {
            bbox.grow_box(&t.bbox);
            cbox.grow_pt(V3(t.cen));
        }
        let idx = nodes.len() as u32;
        let count = end - start;
        if count <= 4 {
            nodes.push(BvhNode { bbox, left: 0, right: 0, start: start as u32, count: count as u32 });
            return idx;
        }
        let ext = [cbox.max[0] - cbox.min[0], cbox.max[1] - cbox.min[1], cbox.max[2] - cbox.min[2]];
        let axis = if ext[0] >= ext[1] && ext[0] >= ext[2] { 0 } else if ext[1] >= ext[2] { 1 } else { 2 };
        if ext[axis] <= 1e-9 {
            nodes.push(BvhNode { bbox, left: 0, right: 0, start: start as u32, count: count as u32 });
            return idx;
        }
        let mid = start + count / 2;
        tris[start..end].select_nth_unstable_by(mid - start, |a, b| a.cen[axis].total_cmp(&b.cen[axis]));
        nodes.push(BvhNode { bbox, left: 0, right: 0, start: 0, count: 0 });
        let l = Self::build_rec(tris, nodes, start, mid);
        let r = Self::build_rec(tris, nodes, mid, end);
        nodes[idx as usize].left = l;
        nodes[idx as usize].right = r;
        idx
    }
    #[inline]
    fn any_hit(&self, orig: V3, dir: V3, exclude_oid: i32) -> bool {
        if self.nodes.is_empty() { return false; }
        let inv_d = [
            if dir.0[0].abs() > 1e-12 { 1.0 / dir.0[0] } else { 1e12_f64.copysign(dir.0[0]) },
            if dir.0[1].abs() > 1e-12 { 1.0 / dir.0[1] } else { 1e12_f64.copysign(dir.0[1]) },
            if dir.0[2].abs() > 1e-12 { 1.0 / dir.0[2] } else { 1e12_f64.copysign(dir.0[2]) },
        ];
        let mut stack = [0u32; 64];
        let mut sp = 1usize;
        stack[0] = 0;
        while sp > 0 {
            sp -= 1;
            let node = &self.nodes[stack[sp] as usize];
            if !node.bbox.hit(orig, inv_d) { continue; }
            if node.count > 0 {
                let s = node.start as usize;
                let e = s + node.count as usize;
                for t in &self.tris[s..e] {
                    if t.hit(orig, dir, exclude_oid) { return true; }
                }
            } else if sp + 2 <= 64 {
                stack[sp] = node.left;
                stack[sp + 1] = node.right;
                sp += 2;
            }
        }
        false
    }
}

#[inline]
fn solar_vector_hour(lat_rad: f64, hour_idx: usize) -> (V3, f64, f64) {
    let day = ((hour_idx / 24) % 365) as f64 + 1.0;
    let hod = (hour_idx % 24) as f64 + 0.5;
    let b = 2.0 * std::f64::consts::PI * (day - 81.0) / 365.0;
    let decl = 23.45 * DEG2RAD * (2.0 * std::f64::consts::PI * (284.0 + day) / 365.0).sin();
    let eot = 9.87 * (2.0 * b).sin() - 7.53 * b.cos() - 1.5 * b.sin();
    let ha = ((hod - 12.0) * 15.0 + eot * 0.25) * DEG2RAD;
    let sin_alt = (lat_rad.sin() * decl.sin() + lat_rad.cos() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let cos_alt = (1.0 - sin_alt * sin_alt).max(0.0).sqrt();
    let sx = -decl.cos() * ha.sin();
    let sy = (lat_rad.cos() * decl.sin() - lat_rad.sin() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let lxy = sx.hypot(sy);
    let (nx, ny) = if lxy > 1e-12 { (sx * cos_alt / lxy, sy * cos_alt / lxy) } else { (0.0, 0.0) };
    let g_ext = 1367.0 * (1.0 + 0.033 * (2.0 * std::f64::consts::PI * day / 365.0).cos());
    (V3::new(nx, ny, sin_alt), sin_alt, g_ext)
}

#[derive(Copy, Clone)]
struct BifiCand {
    tilt_deg: f64,
    pitch_m: f64,
    azimuth_deg: f64,
    width_m: f64,
    hub_height_m: f64,
    albedo: f64,
    bifaciality: f64,
    rear_struct_shd: f64,
    rear_mismatch: f64,
    cross_slope_deg: f64,
    is_tracker: bool,
    backtracking: bool,
    phi_max_deg: f64,
    dc_kw: f64,
    dc_ac_ratio: f64,
    grid_limit_kw: f64,
    soiling_frac: f64,
}

fn eval_bifacial_candidate(
    cand: BifiCand,
    sun_vecs: &[(V3, f64, f64)],
    ghi: &[f64],
    dhi: &[f64],
    tamb: Option<&[f64]>,
    obs_bvh: &Bvh,
) -> ((f64, f64, f64, f64, f64), (f64, f64, f64, f64, f64)) {
    let pitch = cand.pitch_m.max(cand.width_m * 1.02);
    let width = cand.width_m.max(0.3);
    let gcr = (width / pitch).clamp(0.05, 0.98);
    let az_r = cand.azimuth_deg * DEG2RAD;
    let (fx, fy) = if cand.is_tracker { (1.0, 0.0) } else { (-az_r.sin(), -az_r.cos()) };
    let (rx, ry) = if cand.is_tracker { (0.0, 1.0) } else { (az_r.cos(), -az_r.sin()) };
    let table_len = (width * 4.0).clamp(6.0, 24.0);
    let cross_tan = (cand.cross_slope_deg * DEG2RAD).tan();
    let slope_sec = (1.0 + cross_tan * cross_tan).sqrt();
    let tilt_fixed_r = cand.tilt_deg.clamp(0.0, 89.0) * DEG2RAD;
    let phi_max_r = cand.phi_max_deg.clamp(0.0, 89.0) * DEG2RAD;

    let mut p_ac_cap = cand.dc_kw / cand.dc_ac_ratio.max(0.5);
    if cand.grid_limit_kw > 0.0 {
        p_ac_cap = p_ac_cap.min(cand.grid_limit_kw);
    }

    const N_REAR: usize = 5;
    const N_GND: usize = 20;
    let rear_us: [f64; N_REAR] = [-0.4, -0.2, 0.0, 0.2, 0.4];
    let ds = pitch / (N_GND as f64);
    let ds_slope = ds * slope_sec;

    let mut front_wh = 0.0_f64;
    let mut rear_eff_wh = 0.0_f64;
    let mut rear_gnd_wh = 0.0_f64;
    let mut rear_sky_wh = 0.0_f64;
    let mut vf_unshd_sum = 0.0_f64;
    let mut vf_shd_sum = 0.0_f64;
    let mut vf_hours = 0_usize;
    let mut e_grid_kwh = 0.0_f64;
    let mut e_array_kwh = 0.0_f64;
    let mut glob_eff_wh = 0.0_f64;

    let has_obs = !obs_bvh.nodes.is_empty();
    let gn_s = -cross_tan / slope_sec;
    let gn_z = 1.0 / slope_sec;

    for h in 0..ghi.len() {
        let g_hor = ghi[h].max(0.0);
        if g_hor <= 1.0 { continue; }
        let (sun_dir, sin_alt, g_ext) = sun_vecs[h];
        if sin_alt <= 0.0175 { continue; }
        let d_hor = dhi[h].clamp(0.0, g_hor);
        let dni = ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0);

        let (beta, panel_n, mut f_row_shd) = if !cand.is_tracker {
            let ct = tilt_fixed_r.cos();
            let st = tilt_fixed_r.sin();
            (tilt_fixed_r, V3::new(fx * st, fy * st, ct), 0.0)
        } else {
            let phi_true = sun_dir.0[0].atan2(sun_dir.0[2]);
            let mut phi = phi_true.clamp(-phi_max_r, phi_max_r);
            let mut r_shd = 0.0_f64;
            let cos_pt = phi_true.cos().abs();
            if cos_pt < gcr {
                if cand.backtracking {
                    let bt_d = (cos_pt / gcr).clamp(-1.0, 1.0).acos();
                    phi = (phi_true - phi_true.signum() * bt_d).clamp(-phi_max_r, phi_max_r);
                } else {
                    let tan_p = (sun_dir.0[0].abs() / sun_dir.0[2].max(1e-4)).min(50.0);
                    let pw = phi.cos().abs() + phi.sin().abs() * tan_p;
                    r_shd = ((gcr * pw - 1.0) / (gcr * pw).max(1e-6)).clamp(0.0, 1.0);
                }
            }
            (phi, V3::new(phi.sin(), 0.0, phi.cos()), r_shd)
        };

        let cos_beta = beta.cos().max(0.0);
        let sin_beta = beta.sin();
        let cos_aoi = sun_dir.dot(panel_n).clamp(0.0, 1.0);
        let sun_s = sun_dir.0[0] * fx + sun_dir.0[1] * fy;
        let sun_z = sin_alt;
        if !cand.is_tracker && sun_s > 1e-4 && sun_z > 1e-4 {
            let s_top = pitch - 0.5 * width * cos_beta;
            let dz_top = pitch * cross_tan + 0.5 * width * sin_beta;
            let det = sun_s * sin_beta + sun_z * cos_beta;
            if det > 1e-6 {
                let t_hit = (s_top * sin_beta + dz_top * cos_beta) / det;
                let u_hit = (sun_s * dz_top - sun_z * s_top) / (width * det);
                if t_hit > 0.0 && u_hit > -0.5 {
                    f_row_shd = (u_hit + 0.5).clamp(0.0, 1.0);
                }
            }
        }
        let mut f_obs_front = 0.0_f64;
        if has_obs && cos_aoi > 1e-4 && dni > 1.0 {
            let ux = -fx * cos_beta;
            let uy = -fy * cos_beta;
            let uz = sin_beta;
            let mut hits = 0_usize;
            for &sw in &[-0.75_f64, 0.0, 0.75] {
                for &sl in &[-0.6_f64, 0.0, 0.6] {
                    let pt = V3::new(
                        sl * 0.5 * table_len * rx + sw * 0.5 * width * ux + panel_n.0[0] * 2e-3,
                        sl * 0.5 * table_len * ry + sw * 0.5 * width * uy + panel_n.0[1] * 2e-3,
                        cand.hub_height_m + sw * 0.5 * width * uz + panel_n.0[2] * 2e-3,
                    );
                    if obs_bvh.any_hit(pt, sun_dir, -1) {
                        hits += 1;
                    }
                }
            }
            f_obs_front = (hits as f64) / 9.0;
        }
        let f_beam_shd = (1.0 - (1.0 - f_row_shd) * (1.0 - f_obs_front)).clamp(0.0, 1.0);
        let ai = (dni / g_ext.max(1000.0)).clamp(0.0, 1.0);
        let rb = (cos_aoi / sin_alt.max(0.087)).min(5.0);
        let f_diff_shd = (0.5 * (1.0 - (1.0 - (gcr * sin_beta.abs()).min(0.95).powi(2)).sqrt()) * gcr).clamp(0.0, 0.35);

        let gb_eff = dni * cos_aoi * (1.0 - f_beam_shd);
        let gd_sky = d_hor * (ai * rb * (1.0 - f_beam_shd) + (1.0 - ai) * 0.5 * (1.0 + cos_beta) * (1.0 - f_diff_shd));
        let gd_gnd = cand.albedo * g_hor * 0.5 * (1.0 - cos_beta) * (1.0 - f_diff_shd);
        let g_front_h = (gb_eff + gd_sky + gd_gnd).max(0.0);
        front_wh += g_front_h;

        let rn_s = -sin_beta;
        let rn_z = -cos_beta;
        let ts_w = -cos_beta;
        let tz_w = sin_beta;

        let mut shd_intervals: [(f64, f64); 5] = [(0.0, 0.0); 5];
        let mut n_iv = 0usize;
        let denom_sun = sun_z - sun_s * cross_tan;
        if denom_sun.abs() > 1e-4 {
            for r_i in -2_i32..=2_i32 {
                let row_s0 = (r_i as f64) * pitch;
                let row_z0 = row_s0 * cross_tan + cand.hub_height_m;
                let e1_s = row_s0 - 0.5 * width * ts_w;
                let e1_z = row_z0 - 0.5 * width * tz_w;
                let e2_s = row_s0 + 0.5 * width * ts_w;
                let e2_z = row_z0 + 0.5 * width * tz_w;
                let t1 = (e1_z - e1_s * cross_tan) / denom_sun;
                let t2 = (e2_z - e2_s * cross_tan) / denom_sun;
                if t1 > 0.0 && t2 > 0.0 {
                    let g1 = e1_s - t1 * sun_s;
                    let g2 = e2_s - t2 * sun_s;
                    shd_intervals[n_iv] = if g1 <= g2 { (g1, g2) } else { (g2, g1) };
                    n_iv += 1;
                }
            }
        }

        // Exact view-factor ceiling based on angle between rear normal and sloped ground normal
        let cos_rg = (-(rn_s * gn_s + rn_z * gn_z)).clamp(-1.0, 1.0);
        let f_gnd_max = (0.5 * (1.0 + cos_rg)).clamp(0.0, 1.0);
        let mut f_gnd_unshd = 0.0_f64;
        let mut f_gnd_shd = 0.0_f64;
        let mut f_sky_rear = 0.0_f64;

        for &u_frac in &rear_us {
            let ps = u_frac * width * ts_w;
            let pz = cand.hub_height_m + u_frac * width * tz_w;
            let mut sum_u = 0.0_f64;
            let mut sum_s = 0.0_f64;
            for r_g in -1_i32..=1_i32 {
                for j in 0..N_GND {
                    let gs = (r_g as f64) * pitch + ((j as f64) + 0.5) * ds - 0.5 * pitch;
                    let gz = gs * cross_tan;
                    let ds_v = gs - ps;
                    let dz_v = gz - pz;
                    let dist2 = ds_v * ds_v + dz_v * dz_v;
                    if dist2 <= 1e-6 { continue; }
                    let dist = dist2.sqrt();
                    let cos_r = (ds_v * rn_s + dz_v * rn_z) / dist;
                    if cos_r <= 1e-4 { continue; }
                    let cos_g = ((-ds_v) * gn_s + (-dz_v) * gn_z) / dist;
                    if cos_g <= 1e-4 { continue; }
                    let df = (cos_r * cos_g * ds_slope) / (2.0 * dist);
                    let mut is_shd = false;
                    for iv in &shd_intervals[..n_iv] {
                        if gs >= iv.0 && gs <= iv.1 { is_shd = true; break; }
                    }
                    if !is_shd && has_obs {
                        let g_pt = V3::new(gs * fx, gs * fy, gz + 0.03);
                        if obs_bvh.any_hit(g_pt, sun_dir, -1) { is_shd = true; }
                    }
                    if is_shd { sum_s += df; } else { sum_u += df; }
                }
            }
            let f_tot_g = sum_u + sum_s;
            if f_tot_g > f_gnd_max && f_tot_g > 1e-9 {
                let sc = f_gnd_max / f_tot_g;
                sum_u *= sc;
                sum_s *= sc;
            }
            // Floor remaining sky fraction at 0.0 to prevent 1-ULP clamp panic on 0-deg flat rows!
            let sky_rem = (1.0 - (sum_u + sum_s)).max(0.0);
            let f_sky_pt = (0.5 * (1.0 - cos_beta) * (1.0 - 0.5 * gcr)).clamp(0.0, sky_rem);
            f_gnd_unshd += sum_u;
            f_gnd_shd += sum_s;
            f_sky_rear += f_sky_pt;
        }
        let inv_nr = 1.0 / (N_REAR as f64);
        f_gnd_unshd *= inv_nr;
        f_gnd_shd *= inv_nr;
        f_sky_rear *= inv_nr;

        vf_unshd_sum += f_gnd_unshd;
        vf_shd_sum += f_gnd_shd;
        vf_hours += 1;

        // Sloped ground local solar incidence (ZERO when sun is below sloped ground horizon!)
        let cos_sun_gnd = (sun_s * gn_s + sun_z * gn_z).max(0.0);
        let svf_gnd = (1.0 - gcr * cos_beta).clamp(0.15, 1.0);
        let g_gnd_unshd = (dni * cos_sun_gnd + d_hor * svf_gnd).max(0.0);
        let g_gnd_shd = (d_hor * svf_gnd).max(0.0);
        let g_r_gnd = cand.albedo * (f_gnd_unshd * g_gnd_unshd + f_gnd_shd * g_gnd_shd);
        let g_r_sky = d_hor * f_sky_rear;
        let cos_aoi_rear = (-sun_dir.dot(panel_n)).clamp(0.0, 1.0);
        let g_r_beam = if cos_aoi_rear > 0.02 && !cand.is_tracker {
            dni * cos_aoi_rear * (1.0 - gcr).clamp(0.0, 1.0)
        } else {
            0.0
        };
        let rear_factor = (1.0 - cand.rear_struct_shd) * (1.0 - cand.rear_mismatch);
        let g_rear_eff_h = (g_r_gnd + g_r_sky + g_r_beam) * rear_factor;
        rear_gnd_wh += g_r_gnd * rear_factor;
        rear_sky_wh += (g_r_sky + g_r_beam) * rear_factor;
        rear_eff_wh += g_rear_eff_h;

        // Hourly bifacial DC + Faiman temperature + exact hourly AC/grid clipping
        let iam_b = if cos_aoi > 0.087 { (1.0 - 0.05 * (1.0 / cos_aoi - 1.0)).clamp(0.0, 1.0) } else { 0.0 };
        let g_front_eff_h = (gb_eff * iam_b + (gd_sky + gd_gnd) * 0.95) * (1.0 - cand.soiling_frac);
        let g_tot_eff_h = (g_front_eff_h + cand.bifaciality * g_rear_eff_h * 0.95 * (1.0 - cand.soiling_frac)).max(0.0);
        if g_tot_eff_h > 0.0 {
            glob_eff_wh += g_tot_eff_h;
            let t_amb_h = tamb.map(|a| a[h]).unwrap_or(20.0);
            let t_cell = t_amb_h + g_tot_eff_h / (25.0 + 6.84 * 2.0);
            let tf = (1.0 - 0.0032 * (t_cell - 25.0)).clamp(0.5, 1.25);
            let p_dc = (cand.dc_kw * (g_tot_eff_h / 1000.0) * tf * 0.965).max(0.0);
            e_array_kwh += p_dc;
            e_grid_kwh += (p_dc * 0.982).min(p_ac_cap).max(0.0);
        }
    }

    let front_kwh = front_wh / 1000.0;
    let rear_kwh = rear_eff_wh / 1000.0;
    let rear_gnd_kwh = rear_gnd_wh / 1000.0;
    let rear_sky_kwh = rear_sky_wh / 1000.0;
    let bifi_gain_pct = if front_kwh > 1e-6 { (cand.bifaciality * rear_kwh / front_kwh) * 100.0 } else { 0.0 };
    let mean_vf_u = if vf_hours > 0 { vf_unshd_sum / (vf_hours as f64) } else { 0.0 };
    let mean_vf_s = if vf_hours > 0 { vf_shd_sum / (vf_hours as f64) } else { 0.0 };
    (
        (front_kwh, rear_kwh, rear_gnd_kwh, rear_sky_kwh, bifi_gain_pct),
        (mean_vf_u, mean_vf_s, e_grid_kwh, e_array_kwh, glob_eff_wh / 1000.0),
    )
}

#[pyfunction]
#[pyo3(signature = (latitude_deg, ghi, dhi, obstacle_tris, candidates, tamb=None, power_specs=None))]
#[allow(clippy::type_complexity)]
pub fn compute_bifacial_view_factor_3d_rs(
    py: Python<'_>,
    latitude_deg: f64,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    obstacle_tris: Vec<([f64; 3], [f64; 3], [f64; 3])>,
    candidates: Vec<((f64, f64, f64, f64, f64, f64, f64), (f64, f64, f64, bool, bool, f64))>,
    tamb: Option<Vec<f64>>,
    power_specs: Option<Vec<(f64, f64, f64, f64)>>,
) -> PyResult<Vec<((f64, f64, f64, f64, f64), (f64, f64, f64, f64, f64))>> {
    if !latitude_deg.is_finite() || !(-89.0..=89.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be finite in [-89, 89]"));
    }
    let n = ghi.len();
    if n == 0 || dhi.len() != n {
        return Err(PyValueError::new_err("ghi and dhi must have matching non-zero length"));
    }
    for h in 0..n {
        if !ghi[h].is_finite() {
            return Err(PyValueError::new_err(format!("ghi[{h}] must be finite")));
        }
        if !dhi[h].is_finite() {
            return Err(PyValueError::new_err(format!("dhi[{h}] must be finite")));
        }
    }
    if let Some(ref ta) = tamb {
        if ta.len() != n {
            return Err(PyValueError::new_err("tamb length must match ghi length"));
        }
        for (h, &v) in ta.iter().enumerate() {
            if !v.is_finite() {
                return Err(PyValueError::new_err(format!("tamb[{h}] must be finite")));
            }
        }
    }
    if let Some(ref ps) = power_specs {
        if ps.len() != candidates.len() {
            return Err(PyValueError::new_err("power_specs length must match candidates length"));
        }
    }
    let mut specs = Vec::with_capacity(candidates.len());
    for (idx, ((tilt, pitch, az, cw, hub, alb, bifi), (rshd, rmism, cslope, is_trk, bt, pmax))) in candidates.into_iter().enumerate() {
        let (dc_kw, dc_ac, grid_lim, soil_pct) = power_specs.as_ref().map(|v| v[idx]).unwrap_or((1000.0, 1.2, 0.0, 2.0));
        for (nm, v) in [
            ("tilt_deg", tilt), ("pitch_m", pitch), ("azimuth_deg", az),
            ("collector_width_m", cw), ("hub_height_m", hub), ("albedo", alb),
            ("bifaciality", bifi), ("rear_struct_shd", rshd), ("rear_mismatch", rmism),
            ("cross_slope_deg", cslope), ("phi_max_deg", pmax),
            ("dc_kw", dc_kw), ("dc_ac_ratio", dc_ac), ("grid_limit_kw", grid_lim), ("soiling_pct", soil_pct),
        ] {
            if !v.is_finite() {
                return Err(PyValueError::new_err(format!("candidates[{idx}].{nm} must be finite")));
            }
        }
        if pitch <= 0.0 || cw <= 0.0 || hub <= 0.0 || dc_kw <= 0.0 || dc_ac <= 0.0 || grid_lim < 0.0
            || !(0.0..=0.95).contains(&alb)
            || !(0.0..=1.0).contains(&bifi)
            || !(0.0..=0.5).contains(&rshd)
            || !(0.0..=0.5).contains(&rmism)
            || !(-30.0..=30.0).contains(&cslope)
            || !(0.0..=90.0).contains(&pmax)
        {
            return Err(PyValueError::new_err(format!("candidates[{idx}] has out-of-range bifacial parameters")));
        }
        specs.push(BifiCand {
            tilt_deg: tilt, pitch_m: pitch, azimuth_deg: az, width_m: cw,
            hub_height_m: hub, albedo: alb, bifaciality: bifi,
            rear_struct_shd: rshd, rear_mismatch: rmism, cross_slope_deg: cslope,
            is_tracker: is_trk, backtracking: bt, phi_max_deg: pmax,
            dc_kw, dc_ac_ratio: dc_ac, grid_limit_kw: grid_lim,
            soiling_frac: (soil_pct / 100.0).clamp(0.0, 0.5),
        });
    }

    Ok(py.allow_threads(move || {
        let lat_rad = latitude_deg * DEG2RAD;
        let sun_vecs: Vec<(V3, f64, f64)> = (0..n).map(|h| solar_vector_hour(lat_rad, h)).collect();
        let obs_t: Vec<Tri> = obstacle_tris.into_iter().map(|(a, b, c)| Tri::new(V3(a), V3(b), V3(c), i32::MIN)).collect();
        let obs_bvh = Bvh::build(obs_t);
        let ta_ref = tamb.as_deref();
        specs.par_iter().map(|&c| eval_bifacial_candidate(c, &sun_vecs, &ghi, &dhi, ta_ref, &obs_bvh)).collect()
    }))
}

/// O(B log B) exact global bypass-diode MPP solver over absolute sub-string irradiances (W/m2).
///
/// Sorts sub-string currents descending once, then sweeps m = 1..B active sections:
/// `P_eq(m) = I[m-1] * (m - (B - m) * v_diode) / 3.0` (summed across modules so 1-module string == MLPE at eta=1.0).
#[inline]
fn exact_string_mpp_abs_wm2(sub_wm2: &mut [f64], v_diode: f64) -> f64 {
    let b = sub_wm2.len();
    if b == 0 {
        return 0.0;
    }
    sub_wm2.sort_by(|a, b| b.total_cmp(a));
    let mut best_p = 0.0_f64;
    for m in 1..=b {
        let i_cur = sub_wm2[m - 1];
        if i_cur <= 1e-6 {
            break;
        }
        let v_eff = (m as f64) - ((b - m) as f64) * v_diode;
        if v_eff > 0.0 {
            // Each module has 3 bypass-diode sections -> divide by 3.0 gives total module-equivalent W/m2
            let p = i_cur * (v_eff / 3.0);
            if p > best_p {
                best_p = p;
            }
        }
    }
    best_p
}

/// Compute unified 3 bypass-diode effective currents (W/m2) for one module (full-cell or half-cut 2x3).
///
/// Using the EXACT SAME 3 currents for both single-module MLPE and series string guarantees that a
/// 1-module string matches a unity-efficiency optimizer identically!
#[inline]
fn module_sub_currents_wm2(g_beam: f64, g_diff: f64, sub_shd: [f64; 6], half_cut: bool) -> [f64; 3] {
    if half_cut {
        // 3 shared bypass diodes pairing physical top & bottom parallel halves per diode strip
        [
            0.5 * ((g_diff + g_beam * (1.0 - sub_shd[0])).max(0.0) + (g_diff + g_beam * (1.0 - sub_shd[3])).max(0.0)),
            0.5 * ((g_diff + g_beam * (1.0 - sub_shd[1])).max(0.0) + (g_diff + g_beam * (1.0 - sub_shd[4])).max(0.0)),
            0.5 * ((g_diff + g_beam * (1.0 - sub_shd[2])).max(0.0) + (g_diff + g_beam * (1.0 - sub_shd[5])).max(0.0)),
        ]
    } else {
        [
            (g_diff + g_beam * (1.0 - sub_shd[0].max(sub_shd[3]))).max(0.0),
            (g_diff + g_beam * (1.0 - sub_shd[1].max(sub_shd[4]))).max(0.0),
            (g_diff + g_beam * (1.0 - sub_shd[2].max(sub_shd[5]))).max(0.0),
        ]
    }
}

#[pyfunction]
#[pyo3(signature = (latitude_deg, ghi, dhi, table_quads, obstacle_tris, mppt_groups, cell_layout="half_cut", pvsyst_frame=true, mlpe_eta=0.988, tracker_meta=None, skip_string_compare=false))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn simulate_string_electrical_mismatch_rs(
    py: Python<'_>,
    latitude_deg: f64,
    ghi: Vec<f64>,
    dhi: Vec<f64>,
    table_quads: Vec<([f64; 3], [f64; 3], [f64; 3], [f64; 3], i32)>,
    obstacle_tris: Vec<([f64; 3], [f64; 3], [f64; 3])>,
    mppt_groups: Vec<usize>,
    cell_layout: &str,
    pvsyst_frame: bool,
    mlpe_eta: f64,
    tracker_meta: Option<Vec<(bool, f64, f64, bool)>>,
    skip_string_compare: bool,
) -> PyResult<(Vec<f64>, Vec<f64>, Vec<Vec<f64>>, (f64, f64, f64, f64, f64))> {
    if !latitude_deg.is_finite() || !(-89.0..=89.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be finite in [-89, 89]"));
    }
    let n_hours = ghi.len();
    if n_hours == 0 || dhi.len() != n_hours {
        return Err(PyValueError::new_err("ghi and dhi must have matching non-zero length"));
    }
    for h in 0..n_hours {
        if !ghi[h].is_finite() {
            return Err(PyValueError::new_err(format!("ghi[{h}] must be finite")));
        }
        if !dhi[h].is_finite() {
            return Err(PyValueError::new_err(format!("dhi[{h}] must be finite")));
        }
    }
    if !mlpe_eta.is_finite() || !(0.85..=1.0).contains(&mlpe_eta) {
        return Err(PyValueError::new_err("mlpe_eta must be in [0.85, 1.0]"));
    }
    let half_cut = match cell_layout {
        "half_cut" => true,
        "full_cell" => false,
        _ => return Err(PyValueError::new_err("cell_layout must be 'half_cut' or 'full_cell'")),
    };
    let n_tbl = table_quads.len();
    if n_tbl == 0 {
        return Ok((Vec::new(), Vec::new(), Vec::new(), (0.0, 0.0, 0.0, 0.0, 1.0)));
    }
    if mppt_groups.len() != n_tbl {
        return Err(PyValueError::new_err("mppt_groups length must match table_quads length"));
    }
    if let Some(ref tm) = tracker_meta {
        if tm.len() != n_tbl {
            return Err(PyValueError::new_err("tracker_meta length must match table_quads length"));
        }
    }

    // Compact sparse group IDs deterministically
    let mut uniq_map: BTreeMap<usize, usize> = BTreeMap::new();
    for &g in &mppt_groups {
        let next_id = uniq_map.len();
        uniq_map.entry(g).or_insert(next_id);
    }
    let compact_groups: Vec<usize> = mppt_groups.iter().map(|g| uniq_map[g]).collect();
    let n_grp = uniq_map.len().max(1);
    let trk_vec: Vec<(bool, f64, f64, bool)> = tracker_meta.unwrap_or_else(|| vec![(false, 0.35, 55.0, true); n_tbl]);

    Ok(py.allow_threads(move || {
        let mut all_tris: Vec<Tri> = Vec::with_capacity(n_tbl * 2 + obstacle_tris.len());
        for (idx, &(c0, c1, c2, c3, oid)) in table_quads.iter().enumerate() {
            if trk_vec[idx].0 { continue; }
            all_tris.push(Tri::new(V3(c0), V3(c1), V3(c2), oid));
            all_tris.push(Tri::new(V3(c0), V3(c2), V3(c3), oid));
        }
        for (a, b, c) in obstacle_tris {
            all_tris.push(Tri::new(V3(a), V3(b), V3(c), i32::MIN));
        }
        let bvh = Bvh::build(all_tris);

        let lat_rad = latitude_deg * DEG2RAD;
        let mut daylight: Vec<(usize, V3, V3, f64, f64)> = Vec::with_capacity(n_hours / 2 + 1);
        for h in 0..n_hours {
            let g_hor = ghi[h].max(0.0);
            if g_hor <= 1.0 { continue; }
            let (sun_enu, sin_alt, _) = solar_vector_hour(lat_rad, h);
            if sin_alt <= 0.0175 { continue; }
            let d_hor = dhi[h].clamp(0.0, g_hor);
            let dni = ((g_hor - d_hor) / sin_alt).clamp(0.0, 1200.0);
            if dni <= 1.0 && d_hor <= 1.0 { continue; }
            let sun_scene = if pvsyst_frame { V3::new(-sun_enu.0[0], -sun_enu.0[1], sun_enu.0[2]) } else { sun_enu };
            let day = (h / 24) % 365;
            daylight.push(((day * 4 / 365).min(3) * 6 + ((h % 24) / 4).min(5), sun_scene, sun_enu, dni, d_hor));
        }

        let sub_uvs: [[(f64, f64); 2]; 6] = [
            [(0.18, 0.16), (0.38, 0.16)],
            [(0.18, 0.50), (0.38, 0.50)],
            [(0.18, 0.84), (0.38, 0.84)],
            [(0.62, 0.16), (0.82, 0.16)],
            [(0.62, 0.50), (0.82, 0.50)],
            [(0.62, 0.84), (0.82, 0.84)],
        ];

        let sgn_axis = if pvsyst_frame { -1.0_f64 } else { 1.0_f64 };
        let tbl_geom: Vec<(V3, i32, V3, f64, [[V3; 2]; 6])> = table_quads
            .iter()
            .map(|&(c0, c1, c2, c3, oid)| {
                let p0 = V3(c0);
                let p1 = V3(c1);
                let p2 = V3(c2);
                let p3 = V3(c3);
                let ctr = p0.add(p1).add(p2).add(p3).scale(0.25);
                let mut nr = p1.sub(p0).cross(p3.sub(p0));
                if nr.dot(nr) <= 1e-12 { nr = p2.sub(p0).cross(p3.sub(p0)); }
                let nl = nr.dot(nr).sqrt();
                let mut nv = if nl > 1e-12 { nr.scale(1.0 / nl) } else { V3::new(0.0, 0.0, 1.0) };
                if nv.0[2] < 0.0 { nv = nv.scale(-1.0); }
                let phi_park = (nv.0[0] * sgn_axis).atan2(nv.0[2]);
                let mut pts = [[V3::new(0.0, 0.0, 0.0); 2]; 6];
                for s in 0..6 {
                    for k in 0..2 {
                        let (u, v) = sub_uvs[s][k];
                        let bot = p0.scale(1.0 - u).add(p1.scale(u));
                        let top = p3.scale(1.0 - u).add(p2.scale(u));
                        pts[s][k] = bot.scale(1.0 - v).add(top.scale(v)).add(nv.scale(2e-3));
                    }
                }
                (nv, oid, ctr, phi_park, pts)
            })
            .collect();

        let n_trackers = trk_vec.iter().filter(|t| t.0).count();
        let seq_grp: Vec<usize> = (0..n_tbl).map(|i| (i * n_grp) / n_tbl).collect();
        let v_diode = 0.045_f64;

        let hour_res: Vec<(Vec<(f64, f64, f64, usize)>, f64, f64, f64, f64)> = daylight
            .par_iter()
            .map(|&(bin, sun_dir, sun_enu, dni, d_hor)| {
                let mut tbl_step = Vec::with_capacity(n_tbl);
                let mut poa_sum = 0.0_f64;
                let mut mlpe_out = 0.0_f64;
                let mut seq_subs: Vec<Vec<f64>> = if skip_string_compare { Vec::new() } else { vec![Vec::new(); n_grp] };
                let mut mppt_subs: Vec<Vec<f64>> = if skip_string_compare { Vec::new() } else { vec![Vec::new(); n_grp] };

                for i in 0..n_tbl {
                    let (nv, oid, ctr, phi_park, pts) = &tbl_geom[i];
                    let (is_trk, gcr_raw, phi_max_deg, bt) = trk_vec[i];
                    let (cos_aoi, cos_tilt, f_row, delta_phi) = if !is_trk {
                        (sun_dir.dot(*nv).max(0.0), nv.0[2].max(0.0), 0.0_f64, 0.0_f64)
                    } else {
                        let gcr = gcr_raw.clamp(0.05, 0.98);
                        let phi_max_rad = phi_max_deg.clamp(0.0, 89.0) * DEG2RAD;
                        let phi_true = sun_enu.0[0].atan2(sun_enu.0[2]);
                        let mut phi = phi_true.clamp(-phi_max_rad, phi_max_rad);
                        let mut row_shd = 0.0_f64;
                        let cos_pt = phi_true.cos().abs();
                        if n_trackers >= 2 && cos_pt < gcr {
                            if bt {
                                let bt_d = (cos_pt / gcr).clamp(-1.0, 1.0).acos();
                                phi = (phi_true - phi_true.signum() * bt_d).clamp(-phi_max_rad, phi_max_rad);
                            } else {
                                let tan_p = (sun_enu.0[0].abs() / sun_enu.0[2].max(1e-4)).min(50.0);
                                let pw = phi.cos().abs() + phi.sin().abs() * tan_p;
                                row_shd = ((gcr * pw - 1.0) / (gcr * pw).max(1e-6)).clamp(0.0, 1.0);
                            }
                        }
                        let pn_enu = V3::new(phi.sin(), 0.0, phi.cos());
                        (sun_enu.dot(pn_enu).max(0.0), phi.cos().max(0.0), row_shd, phi - *phi_park)
                    };

                    let g_beam = dni * cos_aoi;
                    let g_diff = d_hor * 0.5 * (1.0 + cos_tilt);
                    let g_poa = g_beam + g_diff;

                    let mut sub_shd = [0.0_f64; 6];
                    if g_beam > 1.0 && !bvh.nodes.is_empty() {
                        let (cd, sd) = if is_trk { (delta_phi.cos(), delta_phi.sin()) } else { (1.0, 0.0) };
                        for s in 0..6 {
                            let mut hits = 0_usize;
                            for k in 0..2 {
                                let p_orig = if is_trk {
                                    let d = pts[s][k].sub(*ctr);
                                    V3::new(
                                        ctr.0[0] + d.0[0] * cd + sgn_axis * d.0[2] * sd,
                                        ctr.0[1] + d.0[1],
                                        ctr.0[2] + d.0[2] * cd - sgn_axis * d.0[0] * sd,
                                    )
                                } else {
                                    pts[s][k]
                                };
                                if bvh.any_hit(p_orig, sun_dir, *oid) {
                                    hits += 1;
                                }
                            }
                            sub_shd[s] = (hits as f64) * 0.5;
                        }
                    }
                    // Apply dynamic tracker inter-row shadow progressively from bottom strip (strip 0 -> 1 -> 2)
                    if f_row > 1e-6 {
                        for strip in 0..3 {
                            let f_strip = ((f_row * 3.0) - (strip as f64)).clamp(0.0, 1.0);
                            sub_shd[strip] = 1.0 - (1.0 - sub_shd[strip]) * (1.0 - f_strip);
                            sub_shd[strip + 3] = 1.0 - (1.0 - sub_shd[strip + 3]) * (1.0 - f_strip);
                        }
                    }

                    let mut mod_subs = module_sub_currents_wm2(g_beam, g_diff, sub_shd, half_cut);
                    let mod_out_wm2 = exact_string_mpp_abs_wm2(&mut mod_subs, v_diode);
                    let lin_loss_wm2 = (sub_shd.iter().sum::<f64>() / 6.0) * g_beam;
                    let elec_loss_wm2 = (g_poa - mod_out_wm2).max(0.0);

                    poa_sum += g_poa;
                    mlpe_out += mod_out_wm2 * mlpe_eta;
                    tbl_step.push((g_poa, lin_loss_wm2, elec_loss_wm2, bin));

                    if !skip_string_compare {
                        // Keep ALL electrically connected modules (including dark 0 W/m2 modules) in series string!
                        let sg = seq_grp[i];
                        let mg = compact_groups[i];
                        seq_subs[sg].extend_from_slice(&mod_subs);
                        mppt_subs[mg].extend_from_slice(&mod_subs);
                    }
                }

                let mut seq_out = 0.0_f64;
                let mut mppt_out = 0.0_f64;
                if !skip_string_compare {
                    for g in 0..n_grp {
                        seq_out += exact_string_mpp_abs_wm2(&mut seq_subs[g], v_diode);
                        mppt_out += exact_string_mpp_abs_wm2(&mut mppt_subs[g], v_diode);
                    }
                }
                (tbl_step, poa_sum, seq_out, mppt_out, mlpe_out)
            })
            .collect();

        let mut t_raw = vec![0.0_f64; n_tbl];
        let mut t_lin = vec![0.0_f64; n_tbl];
        let mut t_elec = vec![0.0_f64; n_tbl];
        let mut t_bin_raw = vec![[0.0_f64; 24]; n_tbl];
        let mut t_bin_elec = vec![[0.0_f64; 24]; n_tbl];
        let (mut tot_poa, mut tot_lin_loss, mut tot_seq_out, mut tot_mppt_out, mut tot_mlpe_out) = (0.0, 0.0, 0.0, 0.0, 0.0);

        for (tbl_step, poa_s, seq_o, mppt_o, mlpe_o) in hour_res {
            tot_poa += poa_s;
            tot_seq_out += seq_o;
            tot_mppt_out += mppt_o;
            tot_mlpe_out += mlpe_o;
            for (i, (raw, lin_l, el_l, bin)) in tbl_step.into_iter().enumerate() {
                t_raw[i] += raw;
                t_lin[i] += lin_l;
                t_elec[i] += el_l;
                tot_lin_loss += lin_l;
                t_bin_raw[i][bin] += raw;
                t_bin_elec[i][bin] += el_l;
            }
        }

        let mut lin_pct = Vec::with_capacity(n_tbl);
        let mut elec_pct = Vec::with_capacity(n_tbl);
        let mut elec_profs = Vec::with_capacity(n_tbl);
        for i in 0..n_tbl {
            lin_pct.push(if t_raw[i] > 1.0 { (t_lin[i] / t_raw[i]) * 100.0 } else { 0.0 });
            elec_pct.push(if t_raw[i] > 1.0 { (t_elec[i] / t_raw[i]) * 100.0 } else { 0.0 });
            let mut p24 = Vec::with_capacity(24);
            for b in 0..24 {
                p24.push(if t_bin_raw[i][b] > 1.0 { t_bin_elec[i][b] / t_bin_raw[i][b] } else { 0.0 });
            }
            elec_profs.push(p24);
        }

        let ov_lin = if tot_poa > 1.0 { (tot_lin_loss / tot_poa) * 100.0 } else { 0.0 };
        let ov_seq = if tot_poa > 1.0 { ((tot_poa - tot_seq_out) / tot_poa) * 100.0 } else { 0.0 };
        let ov_mppt = if tot_poa > 1.0 { ((tot_poa - tot_mppt_out) / tot_poa) * 100.0 } else { 0.0 };
        let ov_mlpe = if tot_poa > 1.0 { ((tot_poa - tot_mlpe_out) / tot_poa) * 100.0 } else { 0.0 };
        let mism_ratio = if ov_lin > 1e-6 { ov_seq / ov_lin } else { 1.0 };

        (lin_pct, elec_pct, elec_profs, (ov_lin, ov_seq, ov_mppt, ov_mlpe, mism_ratio))
    }))
}
