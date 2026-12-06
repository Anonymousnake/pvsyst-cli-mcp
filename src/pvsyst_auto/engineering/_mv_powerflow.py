"""8,760h Radial MV Collector Load-Flow (Backward-Forward Sweep), POI SVG Reactive Power Sizing,
and IEC 60909-0 Three-Phase Short-Circuit Fault Audit (v0.36.0).

Uses `rayon`-parallel Rust ``simulate_mv_loadflow_and_sc_rs`` with exact 1:1 pure-Python fallback
under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

from collections import deque
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_SQRT3 = math.sqrt(3.0)
_SQRT2 = math.sqrt(2.0)
_STD_ICU_KA: tuple[float, ...] = (16.0, 20.0, 25.0, 31.5, 40.0, 50.0, 63.0)


def _simulate_mv_loadflow_sc_py(
    edges, bus_rated_kw, hourly_pu_p,
    v_nom_kv, v_slack_pu, v_min_pu, v_max_pu, target_pf_poi, inverter_pf,
    s_sc_grid_mva, grid_xr_ratio, tx_s_mva, tx_uk_pct, tx_xr_ratio, inv_sc_factor, c_max,
):
    n_bus = len(bus_rated_kw)
    if n_bus < 2 or len(edges) != n_bus - 1:
        raise ValueError("Radial MV network requires n_bus >= 2 and exactly n_bus - 1 tree edges")
    if not hourly_pu_p:
        raise ValueError("hourly_pu_p must be non-empty")
    for i, kw in enumerate(bus_rated_kw):
        if not math.isfinite(float(kw)) or float(kw) < 0.0:
            raise ValueError(f"Invalid bus_rated_kw at bus {i}")
    for i, p in enumerate(hourly_pu_p):
        if not math.isfinite(float(p)) or float(p) < 0.0:
            raise ValueError(f"Invalid hourly_pu_p at index {i}")

    children: list[list[tuple[int, float, float, float, float]]] = [[] for _ in range(n_bus)]
    in_deg = [0] * n_bus
    for u, v, r, x, b_us, i_rat in edges:
        ui, vi = int(u), int(v)
        rf, xf, bf, irf = float(r), float(x), float(b_us), float(i_rat)
        if ui < 0 or vi < 0 or ui >= n_bus or vi >= n_bus or ui == vi:
            raise ValueError("Invalid edge bus index or self-loop")
        if not (math.isfinite(rf) and rf >= 0.0 and math.isfinite(xf) and xf >= 0.0 and math.isfinite(bf) and bf >= 0.0 and math.isfinite(irf) and irf > 0.0):
            raise ValueError("Invalid branch impedance, susceptance, or ampacity")
        children[ui].append((vi, rf, xf, bf, irf))
        in_deg[vi] += 1
    if in_deg[0] != 0 or any(d != 1 for d in in_deg[1:]):
        raise ValueError("Edges must form a directed rooted tree with slack bus 0 as root")

    topo: list[int] = []
    parent_of = [0] * n_bus
    branch_params = [(0.0, 0.0, 0.0, 1.0)] * n_bus
    q = deque([0])
    while q:
        u = q.popleft()
        topo.append(u)
        for v, r, x, b_us, i_rat in children[u]:
            parent_of[v] = u
            branch_params[v] = (r, x, b_us, i_rat)
            q.append(v)
    if len(topo) != n_bus:
        raise ValueError("Edges contain a cycle or disconnected bus")

    z_base = v_nom_kv * v_nom_kv
    i_base_a = 1000.0 / (_SQRT3 * v_nom_kv)
    branch_pu = [(r / z_base, x / z_base, (b_us * 1e-6) * z_base, i_rat) for r, x, b_us, i_rat in branch_params]
    bus_p_mw = [float(kw) / 1000.0 for kw in bus_rated_kw]
    inv_tan = (math.copysign(1.0, inverter_pf) * math.sqrt(max(0.0, 1.0 / (inverter_pf * inverter_pf) - 1.0))) if abs(inverter_pf) < 1.0 - 1e-9 else 0.0
    tgt_tan = math.sqrt(max(0.0, 1.0 / (target_pf_poi * target_pf_poi) - 1.0)) if target_pf_poi < 1.0 - 1e-9 else 0.0
    rev_topo = list(reversed(topo))

    gen_mwh = poi_mwh = loss_mwh = 0.0
    vmax_all = vmin_all = v_slack_pu
    worst_bus = v_viol_hrs = ovl_hrs = unconv_hrs = 0
    max_load_all = svg_cap = svg_ind = 0.0
    max_q_poi, min_q_poi = -math.inf, math.inf

    for pu_raw in hourly_pu_p:
        pu_p = float(pu_raw)
        v_bus = [complex(v_slack_pu, 0.0)] * n_bus
        i_br = [0j] * n_bus
        converged = False
        for _ in range(40):
            max_dv = 0.0
            for b in rev_topo:
                if b == 0:
                    continue
                pg = bus_p_mw[b] * pu_p
                sg = complex(pg, pg * inv_tan)
                i_tot = (sg / v_bus[b]).conjugate() + complex(0.0, -0.5 * branch_pu[b][2]) * v_bus[b]
                for ch, *_ in children[b]:
                    i_tot += i_br[ch] + complex(0.0, -0.5 * branch_pu[ch][2]) * v_bus[b]
                i_br[b] = i_tot
            for b in topo:
                if b == 0:
                    continue
                r_pu, x_pu, _, _ = branch_pu[b]
                vn = v_bus[parent_of[b]] + i_br[b] * complex(r_pu, x_pu)
                dv = abs(vn - v_bus[b])
                if dv > max_dv:
                    max_dv = dv
                v_bus[b] = vn
            if math.isfinite(max_dv) and max_dv < 1e-7:
                converged = True
                break
            if not math.isfinite(max_dv):
                break
        if converged and any(not (math.isfinite(v.real) and math.isfinite(v.imag)) or abs(v) < 0.1 for v in v_bus):
            converged = False

        p_gen_0 = bus_p_mw[0] * pu_p
        q_gen_0 = p_gen_0 * inv_tan
        p_gen_h = p_gen_0
        p_loss_h = max_lh = 0.0
        vmax_h = vmin_h = v_slack_pu
        vmax_b = 0
        any_ovl = not converged
        for b in range(1, n_bus):
            p_gen_h += bus_p_mw[b] * pu_p
            r_pu, _, b_pu, i_rat = branch_pu[b]
            i_ser = i_br[b]
            i_mag = abs(i_ser)
            p_loss_h += i_mag * i_mag * r_pu
            vm = abs(v_bus[b])
            if vm > vmax_h:
                vmax_h, vmax_b = vm, b
            if vm < vmin_h:
                vmin_h = vm
            i_child_t = abs(i_ser + complex(0.0, 0.5 * b_pu) * v_bus[b])
            i_parent_t = abs(i_ser + complex(0.0, -0.5 * b_pu) * v_bus[parent_of[b]])
            lp = (max(i_mag, i_child_t, i_parent_t) * i_base_a / i_rat) * 100.0
            if lp > max_lh:
                max_lh = lp
            if lp > 100.0 + 1e-6:
                any_ovl = True
        i_poi = sum((i_br[ch] + complex(0.0, -0.5 * branch_pu[ch][2]) * v_bus[0] for ch, *_ in children[0]), 0j)
        s_poi = v_bus[0] * i_poi.conjugate()
        p_poi, q_poi = s_poi.real + p_gen_0, s_poi.imag + q_gen_0
        gen_mwh += p_gen_h
        poi_mwh += p_poi
        loss_mwh += p_loss_h
        if vmax_h > vmax_all:
            vmax_all, worst_bus = vmax_h, vmax_b
        if vmin_h < vmin_all:
            vmin_all = vmin_h
        if (not converged) or vmin_h < v_min_pu - 1e-6 or vmax_h > v_max_pu + 1e-6:
            v_viol_hrs += 1
        if not converged:
            unconv_hrs += 1
        if max_lh > max_load_all:
            max_load_all = max_lh
        if any_ovl:
            ovl_hrs += 1
        max_q_poi = max(max_q_poi, q_poi)
        min_q_poi = min(min_q_poi, q_poi)
        svg_cap = max(svg_cap, max(0.0, max(0.0, p_poi) * tgt_tan - q_poi))
        svg_ind = max(svg_ind, max(0.0, q_poi + max(0.0, p_poi) * tgt_tan))

    loss_pct = max(0.0, min(100.0, loss_mwh / gen_mwh * 100.0)) if gen_mwh > 1e-6 else 0.0
    svg_rec = max(svg_cap, svg_ind)

    z_q = c_max * v_nom_kv * v_nom_kv / s_sc_grid_mva
    x_q = z_q * grid_xr_ratio / math.hypot(1.0, grid_xr_ratio)
    r_q = x_q / grid_xr_ratio
    if tx_s_mva > 1e-6:
        z_t = (tx_uk_pct / 100.0) * v_nom_kv * v_nom_kv / tx_s_mva
        x_tr = z_t * tx_xr_ratio / math.hypot(1.0, tx_xr_ratio)
        r_tr = x_tr / tx_xr_ratio
        x_t_pu = (tx_uk_pct / 100.0) * tx_xr_ratio / math.hypot(1.0, tx_xr_ratio)
        kt = 0.95 * c_max / (1.0 + 0.6 * x_t_pu)
        r_t, x_t = r_tr * kt, x_tr * kt
    else:
        r_t = x_t = 0.0

    r_th = [0.0] * n_bus
    x_th = [0.0] * n_bus
    depth = [0] * n_bus
    r_th[0], x_th[0] = r_q + r_t, x_q + x_t
    for b in topo:
        if b == 0:
            continue
        p = parent_of[b]
        r_th[b] = r_th[p] + branch_params[b][0]
        x_th[b] = x_th[p] + branch_params[b][1]
        depth[b] = depth[p] + 1

    z_th_mag = [max(1e-9, math.hypot(r_th[b], x_th[b])) for b in range(n_bus)]

    def _lca(a: int, b: int) -> int:
        while depth[a] > depth[b]:
            a = parent_of[a]
        while depth[b] > depth[a]:
            b = parent_of[b]
        while a != b:
            a, b = parent_of[a], parent_of[b]
        return a

    bus_ik_inv = [inv_sc_factor * mw / (_SQRT3 * v_nom_kv) for mw in bus_p_mw]
    bus_ik3 = [0.0] * n_bus
    max_ik3 = max_ip = 0.0
    min_ik3 = math.inf
    max_sc_bus = 0
    for f in range(n_bus):
        z_ff = z_th_mag[f]
        ik_g = c_max * v_nom_kv / (_SQRT3 * z_ff)
        ik_inv_f = sum((z_th_mag[_lca(f, m)] / z_ff) * bus_ik_inv[m] for m in range(n_bus) if bus_ik_inv[m] > 0.0)
        ik3 = ik_g + ik_inv_f
        rx = r_th[f] / max(1e-9, x_th[f])
        kappa = max(1.02, min(2.0, 1.02 + 0.98 * math.exp(-3.0 * rx)))
        ip = kappa * _SQRT2 * ik_g + _SQRT2 * ik_inv_f
        bus_ik3[f] = ik3
        if ik3 > max_ik3:
            max_ik3, max_sc_bus = ik3, f
        if ik3 < min_ik3:
            min_ik3 = ik3
        if ip > max_ip:
            max_ip = ip
    req_icu = max_ik3 * 1.15
    rec_icu = next((r for r in _STD_ICU_KA if r >= req_icu), math.ceil(req_icu))
    return (
        (gen_mwh, poi_mwh, loss_mwh, loss_pct),
        (vmax_all, vmin_all, worst_bus, v_viol_hrs, max_load_all, ovl_hrs, unconv_hrs),
        (svg_cap, svg_ind, svg_rec, max_q_poi, min_q_poi),
        (max_ik3, min_ik3, max_ip, max_sc_bus, rec_icu),
        bus_ik3,
    )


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

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "simulate_mv_loadflow_and_sc_rs"):
        en, vt, rq, sc, bus_ik3 = rs.simulate_mv_loadflow_and_sc_rs(
            edges, bus_rated_kw, hourly_pu_p,
            float(v_nom_kv), float(v_slack_pu), float(v_min_pu), float(v_max_pu),
            float(target_pf_poi), float(inverter_pf), float(s_sc_grid_mva), float(grid_xr_ratio),
            float(tx_s_mva), float(tx_uk_pct), float(tx_xr_ratio), float(inv_sc_factor), float(c_max),
        )
        backend = "rust_mv_loadflow_sc"
    else:
        en, vt, rq, sc, bus_ik3 = _simulate_mv_loadflow_sc_py(
            edges, bus_rated_kw, hourly_pu_p,
            float(v_nom_kv), float(v_slack_pu), float(v_min_pu), float(v_max_pu),
            float(target_pf_poi), float(inverter_pf), float(s_sc_grid_mva), float(grid_xr_ratio),
            float(tx_s_mva), float(tx_uk_pct), float(tx_xr_ratio), float(inv_sc_factor), float(c_max),
        )
        backend = "python_mv_loadflow_sc"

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
