//! Rust 8,760h Radial MV Collector Load-Flow (Backward-Forward Sweep), SVG Reactive Power Sizing,
//! IEC 60909-0 Short-Circuit Fault Audit, and DEM Priority-Flood + D8 Hydrology / Drainage Engine (v0.36.0).
//!
//! Zero new crates: pure Rust + `rayon` + `pyo3`. Exact parity with pure-Python fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, VecDeque};

const SQRT3: f64 = 1.7320508075688772;
const SQRT2: f64 = 1.4142135623730951;
const STD_ICU_KA: [f64; 7] = [16.0, 20.0, 25.0, 31.5, 40.0, 50.0, 63.0];

#[derive(Clone, Copy)]
struct C64(f64, f64);

impl C64 {
    #[inline] fn add(self, o: Self) -> Self { Self(self.0 + o.0, self.1 + o.1) }
    #[inline] fn mul(self, o: Self) -> Self { Self(self.0 * o.0 - self.1 * o.1, self.0 * o.1 + self.1 * o.0) }
    #[inline] fn conj(self) -> Self { Self(self.0, -self.1) }
    #[inline] fn norm2(self) -> f64 { self.0 * self.0 + self.1 * self.1 }
    #[inline] fn abs(self) -> f64 { self.0.hypot(self.1) }
    #[inline] fn div(self, o: Self) -> Self {
        let d = o.norm2().max(1e-18);
        Self((self.0 * o.0 + self.1 * o.1) / d, (self.1 * o.0 - self.0 * o.1) / d)
    }
}

/// Return type for `simulate_mv_loadflow_and_sc_rs`:
/// `(energy_metrics, voltage_thermal_metrics, reactive_svg_metrics, short_circuit_metrics, bus_sc_ik3_ka)`
#[allow(clippy::type_complexity)]
pub type MvLoadFlowScResult = (
    (f64, f64, f64, f64),
    (f64, f64, usize, usize, f64, usize, usize),
    (f64, f64, f64, f64, f64),
    (f64, f64, f64, usize, f64),
    Vec<f64>,
);

/// Rayon-parallel 8,760h radial MV collector Backward-Forward Sweep load-flow,
/// POI SVG/STATCOM reactive power sizing, and IEC 60909-0 three-phase short-circuit audit.
#[pyfunction]
#[pyo3(signature = (
    edges,
    bus_rated_kw,
    hourly_pu_p,
    v_nom_kv=35.0,
    v_slack_pu=1.0,
    v_min_pu=0.95,
    v_max_pu=1.05,
    target_pf_poi=0.95,
    inverter_pf=1.0,
    s_sc_grid_mva=500.0,
    grid_xr_ratio=10.0,
    tx_s_mva=0.0,
    tx_uk_pct=10.5,
    tx_xr_ratio=15.0,
    inv_sc_factor=1.2,
    c_max=1.1
))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn simulate_mv_loadflow_and_sc_rs(
    py: Python<'_>,
    edges: Vec<(usize, usize, f64, f64, f64, f64)>,
    bus_rated_kw: Vec<f64>,
    hourly_pu_p: Vec<f64>,
    v_nom_kv: f64,
    v_slack_pu: f64,
    v_min_pu: f64,
    v_max_pu: f64,
    target_pf_poi: f64,
    inverter_pf: f64,
    s_sc_grid_mva: f64,
    grid_xr_ratio: f64,
    tx_s_mva: f64,
    tx_uk_pct: f64,
    tx_xr_ratio: f64,
    inv_sc_factor: f64,
    c_max: f64,
) -> PyResult<MvLoadFlowScResult> {
    let n_bus = bus_rated_kw.len();
    if n_bus < 2 || edges.len() != n_bus - 1 {
        return Err(PyValueError::new_err("Radial MV network requires n_bus >= 2 and exactly n_bus - 1 tree edges"));
    }
    if hourly_pu_p.is_empty() {
        return Err(PyValueError::new_err("hourly_pu_p must be non-empty"));
    }
    if !(v_nom_kv.is_finite() && v_nom_kv > 0.0
        && v_slack_pu.is_finite() && (0.8..=1.2).contains(&v_slack_pu)
        && v_min_pu.is_finite() && v_max_pu.is_finite() && (0.5..=1.5).contains(&v_min_pu) && (0.5..=1.5).contains(&v_max_pu) && v_max_pu > v_min_pu
        && target_pf_poi.is_finite() && (0.5..=1.0).contains(&target_pf_poi)
        && inverter_pf.is_finite() && (0.5..=1.0).contains(&inverter_pf.abs())
        && s_sc_grid_mva.is_finite() && s_sc_grid_mva > 0.0
        && grid_xr_ratio.is_finite() && grid_xr_ratio > 0.0
        && tx_s_mva.is_finite() && tx_s_mva >= 0.0
        && tx_uk_pct.is_finite() && tx_uk_pct > 0.0
        && tx_xr_ratio.is_finite() && tx_xr_ratio > 0.0
        && inv_sc_factor.is_finite() && (0.0..=3.0).contains(&inv_sc_factor)
        && c_max.is_finite() && (0.9..=1.2).contains(&c_max))
    {
        return Err(PyValueError::new_err("Invalid electrical or IEC 60909 parameters"));
    }
    for (i, &kw) in bus_rated_kw.iter().enumerate() {
        if !kw.is_finite() || kw < 0.0 {
            return Err(PyValueError::new_err(format!("Invalid bus_rated_kw at bus {i}")));
        }
    }
    for (i, &p) in hourly_pu_p.iter().enumerate() {
        if !p.is_finite() || p < 0.0 {
            return Err(PyValueError::new_err(format!("Invalid hourly_pu_p at index {i}")));
        }
    }

    // Validate rooted radial tree spanning 0..n_bus from root 0
    let mut children: Vec<Vec<(usize, f64, f64, f64, f64)>> = vec![Vec::new(); n_bus];
    let mut in_deg = vec![0usize; n_bus];
    for &(u, v, r, x, b_us, i_rat) in &edges {
        if u >= n_bus || v >= n_bus || u == v {
            return Err(PyValueError::new_err("Invalid edge bus index or self-loop"));
        }
        if !(r.is_finite() && r >= 0.0 && x.is_finite() && x >= 0.0 && b_us.is_finite() && b_us >= 0.0 && i_rat.is_finite() && i_rat > 0.0) {
            return Err(PyValueError::new_err("Invalid branch impedance, susceptance, or ampacity"));
        }
        children[u].push((v, r, x, b_us, i_rat));
        in_deg[v] += 1;
    }
    if in_deg[0] != 0 || in_deg.iter().skip(1).any(|&d| d != 1) {
        return Err(PyValueError::new_err("Edges must form a directed rooted tree with slack bus 0 as root"));
    }
    let mut topo: Vec<usize> = Vec::with_capacity(n_bus);
    let mut parent_of = vec![0usize; n_bus];
    let mut branch_params = vec![(0.0_f64, 0.0_f64, 0.0_f64, 1.0_f64); n_bus]; // indexed by child bus
    let mut q = VecDeque::new();
    q.push_back(0usize);
    while let Some(u) = q.pop_front() {
        topo.push(u);
        for &(v, r, x, b_us, i_rat) in &children[u] {
            parent_of[v] = u;
            branch_params[v] = (r, x, b_us, i_rat);
            q.push_back(v);
        }
    }
    if topo.len() != n_bus {
        return Err(PyValueError::new_err("Edges contain a cycle or disconnected bus"));
    }

    Ok(py.allow_threads(move || {
        // Per-unit base: S_base = 1.0 MVA, V_base = v_nom_kv -> Z_base = v_nom_kv^2 Ohm, I_base = 1000 / (sqrt(3)*v_nom_kv) A
        let z_base = v_nom_kv * v_nom_kv;
        let i_base_a = 1000.0 / (SQRT3 * v_nom_kv);
        let branch_pu: Vec<(f64, f64, f64, f64)> = branch_params
            .iter()
            .map(|&(r, x, b_us, i_rat)| (r / z_base, x / z_base, (b_us * 1e-6) * z_base, i_rat))
            .collect();
        let bus_p_base_mw: Vec<f64> = bus_rated_kw.iter().map(|&kw| kw / 1000.0).collect();
        let inv_tan_phi = if inverter_pf.abs() < 1.0 - 1e-9 {
            inverter_pf.signum() * ((1.0 / (inverter_pf * inverter_pf)) - 1.0).max(0.0).sqrt()
        } else {
            0.0
        };
        let target_tan_phi = if target_pf_poi < 1.0 - 1e-9 {
            ((1.0 / (target_pf_poi * target_pf_poi)) - 1.0).max(0.0).sqrt()
        } else {
            0.0
        };

        // Per-hour parallel Backward-Forward Sweep load-flow
        let hour_results: Vec<(f64, f64, f64, f64, f64, usize, f64, bool, f64, f64, f64, bool, bool)> = hourly_pu_p
            .par_iter()
            .map(|&pu_p| {
                let mut v_bus = vec![C64(v_slack_pu, 0.0); n_bus];
                let mut i_br = vec![C64(0.0, 0.0); n_bus];
                let mut converged = false;
                for _iter in 0..40 {
                    let mut max_dv = 0.0_f64;
                    // Backward sweep: leaves -> root (series current flowing child -> parent)
                    for &b in topo.iter().rev() {
                        if b == 0 { continue; }
                        let p_gen = bus_p_base_mw[b] * pu_p;
                        let q_gen = p_gen * inv_tan_phi;
                        let s_gen = C64(p_gen, q_gen);
                        let mut i_tot = s_gen.div(v_bus[b]).conj();
                        let (_, _, b_pu, _) = branch_pu[b];
                        let i_shunt_child = C64(0.0, -0.5 * b_pu).mul(v_bus[b]);
                        i_tot = i_tot.add(i_shunt_child);
                        for &(ch, _, _, _, _) in &children[b] {
                            let (_, _, ch_b_pu, _) = branch_pu[ch];
                            let i_shunt_par = C64(0.0, -0.5 * ch_b_pu).mul(v_bus[b]);
                            i_tot = i_tot.add(i_br[ch]).add(i_shunt_par);
                        }
                        i_br[b] = i_tot;
                    }
                    // Forward sweep: root -> leaves (V_c = V_p + I_{c->p} * Z_e)
                    for &b in &topo {
                        if b == 0 { continue; }
                        let p = parent_of[b];
                        let (r_pu, x_pu, _, _) = branch_pu[b];
                        let v_new = v_bus[p].add(i_br[b].mul(C64(r_pu, x_pu)));
                        let dv = C64(v_new.0 - v_bus[b].0, v_new.1 - v_bus[b].1).abs();
                        if dv > max_dv { max_dv = dv; }
                        v_bus[b] = v_new;
                    }
                    if max_dv.is_finite() && max_dv < 1e-7 {
                        converged = true;
                        break;
                    }
                    if !max_dv.is_finite() {
                        break;
                    }
                }
                if converged && v_bus.iter().any(|v| !v.0.is_finite() || !v.1.is_finite() || v.abs() < 0.1) {
                    converged = false;
                }

                // Compute hour totals including local generation at slack bus 0 & both pi-model terminal currents
                let p_gen_0 = bus_p_base_mw[0] * pu_p;
                let q_gen_0 = p_gen_0 * inv_tan_phi;
                let mut p_gen_tot = p_gen_0;
                let mut p_loss_tot = 0.0_f64;
                let mut vmax = v_slack_pu;
                let mut vmin = v_slack_pu;
                let mut vmax_bus = 0usize;
                let mut max_load_pct = 0.0_f64;
                let mut any_overload = !converged;
                for b in 1..n_bus {
                    p_gen_tot += bus_p_base_mw[b] * pu_p;
                    let (r_pu, _, b_pu, i_rat) = branch_pu[b];
                    let i_ser = i_br[b];
                    let i2 = i_ser.norm2();
                    p_loss_tot += i2 * r_pu;
                    let vm = v_bus[b].abs();
                    if vm > vmax { vmax = vm; vmax_bus = b; }
                    if vm < vmin { vmin = vm; }
                    // Check both pi-model cable terminals (child terminal & parent terminal including local shunt current)
                    let p = parent_of[b];
                    let i_child_term = i_ser.add(C64(0.0, 0.5 * b_pu).mul(v_bus[b])).abs();
                    let i_parent_term = i_ser.add(C64(0.0, -0.5 * b_pu).mul(v_bus[p])).abs();
                    let i_max_pu = i2.sqrt().max(i_child_term).max(i_parent_term);
                    let load_pct = (i_max_pu * i_base_a / i_rat) * 100.0;
                    if load_pct > max_load_pct { max_load_pct = load_pct; }
                    if load_pct > 100.0 + 1e-6 { any_overload = true; }
                }
                let mut i_poi = C64(0.0, 0.0);
                for &(ch, _, _, _, _) in &children[0] {
                    let (_, _, ch_b_pu, _) = branch_pu[ch];
                    let i_shunt_root = C64(0.0, -0.5 * ch_b_pu).mul(v_bus[0]);
                    i_poi = i_poi.add(i_br[ch]).add(i_shunt_root);
                }
                let s_poi = v_bus[0].mul(i_poi.conj());
                let p_poi = s_poi.0 + p_gen_0;
                let q_poi = s_poi.1 + q_gen_0;
                let q_req_cap = (p_poi.max(0.0) * target_tan_phi - q_poi).max(0.0);
                let q_req_ind = (q_poi + p_poi.max(0.0) * target_tan_phi).max(0.0);
                let v_viol = !converged || vmin < v_min_pu - 1e-6 || vmax > v_max_pu + 1e-6;
                (p_gen_tot, p_poi, p_loss_tot, vmax, vmin, vmax_bus, max_load_pct, any_overload, q_poi, q_req_cap, q_req_ind, v_viol, !converged)
            })
            .collect();

        let mut gen_mwh = 0.0_f64;
        let mut poi_mwh = 0.0_f64;
        let mut loss_mwh = 0.0_f64;
        let mut vmax_all = v_slack_pu;
        let mut vmin_all = v_slack_pu;
        let mut worst_bus = 0usize;
        let mut v_viol_hrs = 0usize;
        let mut max_load_all = 0.0_f64;
        let mut ovl_hrs = 0usize;
        let mut unconv_hrs = 0usize;
        let mut svg_cap_mvar = 0.0_f64;
        let mut svg_ind_mvar = 0.0_f64;
        let mut max_q_poi = f64::NEG_INFINITY;
        let mut min_q_poi = f64::INFINITY;

        for r in hour_results {
            gen_mwh += r.0;
            poi_mwh += r.1;
            loss_mwh += r.2;
            if r.3 > vmax_all { vmax_all = r.3; worst_bus = r.5; }
            if r.4 < vmin_all { vmin_all = r.4; }
            if r.11 { v_viol_hrs += 1; }
            if r.12 { unconv_hrs += 1; }
            if r.6 > max_load_all { max_load_all = r.6; }
            if r.7 { ovl_hrs += 1; }
            if r.8 > max_q_poi { max_q_poi = r.8; }
            if r.8 < min_q_poi { min_q_poi = r.8; }
            if r.9 > svg_cap_mvar { svg_cap_mvar = r.9; }
            if r.10 > svg_ind_mvar { svg_ind_mvar = r.10; }
        }
        let loss_pct = if gen_mwh > 1e-6 { (loss_mwh / gen_mwh * 100.0).clamp(0.0, 100.0) } else { 0.0 };
        let svg_rec = svg_cap_mvar.max(svg_ind_mvar);

        // IEC 60909-0:2016 Three-Phase Short-Circuit Current (exact KT & §7.2.1 transfer-weighted Type-4 contribution)
        let z_q_mag = c_max * v_nom_kv * v_nom_kv / s_sc_grid_mva;
        let x_q = z_q_mag * grid_xr_ratio / (1.0 + grid_xr_ratio * grid_xr_ratio).sqrt();
        let r_q = x_q / grid_xr_ratio;
        let (r_t, x_t) = if tx_s_mva > 1e-6 {
            let z_t_mag = (tx_uk_pct / 100.0) * v_nom_kv * v_nom_kv / tx_s_mva;
            let x_t_raw = z_t_mag * tx_xr_ratio / (1.0 + tx_xr_ratio * tx_xr_ratio).sqrt();
            let r_t_raw = x_t_raw / tx_xr_ratio;
            let x_t_pu = (tx_uk_pct / 100.0) * tx_xr_ratio / (1.0 + tx_xr_ratio * tx_xr_ratio).sqrt();
            // Exact IEC 60909-0 §6.3.3 KT (do NOT clip valid KT > 1.0)
            let kt = 0.95 * c_max / (1.0 + 0.6 * x_t_pu);
            (r_t_raw * kt, x_t_raw * kt)
        } else {
            (0.0, 0.0)
        };
        let mut r_th = vec![0.0_f64; n_bus];
        let mut x_th = vec![0.0_f64; n_bus];
        let mut depth = vec![0usize; n_bus];
        r_th[0] = r_q + r_t;
        x_th[0] = x_q + x_t;
        for &b in &topo {
            if b == 0 { continue; }
            let p = parent_of[b];
            let (rb, xb, _, _) = branch_params[b];
            r_th[b] = r_th[p] + rb;
            x_th[b] = x_th[p] + xb;
            depth[b] = depth[p] + 1;
        }
        let z_th_mag: Vec<f64> = (0..n_bus).map(|b| r_th[b].hypot(x_th[b]).max(1e-9)).collect();
        let lca = |mut a: usize, mut b: usize| -> usize {
            while depth[a] > depth[b] { a = parent_of[a]; }
            while depth[b] > depth[a] { b = parent_of[b]; }
            while a != b { a = parent_of[a]; b = parent_of[b]; }
            a
        };
        let bus_ik_inv: Vec<f64> = bus_p_base_mw.iter().map(|&mw| inv_sc_factor * mw / (SQRT3 * v_nom_kv)).collect();
        let mut bus_ik3_ka = vec![0.0_f64; n_bus];
        let mut max_ik3 = 0.0_f64;
        let mut min_ik3 = f64::INFINITY;
        let mut max_ip = 0.0_f64;
        let mut max_sc_bus = 0usize;
        for f in 0..n_bus {
            let z_ff = z_th_mag[f];
            let ik_grid = c_max * v_nom_kv / (SQRT3 * z_ff);
            // IEC 60909-0:2016 §7.2.1 transfer-to-driving-point weighted converter fault contribution
            let mut ik_inv_f = 0.0_f64;
            for m in 0..n_bus {
                if bus_ik_inv[m] <= 0.0 { continue; }
                let anc = lca(f, m);
                let z_fm = z_th_mag[anc];
                ik_inv_f += (z_fm / z_ff) * bus_ik_inv[m];
            }
            let ik3 = ik_grid + ik_inv_f;
            let rx = r_th[f] / x_th[f].max(1e-9);
            let kappa = (1.02 + 0.98 * (-3.0 * rx).exp()).clamp(1.02, 2.0);
            let ip = kappa * SQRT2 * ik_grid + SQRT2 * ik_inv_f;
            bus_ik3_ka[f] = ik3;
            if ik3 > max_ik3 { max_ik3 = ik3; max_sc_bus = f; }
            if ik3 < min_ik3 { min_ik3 = ik3; }
            if ip > max_ip { max_ip = ip; }
        }
        let req_icu = max_ik3 * 1.15;
        let rec_icu = STD_ICU_KA.iter().copied().find(|&r| r >= req_icu).unwrap_or(req_icu.ceil());

        (
            (gen_mwh, poi_mwh, loss_mwh, loss_pct),
            (vmax_all, vmin_all, worst_bus, v_viol_hrs, max_load_all, ovl_hrs, unconv_hrs),
            (svg_cap_mvar, svg_ind_mvar, svg_rec, max_q_poi, min_q_poi),
            (max_ik3, min_ik3, max_ip, max_sc_bus, rec_icu),
            bus_ik3_ka,
        )
    }))
}

#[derive(Clone, Copy)]
struct FloodCell {
    z: f64,
    idx: usize,
}
impl PartialEq for FloodCell {
    fn eq(&self, other: &Self) -> bool {
        self.idx == other.idx && self.z.to_bits() == other.z.to_bits()
    }
}
impl Eq for FloodCell {}
impl Ord for FloodCell {
    fn cmp(&self, other: &Self) -> Ordering {
        // Min-heap ordering matching Python heapq tuple (z, idx) identically
        other.z.total_cmp(&self.z).then_with(|| other.idx.cmp(&self.idx))
    }
}
impl PartialOrd for FloodCell {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Return type for `analyze_dem_hydrology_rs`:
/// `(summary_tuple, drainage_polylines, asset_risks)`
/// where `summary_tuple = (runoff_depth_mm, total_runoff_m3, max_flow_area_m2, max_depression_depth_m, channel_cell_count, total_drainage_length_m)`
/// and `asset_risks` is `Vec<(asset_id, depression_depth_m, contributing_area_m2, risk_level)>` (risk_level 3 = outside_dem).
#[allow(clippy::type_complexity)]
pub type DemHydrologyResult = (
    (f64, f64, f64, f64, usize, f64),
    Vec<Vec<[f64; 2]>>,
    Vec<(i64, f64, f64, u8)>,
);

/// DEM Priority-Flood depression filling, D8 flow direction & exact topological flow accumulation,
/// SCS-CN stormwater runoff, concentrated drainage gully polyline tracing, and asset flood/scour risk audit.
#[pyfunction]
#[pyo3(signature = (
    z_grid, nx, ny, origin_x, origin_y, cell_size_m,
    design_rainfall_mm=120.0, curve_number=78.0, channel_threshold_m2=2500.0,
    asset_points=vec![]
))]
#[allow(clippy::too_many_arguments)]
pub fn analyze_dem_hydrology_rs(
    py: Python<'_>,
    z_grid: Vec<f64>,
    nx: usize,
    ny: usize,
    origin_x: f64,
    origin_y: f64,
    cell_size_m: f64,
    design_rainfall_mm: f64,
    curve_number: f64,
    channel_threshold_m2: f64,
    asset_points: Vec<([f64; 2], i64)>,
) -> PyResult<DemHydrologyResult> {
    if nx < 3 || ny < 3 || z_grid.len() != nx * ny {
        return Err(PyValueError::new_err("z_grid must have nx >= 3, ny >= 3 and length == nx * ny"));
    }
    if !(origin_x.is_finite() && origin_y.is_finite() && cell_size_m.is_finite() && cell_size_m > 0.0
        && design_rainfall_mm.is_finite() && design_rainfall_mm >= 0.0
        && curve_number.is_finite() && (30.0..=98.0).contains(&curve_number)
        && channel_threshold_m2.is_finite() && channel_threshold_m2 > 0.0)
    {
        return Err(PyValueError::new_err("Invalid DEM hydrology parameters"));
    }
    for (i, &z) in z_grid.iter().enumerate() {
        if !z.is_finite() {
            return Err(PyValueError::new_err(format!("Non-finite elevation at cell {i}")));
        }
    }
    for &(pt, _) in &asset_points {
        if !pt[0].is_finite() || !pt[1].is_finite() {
            return Err(PyValueError::new_err("Non-finite asset point coordinate"));
        }
    }

    Ok(py.allow_threads(move || {
        let n = nx * ny;
        const DX: [isize; 8] = [1, 1, 0, -1, -1, -1, 0, 1];
        const DY: [isize; 8] = [0, 1, 1, 1, 0, -1, -1, -1];
        const DIST: [f64; 8] = [1.0, SQRT2, 1.0, SQRT2, 1.0, SQRT2, 1.0, SQRT2];
        const EPS_GRAD: f64 = 1e-4;

        // 1. Priority-Flood depression filling: track physical spill elevation (`z_spill`)
        // separately from `z_fill` (+EPS_GRAD strictly for D8 drainage routing) so ponding depth is uninflated.
        let mut z_fill = z_grid.clone();
        let mut z_spill = z_grid.clone();
        let mut visited = vec![false; n];
        let mut heap: BinaryHeap<FloodCell> = BinaryHeap::with_capacity(n);
        for y in 0..ny {
            for x in 0..nx {
                if x == 0 || y == 0 || x == nx - 1 || y == ny - 1 {
                    let idx = y * nx + x;
                    visited[idx] = true;
                    heap.push(FloodCell { z: z_fill[idx], idx });
                }
            }
        }
        let mut max_dep = 0.0_f64;
        let mut dep_depth = vec![0.0_f64; n];
        while let Some(cell) = heap.pop() {
            let cx = (cell.idx % nx) as isize;
            let cy = (cell.idx / nx) as isize;
            let parent_spill = z_spill[cell.idx];
            for k in 0..8 {
                let nx_i = cx + DX[k];
                let ny_i = cy + DY[k];
                if nx_i < 0 || ny_i < 0 || nx_i >= nx as isize || ny_i >= ny as isize {
                    continue;
                }
                let nidx = (ny_i as usize) * nx + (nx_i as usize);
                if visited[nidx] { continue; }
                visited[nidx] = true;
                if z_spill[nidx] < parent_spill {
                    z_spill[nidx] = parent_spill;
                    let d = (parent_spill - z_grid[nidx]).max(0.0);
                    dep_depth[nidx] = d;
                    if d > max_dep { max_dep = d; }
                }
                let min_route = cell.z + EPS_GRAD;
                if z_fill[nidx] < min_route {
                    z_fill[nidx] = min_route;
                }
                heap.push(FloodCell { z: z_fill[nidx], idx: nidx });
            }
        }

        // 2. D8 steepest-descent flow direction & topological O(N) flow accumulation
        let mut downstream: Vec<Option<usize>> = vec![None; n];
        let mut in_deg = vec![0u32; n];
        for y in 1..(ny - 1) {
            for x in 1..(nx - 1) {
                let idx = y * nx + x;
                let zc = z_fill[idx];
                let mut best_slope = 0.0_f64;
                let mut best_nbr: Option<usize> = None;
                for k in 0..8 {
                    let nidx = ((y as isize + DY[k]) as usize) * nx + ((x as isize + DX[k]) as usize);
                    let slp = (zc - z_fill[nidx]) / DIST[k];
                    if slp > best_slope {
                        best_slope = slp;
                        best_nbr = Some(nidx);
                    }
                }
                if let Some(dn) = best_nbr {
                    downstream[idx] = Some(dn);
                    in_deg[dn] += 1;
                }
            }
        }

        let mut acc_cells = vec![1usize; n];
        let mut queue: VecDeque<usize> = VecDeque::with_capacity(n);
        for (i, &deg) in in_deg.iter().enumerate() {
            if deg == 0 {
                queue.push_back(i);
            }
        }
        let mut max_acc = 1usize;
        while let Some(u) = queue.pop_front() {
            if acc_cells[u] > max_acc {
                max_acc = acc_cells[u];
            }
            if let Some(v) = downstream[u] {
                acc_cells[v] += acc_cells[u];
                in_deg[v] -= 1;
                if in_deg[v] == 0 {
                    queue.push_back(v);
                }
            }
        }

        let cell_area = cell_size_m * cell_size_m;
        let max_flow_area = (max_acc as f64) * cell_area;
        let thresh_cells = ((channel_threshold_m2 / cell_area).ceil() as usize).max(2);

        // 3. SCS-CN stormwater runoff depth & site total volume
        let s_mm = 25.4 * (1000.0 / curve_number - 10.0);
        let ia_mm = 0.2 * s_mm;
        let runoff_mm = if design_rainfall_mm > ia_mm {
            let num = design_rainfall_mm - ia_mm;
            (num * num) / (num + s_mm)
        } else {
            0.0
        };
        let total_runoff_m3 = (runoff_mm * 0.001) * ((n as f64) * cell_area);

        // 4. Trace concentrated drainage gully polylines starting from channel heads (deterministic order)
        let is_channel: Vec<bool> = acc_cells.iter().map(|&c| c >= thresh_cells).collect();
        let channel_count = is_channel.iter().filter(|&&b| b).count();
        let mut chan_in_deg = vec![0u32; n];
        for i in 0..n {
            if is_channel[i] {
                if let Some(v) = downstream[i] {
                    if is_channel[v] {
                        chan_in_deg[v] += 1;
                    }
                }
            }
        }
        let cell_xy = |idx: usize| -> [f64; 2] {
            let cx = (idx % nx) as f64;
            let cy = (idx / nx) as f64;
            [origin_x + (cx + 0.5) * cell_size_m, origin_y + (cy + 0.5) * cell_size_m]
        };
        let mut traced = vec![false; n];
        let mut polylines: Vec<Vec<[f64; 2]>> = Vec::new();
        let mut total_drain_m = 0.0_f64;
        for start in 0..n {
            if !is_channel[start] || chan_in_deg[start] != 0 || traced[start] {
                continue;
            }
            let mut line: Vec<[f64; 2]> = Vec::new();
            let mut cur = start;
            loop {
                line.push(cell_xy(cur));
                if traced[cur] { break; }
                traced[cur] = true;
                match downstream[cur] {
                    Some(nxt) if is_channel[nxt] => {
                        let a = cell_xy(cur);
                        let b = cell_xy(nxt);
                        total_drain_m += (b[0] - a[0]).hypot(b[1] - a[1]);
                        cur = nxt;
                    }
                    _ => break,
                }
            }
            if line.len() >= 2 {
                polylines.push(line);
            }
        }

        // 5. Asset flood/ponding & gully scour risk audit (explicitly flag outside-DEM assets as risk_level = 3)
        let mut asset_risks: Vec<(i64, f64, f64, u8)> = Vec::with_capacity(asset_points.len());
        let max_x = origin_x + (nx as f64) * cell_size_m;
        let max_y = origin_y + (ny as f64) * cell_size_m;
        for (pt, aid) in asset_points {
            if pt[0] < origin_x || pt[0] > max_x || pt[1] < origin_y || pt[1] > max_y {
                asset_risks.push((aid, f64::NAN, f64::NAN, 3));
                continue;
            }
            let ix = (((pt[0] - origin_x) / cell_size_m).floor() as isize).clamp(0, (nx - 1) as isize) as usize;
            let iy = (((pt[1] - origin_y) / cell_size_m).floor() as isize).clamp(0, (ny - 1) as isize) as usize;
            let idx = iy * nx + ix;
            let dep = dep_depth[idx];
            let area_m2 = (acc_cells[idx] as f64) * cell_area;
            let risk: u8 = if dep >= 0.25 || area_m2 >= channel_threshold_m2 {
                2
            } else if dep >= 0.05 || area_m2 >= 0.35 * channel_threshold_m2 {
                1
            } else {
                0
            };
            asset_risks.push((aid, dep, area_m2, risk));
        }

        (
            (runoff_mm, total_runoff_m3, max_flow_area, max_dep, channel_count, total_drain_m),
            polylines,
            asset_risks,
        )
    }))
}
