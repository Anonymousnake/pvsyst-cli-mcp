//! Rust CAD `.DXF` open-loop endpoint stitching & WebGL2 GPU instance buffer pre-packer (v0.31.0).
//!
//! 1. `stitch_open_loops_rs`: exact 1:1 Rust port of `scene/dxf_geometry.py:_stitch_open_loops`
//!    using spatial grid hashing with `f64::round_ties_even()` matching Python `round()`.
//! 2. `pack_webgl_instances_rs`: `rayon`-parallel 3D PV table quad + ear-clipped non-quad WebGL2
//!    Float32 instance buffer pre-packer with 2D spatial-grid DEM TIN burial culling (O(T) vs O(T*M)).

use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use std::collections::HashMap;

type Pt3 = (f64, f64, f64);
type ChainIn = (Vec<Pt3>, Pt3);

#[inline]
fn dist_pt(a: Pt3, b: Pt3, match_3d: bool) -> f64 {
    let dx = (a.0 - b.0).abs();
    let dy = (a.1 - b.1).abs();
    if match_3d {
        let dz = (a.2 - b.2).abs();
        let m = dx.max(dy).max(dz);
        if m == 0.0 {
            0.0
        } else {
            let sx = dx / m;
            let sy = dy / m;
            let sz = dz / m;
            m * (sx * sx + sy * sy + sz * sz).sqrt()
        }
    } else {
        dx.hypot(dy)
    }
}

#[inline]
fn grid_cell(pt: Pt3, cell: f64) -> (i64, i64) {
    ((pt.0 / cell).round_ties_even() as i64, (pt.1 / cell).round_ties_even() as i64)
}

/// Exact 1:1 Rust accelerator for `scene/dxf_geometry.py:_stitch_open_loops`.
#[pyfunction]
#[pyo3(signature = (chains, tol=1e-3, match_3d=false))]
pub fn stitch_open_loops_rs(
    py: Python<'_>,
    chains: Vec<ChainIn>,
    tol: f64,
    match_3d: bool,
) -> PyResult<Vec<ChainIn>> {
    Ok(py.allow_threads(move || {
        let pool: Vec<ChainIn> = chains.into_iter().filter(|(pts, _)| pts.len() >= 2).collect();
        if pool.is_empty() {
            return Vec::new();
        }
        let cell = (tol * 4.0).max(1e-3);
        let mut buckets: HashMap<(i64, i64), Vec<(usize, bool)>> = HashMap::with_capacity(pool.len() * 2);
        for (idx, (ch, _)) in pool.iter().enumerate() {
            buckets.entry(grid_cell(ch[0], cell)).or_default().push((idx, true));
            buckets.entry(grid_cell(*ch.last().unwrap(), cell)).or_default().push((idx, false));
        }
        let mut used = vec![false; pool.len()];

        let find_match = |pt: Pt3, used_ref: &[bool]| -> Option<(usize, bool)> {
            let (gx, gy) = grid_cell(pt, cell);
            let mut best: Option<(f64, usize, bool)> = None;
            for dx in -1_i64..=1 {
                for dy in -1_i64..=1 {
                    if let Some(entries) = buckets.get(&(gx + dx, gy + dy)) {
                        for &(idx, at_start) in entries {
                            if !used_ref[idx] {
                                let cand = if at_start { pool[idx].0[0] } else { *pool[idx].0.last().unwrap() };
                                let d = dist_pt(pt, cand, match_3d);
                                if d <= tol && best.is_none_or(|b| d < b.0) {
                                    best = Some((d, idx, at_start));
                                }
                            }
                        }
                    }
                }
            }
            best.map(|(_, idx, at_s)| (idx, at_s))
        };

        let mut closed_loops: Vec<ChainIn> = Vec::new();
        for start_idx in 0..pool.len() {
            if used[start_idx] {
                continue;
            }
            used[start_idx] = true;
            let mut cur = pool[start_idx].0.clone();
            let mut exts = vec![pool[start_idx].1];

            while !(cur.len() >= 3 && dist_pt(cur[0], *cur.last().unwrap(), match_3d) <= tol) {
                if let Some((hit_idx, at_start)) = find_match(*cur.last().unwrap(), &used) {
                    used[hit_idx] = true;
                    let (ref pts_h, ext_h) = pool[hit_idx];
                    if at_start {
                        cur.extend_from_slice(&pts_h[1..]);
                    } else {
                        for &p in pts_h.iter().rev().skip(1) {
                            cur.push(p);
                        }
                    }
                    exts.push(ext_h);
                } else if let Some((hit_idx, at_start)) = find_match(cur[0], &used) {
                    used[hit_idx] = true;
                    let (ref pts_h, ext_h) = pool[hit_idx];
                    let mut prefix: Vec<Pt3> = Vec::with_capacity(pts_h.len().saturating_sub(1) + cur.len());
                    if at_start {
                        let rev_len = pts_h.len().saturating_sub(1);
                        for &p in pts_h.iter().rev().take(rev_len) {
                            prefix.push(p);
                        }
                    } else {
                        prefix.extend_from_slice(&pts_h[..pts_h.len() - 1]);
                    }
                    prefix.extend_from_slice(&cur);
                    cur = prefix;
                    exts.push(ext_h);
                } else {
                    break;
                }
            }

            if cur.len() >= 4 && dist_pt(cur[0], *cur.last().unwrap(), match_3d) <= tol {
                cur.pop();
                if cur.len() >= 3 {
                    let ext = exts
                        .into_iter()
                        .find(|e| e.0.abs() > 0.0 || e.1.abs() > 0.0 || e.2.abs() > 0.0)
                        .unwrap_or((0.0, 0.0, 0.0));
                    closed_loops.push((cur, ext));
                }
            }
        }
        closed_loops
    }))
}

// --------------------------------------------------------------------- WebGL2 GPU instance pre-packer

#[derive(Clone, Copy)]
struct TinTri {
    p0: [f64; 3],
    p1: [f64; 3],
    p2: [f64; 3],
    denom: f64,
    min_x: f64,
    max_x: f64,
    min_y: f64,
    max_y: f64,
}

struct TinGrid {
    tris: Vec<TinTri>,
    min_x: f64,
    min_y: f64,
    inv_cell_x: f64,
    inv_cell_y: f64,
    nx: usize,
    ny: usize,
    cells: Vec<Vec<usize>>,
}

impl TinGrid {
    fn build(verts: &[[f64; 3]], tri_indices: &[[usize; 3]]) -> Option<Self> {
        let mut tris = Vec::with_capacity(tri_indices.len());
        let mut gx0 = f64::INFINITY;
        let mut gx1 = f64::NEG_INFINITY;
        let mut gy0 = f64::INFINITY;
        let mut gy1 = f64::NEG_INFINITY;
        for &[ia, ib, ic] in tri_indices {
            if ia >= verts.len() || ib >= verts.len() || ic >= verts.len() {
                continue;
            }
            let p0 = verts[ia];
            let p1 = verts[ib];
            let p2 = verts[ic];
            let denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1]);
            if denom.abs() <= 1e-12 {
                continue;
            }
            let min_x = p0[0].min(p1[0]).min(p2[0]);
            let max_x = p0[0].max(p1[0]).max(p2[0]);
            let min_y = p0[1].min(p1[1]).min(p2[1]);
            let max_y = p0[1].max(p1[1]).max(p2[1]);
            gx0 = gx0.min(min_x);
            gx1 = gx1.max(max_x);
            gy0 = gy0.min(min_y);
            gy1 = gy1.max(max_y);
            tris.push(TinTri { p0, p1, p2, denom, min_x, max_x, min_y, max_y });
        }
        if tris.is_empty() {
            return None;
        }
        let side = ((tris.len() as f64).sqrt().ceil() as usize).clamp(4, 128);
        let span_x = (gx1 - gx0).max(1e-3);
        let span_y = (gy1 - gy0).max(1e-3);
        let inv_cell_x = (side as f64) / span_x;
        let inv_cell_y = (side as f64) / span_y;
        let mut cells = vec![Vec::new(); side * side];
        for (ti, t) in tris.iter().enumerate() {
            let ix0 = (((t.min_x - gx0) * inv_cell_x).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            let ix1 = (((t.max_x - gx0) * inv_cell_x).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            let iy0 = (((t.min_y - gy0) * inv_cell_y).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            let iy1 = (((t.max_y - gy0) * inv_cell_y).floor() as isize).clamp(0, (side - 1) as isize) as usize;
            for iy in iy0..=iy1 {
                for ix in ix0..=ix1 {
                    cells[iy * side + ix].push(ti);
                }
            }
        }
        Some(Self { tris, min_x: gx0, min_y: gy0, inv_cell_x, inv_cell_y, nx: side, ny: side, cells })
    }

    #[inline]
    fn sample_z(&self, x: f64, y: f64) -> Option<f64> {
        let fx = (x - self.min_x) * self.inv_cell_x;
        let fy = (y - self.min_y) * self.inv_cell_y;
        if fx < -1e-4 || fy < -1e-4 || fx > (self.nx as f64) + 1e-4 || fy > (self.ny as f64) + 1e-4 {
            return None;
        }
        let ix = (fx.floor() as isize).clamp(0, (self.nx - 1) as isize) as usize;
        let iy = (fy.floor() as isize).clamp(0, (self.ny - 1) as isize) as usize;
        for &ti in &self.cells[iy * self.nx + ix] {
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

    #[inline]
    fn is_buried(&self, corners: &[[f64; 3]]) -> bool {
        let mut checked = 0usize;
        for p in corners {
            match self.sample_z(p[0], p[1]) {
                Some(gz) if p[2] < gz - 0.05 => checked += 1,
                _ => return false,
            }
        }
        checked > 0
    }
}

fn ear_clip_triangulate(pts: &[[f64; 3]]) -> Vec<[usize; 3]> {
    if pts.len() < 3 {
        return Vec::new();
    }
    let mut ring: Vec<usize> = Vec::with_capacity(pts.len());
    for i in 0..pts.len() {
        let p = pts[i];
        if let Some(&last) = ring.last() {
            let prev = pts[last];
            if (p[0] - prev[0]).hypot(p[1] - prev[1]) <= 1e-7 {
                continue;
            }
        }
        ring.push(i);
    }
    while ring.len() > 2 {
        let first = pts[ring[0]];
        let last = pts[*ring.last().unwrap()];
        if (first[0] - last[0]).hypot(first[1] - last[1]) <= 1e-7 {
            ring.pop();
        } else {
            break;
        }
    }
    let n = ring.len();
    if n < 3 {
        return Vec::new();
    }
    if n == 3 {
        return vec![[ring[0], ring[1], ring[2]]];
    }
    let mut area2 = 0.0_f64;
    for i in 0..n {
        let a = pts[ring[i]];
        let b = pts[ring[(i + 1) % n]];
        area2 += a[0] * b[1] - b[0] * a[1];
    }
    let mut idx: Vec<usize> = if area2 >= 0.0 { ring } else { ring.into_iter().rev().collect() };
    let cross2 = |a: [f64; 3], b: [f64; 3], c: [f64; 3]| -> f64 {
        (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    };
    let in_tri = |p: [f64; 3], a: [f64; 3], b: [f64; 3], c: [f64; 3]| -> bool {
        cross2(a, b, p) >= -1e-9 && cross2(b, c, p) >= -1e-9 && cross2(c, a, p) >= -1e-9
    };
    let mut tris = Vec::with_capacity(n - 2);
    let mut guard = n * n + 10;
    while idx.len() > 3 && guard > 0 {
        guard -= 1;
        let mut clipped = false;
        let m = idx.len();
        for pass in 0..2 {
            if clipped {
                break;
            }
            let min_cross = if pass == 0 { 1e-9 } else { -1e-9 };
            for i in 0..m {
                let ia = idx[(i + m - 1) % m];
                let ib = idx[i];
                let ic = idx[(i + 1) % m];
                let (a, b, c) = (pts[ia], pts[ib], pts[ic]);
                let cr = cross2(a, b, c);
                if cr <= min_cross {
                    continue;
                }
                let mut has_inside = false;
                for &ij in &idx {
                    if ij == ia || ij == ib || ij == ic {
                        continue;
                    }
                    if in_tri(pts[ij], a, b, c) {
                        has_inside = true;
                        break;
                    }
                }
                if !has_inside {
                    if cr > 1e-12 {
                        tris.push([ia, ib, ic]);
                    }
                    idx.remove(i);
                    clipped = true;
                    break;
                }
            }
        }
        if !clipped {
            break;
        }
    }
    if idx.len() == 3 {
        tris.push([idx[0], idx[1], idx[2]]);
    }
    tris
}

#[inline]
fn pack_quad_f32(c0: [f64; 3], c1: [f64; 3], c2: [f64; 3], c3: [f64; 3], meta: [f32; 4]) -> [f32; 16] {
    [
        c0[0] as f32, c0[1] as f32, c0[2] as f32,
        c1[0] as f32, c1[1] as f32, c1[2] as f32,
        c2[0] as f32, c2[1] as f32, c2[2] as f32,
        c3[0] as f32, c3[1] as f32, c3[2] as f32,
        meta[0], meta[1], meta[2], meta[3],
    ]
}

/// Pre-pack 10,000+ PV tables into little-endian Float32 WebGL2 instance buffers with DEM burial culling.
///
/// Input `tables`: `Vec<(corners: Vec<[f64; 3]>, is_tracker: f32, shade: f32, group: f32, grading_m: f32)>`.
/// Returns `(inst_bytes, shd_quad_bytes, extra_shd_bytes, inst_count, shd_quad_count, extra_shd_count, buried_count)`.
#[pyfunction]
#[pyo3(signature = (tables, terrain_verts, terrain_tris))]
#[allow(clippy::type_complexity)]
pub fn pack_webgl_instances_rs<'py>(
    py: Python<'py>,
    tables: Vec<(Vec<[f64; 3]>, f32, f32, f32, f32)>,
    terrain_verts: Vec<[f64; 3]>,
    terrain_tris: Vec<[usize; 3]>,
) -> PyResult<(Bound<'py, PyBytes>, Bound<'py, PyBytes>, Bound<'py, PyBytes>, usize, usize, usize, usize)> {
    let (inst_b, shd_b, extra_b, inst_n, shd_n, extra_n, buried_n) = py.allow_threads(move || {
        let grid = TinGrid::build(&terrain_verts, &terrain_tris);
        let per_tbl: Vec<(Vec<[f32; 16]>, Vec<[f32; 16]>, Vec<[f32; 16]>, bool)> = tables
            .par_iter()
            .map(|(cs, is_trk, shd, grp, gr_m)| {
                if cs.len() < 3 {
                    return (Vec::new(), Vec::new(), Vec::new(), false);
                }
                let meta = [*is_trk, *shd, *grp, *gr_m];
                let buried = grid.as_ref().is_some_and(|g| g.is_buried(cs));
                let mut i_out = Vec::new();
                let mut s_out = Vec::new();
                let mut e_out = Vec::new();
                if cs.len() == 4 {
                    let q = pack_quad_f32(cs[0], cs[1], cs[2], cs[3], meta);
                    i_out.push(q);
                    if !buried {
                        s_out.push(q);
                    }
                } else {
                    for [ia, ib, ic] in ear_clip_triangulate(cs) {
                        let (p0, p1, p2) = (cs[ia], cs[ib], cs[ic]);
                        i_out.push(pack_quad_f32(p0, p1, p2, p2, meta));
                        if !buried {
                            e_out.push(pack_quad_f32(p0, p1, p2, p2, [0.0; 4]));
                        }
                    }
                }
                (i_out, s_out, e_out, buried)
            })
            .collect();

        let mut inst_n = 0usize;
        let mut shd_n = 0usize;
        let mut extra_n = 0usize;
        let mut buried_n = 0usize;
        for (i_v, s_v, e_v, bur) in &per_tbl {
            inst_n += i_v.len();
            shd_n += s_v.len();
            extra_n += e_v.len();
            if *bur {
                buried_n += 1;
            }
        }
        let mut inst_bytes = Vec::with_capacity(inst_n * 64);
        let mut shd_bytes = Vec::with_capacity(shd_n * 64);
        let mut extra_bytes = Vec::with_capacity(extra_n * 64);
        for (i_v, s_v, e_v, _) in per_tbl {
            for q in i_v {
                for f in q {
                    inst_bytes.extend_from_slice(&f.to_le_bytes());
                }
            }
            for q in s_v {
                for f in q {
                    shd_bytes.extend_from_slice(&f.to_le_bytes());
                }
            }
            for q in e_v {
                for f in q {
                    extra_bytes.extend_from_slice(&f.to_le_bytes());
                }
            }
        }
        (inst_bytes, shd_bytes, extra_bytes, inst_n, shd_n, extra_n, buried_n)
    });

    Ok((
        PyBytes::new(py, &inst_b),
        PyBytes::new(py, &shd_b),
        PyBytes::new(py, &extra_b),
        inst_n,
        shd_n,
        extra_n,
        buried_n,
    ))
}
