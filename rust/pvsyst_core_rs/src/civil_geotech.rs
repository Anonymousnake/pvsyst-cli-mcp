//! Rust ASCE 7-22 Structural Wind Zoning & Broms Geotechnical Pile Foundation Engine (v0.40.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact 1:1 parity with pure-Python fallback.
//! Implements ASCE 7-22 §26.10 velocity pressure `q_z`, §2.3.1 LRFD strength-level load
//! combinations, governing pile overturning amplification, unbounded Broms lateral equilibrium
//! (sand cubic + exact FHWA clay `2 f^2` moment balance), unplugged steel-section toe area,
//! steel yield-moment plastic-hinge check, and conservative tracker aeroelastic verification.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::f64::consts::PI;

const DEG2RAD: f64 = PI / 180.0;
const STEEL_DENSITY_KG_M3: f64 = 7850.0;

/// Per-table structural & geotechnical audit row:
/// `(table_idx, zone_code [0=interior,1=perimeter,2=corner], aero_flag, bending_overstressed,
///   [q_z_kpa, p_wind_up_kpa, p_wind_down_kpa, pile_comp_kn, pile_uplift_kn,
///    pile_shear_kn, pile_moment_knm, embed_depth_m, total_pile_len_m, steel_kg, aero_sf, bending_util])`
pub type TableGeotechRow = (usize, u8, bool, bool, [f64; 12]);

/// Site-wide summary + per-table audit rows:
/// `(interior_count, perimeter_count, corner_count, aero_flag_count, bending_flag_count,
///   max_uplift_kn, max_comp_kn, max_embed_m, mean_embed_m, total_piles, total_steel_tonnes, rows)`
#[allow(clippy::type_complexity)]
pub type GeotechAuditResult = (
    usize, usize, usize, usize, usize,
    f64, f64, f64, f64, usize, f64,
    Vec<TableGeotechRow>,
);

/// ASCE 7-22 Table 26.10-1 / Table 26.11-1 SI velocity pressure exposure coefficient `K_z`.
#[inline]
fn kz_asce7_22(z_m: f64, exposure_cat: u8) -> f64 {
    let z = z_m.max(4.6); // ASCE 7-22 SI minimum height 4.6 m (15 ft)
    let (alpha, zg, min_kz) = match exposure_cat {
        0 => (7.5_f64, 1000.0_f64, 0.57_f64), // Exposure B (ASCE 7-22 Table 26.11-1 SI)
        1 => (9.8_f64, 750.0_f64, 0.85_f64),  // Exposure C
        _ => (11.5_f64, 590.0_f64, 1.03_f64), // Exposure D
    };
    (2.41 * (z.min(zg) / zg).powf(2.0 / alpha)).max(min_kz)
}

/// Soil geotechnical parameters: `(cu_kpa, gamma_kn_m3, kp, fs_kpa, qb_kpa, min_embed_m)`
#[inline]
fn soil_params(soil_class: u8) -> (f64, f64, f64, f64, f64, f64) {
    match soil_class {
        0 => (0.0, 19.0, 3.85, 55.0, 1800.0, 1.2),     // dense_sand
        1 => (0.0, 17.5, 3.00, 35.0, 1000.0, 1.2),     // medium_sand
        2 => (75.0, 18.5, 1.00, 45.0, 675.0, 1.2),     // stiff_clay
        3 => (28.0, 16.5, 1.00, 20.0, 250.0, 1.4),     // soft_clay
        _ => (250.0, 22.0, 1.00, 140.0, 3500.0, 0.9),  // weathered_rock
    }
}

/// `rayon`-parallel ASCE 7-22 structural wind zoning & Broms geotechnical pile embedment audit.
///
/// Each table tuple is `(cx_m, cy_m, width_m, length_m, tilt_deg, azimuth_deg, hub_height_m, n_piles)`.
#[pyfunction]
#[pyo3(signature = (
    tables,
    v_design_ms=42.0,
    ground_snow_kn_m2=0.5,
    dead_load_kn_m2=0.22,
    exposure_cat=1,
    k_zt=1.0,
    k_d=0.85,
    k_e=1.0,
    soil_class=1,
    pile_width_m=0.15,
    pile_kg_per_m=13.4,
    pile_yield_moment_knm=None,
    is_tracker=false,
    validated_tracker_v_crit_ms=None,
    zone_edge_depth_m=15.0,
    leg_spacing_m=None,
    snow_exposure_factor=0.9,
    snow_thermal_factor=1.2
))]
#[allow(clippy::too_many_arguments)]
pub fn audit_wind_foundation_geotech_rs(
    py: Python<'_>,
    tables: Vec<(f64, f64, f64, f64, f64, f64, f64, usize)>,
    v_design_ms: f64,
    ground_snow_kn_m2: f64,
    dead_load_kn_m2: f64,
    exposure_cat: u8,
    k_zt: f64,
    k_d: f64,
    k_e: f64,
    soil_class: u8,
    pile_width_m: f64,
    pile_kg_per_m: f64,
    pile_yield_moment_knm: Option<f64>,
    is_tracker: bool,
    validated_tracker_v_crit_ms: Option<f64>,
    zone_edge_depth_m: f64,
    leg_spacing_m: Option<f64>,
    snow_exposure_factor: f64,
    snow_thermal_factor: f64,
) -> PyResult<GeotechAuditResult> {
    if tables.is_empty() {
        return Err(PyValueError::new_err("tables must be non-empty"));
    }
    if !(v_design_ms.is_finite() && (10.0..=90.0).contains(&v_design_ms)
        && ground_snow_kn_m2.is_finite() && (0.0..=15.0).contains(&ground_snow_kn_m2)
        && dead_load_kn_m2.is_finite() && (0.05..=2.0).contains(&dead_load_kn_m2)
        && exposure_cat <= 2
        && k_zt.is_finite() && (1.0..=3.0).contains(&k_zt)
        && k_d.is_finite() && (0.7..=1.0).contains(&k_d)
        && k_e.is_finite() && (0.6..=1.05).contains(&k_e)
        && soil_class <= 4
        && pile_width_m.is_finite() && (0.06..=0.50).contains(&pile_width_m)
        && pile_kg_per_m.is_finite() && (3.0..=80.0).contains(&pile_kg_per_m)
        && zone_edge_depth_m.is_finite() && (1.0..=100.0).contains(&zone_edge_depth_m)
        && snow_exposure_factor.is_finite() && (0.7..=1.2).contains(&snow_exposure_factor)
        && snow_thermal_factor.is_finite() && (0.85..=1.3).contains(&snow_thermal_factor))
    {
        return Err(PyValueError::new_err("Invalid wind/geotechnical parameter"));
    }
    if let Some(my) = pile_yield_moment_knm {
        if !(my.is_finite() && (2.0..=500.0).contains(&my)) {
            return Err(PyValueError::new_err("pile_yield_moment_knm must be in [2, 500] kN*m"));
        }
    }
    if let Some(ls) = leg_spacing_m {
        if !(ls.is_finite() && (0.3..=20.0).contains(&ls)) {
            return Err(PyValueError::new_err("leg_spacing_m must be in [0.3, 20] m"));
        }
    }
    if let Some(vc) = validated_tracker_v_crit_ms {
        if !(vc.is_finite() && (10.0..=150.0).contains(&vc)) {
            return Err(PyValueError::new_err("validated_tracker_v_crit_ms must be in [10, 150] m/s"));
        }
    }
    for (i, &(cx, cy, w, l, tlt, az, hub, np)) in tables.iter().enumerate() {
        if !(cx.is_finite() && cy.is_finite()
            && w.is_finite() && w > 0.0
            && l.is_finite() && l > 0.0
            && tlt.is_finite() && (-70.0..=70.0).contains(&tlt)
            && az.is_finite() && (-360.0..=360.0).contains(&az)
            && hub.is_finite() && (0.3..=10.0).contains(&hub)
            && np >= 1)
        {
            return Err(PyValueError::new_err(format!("Invalid table specification at index {i}")));
        }
    }

    py.allow_threads(move || -> Result<GeotechAuditResult, String> {
        // Project into dominant array coordinate frame (az_ref) so zoning is invariant to ANY layout rotation (0, 45, 90 deg)
        let az_ref = tables[0].5 * DEG2RAD;
        let (s_ref, c_ref) = az_ref.sin_cos();
        let mut min_u = f64::INFINITY;
        let mut max_u = f64::NEG_INFINITY;
        let mut min_v = f64::INFINITY;
        let mut max_v = f64::NEG_INFINITY;
        let local_geom: Vec<(f64, f64, f64, f64)> = tables
            .iter()
            .map(|&(cx, cy, w, l, _, az_deg, _, _)| {
                let u_c = cx * c_ref - cy * s_ref;
                let v_c = cx * s_ref + cy * c_ref;
                let d_az = az_deg * DEG2RAD - az_ref;
                let (sd, cd) = d_az.sin_cos();
                let hu = 0.5 * (w * cd.abs() + l * sd.abs());
                let hv = 0.5 * (w * sd.abs() + l * cd.abs());
                min_u = min_u.min(u_c - hu);
                max_u = max_u.max(u_c + hu);
                min_v = min_v.min(v_c - hv);
                max_v = max_v.max(v_c + hv);
                (u_c, v_c, hu, hv)
            })
            .collect();

        let (cu, gamma_s, kp, fs, qb, min_emb) = soil_params(soil_class);
        let perim = 4.0 * pile_width_m;
        // Conservative unplugged open steel H/W-pile toe cross-sectional area (FHWA GEC-12)
        let steel_toe_area = (pile_kg_per_m / STEEL_DENSITY_KG_M3).min(pile_width_m * pile_width_m);
        let phi_u = 0.65_f64;
        let phi_l = 0.70_f64;
        let phi_c = 0.75_f64;

        let rows: Vec<TableGeotechRow> = tables
            .par_iter()
            .enumerate()
            .map(|(i, &(_cx, _cy, w, l, tlt_deg, _az_deg, hub_m, n_piles))| -> Result<TableGeotechRow, String> {
                let (u_c, v_c, hu, hv) = local_geom[i];
                let du_edge = ((u_c - hu) - min_u).min(max_u - (u_c + hu)).max(0.0);
                let dv_edge = ((v_c - hv) - min_v).min(max_v - (v_c + hv)).max(0.0);
                let zone: u8 = if du_edge < zone_edge_depth_m && dv_edge < zone_edge_depth_m {
                    2 // corner
                } else if du_edge < zone_edge_depth_m || dv_edge < zone_edge_depth_m {
                    1 // perimeter
                } else {
                    0 // interior
                };
                let zone_mult = match zone {
                    2 => 1.65,
                    1 => 1.35,
                    _ => 1.00,
                };

                // ASCE 7-22 §26.10 velocity pressure q_z (includes air-density K_e) & physical hub gust v_hub (NO K_e!)
                let kz = kz_asce7_22(hub_m, exposure_cat);
                let q_z = 0.000613 * kz * k_zt * k_e * v_design_ms * v_design_ms;
                let v_hub_ms = v_design_ms * (kz * k_zt).sqrt();
                let beta_abs = tlt_deg.abs();
                let beta_rad = beta_abs * DEG2RAD;
                let sin_b_eff = beta_abs.max(5.0).to_radians().sin();

                // Design net wind pressures incorporating K_d once + ASCE 7-22 §29.4.5 zone sheltering
                let p_wind_down = q_z * k_d * (0.90 + 1.10 * sin_b_eff) * zone_mult;
                let p_wind_up = q_z * k_d * (1.05 + 1.15 * sin_b_eff) * zone_mult;
                let w_down_v = p_wind_down * beta_rad.cos();
                let w_up_v = p_wind_up * beta_rad.cos();
                let w_horiz = p_wind_up.max(p_wind_down) * beta_rad.sin().max(0.18);

                // ASCE 7-22 Ch. 7 sloped balanced snow acting on horizontal projected area
                let cs_snow = if beta_abs <= 15.0 {
                    1.0
                } else if beta_abs >= 70.0 {
                    0.0
                } else {
                    (70.0 - beta_abs) / 55.0
                };
                let p_snow_h = 0.7 * snow_exposure_factor * snow_thermal_factor * ground_snow_kn_m2 * cs_snow;

                let a_pile = (w * l) / (n_piles as f64);
                let d_kn = dead_load_kn_m2 * a_pile;
                let s_kn = p_snow_h * a_pile * beta_rad.cos();
                let w_down_kn = w_down_v * a_pile;
                let w_up_kn = w_up_v * a_pile;
                let h_shear_kn = w_horiz * a_pile;

                // Governing chord & full 2-line rack overturning couple resolved across support lines:
                // M_rack = n_piles * m0_knm carried by (n_piles/2) uplift piles & (n_piles/2) compression piles -> 2 * m0_knm / leg_span
                let chord_m = if is_tracker { w.min(l) } else { l };
                let ecc_m = (if is_tracker { 0.12 } else { 0.15 }) * chord_m;
                let m_aero_knm = w_up_kn.max(w_down_kn) * ecc_m;
                let m0_knm = h_shear_kn * hub_m + m_aero_knm;

                let leg_ot_delta = if !is_tracker && n_piles >= 2 {
                    let leg_span = leg_spacing_m.unwrap_or((0.55 * chord_m).max(0.5));
                    (2.0 * m0_knm) / leg_span
                } else {
                    0.0
                };

                // ASCE 7-22 §2.3.1 strength-level LRFD combinations (1.0 S with 0.5 W; 1.0 W with 0.3 S)
                let p_comp_kn = (1.4 * d_kn)
                    .max(1.2 * d_kn + 1.0 * s_kn + 0.5 * (w_down_kn + leg_ot_delta))
                    .max(1.2 * d_kn + (w_down_kn + leg_ot_delta) + 0.3 * s_kn);
                let p_uplift_kn = ((w_up_kn + leg_ot_delta) - 0.9 * d_kn).max(0.0);

                // Axial embedment using conservative unplugged steel toe area
                let l_up = p_uplift_kn / (phi_u * fs * perim);
                let l_comp = (p_comp_kn - phi_c * qb * steel_toe_area).max(0.0) / (phi_c * fs * perim);

                // Broms lateral embedment + peak shaft bending moment check
                let (l_lat, m_max_knm) = if cu <= 0.0 {
                    // Cohesionless sand: dynamically bracket upper bound and fail explicitly if unbracketed
                    let c_sand = 0.5 * phi_l * gamma_s * pile_width_m * kp;
                    let mut hi = 4.0_f64;
                    while c_sand * hi * hi * hi < h_shear_kn * hi + m0_knm && hi < 256.0 {
                        hi *= 2.0;
                    }
                    if c_sand * hi * hi * hi < h_shear_kn * hi + m0_knm {
                        return Err(format!("Broms sand lateral embedment at table {i} exceeds 256 m bracket"));
                    }
                    let mut lo = 0.2_f64;
                    for _ in 0..46 {
                        let mid = 0.5 * (lo + hi);
                        if c_sand * mid * mid * mid >= h_shear_kn * mid + m0_knm {
                            hi = mid;
                        } else {
                            lo = mid;
                        }
                    }
                    let f_s = (h_shear_kn / (1.5 * phi_l * gamma_s * pile_width_m * kp).max(1e-6)).sqrt();
                    let m_max = m0_knm + (2.0 / 3.0) * h_shear_kn * f_s;
                    (hi, m_max)
                } else {
                    // Exact FHWA/Broms cohesive soil moment balance: 2.25 * phi_l * cu * B * g^2 = M_max -> 2*f^2
                    let p_ult_lin = phi_l * 9.0 * cu * pile_width_m;
                    let f_d = h_shear_kn / p_ult_lin;
                    let m_max = m0_knm + h_shear_kn * (1.5 * pile_width_m + 0.5 * f_d);
                    let g_d = ((m0_knm + h_shear_kn * 1.5 * pile_width_m) / (2.25 * phi_l * cu * pile_width_m) + 2.0 * f_d * f_d).sqrt();
                    (1.5 * pile_width_m + f_d + g_d, m_max)
                };

                let embed_m = l_up.max(l_comp).max(l_lat).max(min_emb);
                let total_len_m = embed_m + hub_m + 0.15;
                let steel_kg = (n_piles as f64) * total_len_m * pile_kg_per_m;
                let (bending_util, bending_overstressed) = match pile_yield_moment_knm {
                    Some(my) => {
                        let u = m_max_knm / my;
                        (u, u > 1.0)
                    }
                    None => (f64::NAN, false),
                };

                // Tracker aeroelastic check against local hub-height 3-s gust speed v_hub_ms
                let (aero_sf, aero_flag) = if is_tracker {
                    match validated_tracker_v_crit_ms {
                        Some(vc) => {
                            let sf = vc / v_hub_ms;
                            (sf, sf < 1.15)
                        }
                        None => {
                            let screen_vc = (68.0 - 0.55 * beta_abs.min(55.0)) * (2.2 / chord_m.max(1.0)).sqrt() / zone_mult.sqrt();
                            (screen_vc / v_hub_ms, true)
                        }
                    }
                } else {
                    (9.99, false)
                };

                Ok((
                    i,
                    zone,
                    aero_flag,
                    bending_overstressed,
                    [
                        q_z, p_wind_up, p_wind_down, p_comp_kn, p_uplift_kn,
                        h_shear_kn, m_max_knm, embed_m, total_len_m, steel_kg, aero_sf, bending_util,
                    ],
                ))
            })
            .collect::<Result<Vec<TableGeotechRow>, String>>()?;

        let (mut n_int, mut n_per, mut n_cor, mut n_aero, mut n_bend) = (0usize, 0usize, 0usize, 0usize, 0usize);
        let (mut max_up, mut max_comp, mut max_emb, mut sum_emb) = (0.0_f64, 0.0_f64, 0.0_f64, 0.0_f64);
        let mut total_piles = 0usize;
        let mut total_steel_kg = 0.0_f64;

        for (r, t) in rows.iter().zip(tables.iter()) {
            match r.1 {
                2 => n_cor += 1,
                1 => n_per += 1,
                _ => n_int += 1,
            }
            if r.2 { n_aero += 1; }
            if r.3 { n_bend += 1; }
            max_comp = max_comp.max(r.4[3]);
            max_up = max_up.max(r.4[4]);
            max_emb = max_emb.max(r.4[7]);
            sum_emb += r.4[7];
            total_piles += t.7;
            total_steel_kg += r.4[9];
        }
        let mean_emb = sum_emb / (rows.len() as f64);
        Ok((
            n_int, n_per, n_cor, n_aero, n_bend,
            max_up, max_comp, max_emb, mean_emb, total_piles, total_steel_kg / 1000.0,
            rows,
        ))
    })
    .map_err(PyValueError::new_err)
}
