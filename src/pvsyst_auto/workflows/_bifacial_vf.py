"""3D segmented ground-shadow view-factor bifacial rear irradiance engine (v0.30.0).

Uses Rust ``compute_bifacial_view_factor_3d_rs`` with exact 1:1 pure-Python fallback under
``PVSYST_DISABLE_RUST=1``. Includes hourly Faiman DC + exact AC/grid clipping.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bvh_surrogate import (
    _DEG2RAD,
    _ray_aabb_hit_py,
    _ray_tri_hit_py,
    _tri_with_aabb,
    generate_clear_sky_meteo,
)


def _solar_vec_py(lat_rad: float, hour_idx: int) -> tuple[tuple[float, float, float], float, float]:
    day = ((hour_idx // 24) % 365) + 1.0
    hod = (hour_idx % 24) + 0.5
    b = 2.0 * math.pi * (day - 81.0) / 365.0
    decl = 23.45 * _DEG2RAD * math.sin(2.0 * math.pi * (284.0 + day) / 365.0)
    eot = 9.87 * math.sin(2.0 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
    ha = ((hod - 12.0) * 15.0 + eot * 0.25) * _DEG2RAD
    sin_alt = max(-1.0, min(1.0, math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha)))
    cos_alt = math.sqrt(max(0.0, 1.0 - sin_alt * sin_alt))
    sx = -math.cos(decl) * math.sin(ha)
    sy = max(-1.0, min(1.0, math.cos(lat_rad) * math.sin(decl) - math.sin(lat_rad) * math.cos(decl) * math.cos(ha)))
    lxy = math.hypot(sx, sy)
    nx, ny = (sx * cos_alt / lxy, sy * cos_alt / lxy) if lxy > 1e-12 else (0.0, 0.0)
    g_ext = 1367.0 * (1.0 + 0.033 * math.cos(2.0 * math.pi * day / 365.0))
    return (nx, ny, sin_alt), sin_alt, g_ext


def _eval_bifacial_py(
    cand: tuple[tuple[float, float, float, float, float, float, float], tuple[float, float, float, bool, bool, float]],
    pwr: tuple[float, float, float, float],
    sun_vecs: list[tuple[tuple[float, float, float], float, float]],
    ghi: list[float],
    dhi: list[float],
    tamb: list[float] | None,
    obs_tris_boxed: list[Any],
) -> tuple[tuple[float, float, float, float, float], tuple[float, float, float, float, float]]:
    (tilt_deg, pitch_m, az_deg, width_m, hub_h, alb, bifi), (r_shd_s, r_mism, cslope_deg, is_trk, bt, phi_max_deg) = cand
    dc_kw, dc_ac, grid_lim, soil_pct = pwr
    soil_f = max(0.0, min(0.5, soil_pct / 100.0))
    p_ac_cap = dc_kw / max(0.5, dc_ac)
    if grid_lim > 0.0:
        p_ac_cap = min(p_ac_cap, grid_lim)

    pitch = max(pitch_m, width_m * 1.02)
    width = max(width_m, 0.3)
    gcr = max(0.05, min(0.98, width / pitch))
    az_r = az_deg * _DEG2RAD
    fx, fy = (1.0, 0.0) if is_trk else (-math.sin(az_r), -math.cos(az_r))
    rx, ry = (0.0, 1.0) if is_trk else (math.cos(az_r), -math.sin(az_r))
    table_len = max(6.0, min(24.0, width * 4.0))
    cross_tan = math.tan(cslope_deg * _DEG2RAD)
    slope_sec = math.sqrt(1.0 + cross_tan * cross_tan)
    gn_s, gn_z = -cross_tan / slope_sec, 1.0 / slope_sec
    tilt_fixed_r = max(0.0, min(89.0, tilt_deg)) * _DEG2RAD
    phi_max_r = max(0.0, min(89.0, phi_max_deg)) * _DEG2RAD

    rear_us = (-0.4, -0.2, 0.0, 0.2, 0.4)
    n_gnd = 20
    ds = pitch / n_gnd
    ds_slope = ds * slope_sec
    has_obs = bool(obs_tris_boxed)

    front_wh = rear_eff_wh = rear_gnd_wh = rear_sky_wh = vf_u_sum = vf_s_sum = 0.0
    e_grid_kwh = e_array_kwh = glob_eff_wh = 0.0
    vf_hours = 0

    for h in range(len(ghi)):
        g_hor = max(0.0, ghi[h])
        if g_hor <= 1.0:
            continue
        sun_dir, sin_alt, g_ext = sun_vecs[h]
        if sin_alt <= 0.0175:
            continue
        d_hor = max(0.0, min(g_hor, dhi[h]))
        dni = max(0.0, min(1200.0, (g_hor - d_hor) / sin_alt))

        if not is_trk:
            ct, st = math.cos(tilt_fixed_r), math.sin(tilt_fixed_r)
            beta = tilt_fixed_r
            pn = (fx * st, fy * st, ct)
            f_row_shd = 0.0
        else:
            phi_true = math.atan2(sun_dir[0], sun_dir[2])
            phi = max(-phi_max_r, min(phi_max_r, phi_true))
            f_row_shd = 0.0
            cos_pt = abs(math.cos(phi_true))
            if cos_pt < gcr:
                if bt:
                    bt_d = math.acos(max(-1.0, min(1.0, cos_pt / gcr)))
                    phi = max(-phi_max_r, min(phi_max_r, phi_true - (1.0 if phi_true >= 0 else -1.0) * bt_d))
                else:
                    tan_p = min(50.0, abs(sun_dir[0]) / max(sun_dir[2], 1e-4))
                    pw = abs(math.cos(phi)) + abs(math.sin(phi)) * tan_p
                    f_row_shd = max(0.0, min(1.0, (gcr * pw - 1.0) / max(gcr * pw, 1e-6)))
            beta = phi
            pn = (math.sin(phi), 0.0, math.cos(phi))

        cos_beta = max(0.0, math.cos(beta))
        sin_beta = math.sin(beta)
        cos_aoi = max(0.0, min(1.0, sun_dir[0] * pn[0] + sun_dir[1] * pn[1] + sun_dir[2] * pn[2]))
        sun_s, sun_z = sun_dir[0] * fx + sun_dir[1] * fy, sin_alt
        if not is_trk and sun_s > 1e-4 and sun_z > 1e-4:
            s_top = pitch - 0.5 * width * cos_beta
            dz_top = pitch * cross_tan + 0.5 * width * sin_beta
            det = sun_s * sin_beta + sun_z * cos_beta
            if det > 1e-6:
                t_hit = (s_top * sin_beta + dz_top * cos_beta) / det
                u_hit = (sun_s * dz_top - sun_z * s_top) / (width * det)
                if t_hit > 0.0 and u_hit > -0.5:
                    f_row_shd = max(0.0, min(1.0, u_hit + 0.5))
        f_obs_front = 0.0
        if has_obs and cos_aoi > 1e-4 and dni > 1.0:
            ux, uy, uz = -fx * cos_beta, -fy * cos_beta, sin_beta
            hits = 0
            for sw in (-0.75, 0.0, 0.75):
                for sl in (-0.6, 0.0, 0.6):
                    pt = (
                        sl * 0.5 * table_len * rx + sw * 0.5 * width * ux + pn[0] * 2e-3,
                        sl * 0.5 * table_len * ry + sw * 0.5 * width * uy + pn[1] * 2e-3,
                        hub_h + sw * 0.5 * width * uz + pn[2] * 2e-3,
                    )
                    for tri, box in obs_tris_boxed:
                        if _ray_aabb_hit_py(pt, sun_dir, box) and _ray_tri_hit_py(pt, sun_dir, tri, -1):
                            hits += 1
                            break
            f_obs_front = hits / 9.0
        f_beam_shd = max(0.0, min(1.0, 1.0 - (1.0 - f_row_shd) * (1.0 - f_obs_front)))
        ai = max(0.0, min(1.0, dni / max(1000.0, g_ext)))
        rb = min(5.0, cos_aoi / max(0.087, sin_alt))
        f_diff_shd = max(0.0, min(0.35, 0.5 * (1.0 - math.sqrt(1.0 - min(0.95, gcr * abs(sin_beta)) ** 2)) * gcr))

        gb_eff = dni * cos_aoi * (1.0 - f_beam_shd)
        gd_sky = d_hor * (ai * rb * (1.0 - f_beam_shd) + (1.0 - ai) * 0.5 * (1.0 + cos_beta) * (1.0 - f_diff_shd))
        gd_gnd = alb * g_hor * 0.5 * (1.0 - cos_beta) * (1.0 - f_diff_shd)
        front_wh += max(0.0, gb_eff + gd_sky + gd_gnd)

        rn_s, rn_z = -sin_beta, -cos_beta
        ts_w, tz_w = -cos_beta, sin_beta

        shd_iv: list[tuple[float, float]] = []
        denom_sun = sun_z - sun_s * cross_tan
        if abs(denom_sun) > 1e-4:
            for r_i in range(-2, 3):
                row_s0 = r_i * pitch
                row_z0 = row_s0 * cross_tan + hub_h
                e1_s, e1_z = row_s0 - 0.5 * width * ts_w, row_z0 - 0.5 * width * tz_w
                e2_s, e2_z = row_s0 + 0.5 * width * ts_w, row_z0 + 0.5 * width * tz_w
                t1 = (e1_z - e1_s * cross_tan) / denom_sun
                t2 = (e2_z - e2_s * cross_tan) / denom_sun
                if t1 > 0.0 and t2 > 0.0:
                    g1, g2 = e1_s - t1 * sun_s, e2_s - t2 * sun_s
                    shd_iv.append((g1, g2) if g1 <= g2 else (g2, g1))

        cos_rg = max(-1.0, min(1.0, -(rn_s * gn_s + rn_z * gn_z)))
        f_gnd_max = max(0.0, min(1.0, 0.5 * (1.0 + cos_rg)))
        f_gnd_u = f_gnd_s = f_sky_r = 0.0
        for u_frac in rear_us:
            ps = u_frac * width * ts_w
            pz = hub_h + u_frac * width * tz_w
            su = ss = 0.0
            for r_g in (-1, 0, 1):
                for j in range(n_gnd):
                    gs = r_g * pitch + (j + 0.5) * ds - 0.5 * pitch
                    gz = gs * cross_tan
                    dsv, dzv = gs - ps, gz - pz
                    d2 = dsv * dsv + dzv * dzv
                    if d2 <= 1e-6:
                        continue
                    dist = math.sqrt(d2)
                    cos_r = (dsv * rn_s + dzv * rn_z) / dist
                    if cos_r <= 1e-4:
                        continue
                    cos_g = ((-dsv) * gn_s + (-dzv) * gn_z) / dist
                    if cos_g <= 1e-4:
                        continue
                    df = (cos_r * cos_g * ds_slope) / (2.0 * dist)
                    is_shd = any(iv0 <= gs <= iv1 for iv0, iv1 in shd_iv)
                    if not is_shd and has_obs:
                        gpt = (gs * fx, gs * fy, gz + 0.03)
                        for tri, box in obs_tris_boxed:
                            if _ray_aabb_hit_py(gpt, sun_dir, box) and _ray_tri_hit_py(gpt, sun_dir, tri, -1):
                                is_shd = True
                                break
                    if is_shd:
                        ss += df
                    else:
                        su += df
            ft = su + ss
            if ft > f_gnd_max and ft > 1e-9:
                sc = f_gnd_max / ft
                su *= sc
                ss *= sc
            sky_rem = max(0.0, 1.0 - (su + ss))
            f_sky_pt = max(0.0, min(sky_rem, 0.5 * (1.0 - cos_beta) * (1.0 - 0.5 * gcr)))
            f_gnd_u += su
            f_gnd_s += ss
            f_sky_r += f_sky_pt

        inv_nr = 1.0 / len(rear_us)
        f_gnd_u *= inv_nr
        f_gnd_s *= inv_nr
        f_sky_r *= inv_nr
        vf_u_sum += f_gnd_u
        vf_s_sum += f_gnd_s
        vf_hours += 1

        cos_sun_gnd = max(0.0, sun_s * gn_s + sun_z * gn_z)
        svf_gnd = max(0.15, min(1.0, 1.0 - gcr * cos_beta))
        g_gnd_u = max(0.0, dni * cos_sun_gnd + d_hor * svf_gnd)
        g_gnd_s = max(0.0, d_hor * svf_gnd)
        g_r_gnd = alb * (f_gnd_u * g_gnd_u + f_gnd_s * g_gnd_s)
        g_r_sky = d_hor * f_sky_r
        cos_aoi_r = max(0.0, min(1.0, -(sun_dir[0] * pn[0] + sun_dir[1] * pn[1] + sun_dir[2] * pn[2])))
        g_r_beam = dni * cos_aoi_r * max(0.0, min(1.0, 1.0 - gcr)) if (cos_aoi_r > 0.02 and not is_trk) else 0.0
        rf = (1.0 - r_shd_s) * (1.0 - r_mism)
        g_rear_eff_h = (g_r_gnd + g_r_sky + g_r_beam) * rf
        rear_gnd_wh += g_r_gnd * rf
        rear_sky_wh += (g_r_sky + g_r_beam) * rf
        rear_eff_wh += g_rear_eff_h

        iam_b = max(0.0, min(1.0, 1.0 - 0.05 * (1.0 / cos_aoi - 1.0))) if cos_aoi > 0.087 else 0.0
        g_front_eff_h = (gb_eff * iam_b + (gd_sky + gd_gnd) * 0.95) * (1.0 - soil_f)
        g_tot_eff_h = max(0.0, g_front_eff_h + bifi * g_rear_eff_h * 0.95 * (1.0 - soil_f))
        if g_tot_eff_h > 0.0:
            glob_eff_wh += g_tot_eff_h
            t_amb_h = tamb[h] if tamb is not None else 20.0
            t_cell = t_amb_h + g_tot_eff_h / (25.0 + 6.84 * 2.0)
            tf = max(0.5, min(1.25, 1.0 - 0.0032 * (t_cell - 25.0)))
            p_dc = max(0.0, dc_kw * (g_tot_eff_h / 1000.0) * tf * 0.965)
            e_array_kwh += p_dc
            e_grid_kwh += max(0.0, min(p_ac_cap, p_dc * 0.982))

    f_kwh, r_kwh = front_wh / 1000.0, rear_eff_wh / 1000.0
    bg_pct = (bifi * r_kwh / f_kwh * 100.0) if f_kwh > 1e-6 else 0.0
    return (
        (f_kwh, r_kwh, rear_gnd_wh / 1000.0, rear_sky_wh / 1000.0, bg_pct),
        ((vf_u_sum / vf_hours) if vf_hours else 0.0, (vf_s_sum / vf_hours) if vf_hours else 0.0, e_grid_kwh, e_array_kwh, glob_eff_wh / 1000.0),
    )


def compute_bifacial_view_factor_3d(
    *,
    latitude_deg: float,
    candidates: list[dict[str, Any]],
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
    tamb_8760: list[float] | None = None,
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Evaluate 3D segmented ground-shadow view-factor rear-side irradiance & hourly-clipped DC/AC energy."""
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if (ghi_8760 is None) != (dhi_8760 is None):
        raise ValueError("Provide both ghi_8760 and dhi_8760 or omit both")
    if ghi_8760 is None:
        ghi_8760, dhi_8760, ta_def = generate_clear_sky_meteo(float(latitude_deg))
        if tamb_8760 is None:
            tamb_8760 = ta_def
    if not ghi_8760 or len(dhi_8760) != len(ghi_8760):  # type: ignore[arg-type]
        raise ValueError("ghi_8760 and dhi_8760 must have matching non-zero length")
    for h, (gv, dv) in enumerate(zip(ghi_8760, dhi_8760)):  # type: ignore[arg-type]
        if not math.isfinite(float(gv)):
            raise ValueError(f"ghi_8760[{h}] must be finite")
        if not math.isfinite(float(dv)):
            raise ValueError(f"dhi_8760[{h}] must be finite")
    if tamb_8760 is not None:
        if len(tamb_8760) != len(ghi_8760):
            raise ValueError("tamb_8760 length must match ghi_8760 length")
        for h, tv in enumerate(tamb_8760):
            if not math.isfinite(float(tv)):
                raise ValueError(f"tamb_8760[{h}] must be finite")

    nested = []
    pwr_specs = []
    for idx, c in enumerate(candidates):
        tilt = float(c.get("tilt_deg", 25.0))
        pitch = float(c.get("pitch_m", 6.5))
        az = float(c.get("azimuth_deg", 0.0))
        cw = float(c.get("collector_width_m", 2.3))
        hub = float(c.get("hub_height_m", 1.5))
        alb = float(c.get("albedo", 0.25))
        bifi = float(c.get("bifaciality", 0.75))
        rshd = float(c.get("rear_structure_shading_frac", 0.05))
        rmism = float(c.get("rear_mismatch_frac", 0.08))
        cslope = float(c.get("cross_slope_deg", 0.0))
        is_trk = bool(c.get("is_tracker", False))
        bt = bool(c.get("backtracking", True))
        pmax = float(c.get("phi_max_deg", 55.0))
        dc_kw = float(c.get("dc_kw", 1000.0))
        dc_ac = float(c.get("dc_ac_ratio", 1.2))
        grid_lim = float(c.get("grid_limit_kw", 0.0))
        soil_pct = float(c.get("soiling_pct", 2.0))
        vals = (tilt, pitch, az, cw, hub, alb, bifi, rshd, rmism, cslope, pmax, dc_kw, dc_ac, grid_lim, soil_pct)
        if not all(math.isfinite(v) for v in vals) or pitch <= 0.0 or cw <= 0.0 or hub <= 0.0 or dc_kw <= 0.0 or dc_ac <= 0.0 or grid_lim < 0.0 or not (0.0 <= alb <= 0.95) or not (0.0 <= bifi <= 1.0) or not (0.0 <= rshd <= 0.5) or not (0.0 <= rmism <= 0.5) or not (-30.0 <= cslope <= 30.0) or not (0.0 <= pmax <= 90.0):
            raise ValueError(f"candidates[{idx}] has invalid bifacial view-factor parameters")
        nested.append(((tilt, pitch, az, cw, hub, alb, bifi), (rshd, rmism, cslope, is_trk, bt, pmax)))
        pwr_specs.append((dc_kw, dc_ac, grid_lim, soil_pct))

    obs = list(obstacle_tris or [])
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "compute_bifacial_view_factor_3d_rs"):
        raw = rs.compute_bifacial_view_factor_3d_rs(float(latitude_deg), ghi_8760, dhi_8760, obs, nested, tamb_8760, pwr_specs)
        backend = "rust_bifacial_vf"
    else:
        lat_rad = float(latitude_deg) * _DEG2RAD
        sun_vecs = [_solar_vec_py(lat_rad, h) for h in range(len(ghi_8760))]
        obs_boxed = [_tri_with_aabb(a, b, c, -2147483648) for a, b, c in obs]
        raw = [_eval_bifacial_py(t, p, sun_vecs, ghi_8760, dhi_8760, tamb_8760, obs_boxed) for t, p in zip(nested, pwr_specs)]
        backend = "python_bifacial_vf"

    out = []
    for idx, ((f_kwh, r_kwh, rg_kwh, rs_kwh, bg_pct), (vf_u, vf_s, eg_kwh, ea_kwh, ge_kwh)) in enumerate(raw):
        out.append({
            "candidate_index": idx,
            "front_poa_kwh_m2": round(float(f_kwh), 2),
            "rear_eff_kwh_m2": round(float(r_kwh), 2),
            "rear_ground_kwh_m2": round(float(rg_kwh), 2),
            "rear_sky_kwh_m2": round(float(rs_kwh), 2),
            "bifacial_gain_pct": round(float(bg_pct), 3),
            "mean_rear_vf_unshaded": round(float(vf_u), 4),
            "mean_rear_vf_shaded": round(float(vf_s), 4),
            "e_grid_bifacial_kwh": round(float(eg_kwh), 2),
            "e_array_bifacial_kwh": round(float(ea_kwh), 2),
            "glob_eff_bifacial_kwh_m2": round(float(ge_kwh), 2),
        })
    return out, backend
