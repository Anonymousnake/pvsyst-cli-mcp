//! Rust 2D Polygon Offset, Exact Boolean Clipping (Intersection / Difference / Union),
//! and Spatial-Grid Parallel Full-Site General-Arrangement (GA) Clash & Setback Audit (v0.35.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact parity with pure-Python fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::collections::{BTreeMap, HashMap};

const EPS: f64 = 1e-9;

#[derive(Clone, Copy, Debug)]
struct P2(f64, f64);

impl P2 {
    #[inline] fn sub(self, o: Self) -> Self { Self(self.0 - o.0, self.1 - o.1) }
    #[inline] fn add(self, o: Self) -> Self { Self(self.0 + o.0, self.1 + o.1) }
    #[inline] fn scale(self, s: f64) -> Self { Self(self.0 * s, self.1 * s) }
    #[inline] fn dot(self, o: Self) -> f64 { self.0 * o.0 + self.1 * o.1 }
    #[inline] fn cross(self, o: Self) -> f64 { self.0 * o.1 - self.1 * o.0 }
    #[inline] fn len(self) -> f64 { self.0.hypot(self.1) }
}

#[inline]
fn signed_area(pts: &[P2]) -> f64 {
    let n = pts.len();
    if n < 3 { return 0.0; }
    let mut s = 0.0;
    for i in 0..n {
        let a = pts[i];
        let b = pts[(i + 1) % n];
        s += a.0 * b.1 - b.0 * a.1;
    }
    0.5 * s
}

fn clean_ccw(raw: &[[f64; 2]]) -> Vec<P2> {
    let mut clean: Vec<P2> = Vec::with_capacity(raw.len());
    for &[x, y] in raw {
        let p = P2(x, y);
        if clean.last().map_or(true, |q| p.sub(*q).len() > 1e-7) {
            clean.push(p);
        }
    }
    while clean.len() > 1 && clean[0].sub(*clean.last().unwrap()).len() <= 1e-7 {
        clean.pop();
    }
    if clean.len() >= 3 {
        let mut filt: Vec<P2> = Vec::with_capacity(clean.len());
        let m = clean.len();
        for i in 0..m {
            let a = clean[(i + m - 1) % m];
            let b = clean[i];
            let c = clean[(i + 1) % m];
            let ab = b.sub(a);
            let bc = c.sub(b);
            let scale = (ab.len() * bc.len()).max(1.0);
            if ab.cross(bc).abs() <= 1e-9 * scale && ab.dot(bc) > 0.0 {
                continue;
            }
            filt.push(b);
        }
        if filt.len() >= 3 {
            clean = filt;
        }
    }
    if signed_area(&clean) < 0.0 {
        clean.reverse();
    }
    clean
}

#[inline]
fn pt_seg_dist(p: P2, a: P2, b: P2) -> f64 {
    let ab = b.sub(a);
    let l2 = ab.dot(ab);
    if l2 <= 1e-18 {
        return p.sub(a).len();
    }
    let t = (p.sub(a).dot(ab) / l2).clamp(0.0, 1.0);
    p.sub(a.add(ab.scale(t))).len()
}

#[inline]
fn segs_intersect(a: P2, b: P2, c: P2, d: P2) -> bool {
    if a.0.max(b.0) < c.0.min(d.0) - EPS
        || c.0.max(d.0) < a.0.min(b.0) - EPS
        || a.1.max(b.1) < c.1.min(d.1) - EPS
        || c.1.max(d.1) < a.1.min(b.1) - EPS
    {
        return false;
    }
    let ab = b.sub(a);
    let c1 = ab.cross(c.sub(a));
    let c2 = ab.cross(d.sub(a));
    let cd = d.sub(c);
    let c3 = cd.cross(a.sub(c));
    let c4 = cd.cross(b.sub(c));
    if ((c1 > 0.0 && c2 < 0.0) || (c1 < 0.0 && c2 > 0.0))
        && ((c3 > 0.0 && c4 < 0.0) || (c3 < 0.0 && c4 > 0.0))
    {
        return true;
    }
    pt_seg_dist(a, c, d) <= EPS
        || pt_seg_dist(b, c, d) <= EPS
        || pt_seg_dist(c, a, b) <= EPS
        || pt_seg_dist(d, a, b) <= EPS
}

#[inline]
fn seg_seg_dist(a: P2, b: P2, c: P2, d: P2) -> f64 {
    if segs_intersect(a, b, c, d) {
        return 0.0;
    }
    pt_seg_dist(a, c, d)
        .min(pt_seg_dist(b, c, d))
        .min(pt_seg_dist(c, a, b))
        .min(pt_seg_dist(d, a, b))
}

#[inline]
fn point_in_poly(p: P2, poly: &[P2]) -> bool {
    let n = poly.len();
    if n < 3 { return false; }
    let mut inside = false;
    for i in 0..n {
        let a = poly[i];
        let b = poly[(i + 1) % n];
        if pt_seg_dist(p, a, b) <= 1e-7 {
            return true;
        }
        if (a.1 > p.1) != (b.1 > p.1) && p.0 < a.0 + (p.1 - a.1) * (b.0 - a.0) / (b.1 - a.1) {
            inside = !inside;
        }
    }
    inside
}

#[inline]
fn poly_poly_dist(a: &[P2], b: &[P2]) -> f64 {
    if a.is_empty() || b.is_empty() {
        return f64::INFINITY;
    }
    let na = a.len();
    let nb = b.len();
    for i in 0..na {
        let a0 = a[i];
        let a1 = a[(i + 1) % na];
        for j in 0..nb {
            if segs_intersect(a0, a1, b[j], b[(j + 1) % nb]) {
                return 0.0;
            }
        }
    }
    if point_in_poly(a[0], b) || point_in_poly(b[0], a) {
        return 0.0;
    }
    let mut best = f64::INFINITY;
    for i in 0..na {
        let a0 = a[i];
        let a1 = a[(i + 1) % na];
        for j in 0..nb {
            let d = seg_seg_dist(a0, a1, b[j], b[(j + 1) % nb]);
            if d < best {
                best = d;
            }
        }
    }
    best
}

#[inline]
fn poly_seg_dist(poly: &[P2], s0: P2, s1: P2) -> f64 {
    if poly.is_empty() { return f64::INFINITY; }
    if point_in_poly(s0, poly) || point_in_poly(s1, poly) {
        return 0.0;
    }
    let n = poly.len();
    let mut best = f64::INFINITY;
    for i in 0..n {
        let d = seg_seg_dist(poly[i], poly[(i + 1) % n], s0, s1);
        if d <= 0.0 {
            return 0.0;
        }
        if d < best {
            best = d;
        }
    }
    best
}

#[inline]
fn pt_in_tri(p: P2, a: P2, b: P2, c: P2) -> bool {
    b.sub(a).cross(p.sub(a)) >= -1e-9
        && c.sub(b).cross(p.sub(b)) >= -1e-9
        && a.sub(c).cross(p.sub(c)) >= -1e-9
}

/// Ear-clipping triangulation of a simple CCW polygon.
fn ear_clip(pts: &[P2]) -> Vec<[P2; 3]> {
    let n = pts.len();
    if n < 3 { return Vec::new(); }
    if n == 3 { return vec![[pts[0], pts[1], pts[2]]]; }
    let mut rem: Vec<usize> = (0..n).collect();
    let mut tris: Vec<[P2; 3]> = Vec::with_capacity(n - 2);
    let mut guard = n * n * 2;
    let mut idx = 0usize;
    while rem.len() > 3 && guard > 0 {
        guard -= 1;
        let m = rem.len();
        let ip = rem[(idx + m - 1) % m];
        let ic = rem[idx % m];
        let inx = rem[(idx + 1) % m];
        let (a, b, c) = (pts[ip], pts[ic], pts[inx]);
        if b.sub(a).cross(c.sub(a)) > 1e-9 {
            let mut has_inside = false;
            for &k in &rem {
                if k != ip && k != ic && k != inx && pt_in_tri(pts[k], a, b, c) {
                    has_inside = true;
                    break;
                }
            }
            if !has_inside {
                tris.push([a, b, c]);
                rem.remove(idx % m);
                idx %= rem.len();
                continue;
            }
        }
        idx = (idx + 1) % m;
    }
    if rem.len() == 3 {
        tris.push([pts[rem[0]], pts[rem[1]], pts[rem[2]]]);
    }
    tris
}

/// Split a convex CCW polygon by directed line `a -> b`:
/// returns `(left_or_on_side, right_or_on_side)`.
fn split_convex_by_line(poly: &[P2], a: P2, b: P2) -> (Vec<P2>, Vec<P2>) {
    if poly.len() < 3 {
        return (Vec::new(), Vec::new());
    }
    let ab = b.sub(a);
    let n = poly.len();
    let mut left = Vec::with_capacity(n + 1);
    let mut right = Vec::with_capacity(n + 1);
    let mut prev = poly[n - 1];
    let mut prev_d = ab.cross(prev.sub(a));
    for &cur in poly {
        let cur_d = ab.cross(cur.sub(a));
        let prev_l = prev_d >= -1e-10;
        let cur_l = cur_d >= -1e-10;
        if prev_l != cur_l {
            let denom = prev_d - cur_d;
            let t = if denom.abs() > 1e-18 { (prev_d / denom).clamp(0.0, 1.0) } else { 0.5 };
            let inter = prev.add(cur.sub(prev).scale(t));
            left.push(inter);
            right.push(inter);
        }
        if cur_l {
            left.push(cur);
        } else {
            right.push(cur);
        }
        prev = cur;
        prev_d = cur_d;
    }
    let clean_piece = |v: Vec<P2>| -> Vec<P2> {
        let mut out: Vec<P2> = Vec::with_capacity(v.len());
        for p in v {
            if out.last().map_or(true, |q| p.sub(*q).len() > 1e-7) {
                out.push(p);
            }
        }
        while out.len() > 1 && out[0].sub(*out.last().unwrap()).len() <= 1e-7 {
            out.pop();
        }
        if out.len() >= 3 && signed_area(&out) > 1e-9 { out } else { Vec::new() }
    };
    (clean_piece(left), clean_piece(right))
}

fn clip_convex_against_tri_intersection(poly: &[P2], tri: [P2; 3]) -> Vec<P2> {
    let mut cur = poly.to_vec();
    for i in 0..3 {
        let (inside, _) = split_convex_by_line(&cur, tri[i], tri[(i + 1) % 3]);
        if inside.len() < 3 {
            return Vec::new();
        }
        cur = inside;
    }
    cur
}

fn subtract_tri_from_convex(poly: &[P2], tri: [P2; 3]) -> Vec<Vec<P2>> {
    let mut outside_pieces: Vec<Vec<P2>> = Vec::new();
    let mut rem = poly.to_vec();
    for i in 0..3 {
        let (inside, outside) = split_convex_by_line(&rem, tri[i], tri[(i + 1) % 3]);
        if outside.len() >= 3 {
            outside_pieces.push(outside);
        }
        if inside.len() < 3 {
            return outside_pieces;
        }
        rem = inside;
    }
    outside_pieces
}

#[inline]
fn aabb_of(pts: &[P2]) -> [f64; 4] {
    let (mut x0, mut y0, mut x1, mut y1) = (f64::INFINITY, f64::INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY);
    for p in pts {
        x0 = x0.min(p.0); y0 = y0.min(p.1);
        x1 = x1.max(p.0); y1 = y1.max(p.1);
    }
    [x0, y0, x1, y1]
}

#[inline]
fn aabb_overlap(a: [f64; 4], b: [f64; 4], pad: f64) -> bool {
    !(a[2] + pad < b[0] || b[2] + pad < a[0] || a[3] + pad < b[1] || b[3] + pad < a[1])
}

/// Extract clean merged boundary loops from a set of non-overlapping CCW convex pieces
/// by canceling oppositely directed shared edges (with T-junction splitting on shared collinear edges).
fn stitch_convex_pieces_to_loops(pieces: &[Vec<P2>]) -> Vec<Vec<[f64; 2]>> {
    if pieces.is_empty() {
        return Vec::new();
    }
    const Q: f64 = 1e5;
    let qpt = |p: P2| -> (i64, i64) { ((p.0 * Q).round() as i64, (p.1 * Q).round() as i64) };

    // Collect all unique quantized vertices for T-junction splitting
    let mut all_verts: Vec<P2> = Vec::new();
    let mut seen_v: HashMap<(i64, i64), usize> = HashMap::new();
    for pc in pieces {
        for &p in pc {
            let k = qpt(p);
            if let std::collections::hash_map::Entry::Vacant(e) = seen_v.entry(k) {
                e.insert(all_verts.len());
                all_verts.push(p);
            }
        }
    }

    // Split each piece edge at any vertex lying strictly on its interior so shared T-junctions match
    let mut edge_counts: HashMap<((i64, i64), (i64, i64)), i32> = HashMap::new();
    let mut coord_map: HashMap<(i64, i64), P2> = HashMap::new();
    for pc in pieces {
        let m = pc.len();
        for i in 0..m {
            let a = pc[i];
            let b = pc[(i + 1) % m];
            let ab = b.sub(a);
            let l2 = ab.dot(ab);
            if l2 <= 1e-14 { continue; }
            let len = l2.sqrt();
            let (xmin, xmax) = (a.0.min(b.0) - 1e-4, a.0.max(b.0) + 1e-4);
            let (ymin, ymax) = (a.1.min(b.1) - 1e-4, a.1.max(b.1) + 1e-4);
            let mut splits: Vec<(f64, P2)> = vec![(0.0, a), (1.0, b)];
            for &v in &all_verts {
                if v.0 < xmin || v.0 > xmax || v.1 < ymin || v.1 > ymax { continue; }
                let av = v.sub(a);
                let t = av.dot(ab) / l2;
                if t > 1e-6 && t < 1.0 - 1e-6 && (ab.cross(av).abs() / len) <= 2e-5 {
                    splits.push((t, v));
                }
            }
            splits.sort_by(|x, y| x.0.total_cmp(&y.0));
            for w in splits.windows(2) {
                let ka = qpt(w[0].1);
                let kb = qpt(w[1].1);
                if ka == kb { continue; }
                coord_map.entry(ka).or_insert(w[0].1);
                coord_map.entry(kb).or_insert(w[1].1);
                if let Some(rc) = edge_counts.get_mut(&(kb, ka)) {
                    if *rc > 0 {
                        *rc -= 1;
                        continue;
                    }
                }
                *edge_counts.entry((ka, kb)).or_insert(0) += 1;
            }
        }
    }

    // Build adjacency of surviving directed boundary half-edges
    let mut adj: BTreeMap<(i64, i64), Vec<(i64, i64)>> = BTreeMap::new();
    for ((u, v), cnt) in edge_counts {
        for _ in 0..cnt {
            adj.entry(u).or_default().push(v);
        }
    }
    for nbrs in adj.values_mut() {
        nbrs.sort();
    }

    let mut loops: Vec<Vec<[f64; 2]>> = Vec::new();
    loop {
        let start = match adj.iter().find(|(_, vs)| !vs.is_empty()).map(|(k, _)| *k) {
            Some(k) => k,
            None => break,
        };
        let mut chain: Vec<(i64, i64)> = vec![start];
        let mut cur = start;
        let mut prev_dir = P2(1.0, 0.0);
        for _ in 0..10000 {
            let next_opt = adj.get_mut(&cur).and_then(|vs| {
                if vs.is_empty() { return None; }
                if vs.len() == 1 { return Some(vs.remove(0)); }
                // Pick leftmost turn (largest CCW interior angle) so touching-corner loops stay separate simple rings
                let pc = coord_map[&cur];
                let mut best_i = 0usize;
                let mut best_ang = f64::NEG_INFINITY;
                for (i, &cand) in vs.iter().enumerate() {
                    let d = coord_map[&cand].sub(pc);
                    let ang = prev_dir.cross(d).atan2(prev_dir.dot(d));
                    if ang > best_ang {
                        best_ang = ang;
                        best_i = i;
                    }
                }
                Some(vs.remove(best_i))
            });
            let Some(nxt) = next_opt else { break; };
            prev_dir = coord_map[&nxt].sub(coord_map[&cur]);
            if nxt == start {
                break;
            }
            chain.push(nxt);
            cur = nxt;
        }
        if chain.len() >= 3 {
            let pts: Vec<P2> = chain.iter().map(|k| coord_map[k]).collect();
            let simplified = clean_ccw_preserve_sign(&pts);
            if simplified.len() >= 3 && signed_area(&simplified).abs() > 1e-6 {
                loops.push(simplified.into_iter().map(|p| [p.0, p.1]).collect());
            }
        }
    }
    // Sort deterministically by descending area (outer boundaries first, then holes if any)
    loops.sort_by(|a, b| {
        let pa: Vec<P2> = a.iter().map(|&[x, y]| P2(x, y)).collect();
        let pb: Vec<P2> = b.iter().map(|&[x, y]| P2(x, y)).collect();
        signed_area(&pb).abs().total_cmp(&signed_area(&pa).abs())
    });
    loops
}

fn clean_ccw_preserve_sign(pts: &[P2]) -> Vec<P2> {
    let m = pts.len();
    if m < 3 { return pts.to_vec(); }
    let mut filt: Vec<P2> = Vec::with_capacity(m);
    for i in 0..m {
        let a = pts[(i + m - 1) % m];
        let b = pts[i];
        let c = pts[(i + 1) % m];
        let ab = b.sub(a);
        let bc = c.sub(b);
        let scale = (ab.len() * bc.len()).max(1.0);
        if ab.cross(bc).abs() <= 1e-8 * scale && ab.dot(bc) > 0.0 {
            continue;
        }
        filt.push(b);
    }
    if filt.len() >= 3 { filt } else { pts.to_vec() }
}

/// 2D polygon inward/outward offset (`delta_m > 0` expands outward, `delta_m < 0` insets inward)
/// with miter-limit beveling and self-intersection collapse detection.
#[pyfunction]
#[pyo3(signature = (polygon, delta_m, miter_limit=4.0))]
pub fn offset_polygon_2d_rs(
    polygon: Vec<[f64; 2]>,
    delta_m: f64,
    miter_limit: f64,
) -> PyResult<Vec<[f64; 2]>> {
    if polygon.len() < 3 {
        return Err(PyValueError::new_err("polygon must have at least 3 vertices"));
    }
    for &[x, y] in &polygon {
        if !x.is_finite() || !y.is_finite() {
            return Err(PyValueError::new_err("polygon vertices must be finite"));
        }
    }
    if !delta_m.is_finite() {
        return Err(PyValueError::new_err("delta_m must be finite"));
    }
    if !miter_limit.is_finite() || miter_limit < 1.0 {
        return Err(PyValueError::new_err("miter_limit must be finite and >= 1.0"));
    }

    let ccw = clean_ccw(&polygon);
    if ccw.len() < 3 || signed_area(&ccw) <= 1e-9 {
        return Ok(Vec::new());
    }
    if delta_m.abs() <= 1e-9 {
        return Ok(ccw.into_iter().map(|p| [p.0, p.1]).collect());
    }

    // Shift to centroid for UTM numerical stability
    let inv_n = 1.0 / (ccw.len() as f64);
    let cx = ccw.iter().map(|p| p.0).sum::<f64>() * inv_n;
    let cy = ccw.iter().map(|p| p.1).sum::<f64>() * inv_n;
    let pts: Vec<P2> = ccw.iter().map(|p| P2(p.0 - cx, p.1 - cy)).collect();
    let n = pts.len();

    // Compute unit outward edge normals for CCW polygon: outward normal of edge (dx, dy) is (dy, -dx)/len
    let mut normals: Vec<P2> = Vec::with_capacity(n);
    for i in 0..n {
        let e = pts[(i + 1) % n].sub(pts[i]);
        let l = e.len().max(1e-12);
        normals.push(P2(e.1 / l, -e.0 / l));
    }

    let mut out: Vec<P2> = Vec::with_capacity(n * 2);
    for i in 0..n {
        let n_prev = normals[(i + n - 1) % n];
        let n_cur = normals[i];
        let p = pts[i];
        let denom = 1.0 + n_prev.dot(n_cur);
        let bis = n_prev.add(n_cur);
        // Check if corner is convex relative to offset direction (delta * cross > 0)
        let is_outer_corner = delta_m * n_prev.cross(n_cur) > 0.0;
        if denom > 1e-8 {
            let miter_len = (2.0 / denom).sqrt();
            if is_outer_corner && miter_len > miter_limit {
                // Bevel sharp outer spike cleanly at miter limit
                let p1 = p.add(n_prev.scale(delta_m));
                let p2 = p.add(n_cur.scale(delta_m));
                out.push(p1);
                out.push(p2);
            } else {
                let shift = bis.scale(delta_m / denom);
                out.push(p.add(shift));
            }
        } else {
            out.push(p.add(n_prev.scale(delta_m)));
            out.push(p.add(n_cur.scale(delta_m)));
        }
    }

    let has_self_inter = |ring: &[P2]| -> bool {
        let m = ring.len();
        for i in 0..m {
            for j in (i + 2)..m {
                if i == 0 && j == m - 1 { continue; }
                if segs_intersect(ring[i], ring[(i + 1) % m], ring[j], ring[(j + 1) % m]) {
                    return true;
                }
            }
        }
        false
    };
    let mut needs_boolean = signed_area(&out) <= 1e-6 || has_self_inter(&out);
    if !needs_boolean && out.len() == n {
        for i in 0..n {
            let e_old = pts[(i + 1) % n].sub(pts[i]);
            let e_new = out[(i + 1) % n].sub(out[i]);
            if e_old.dot(e_new) <= 0.0 {
                needs_boolean = true;
                break;
            }
        }
    }

    if needs_boolean {
        // Exact boolean strip fallback for concave local collapse (inward) or notch merging (outward)
        let d_abs = delta_m.abs();
        let make_cap = |center: P2, r: f64| -> Vec<P2> {
            let mut poly = Vec::with_capacity(8);
            for k in 0..8 {
                let ang = (k as f64) * std::f64::consts::FRAC_PI_4;
                poly.push(P2(center.0 + r * ang.cos(), center.1 + r * ang.sin()));
            }
            poly
        };
        if delta_m < 0.0 {
            let mut cur_pieces: Vec<Vec<P2>> = ear_clip(&pts).into_iter().map(|t| t.to_vec()).collect();
            let mut cutouts: Vec<[P2; 3]> = Vec::new();
            for i in 0..n {
                let a = pts[i];
                let b = pts[(i + 1) % n];
                let ni = normals[i]; // outward normal; inward is -ni
                let a_in = a.add(ni.scale(-d_abs));
                let b_in = b.add(ni.scale(-d_abs));
                cutouts.push([a, b, b_in]);
                cutouts.push([a, b_in, a_in]);
                // Add reflex-vertex circular-bevel cap so concave corners keep exact >= d_abs clearance
                let n_prev = normals[(i + n - 1) % n];
                if n_prev.cross(ni) < -1e-6 {
                    for t in ear_clip(&make_cap(a, d_abs)) {
                        cutouts.push(t);
                    }
                }
            }
            for tc in cutouts {
                let bb_c = aabb_of(&tc);
                let mut next_pieces: Vec<Vec<P2>> = Vec::new();
                for pc in cur_pieces {
                    if !aabb_overlap(aabb_of(&pc), bb_c, 1e-7) {
                        next_pieces.push(pc);
                    } else {
                        next_pieces.extend(subtract_tri_from_convex(&pc, tc));
                    }
                }
                cur_pieces = next_pieces;
                if cur_pieces.is_empty() { break; }
            }
            let loops = stitch_convex_pieces_to_loops(&cur_pieces);
            return Ok(loops.into_iter().next().map_or_else(Vec::new, |lp| {
                lp.into_iter().map(|[x, y]| [x + cx, y + cy]).collect()
            }));
        } else {
            let mut pieces: Vec<Vec<P2>> = ear_clip(&pts).into_iter().map(|t| t.to_vec()).collect();
            let mut add_tris: Vec<[P2; 3]> = Vec::new();
            for i in 0..n {
                let a = pts[i];
                let b = pts[(i + 1) % n];
                let ni = normals[i];
                let a_out = a.add(ni.scale(d_abs));
                let b_out = b.add(ni.scale(d_abs));
                add_tris.push([a, a_out, b_out]);
                add_tris.push([a, b_out, b]);
                let n_prev = normals[(i + n - 1) % n];
                if n_prev.cross(ni) > 1e-6 {
                    for t in ear_clip(&make_cap(a, d_abs)) {
                        add_tris.push(t);
                    }
                }
            }
            for tc in add_tris {
                let mut cur_add: Vec<Vec<P2>> = vec![tc.to_vec()];
                for existing in &pieces {
                    let bb_e = aabb_of(existing);
                    let mut next_add: Vec<Vec<P2>> = Vec::new();
                    for pc in cur_add {
                        if !aabb_overlap(aabb_of(&pc), bb_e, 1e-7) {
                            next_add.push(pc);
                        } else {
                            let mut sub_cur = vec![pc];
                            for k in 1..(existing.len() - 1) {
                                let te = [existing[0], existing[k], existing[k + 1]];
                                let bb_t = aabb_of(&te);
                                let mut sub_nxt = Vec::new();
                                for sp in sub_cur {
                                    if !aabb_overlap(aabb_of(&sp), bb_t, 1e-7) {
                                        sub_nxt.push(sp);
                                    } else {
                                        sub_nxt.extend(subtract_tri_from_convex(&sp, te));
                                    }
                                }
                                sub_cur = sub_nxt;
                                if sub_cur.is_empty() { break; }
                            }
                            next_add.extend(sub_cur);
                        }
                    }
                    cur_add = next_add;
                    if cur_add.is_empty() { break; }
                }
                pieces.extend(cur_add);
            }
            let loops = stitch_convex_pieces_to_loops(&pieces);
            return Ok(loops.into_iter().next().map_or_else(Vec::new, |lp| {
                lp.into_iter().map(|[x, y]| [x + cx, y + cy]).collect()
            }));
        }
    }

    Ok(out.into_iter().map(|p| [p.0 + cx, p.1 + cy]).collect())
}

/// Exact 2D polygon Boolean clipping (`"intersection"`, `"difference"`, `"union"`)
/// via ear-clipping + exact convex half-plane clipping + shared-edge boundary stitching.
///
/// Returns `(result_polygons, total_area_m2)`.
#[pyfunction]
#[pyo3(signature = (subject, clip, mode="difference"))]
#[allow(clippy::type_complexity)]
pub fn clip_polygon_2d_rs(
    subject: Vec<[f64; 2]>,
    clip: Vec<[f64; 2]>,
    mode: &str,
) -> PyResult<(Vec<Vec<[f64; 2]>>, f64)> {
    if mode != "intersection" && mode != "difference" && mode != "union" {
        return Err(PyValueError::new_err("mode must be 'intersection', 'difference', or 'union'"));
    }
    for &[x, y] in subject.iter().chain(clip.iter()) {
        if !x.is_finite() || !y.is_finite() {
            return Err(PyValueError::new_err("polygon vertices must be finite"));
        }
    }
    let subj = clean_ccw(&subject);
    let clp = clean_ccw(&clip);
    if subj.len() < 3 || signed_area(&subj) <= 1e-9 {
        if mode == "union" && clp.len() >= 3 && signed_area(&clp) > 1e-9 {
            let a = signed_area(&clp);
            return Ok((vec![clp.into_iter().map(|p| [p.0, p.1]).collect()], a));
        }
        return Ok((Vec::new(), 0.0));
    }
    if clp.len() < 3 || signed_area(&clp) <= 1e-9 {
        if mode == "intersection" {
            return Ok((Vec::new(), 0.0));
        }
        let a = signed_area(&subj);
        return Ok((vec![subj.into_iter().map(|p| [p.0, p.1]).collect()], a));
    }

    // Shift by subject centroid for UTM coordinate stability
    let inv_n = 1.0 / (subj.len() as f64);
    let cx = subj.iter().map(|p| p.0).sum::<f64>() * inv_n;
    let cy = subj.iter().map(|p| p.1).sum::<f64>() * inv_n;
    let subj_s: Vec<P2> = subj.iter().map(|p| P2(p.0 - cx, p.1 - cy)).collect();
    let clp_s: Vec<P2> = clp.iter().map(|p| P2(p.0 - cx, p.1 - cy)).collect();

    let bb_s = aabb_of(&subj_s);
    let bb_c = aabb_of(&clp_s);
    if !aabb_overlap(bb_s, bb_c, 1e-7) {
        return match mode {
            "intersection" => Ok((Vec::new(), 0.0)),
            "difference" => Ok((vec![subj.into_iter().map(|p| [p.0, p.1]).collect()], signed_area(&subj_s))),
            _ => {
                let a_s = signed_area(&subj_s);
                let a_c = signed_area(&clp_s);
                let p_s: Vec<[f64; 2]> = subj.into_iter().map(|p| [p.0, p.1]).collect();
                let p_c: Vec<[f64; 2]> = clp.into_iter().map(|p| [p.0, p.1]).collect();
                let ordered = if a_c > a_s { vec![p_c, p_s] } else { vec![p_s, p_c] };
                Ok((ordered, a_s + a_c))
            }
        };
    }

    let tris_s = ear_clip(&subj_s);
    let tris_c = ear_clip(&clp_s);
    let tris_c_bb: Vec<[f64; 4]> = tris_c.iter().map(|t| aabb_of(t)).collect();
    let tris_s_bb: Vec<[f64; 4]> = tris_s.iter().map(|t| aabb_of(t)).collect();

    let mut pieces: Vec<Vec<P2>> = Vec::new();
    match mode {
        "intersection" => {
            for (ti, ts) in tris_s.iter().enumerate() {
                for (tj, tc) in tris_c.iter().enumerate() {
                    if !aabb_overlap(tris_s_bb[ti], tris_c_bb[tj], 1e-7) { continue; }
                    let inter = clip_convex_against_tri_intersection(ts, *tc);
                    if inter.len() >= 3 {
                        pieces.push(inter);
                    }
                }
            }
        }
        "difference" => {
            for ts in &tris_s {
                let mut cur_pieces: Vec<Vec<P2>> = vec![ts.to_vec()];
                for (tj, tc) in tris_c.iter().enumerate() {
                    let mut next_pieces: Vec<Vec<P2>> = Vec::new();
                    for pc in cur_pieces {
                        if !aabb_overlap(aabb_of(&pc), tris_c_bb[tj], 1e-7) {
                            next_pieces.push(pc);
                        } else {
                            next_pieces.extend(subtract_tri_from_convex(&pc, *tc));
                        }
                    }
                    cur_pieces = next_pieces;
                    if cur_pieces.is_empty() { break; }
                }
                pieces.extend(cur_pieces);
            }
        }
        _ => {
            // Union = subject triangles + (clip \ subject)
            for ts in &tris_s {
                pieces.push(ts.to_vec());
            }
            for tc in &tris_c {
                let mut cur_pieces: Vec<Vec<P2>> = vec![tc.to_vec()];
                for (ti, ts) in tris_s.iter().enumerate() {
                    let mut next_pieces: Vec<Vec<P2>> = Vec::new();
                    for pc in cur_pieces {
                        if !aabb_overlap(aabb_of(&pc), tris_s_bb[ti], 1e-7) {
                            next_pieces.push(pc);
                        } else {
                            next_pieces.extend(subtract_tri_from_convex(&pc, *ts));
                        }
                    }
                    cur_pieces = next_pieces;
                    if cur_pieces.is_empty() { break; }
                }
                pieces.extend(cur_pieces);
            }
        }
    }

    let area: f64 = pieces.iter().map(|pc| signed_area(pc).max(0.0)).sum();
    let loops_shifted = stitch_convex_pieces_to_loops(&pieces);
    let loops = loops_shifted
        .into_iter()
        .map(|lp| lp.into_iter().map(|[x, y]| [x + cx, y + cy]).collect())
        .collect();
    Ok((loops, area))
}

/// Return type for `audit_site_layout_clashes_rs`:
/// `(counts_tuple, clashing_table_ids, clash_records)`
/// where `counts_tuple = (table_table, site_setback, exclusion, road, pad, trench)`
/// and each clash record is `(table_id, category_code, target_idx, measured_dist_m, required_clearance_m)`.
#[allow(clippy::type_complexity)]
pub type SiteClashAuditResult = (
    (usize, usize, usize, usize, usize, usize),
    Vec<i32>,
    Vec<(i32, u8, i32, f64, f64)>,
);

/// Spatial-grid `rayon`-parallel full-site General-Arrangement (GA) clash & clearance audit.
///
/// Category codes:
/// 0 = table_table_gap, 1 = site_boundary_setback, 2 = exclusion_zone,
/// 3 = road_corridor, 4 = equipment_pad, 5 = cable_trench.
#[pyfunction]
#[pyo3(signature = (
    table_quads,
    site_polygon=None,
    boundary_setback_m=0.0,
    exclusion_polygons=vec![],
    exclusion_clearance_m=0.0,
    road_segments=vec![],
    road_clearance_m=0.5,
    pad_boxes=vec![],
    pad_clearance_m=1.0,
    trench_segments=vec![],
    min_table_gap_m=0.2,
    max_records=500
))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn audit_site_layout_clashes_rs(
    py: Python<'_>,
    table_quads: Vec<([f64; 2], [f64; 2], [f64; 2], [f64; 2], i32)>,
    site_polygon: Option<Vec<[f64; 2]>>,
    boundary_setback_m: f64,
    exclusion_polygons: Vec<Vec<[f64; 2]>>,
    exclusion_clearance_m: f64,
    road_segments: Vec<([f64; 2], [f64; 2], f64)>,
    road_clearance_m: f64,
    pad_boxes: Vec<([f64; 2], f64, f64)>,
    pad_clearance_m: f64,
    trench_segments: Vec<([f64; 2], [f64; 2], f64)>,
    min_table_gap_m: f64,
    max_records: usize,
) -> PyResult<SiteClashAuditResult> {
    if !(boundary_setback_m.is_finite() && boundary_setback_m >= 0.0
        && exclusion_clearance_m.is_finite() && exclusion_clearance_m >= 0.0
        && road_clearance_m.is_finite() && road_clearance_m >= 0.0
        && pad_clearance_m.is_finite() && pad_clearance_m >= 0.0
        && min_table_gap_m.is_finite() && min_table_gap_m >= 0.0)
    {
        return Err(PyValueError::new_err("All clearance and setback distances must be finite and >= 0"));
    }
    for &(c0, c1, c2, c3, _) in &table_quads {
        for p in [c0, c1, c2, c3] {
            if !p[0].is_finite() || !p[1].is_finite() {
                return Err(PyValueError::new_err("Non-finite table corner coordinate"));
            }
        }
    }
    if let Some(ref sp) = site_polygon {
        if sp.len() < 3 || sp.iter().any(|p| !p[0].is_finite() || !p[1].is_finite()) {
            return Err(PyValueError::new_err("site_polygon must have >= 3 finite vertices"));
        }
    }
    for ep in &exclusion_polygons {
        if ep.len() < 3 || ep.iter().any(|p| !p[0].is_finite() || !p[1].is_finite()) {
            return Err(PyValueError::new_err("Each exclusion polygon must have >= 3 finite vertices"));
        }
    }
    for &(p0, p1, hw) in road_segments.iter().chain(trench_segments.iter()) {
        if !(p0[0].is_finite() && p0[1].is_finite() && p1[0].is_finite() && p1[1].is_finite() && hw.is_finite() && hw >= 0.0) {
            return Err(PyValueError::new_err("Segment endpoints and half-widths must be finite with half-width >= 0"));
        }
    }
    for &(c, hw, hd) in &pad_boxes {
        if !(c[0].is_finite() && c[1].is_finite() && hw.is_finite() && hd.is_finite() && hw >= 0.0 && hd >= 0.0) {
            return Err(PyValueError::new_err("Pad boxes must have finite center and non-negative half-extents"));
        }
    }

    if table_quads.is_empty() {
        return Ok(((0, 0, 0, 0, 0, 0), Vec::new(), Vec::new()));
    }

    Ok(py.allow_threads(move || {
        let n_tbl = table_quads.len();
        let mut quads: Vec<([P2; 4], [f64; 4], i32)> = Vec::with_capacity(n_tbl);
        let mut avg_span = 0.0_f64;
        for &(c0, c1, c2, c3, tid) in &table_quads {
            let pts = [P2(c0[0], c0[1]), P2(c1[0], c1[1]), P2(c2[0], c2[1]), P2(c3[0], c3[1])];
            let bb = aabb_of(&pts);
            avg_span += (bb[2] - bb[0]).max(bb[3] - bb[1]);
            quads.push((pts, bb, tid));
        }
        let cell_sz = ((avg_span / (n_tbl as f64)).max(4.0) + min_table_gap_m * 2.0).max(5.0);
        let inv_cell = 1.0 / cell_sz;

        // Build 2D spatial hash grid for O(N) table-to-table neighbor lookup
        let mut grid: HashMap<(i32, i32), Vec<usize>> = HashMap::with_capacity(n_tbl * 2);
        let pad_t = min_table_gap_m + 1e-4;
        for (i, &(_, bb, _)) in quads.iter().enumerate() {
            let gx0 = ((bb[0] - pad_t) * inv_cell).floor() as i32;
            let gx1 = ((bb[2] + pad_t) * inv_cell).floor() as i32;
            let gy0 = ((bb[1] - pad_t) * inv_cell).floor() as i32;
            let gy1 = ((bb[3] + pad_t) * inv_cell).floor() as i32;
            for gx in gx0..=gx1 {
                for gy in gy0..=gy1 {
                    grid.entry((gx, gy)).or_default().push(i);
                }
            }
        }

        let site_ccw: Option<Vec<P2>> = site_polygon.as_ref().map(|sp| clean_ccw(sp));
        let excl_ccw: Vec<(Vec<P2>, [f64; 4])> = exclusion_polygons
            .iter()
            .map(|ep| {
                let c = clean_ccw(ep);
                let bb = aabb_of(&c);
                (c, bb)
            })
            .collect();
        let road_bb: Vec<(P2, P2, f64, [f64; 4])> = road_segments
            .iter()
            .map(|&(p0, p1, hw)| {
                let a = P2(p0[0], p0[1]);
                let b = P2(p1[0], p1[1]);
                let req = hw + road_clearance_m;
                (a, b, req, [a.0.min(b.0) - req, a.1.min(b.1) - req, a.0.max(b.0) + req, a.1.max(b.1) + req])
            })
            .collect();
        let pad_polys: Vec<([P2; 4], [f64; 4])> = pad_boxes
            .iter()
            .map(|&(c, hw, hd)| {
                let pts = [
                    P2(c[0] - hw, c[1] - hd),
                    P2(c[0] + hw, c[1] - hd),
                    P2(c[0] + hw, c[1] + hd),
                    P2(c[0] - hw, c[1] + hd),
                ];
                let bb = [c[0] - hw - pad_clearance_m, c[1] - hd - pad_clearance_m, c[0] + hw + pad_clearance_m, c[1] + hd + pad_clearance_m];
                (pts, bb)
            })
            .collect();
        let trench_bb: Vec<(P2, P2, f64, [f64; 4])> = trench_segments
            .iter()
            .map(|&(p0, p1, hw)| {
                let a = P2(p0[0], p0[1]);
                let b = P2(p1[0], p1[1]);
                (a, b, hw, [a.0.min(b.0) - hw, a.1.min(b.1) - hw, a.0.max(b.0) + hw, a.1.max(b.1) + hw])
            })
            .collect();

        // Parallel per-table audit
        let per_table: Vec<Vec<(i32, u8, i32, f64, f64)>> = (0..n_tbl)
            .into_par_iter()
            .map(|i| {
                let (pts, bb, tid) = quads[i];
                let mut hits: Vec<(i32, u8, i32, f64, f64)> = Vec::new();

                // 0. Table-to-table overlap or clearance violation (only report i < j to avoid duplicates)
                let gx0 = ((bb[0] - pad_t) * inv_cell).floor() as i32;
                let gx1 = ((bb[2] + pad_t) * inv_cell).floor() as i32;
                let gy0 = ((bb[1] - pad_t) * inv_cell).floor() as i32;
                let gy1 = ((bb[3] + pad_t) * inv_cell).floor() as i32;
                let mut checked: Vec<usize> = Vec::new();
                for gx in gx0..=gx1 {
                    for gy in gy0..=gy1 {
                        if let Some(bucket) = grid.get(&(gx, gy)) {
                            for &j in bucket {
                                if j <= i || checked.contains(&j) { continue; }
                                checked.push(j);
                                let (q_pts, q_bb, q_tid) = quads[j];
                                if !aabb_overlap(bb, q_bb, pad_t) { continue; }
                                let d = poly_poly_dist(&pts, &q_pts);
                                if d < min_table_gap_m - 1e-6 || (min_table_gap_m <= 1e-6 && d <= 1e-6) {
                                    hits.push((tid, 0, q_tid, d, min_table_gap_m));
                                }
                            }
                        }
                    }
                }

                // 1. Site boundary containment & setback
                if let Some(ref sp) = site_ccw {
                    let mut out_of_site = false;
                    for &p in &pts {
                        if !point_in_poly(p, sp) {
                            out_of_site = true;
                            break;
                        }
                    }
                    let ns = sp.len();
                    let mut min_edge_d = f64::INFINITY;
                    let mut edge_cross = false;
                    for e in 0..ns {
                        let a = sp[e];
                        let b = sp[(e + 1) % ns];
                        let d = poly_seg_dist(&pts, a, b);
                        if d <= 1e-7 {
                            edge_cross = true;
                            min_edge_d = 0.0;
                            break;
                        }
                        if d < min_edge_d {
                            min_edge_d = d;
                        }
                    }
                    if out_of_site || edge_cross {
                        hits.push((tid, 1, -1, 0.0, boundary_setback_m));
                    } else if boundary_setback_m > 1e-6 && min_edge_d < boundary_setback_m - 1e-6 {
                        hits.push((tid, 1, -1, min_edge_d, boundary_setback_m));
                    }
                }

                // 2. Exclusion zone clash
                for (ei, (ep, ebb)) in excl_ccw.iter().enumerate() {
                    if !aabb_overlap(bb, *ebb, exclusion_clearance_m + 1e-4) { continue; }
                    let d = poly_poly_dist(&pts, ep);
                    if d < exclusion_clearance_m - 1e-6 || (exclusion_clearance_m <= 1e-6 && d <= 1e-6) {
                        hits.push((tid, 2, ei as i32, d, exclusion_clearance_m));
                    }
                }

                // 3. Road corridor clash
                for (ri, &(a, b, req, rbb)) in road_bb.iter().enumerate() {
                    if !aabb_overlap(bb, rbb, 1e-4) { continue; }
                    let d = poly_seg_dist(&pts, a, b);
                    if d < req - 1e-6 {
                        hits.push((tid, 3, ri as i32, d, req));
                    }
                }

                // 4. Equipment / MV pad box clash
                for (pi, &(p_pts, pbb)) in pad_polys.iter().enumerate() {
                    if !aabb_overlap(bb, pbb, 1e-4) { continue; }
                    let d = poly_poly_dist(&pts, &p_pts);
                    if d < pad_clearance_m - 1e-6 || (pad_clearance_m <= 1e-6 && d <= 1e-6) {
                        hits.push((tid, 4, pi as i32, d, pad_clearance_m));
                    }
                }

                // 5. Cable trench conflict with table long-axis pile centerline (rotation-invariant)
                let len_a = 0.5 * (pts[1].sub(pts[0]).len() + pts[2].sub(pts[3]).len());
                let len_b = 0.5 * (pts[2].sub(pts[1]).len() + pts[3].sub(pts[0]).len());
                let (mid0, mid1) = if len_a >= len_b {
                    (pts[0].add(pts[3]).scale(0.5), pts[1].add(pts[2]).scale(0.5))
                } else {
                    (pts[0].add(pts[1]).scale(0.5), pts[2].add(pts[3]).scale(0.5))
                };
                for (ti, &(a, b, hw, tbb)) in trench_bb.iter().enumerate() {
                    if !aabb_overlap(bb, tbb, 1e-4) { continue; }
                    let d = seg_seg_dist(mid0, mid1, a, b);
                    if d < hw - 1e-6 || (hw <= 1e-6 && d <= 1e-6) {
                        hits.push((tid, 5, ti as i32, d, hw));
                    }
                }

                hits
            })
            .collect();

        let mut counts = [0usize; 6];
        let mut all_hits: Vec<(i32, u8, i32, f64, f64)> = Vec::new();
        let mut clashing_set: BTreeMap<i32, ()> = BTreeMap::new();
        for vec_h in per_table {
            for rec in vec_h {
                counts[rec.1 as usize] += 1;
                clashing_set.insert(rec.0, ());
                if rec.1 == 0 {
                    clashing_set.insert(rec.2, ());
                }
                all_hits.push(rec);
            }
        }
        all_hits.sort_by(|a, b| a.1.cmp(&b.1).then_with(|| a.0.cmp(&b.0)).then_with(|| a.2.cmp(&b.2)));
        if all_hits.len() > max_records {
            all_hits.truncate(max_records);
        }
        let clashing_ids: Vec<i32> = clashing_set.into_keys().collect();
        (
            (counts[0], counts[1], counts[2], counts[3], counts[4], counts[5]),
            clashing_ids,
            all_hits,
        )
    }))
}
