use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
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

#[pyfunction]
#[pyo3(signature = (chains, tol=1e-3, match_3d=false))]
pub fn stitch_open_loops_rs(
    py: Python<'_>,
    chains: Vec<ChainIn>,
    tol: f64,
    match_3d: bool,
) -> PyResult<Vec<ChainIn>> {
    if !tol.is_finite() || tol < 0.0 {
        return Err(PyValueError::new_err("Loop tolerance must be finite and non-negative"));
    }
    for (vertices, extrusion) in &chains {
        let points = vertices.iter().chain(std::iter::once(extrusion));
        if points.into_iter().any(|point| !point.0.is_finite() || !point.1.is_finite() || !point.2.is_finite()) {
            return Err(PyValueError::new_err("Loop coordinates and extrusion must be finite"));
        }
    }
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
                    if let Some(entries) = buckets.get(&(gx.saturating_add(dx), gy.saturating_add(dy))) {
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
