"""3-Bypass-Diode (Full-Cell / Half-Cut 2x3) String Electrical Mismatch Engine (v0.30.0).

Uses Rust ``simulate_string_electrical_mismatch_rs`` with exact 1:1 pure-Python fallback under
``PVSYST_DISABLE_RUST=1``. Uses O(B log B) sorted bypass-diode sweep over absolute W/m2 currents,
unified half-cut/full-cell circuits, and dynamic tracker pose support.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bifacial_vf import _solar_vec_py
from pvsyst_auto.workflows._bvh_surrogate import (
    _DEG2RAD,
    _ray_aabb_hit_py,
    _ray_tri_hit_py,
    _tri_with_aabb,
    generate_clear_sky_meteo,
)


def _exact_string_mpp_abs_py(sub_wm2: list[float], v_diode: float = 0.045) -> float:
    b = len(sub_wm2)
    if b == 0:
        return 0.0
    s_sorted = sorted(sub_wm2, reverse=True)
    best_p = 0.0
    for m in range(1, b + 1):
        i_cur = s_sorted[m - 1]
        if i_cur <= 1e-6:
            break
        v_eff = m - (b - m) * v_diode
        if v_eff > 0.0:
            p = i_cur * (v_eff / 3.0)
            if p > best_p:
                best_p = p
    return best_p


def _module_sub_currents_py(g_beam: float, g_diff: float, sub_shd: list[float], half_cut: bool) -> list[float]:
    if half_cut:
        return [
            0.5 * (max(0.0, g_diff + g_beam * (1.0 - sub_shd[k])) + max(0.0, g_diff + g_beam * (1.0 - sub_shd[k + 3])))
            for k in range(3)
        ]
    return [max(0.0, g_diff + g_beam * (1.0 - max(sub_shd[k], sub_shd[k + 3]))) for k in range(3)]


def _simulate_mismatch_py(
    latitude_deg: float,
    ghi: list[float],
    dhi: list[float],
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]],
    compact_groups: list[int],
    n_grp: int,
    cell_layout: str,
    pvsyst_frame: bool,
    mlpe_eta: float,
    tracker_meta: list[tuple[bool, float, float, bool]],
    skip_string_compare: bool,
) -> tuple[list[float], list[float], list[list[float]], tuple[float, float, float, float, float]]:
    half_cut = cell_layout == "half_cut"
    n_tbl = len(table_quads)
    if n_tbl == 0:
        return [], [], [], (0.0, 0.0, 0.0, 0.0, 1.0)

    all_tris = []
    for idx, (c0, c1, c2, c3, oid) in enumerate(table_quads):
        if tracker_meta[idx][0]:
            continue
        all_tris.append(_tri_with_aabb(c0, c1, c2, oid))
        all_tris.append(_tri_with_aabb(c0, c2, c3, oid))
    for a, b, c in obstacle_tris:
        all_tris.append(_tri_with_aabb(a, b, c, -2147483648))

    lat_rad = latitude_deg * _DEG2RAD
    daylight = []
    for h in range(len(ghi)):
        g_hor = max(0.0, ghi[h])
        if g_hor <= 1.0:
            continue
        sun_enu, sin_alt, _ = _solar_vec_py(lat_rad, h)
        if sin_alt <= 0.0175:
            continue
        d_hor = max(0.0, min(g_hor, dhi[h]))
        dni = max(0.0, min(1200.0, (g_hor - d_hor) / sin_alt))
        if dni <= 1.0 and d_hor <= 1.0:
            continue
        sun_scene = (-sun_enu[0], -sun_enu[1], sun_enu[2]) if pvsyst_frame else sun_enu
        day = (h // 24) % 365
        daylight.append((min(3, (day * 4) // 365) * 6 + min(5, (h % 24) // 4), sun_scene, sun_enu, dni, d_hor))

    sub_uvs = (
        ((0.18, 0.16), (0.38, 0.16)),
        ((0.18, 0.50), (0.38, 0.50)),
        ((0.18, 0.84), (0.38, 0.84)),
        ((0.62, 0.16), (0.82, 0.16)),
        ((0.62, 0.50), (0.82, 0.50)),
        ((0.62, 0.84), (0.82, 0.84)),
    )
    sgn_axis = -1.0 if pvsyst_frame else 1.0
    tbl_geom = []
    for c0, c1, c2, c3, oid in table_quads:
        ctr = (0.25 * (c0[0] + c1[0] + c2[0] + c3[0]), 0.25 * (c0[1] + c1[1] + c2[1] + c3[1]), 0.25 * (c0[2] + c1[2] + c2[2] + c3[2]))
        ux, uy, uz = c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2]
        vx, vy, vz = c3[0] - c0[0], c3[1] - c0[1], c3[2] - c0[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        if nx * nx + ny * ny + nz * nz <= 1e-12:
            ux, uy, uz = c2[0] - c0[0], c2[1] - c0[1], c2[2] - c0[2]
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        nl = math.sqrt(nx * nx + ny * ny + nz * nz)
        nv = (nx / nl, ny / nl, nz / nl) if nl > 1e-12 else (0.0, 0.0, 1.0)
        if nv[2] < 0.0:
            nv = (-nv[0], -nv[1], -nv[2])
        phi_park = math.atan2(nv[0] * sgn_axis, nv[2])
        pts = []
        for s_uv in sub_uvs:
            pair = []
            for u, v in s_uv:
                bx = c0[0] * (1.0 - u) + c1[0] * u
                by = c0[1] * (1.0 - u) + c1[1] * u
                bz = c0[2] * (1.0 - u) + c1[2] * u
                tx = c3[0] * (1.0 - u) + c2[0] * u
                ty = c3[1] * (1.0 - u) + c2[1] * u
                tz = c3[2] * (1.0 - u) + c2[2] * u
                pair.append((bx * (1.0 - v) + tx * v + nv[0] * 2e-3, by * (1.0 - v) + ty * v + nv[1] * 2e-3, bz * (1.0 - v) + tz * v + nv[2] * 2e-3))
            pts.append(pair)
        tbl_geom.append((nv, oid, ctr, phi_park, pts))

    n_trackers = sum(1 for t in tracker_meta if t[0])
    seq_grp = [(i * n_grp) // n_tbl for i in range(n_tbl)]
    t_raw = [0.0] * n_tbl
    t_lin = [0.0] * n_tbl
    t_elec = [0.0] * n_tbl
    t_bin_raw = [[0.0] * 24 for _ in range(n_tbl)]
    t_bin_elec = [[0.0] * 24 for _ in range(n_tbl)]
    tot_poa = tot_lin_loss = tot_seq_out = tot_mppt_out = tot_mlpe_out = 0.0

    for b_idx, sun_d, sun_enu, dni, d_hor in daylight:
        seq_subs: list[list[float]] = [] if skip_string_compare else [[] for _ in range(n_grp)]
        mppt_subs: list[list[float]] = [] if skip_string_compare else [[] for _ in range(n_grp)]
        for i, (nv, oid, ctr, phi_park, pts) in enumerate(tbl_geom):
            is_trk, gcr_raw, phi_max_deg, bt = tracker_meta[i]
            delta_phi = 0.0
            if not is_trk:
                cos_aoi = max(0.0, sun_d[0] * nv[0] + sun_d[1] * nv[1] + sun_d[2] * nv[2])
                cos_tilt = max(0.0, nv[2])
                f_row = 0.0
            else:
                gcr = max(0.05, min(0.98, gcr_raw))
                phi_max_r = max(0.0, min(89.0, phi_max_deg)) * _DEG2RAD
                phi_true = math.atan2(sun_enu[0], sun_enu[2])
                phi = max(-phi_max_r, min(phi_max_r, phi_true))
                f_row = 0.0
                cos_pt = abs(math.cos(phi_true))
                if n_trackers >= 2 and cos_pt < gcr:
                    if bt:
                        bt_d = math.acos(max(-1.0, min(1.0, cos_pt / gcr)))
                        phi = max(-phi_max_r, min(phi_max_r, phi_true - (1.0 if phi_true >= 0 else -1.0) * bt_d))
                    else:
                        tan_p = min(50.0, abs(sun_enu[0]) / max(sun_enu[2], 1e-4))
                        pw = abs(math.cos(phi)) + abs(math.sin(phi)) * tan_p
                        f_row = max(0.0, min(1.0, (gcr * pw - 1.0) / max(gcr * pw, 1e-6)))
                cos_aoi = max(0.0, sun_enu[0] * math.sin(phi) + sun_enu[2] * math.cos(phi))
                cos_tilt = max(0.0, math.cos(phi))
                delta_phi = phi - phi_park

            g_beam = dni * cos_aoi
            g_diff = d_hor * 0.5 * (1.0 + cos_tilt)
            g_poa = g_beam + g_diff
            sub_shd = [0.0] * 6
            if g_beam > 1.0 and all_tris:
                cd, sd = (math.cos(delta_phi), math.sin(delta_phi)) if is_trk else (1.0, 0.0)
                for s in range(6):
                    hits = 0
                    for pt in pts[s]:
                        if is_trk:
                            dx, dy, dz = pt[0] - ctr[0], pt[1] - ctr[1], pt[2] - ctr[2]
                            pt_r = (ctr[0] + dx * cd + sgn_axis * dz * sd, ctr[1] + dy, ctr[2] + dz * cd - sgn_axis * dx * sd)
                        else:
                            pt_r = pt
                        for tri, box in all_tris:
                            if tri[3] != oid and _ray_aabb_hit_py(pt_r, sun_d, box) and _ray_tri_hit_py(pt_r, sun_d, tri, oid):
                                hits += 1
                                break
                    sub_shd[s] = hits * 0.5
            if f_row > 1e-6:
                for strip in range(3):
                    fs = max(0.0, min(1.0, f_row * 3.0 - strip))
                    sub_shd[strip] = 1.0 - (1.0 - sub_shd[strip]) * (1.0 - fs)
                    sub_shd[strip + 3] = 1.0 - (1.0 - sub_shd[strip + 3]) * (1.0 - fs)

            mod_subs = _module_sub_currents_py(g_beam, g_diff, sub_shd, half_cut)
            mod_out = _exact_string_mpp_abs_py(mod_subs, 0.045)
            lin_l = (sum(sub_shd) / 6.0) * g_beam
            el_l = max(0.0, g_poa - mod_out)

            t_raw[i] += g_poa
            t_lin[i] += lin_l
            t_elec[i] += el_l
            t_bin_raw[i][b_idx] += g_poa
            t_bin_elec[i][b_idx] += el_l
            tot_poa += g_poa
            tot_lin_loss += lin_l
            tot_mlpe_out += mod_out * mlpe_eta
            if not skip_string_compare:
                seq_subs[seq_grp[i]].extend(mod_subs)
                mppt_subs[compact_groups[i]].extend(mod_subs)
        if not skip_string_compare:
            for g in range(n_grp):
                tot_seq_out += _exact_string_mpp_abs_py(seq_subs[g], 0.045)
                tot_mppt_out += _exact_string_mpp_abs_py(mppt_subs[g], 0.045)

    lin_pct = [(t_lin[i] / t_raw[i] * 100.0) if t_raw[i] > 1.0 else 0.0 for i in range(n_tbl)]
    elec_pct = [(t_elec[i] / t_raw[i] * 100.0) if t_raw[i] > 1.0 else 0.0 for i in range(n_tbl)]
    profs = [[(t_bin_elec[i][b] / t_bin_raw[i][b]) if t_bin_raw[i][b] > 1.0 else 0.0 for b in range(24)] for i in range(n_tbl)]
    ov_lin = (tot_lin_loss / tot_poa * 100.0) if tot_poa > 1.0 else 0.0
    ov_seq = ((tot_poa - tot_seq_out) / tot_poa * 100.0) if tot_poa > 1.0 else 0.0
    ov_mppt = ((tot_poa - tot_mppt_out) / tot_poa * 100.0) if tot_poa > 1.0 else 0.0
    ov_mlpe = ((tot_poa - tot_mlpe_out) / tot_poa * 100.0) if tot_poa > 1.0 else 0.0
    mism_ratio = (ov_seq / ov_lin) if ov_lin > 1e-6 else 1.0
    return lin_pct, elec_pct, profs, (ov_lin, ov_seq, ov_mppt, ov_mlpe, mism_ratio)


def simulate_string_electrical_mismatch(
    *,
    latitude_deg: float,
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
    mppt_groups: list[int] | None = None,
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
    cell_layout: str = "half_cut",
    pvsyst_frame: bool = True,
    mlpe_eta: float = 0.988,
    tracker_meta: list[tuple[bool, float, float, bool]] | None = None,
    skip_string_compare: bool = False,
) -> dict[str, Any]:
    """Run 3-bypass-diode SAH-BVH electrical mismatch analysis comparing String Inverter vs Shade-Aware MPPT vs MLPE."""
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if cell_layout not in ("half_cut", "full_cell"):
        raise ValueError("cell_layout must be 'half_cut' or 'full_cell'")
    if isinstance(mlpe_eta, bool) or not math.isfinite(float(mlpe_eta)) or not (0.85 <= float(mlpe_eta) <= 1.0):
        raise ValueError("mlpe_eta must be finite in [0.85, 1.0]")
    if (ghi_8760 is None) != (dhi_8760 is None):
        raise ValueError("Provide both ghi_8760 and dhi_8760 or omit both")
    if ghi_8760 is None:
        ghi_8760, dhi_8760, _ = generate_clear_sky_meteo(float(latitude_deg))
    if not ghi_8760 or len(dhi_8760) != len(ghi_8760):  # type: ignore[arg-type]
        raise ValueError("ghi_8760 and dhi_8760 must have matching non-zero length")
    for h, (gv, dv) in enumerate(zip(ghi_8760, dhi_8760)):  # type: ignore[arg-type]
        if not math.isfinite(float(gv)):
            raise ValueError(f"ghi_8760[{h}] must be finite")
        if not math.isfinite(float(dv)):
            raise ValueError(f"dhi_8760[{h}] must be finite")
    n_tbl = len(table_quads)
    raw_groups = list(mppt_groups) if mppt_groups is not None else [0] * n_tbl
    if len(raw_groups) != n_tbl:
        raise ValueError("mppt_groups length must match table_quads length")
    if any(isinstance(g, bool) or not isinstance(g, int) or g < 0 for g in raw_groups):
        raise ValueError("mppt_groups must contain non-negative integers")
    if tracker_meta is not None and len(tracker_meta) != n_tbl:
        raise ValueError("tracker_meta length must match table_quads length")
    uniq = {g: idx for idx, g in enumerate(sorted(set(raw_groups)))}
    compact_groups = [uniq[g] for g in raw_groups]
    n_grp = max(1, len(uniq))
    trk_list = list(tracker_meta) if tracker_meta is not None else [(False, 0.35, 55.0, True)] * n_tbl
    obs = list(obstacle_tris or [])

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "simulate_string_electrical_mismatch_rs"):
        lin_pct, elec_pct, profs, (ov_lin, ov_seq, ov_mppt, ov_mlpe, mism_r) = rs.simulate_string_electrical_mismatch_rs(
            float(latitude_deg), ghi_8760, dhi_8760, table_quads, obs, compact_groups,
            cell_layout, bool(pvsyst_frame), float(mlpe_eta), trk_list, bool(skip_string_compare),
        )
        backend = "rust_diode_mismatch"
    else:
        lin_pct, elec_pct, profs, (ov_lin, ov_seq, ov_mppt, ov_mlpe, mism_r) = _simulate_mismatch_py(
            float(latitude_deg), ghi_8760, dhi_8760, table_quads, obs, compact_groups, n_grp,
            cell_layout, bool(pvsyst_frame), float(mlpe_eta), trk_list, bool(skip_string_compare),
        )
        backend = "python_diode_mismatch"

    return {
        "enabled": True,
        "backend": backend,
        "cell_layout": cell_layout,
        "table_count": n_tbl,
        "overall_linear_loss_pct": round(float(ov_lin), 3),
        "overall_electrical_loss_pct": round(float(ov_seq), 3),
        "mismatch_amplification_ratio": round(float(mism_r), 3),
        "architecture_comparison": {
            "string_inverter_loss_pct": round(float(ov_seq), 3),
            "shade_aware_mppt_loss_pct": round(float(ov_mppt), 3),
            "mlpe_optimizer_loss_pct": round(float(ov_mlpe), 3),
            "shade_mppt_recovery_pct_pts": round(float(ov_seq - ov_mppt), 3),
            "mlpe_recovery_pct_pts": round(float(ov_seq - ov_mlpe), 3),
        },
        "table_linear_loss_pct": [round(float(x), 3) for x in lin_pct],
        "table_electrical_loss_pct": [round(float(x), 3) for x in elec_pct],
        "table_mismatch_profiles_24d": profs,
    }
