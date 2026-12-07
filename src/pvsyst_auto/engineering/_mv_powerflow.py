"""8,760h Radial MV Collector Load-Flow (Backward-Forward Sweep), POI SVG Reactive Power Sizing,
and IEC 60909-0 Three-Phase Short-Circuit Fault Audit.

Powered by `rayon`-parallel Rust ``simulate_mv_loadflow_and_sc_rs``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core


def simulate_mv_loadflow_and_short_circuit(
    *,
    edges: list[tuple[int, int, float, float, float, float]],
    bus_rated_kw: list[float],
    hourly_pu_p: list[float],
    v_nom_kv: float = 35.0,
    v_slack_pu: float = 1.0,
    v_min_pu: float = 0.95,
    v_max_pu: float = 1.05,
    target_pf_poi: float = 0.95,
    inverter_pf: float = 1.0,
    s_sc_grid_mva: float = 500.0,
    grid_xr_ratio: float = 10.0,
    tx_s_mva: float = 0.0,
    tx_uk_pct: float = 10.5,
    tx_xr_ratio: float = 15.0,
    inv_sc_factor: float = 1.2,
    c_max: float = 1.1,
) -> dict[str, Any]:
    """Run 8,760h radial MV Backward-Forward Sweep load-flow, POI SVG sizing, and IEC 60909-0 short-circuit audit."""
    scalars = (
        ("v_nom_kv", v_nom_kv, 1e-6, 1e6), ("v_slack_pu", v_slack_pu, 0.8, 1.2),
        ("v_min_pu", v_min_pu, 0.5, 1.5), ("v_max_pu", v_max_pu, 0.5, 1.5),
        ("target_pf_poi", target_pf_poi, 0.5, 1.0),
        ("s_sc_grid_mva", s_sc_grid_mva, 1e-6, 1e9), ("grid_xr_ratio", grid_xr_ratio, 1e-6, 1e4),
        ("tx_s_mva", tx_s_mva, 0.0, 1e6), ("tx_uk_pct", tx_uk_pct, 1e-6, 100.0),
        ("tx_xr_ratio", tx_xr_ratio, 1e-6, 1e4), ("inv_sc_factor", inv_sc_factor, 0.0, 3.0),
        ("c_max", c_max, 0.9, 1.2),
    )
    for name, val, lo, hi in scalars:
        if isinstance(val, bool) or not math.isfinite(float(val)) or not (lo <= float(val) <= hi):
            raise ValueError(f"Invalid {name}")
    if isinstance(inverter_pf, bool) or not math.isfinite(float(inverter_pf)) or not (0.5 <= abs(float(inverter_pf)) <= 1.0):
        raise ValueError("Invalid inverter_pf")
    if float(v_max_pu) <= float(v_min_pu):
        raise ValueError("v_max_pu must exceed v_min_pu")

    rs = require_rust_core()
    en, vt, rq, sc, bus_ik3 = rs.simulate_mv_loadflow_and_sc_rs(
        edges, bus_rated_kw, hourly_pu_p,
        float(v_nom_kv), float(v_slack_pu), float(v_min_pu), float(v_max_pu),
        float(target_pf_poi), float(inverter_pf), float(s_sc_grid_mva), float(grid_xr_ratio),
        float(tx_s_mva), float(tx_uk_pct), float(tx_xr_ratio), float(inv_sc_factor), float(c_max),
    )
    backend = "rust_mv_loadflow_sc"

    gen_mwh, poi_mwh, loss_mwh, loss_pct = en
    vmax, vmin, worst_bus, v_viol, max_load, ovl_hrs, unconv_hrs = vt
    svg_cap, svg_ind, svg_rec, max_q, min_q = rq
    max_ik3, min_ik3, max_ip, max_sc_bus, rec_icu = sc

    return {
        "backend": backend,
        "bus_count": len(bus_rated_kw),
        "hours_evaluated": len(hourly_pu_p),
        "v_nom_kv": float(v_nom_kv),
        "loadflow_converged": int(unconv_hrs) == 0,
        "unconverged_hours": int(unconv_hrs),
        "energy": {
            "total_generation_mwh": round(float(gen_mwh), 3),
            "total_poi_export_mwh": round(float(poi_mwh), 3),
            "annual_mv_loss_mwh": round(float(loss_mwh), 3),
            "annual_mv_loss_pct": round(float(loss_pct), 4),
        },
        "voltage_thermal": {
            "max_bus_v_pu": round(float(vmax), 5),
            "min_bus_v_pu": round(float(vmin), 5),
            "worst_overvoltage_bus": int(worst_bus),
            "voltage_violation_hours": int(v_viol),
            "max_branch_loading_pct": round(float(max_load), 2),
            "overloaded_branch_hours": int(ovl_hrs),
            "voltage_compliant": int(v_viol) == 0 and int(unconv_hrs) == 0,
            "thermal_compliant": int(ovl_hrs) == 0 and int(unconv_hrs) == 0,
        },
        "reactive_svg_sizing": {
            "target_pf_poi": float(target_pf_poi),
            "required_svg_capacitive_mvar": round(float(svg_cap), 3),
            "required_svg_inductive_mvar": round(float(svg_ind), 3),
            "recommended_svg_rating_mvar": round(float(svg_rec), 3),
            "max_poi_q_mvar": round(float(max_q), 3),
            "min_poi_q_mvar": round(float(min_q), 3),
        },
        "iec60909_short_circuit": {
            "duty_basis": "max_duty_cmax",
            "max_ik3_ka": round(float(max_ik3), 3),
            "min_bus_ik3_max_duty_ka": round(float(min_ik3), 3),
            "max_peak_ip_ka": round(float(max_ip), 3),
            "max_fault_bus": int(max_sc_bus),
            "recommended_switchgear_icu_ka": round(float(rec_icu), 1),
            "bus_ik3_ka": [round(float(x), 3) for x in bus_ik3],
        },
    }
