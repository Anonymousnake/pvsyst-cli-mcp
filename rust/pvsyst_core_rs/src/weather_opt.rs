use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const DEG2RAD: f64 = std::f64::consts::PI / 180.0;
const RAD2DEG: f64 = 180.0 / std::f64::consts::PI;
const EARTH_RADIUS_M: f64 = 6_371_000.0;

#[inline]
fn q1(v: f64) -> f64 {
    let r = (v * 10.0).round() / 10.0;
    if r.abs() < 1e-9 { 0.0 } else { r }
}

/// Extract a 360-degree PVsyst-convention far-horizon profile `(azimuth_deg, elevation_deg)` from
/// local DEM points `(x, y, z)` and optional TIN triangles.
///
/// PVsyst azimuth convention: 0° = South, -90° = East, +90° = West, ±180° = North.
/// When `pvsyst_frame=false` (default), input coordinates are ENU (+X East, +Y North, +Z Up).
/// When `pvsyst_frame=true`, input coordinates are PVsyst native (+X West, +Y South, +Z Up).
#[pyfunction]
#[pyo3(signature = (terrain_pts, origin_x, origin_y, origin_z, n_sectors=36, max_radius_m=50000.0, earth_curvature=true, pvsyst_frame=false, triangles=None, min_radius_m=50.0))]
pub fn extract_dem_horizon_360_rs(
    py: Python<'_>,
    terrain_pts: Vec<(f64, f64, f64)>,
    origin_x: f64,
    origin_y: f64,
    origin_z: f64,
    n_sectors: usize,
    max_radius_m: f64,
    earth_curvature: bool,
    pvsyst_frame: bool,
    triangles: Option<Vec<(usize, usize, usize)>>,
    min_radius_m: f64,
) -> PyResult<(Vec<(f64, f64)>, usize)> {
    if ![origin_x, origin_y, origin_z, max_radius_m, min_radius_m].iter().all(|v| v.is_finite())
        || max_radius_m <= 1.0
        || min_radius_m < 1.0
        || min_radius_m >= max_radius_m
    {
        return Err(PyValueError::new_err("Origin, min_radius_m (>=1) and max_radius_m must be finite with min_radius_m < max_radius_m"));
    }
    if terrain_pts.iter().any(|&(x, y, z)| !x.is_finite() || !y.is_finite() || !z.is_finite()) {
        return Err(PyValueError::new_err("terrain_pts coordinates must be finite"));
    }
    let sectors = n_sectors.clamp(4, 96);
    if terrain_pts.is_empty() {
        let step = 360.0 / (sectors as f64);
        let mut pts: Vec<(f64, f64)> = (0..sectors)
            .map(|k| (q1(-180.0 + (k as f64) * step), 0.0))
            .collect();
        pts.push((180.0, 0.0));
        return Ok((pts, 0));
    }

    let result = py.allow_threads(move || {
        let mut samples: Vec<(f64, f64, f64)> = Vec::with_capacity(
            terrain_pts.len() + triangles.as_ref().map_or(0, |t| t.len() * 4),
        );
        samples.extend_from_slice(&terrain_pts);
        if let Some(ref tris) = triangles {
            let n_v = terrain_pts.len();
            for &(a, b, c) in tris {
                if a < n_v && b < n_v && c < n_v {
                    let pa = terrain_pts[a];
                    let pb = terrain_pts[b];
                    let pc = terrain_pts[c];
                    samples.push((0.5 * (pa.0 + pb.0), 0.5 * (pa.1 + pb.1), 0.5 * (pa.2 + pb.2)));
                    samples.push((0.5 * (pb.0 + pc.0), 0.5 * (pb.1 + pc.1), 0.5 * (pb.2 + pc.2)));
                    samples.push((0.5 * (pc.0 + pa.0), 0.5 * (pc.1 + pa.1), 0.5 * (pc.2 + pa.2)));
                    samples.push(((pa.0 + pb.0 + pc.0) / 3.0, (pa.1 + pb.1 + pc.1) / 3.0, (pa.2 + pb.2 + pc.2) / 3.0));
                }
            }
        }

        let step = 360.0 / (sectors as f64);
        let half_bin = 0.5 * step;
        let min_r2 = min_radius_m * min_radius_m;
        let max_r2 = max_radius_m * max_radius_m;

        let chunk_size = (samples.len() / rayon::current_num_threads().max(1)).max(256);
        let (sector_max, usable_count) = samples
            .par_chunks(chunk_size)
            .map(|chunk| {
                let mut local = vec![0.0_f64; sectors];
                let mut cnt = 0usize;
                for &(x, y, z) in chunk {
                    let dx = x - origin_x;
                    let dy = y - origin_y;
                    let d2 = dx * dx + dy * dy;
                    if d2 < min_r2 || d2 > max_r2 {
                        continue;
                    }
                    cnt += 1;
                    let d = d2.sqrt();
                    let curv = if earth_curvature {
                        -d2 / (2.0 * EARTH_RADIUS_M)
                    } else {
                        0.0
                    };
                    let dz = (z - origin_z) + curv;
                    if dz <= 0.0 {
                        continue;
                    }
                    let elev = (dz / d).atan().to_degrees().clamp(0.0, 89.0);
                    let az_deg = if pvsyst_frame {
                        dx.atan2(dy) * RAD2DEG
                    } else {
                        (-dx).atan2(-dy) * RAD2DEG
                    };
                    let shifted = (az_deg + 180.0 + half_bin).rem_euclid(360.0);
                    let idx = ((shifted / step).floor() as usize) % sectors;
                    if elev > local[idx] {
                        local[idx] = elev;
                    }
                }
                (local, cnt)
            })
            .reduce(
                || (vec![0.0_f64; sectors], 0usize),
                |(mut a, ca), (b, cb)| {
                    for i in 0..sectors {
                        if b[i] > a[i] {
                            a[i] = b[i];
                        }
                    }
                    (a, ca + cb)
                },
            );

        let mut pts: Vec<(f64, f64)> = Vec::with_capacity(sectors + 1);
        for k in 0..sectors {
            let az = q1(-180.0 + (k as f64) * step);
            pts.push((az, q1(sector_max[k])));
        }
        pts.push((180.0, pts[0].1));
        (pts, usable_count)
    });

    Ok(result)
}

/// Rayon-parallel Erbs (1982) diffuse/direct irradiance decomposition & clearness-index QA for
/// 8760h hourly or sub-hourly (5/10/15/30-min) GHI series.
///
/// Returns `(dhi_w_m2, dni_w_m2, kt_series, night_positive_count, kt_exceed_count)`.
#[pyfunction]
#[pyo3(signature = (ghi, latitude_deg, step_minutes=60))]
pub fn erbs_decompose_weather_rs(
    py: Python<'_>,
    ghi: Vec<f64>,
    latitude_deg: f64,
    step_minutes: usize,
) -> PyResult<(Vec<f64>, Vec<f64>, Vec<f64>, usize, usize)> {
    if !latitude_deg.is_finite() || !(-90.0..=90.0).contains(&latitude_deg) {
        return Err(PyValueError::new_err("latitude_deg must be finite in [-90, 90]"));
    }
    if step_minutes == 0 || 1440 % step_minutes != 0 {
        return Err(PyValueError::new_err("step_minutes must evenly divide 1440"));
    }
    if ghi.iter().any(|v| !v.is_finite()) {
        return Err(PyValueError::new_err("ghi values must be finite"));
    }
    let steps_per_day = 1440 / step_minutes;
    let step_hours = (step_minutes as f64) / 60.0;
    let lat_rad = latitude_deg * DEG2RAD;
    let (sin_lat, cos_lat) = lat_rad.sin_cos();

    let out = py.allow_threads(move || {
        let rows: Vec<(f64, f64, f64, u8, u8)> = ghi
            .par_iter()
            .enumerate()
            .map(|(i, &g_raw)| {
                let g = g_raw.max(0.0);
                let day = ((i / steps_per_day) % 365) as f64 + 1.0;
                let hod = ((i % steps_per_day) as f64 + 0.5) * step_hours;
                let b = 2.0 * std::f64::consts::PI * (day - 81.0) / 365.0;
                let decl = 23.45 * DEG2RAD * (2.0 * std::f64::consts::PI * (284.0 + day) / 365.0).sin();
                let eot = 9.87 * (2.0 * b).sin() - 7.53 * b.cos() - 1.5 * b.sin();
                let ha = ((hod - 12.0) * 15.0 + eot * 0.25) * DEG2RAD;
                let sin_alt = (sin_lat * decl.sin() + cos_lat * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
                if sin_alt <= 0.0175 {
                    let night_pos = if g > 5.0 { 1u8 } else { 0u8 };
                    return (g, 0.0, 0.0, night_pos, 0u8);
                }
                let g_ext = 1367.0 * (1.0 + 0.033 * (2.0 * std::f64::consts::PI * day / 365.0).cos());
                let g0_hor = g_ext * sin_alt;
                let kt_raw = if g0_hor > 1e-6 { g / g0_hor } else { 0.0 };
                let kt_exceed = if kt_raw > 1.2 { 1u8 } else { 0u8 };
                let kt = kt_raw.clamp(0.0, 1.2);
                let kd = if kt <= 0.22 {
                    1.0 - 0.09 * kt
                } else if kt <= 0.80 {
                    let kt2 = kt * kt;
                    let kt3 = kt2 * kt;
                    let kt4 = kt2 * kt2;
                    (0.9511 - 0.1604 * kt + 4.388 * kt2 - 16.638 * kt3 + 12.336 * kt4).clamp(0.0, 1.0)
                } else {
                    0.165
                };
                let mut dhi = (g * kd).clamp(0.0, g);
                let mut dni = ((g - dhi) / sin_alt).max(0.0);
                if dni > 1367.0 {
                    dni = 1367.0;
                    dhi = (g - dni * sin_alt).clamp(0.0, g);
                }
                (dhi, dni, kt, 0u8, kt_exceed)
            })
            .collect();

        let n = rows.len();
        let mut dhi = Vec::with_capacity(n);
        let mut dni = Vec::with_capacity(n);
        let mut kt = Vec::with_capacity(n);
        let mut night_pos = 0usize;
        let mut kt_exc = 0usize;
        for (dh, dn, k, np, ke) in rows {
            dhi.push(dh);
            dni.push(dn);
            kt.push(k);
            night_pos += np as usize;
            kt_exc += ke as usize;
        }
        (dhi, dni, kt, night_pos, kt_exc)
    });
    Ok(out)
}
