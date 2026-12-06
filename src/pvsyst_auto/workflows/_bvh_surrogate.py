"""3D SAH-BVH physical fast pre-screening surrogate for parametric PV sweeps (v0.25.0).

Uses Rust ``prescreen_pv_candidates_bvh_rs`` (or a pure-Python fallback under ``PVSYST_DISABLE_RUST=1``)
to evaluate 8760h ray-cast shading + Hay tilted irradiance + Faiman thermal physics across all sweep
candidates in milliseconds, then routes Top-K candidates back to native ``PVsystCLI.exe`` for
authoritative simulation & verification.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import get_rust_core

_DEG2RAD = math.pi / 180.0


def generate_clear_sky_meteo(latitude_deg: float, n_hours: int = 8760) -> tuple[list[float], list[float], list[float]]:
    """Generate deterministic clear-sky hourly (GHI, DHI, T_amb) series when no hourly weather is loaded."""
    lat_rad = latitude_deg * _DEG2RAD
    ghi: list[float] = []
    dhi: list[float] = []
    tamb: list[float] = []
    for h in range(n_hours):
        day = ((h // 24) % 365) + 1.0
        hod = (h % 24) + 0.5
        decl = 23.45 * _DEG2RAD * math.sin(2.0 * math.pi * (284.0 + day) / 365.0)
        ha = (hod - 12.0) * 15.0 * _DEG2RAD
        sin_alt = max(0.0, math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha))
        if sin_alt > 0.02:
            am = 1.0 / (sin_alt + 0.50572 * ((math.asin(sin_alt) / _DEG2RAD + 6.07995) ** -1.6364))
            dni = 1367.0 * (0.7 ** (am ** 0.678))
            g = dni * sin_alt * 1.15
            d = g * 0.16
        else:
            g, d = 0.0, 0.0
        # Smooth seasonal + diurnal ambient temperature proxy
        t_season = 18.0 - 10.0 * math.cos(2.0 * math.pi * (day - 15.0) / 365.0) * (1.0 if latitude_deg >= 0 else -1.0)
        t_diurnal = -5.0 * math.cos(2.0 * math.pi * (hod - 14.0) / 24.0)
        ghi.append(g)
        dhi.append(d)
        tamb.append(t_season + t_diurnal)
    return ghi, dhi, tamb


def _ray_tri_hit_py(orig: tuple[float, float, float], d: tuple[float, float, float], tri: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int], exclude_id: int) -> bool:
    v0, v1, v2, oid = tri
    if exclude_id >= 0 and oid == exclude_id:
        return False
    e1 = (v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2])
    e2 = (v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2])
    px = d[1] * e2[2] - d[2] * e2[1]
    py = d[2] * e2[0] - d[0] * e2[2]
    pz = d[0] * e2[1] - d[1] * e2[0]
    det = e1[0] * px + e1[1] * py + e1[2] * pz
    if abs(det) < 1e-12:
        return False
    inv = 1.0 / det
    tx, ty, tz = orig[0] - v0[0], orig[1] - v0[1], orig[2] - v0[2]
    u = (tx * px + ty * py + tz * pz) * inv
    if u < -1e-7 or u > 1.0 + 1e-7:
        return False
    qx = ty * e1[2] - tz * e1[1]
    qy = tz * e1[0] - tx * e1[2]
    qz = tx * e1[1] - ty * e1[0]
    v = (d[0] * qx + d[1] * qy + d[2] * qz) * inv
    if v < -1e-7 or u + v > 1.0 + 1e-7:
        return False
    t = (e2[0] * qx + e2[1] * qy + e2[2] * qz) * inv
    return t > 1e-4


def raycast_bvh_shading(
    scene_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    sample_points: list[tuple[tuple[float, float, float], int]],
    sun_dirs: list[tuple[float, float, float]],
) -> tuple[list[float], str]:
    """Compute hourly beam shading fraction via Rust SAH-BVH or pure-Python Möller–Trumbore fallback."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "raycast_bvh_shading_rs"):
        return list(rs.raycast_bvh_shading_rs(scene_tris, sample_points, sun_dirs)), "rust_bvh"
    if not sample_points:
        raise ValueError("sample_points must be non-empty")
    n_pts = float(len(sample_points))
    out: list[float] = []
    for d in sun_dirs:
        if d[2] <= 1e-4:
            out.append(1.0)
            continue
        length = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])
        if length <= 1e-12:
            out.append(1.0)
            continue
        dn = (d[0] / length, d[1] / length, d[2] / length)
        hits = sum(1 for pt, oid in sample_points if any(_ray_tri_hit_py(pt, dn, tri, oid) for tri in scene_tris))
        out.append(hits / n_pts)
    return out, "python_bvh"


def _ray_aabb_hit_py(
    orig: tuple[float, float, float],
    d: tuple[float, float, float],
    box: tuple[float, float, float, float, float, float],
) -> bool:
    tmin, tmax = 1e-5, math.inf
    for i in range(3):
        bmin, bmax = box[2 * i], box[2 * i + 1]
        di = d[i]
        oi = orig[i]
        if abs(di) < 1e-12:
            if oi < bmin or oi > bmax:
                return False
            continue
        inv = 1.0 / di
        t0 = (bmin - oi) * inv
        t1 = (bmax - oi) * inv
        if t0 > t1:
            t0, t1 = t1, t0
        if t0 > tmin:
            tmin = t0
        if t1 < tmax:
            tmax = t1
        if tmax < tmin:
            return False
    return True


def _tri_with_aabb(
    v0: tuple[float, float, float],
    v1: tuple[float, float, float],
    v2: tuple[float, float, float],
    oid: int,
) -> tuple[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int], tuple[float, float, float, float, float, float]]:
    box = (
        min(v0[0], v1[0], v2[0]), max(v0[0], v1[0], v2[0]),
        min(v0[1], v1[1], v2[1]), max(v0[1], v1[1], v2[1]),
        min(v0[2], v1[2], v2[2]), max(v0[2], v1[2], v2[2]),
    )
    return (v0, v1, v2, oid), box


def _prescreen_candidate_py(
    cand: tuple[float, float, float, float, float, float, float, bool, bool, float, float, float],
    lat_rad: float,
    ghi: list[float],
    dhi: list[float],
    tamb: list[float],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
) -> tuple[float, float, float, float, float, float]:
    """Pure-Python 8760h 3D 5x3-patch raycast + Hay + Faiman fallback matching bvh_shadow.rs bit-for-bit."""
    tilt, pitch, az, cw, dc_ac, alb, soil_pct, is_trk, bt, phi_max, dc_kw, grid_lim = cand
    pitch = max(pitch, cw * 1.02)
    width = max(cw, 0.5)
    table_len = max(6.0, min(24.0, width * 4.0))
    gcr = max(0.05, min(0.98, width / pitch))
    az_r = az * _DEG2RAD
    face_x, face_y = -math.sin(az_r), -math.cos(az_r)
    row_x, row_y = math.cos(az_r), -math.sin(az_r)
    tilt_r = max(0.0, min(89.0, tilt)) * _DEG2RAD
    phi_max_r = max(5.0, min(85.0, phi_max)) * _DEG2RAD
    beta_nom = 20.0 * _DEG2RAD if is_trk else tilt_r
    f_shd_diff = max(0.0, min(0.35, 0.5 * (1.0 - math.sqrt(1.0 - min(0.95, gcr * math.sin(beta_nom)) ** 2)) * gcr))
    p_ac_cap = dc_kw / max(0.5, dc_ac)
    if grid_lim > 0.0:
        p_ac_cap = min(p_ac_cap, grid_lim)
    soil_f = max(0.0, min(0.5, soil_pct / 100.0))

    static_tris = [_tri_with_aabb(v0, v1, v2, -2) for v0, v1, v2 in (obstacle_tris or [])]
    sample_pts: list[tuple[tuple[float, float, float], int]] = []
    center_id = 7

    if not is_trk:
        cos_t, sin_t = math.cos(tilt_r), math.sin(tilt_r)
        nx_p, ny_p, nz_p = face_x * sin_t, face_y * sin_t, cos_t
        z_hub = 1.0 + 0.5 * width * sin_t
        half_l, half_w = 0.5 * table_len, 0.5 * width
        ux, uy, uz = -face_x * cos_t, -face_y * cos_t, sin_t
        tid = 0
        for row_i in range(-2, 3):
            for col_j in range(-1, 2):
                cx = row_i * pitch * face_x + col_j * (table_len + 0.5) * row_x
                cy = row_i * pitch * face_y + col_j * (table_len + 0.5) * row_y

                def _corner(sl: float, sw: float) -> tuple[float, float, float]:
                    return (
                        cx + sl * half_l * row_x + sw * half_w * ux,
                        cy + sl * half_l * row_y + sw * half_w * uy,
                        z_hub + sw * half_w * uz,
                    )

                c0, c1, c2, c3 = _corner(-1.0, -1.0), _corner(1.0, -1.0), _corner(1.0, 1.0), _corner(-1.0, 1.0)
                static_tris.append(_tri_with_aabb(c0, c1, c2, tid))
                static_tris.append(_tri_with_aabb(c0, c2, c3, tid))
                if tid == center_id:
                    for sw in (-0.75, 0.0, 0.75):
                        for sl in (-0.6, 0.0, 0.6):
                            cp = _corner(sl, sw)
                            sample_pts.append(((cp[0] + nx_p * 2e-3, cp[1] + ny_p * 2e-3, cp[2] + nz_p * 2e-3), center_id))
                tid += 1
    else:
        z_hub = 1.6
        for sl in (-0.6, 0.0, 0.6):
            for sw in (-0.7, 0.0, 0.7):
                sample_pts.append(((sw * 0.5 * width, sl * 0.5 * table_len, z_hub + 0.05), -1))

    n_samples = float(max(1, len(sample_pts)))
    has_tris = bool(static_tris)
    e_grid = e_array = glob_inc = glob_eff = beam_raw = beam_shd = 0.0

    for h in range(len(ghi)):
        g_hor = max(0.0, ghi[h])
        if g_hor <= 1.0:
            continue
        day = ((h // 24) % 365) + 1.0
        hod = (h % 24) + 0.5
        b = 2.0 * math.pi * (day - 81.0) / 365.0
        decl = 23.45 * _DEG2RAD * math.sin(2.0 * math.pi * (284.0 + day) / 365.0)
        eot = 9.87 * math.sin(2.0 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
        ha = ((hod - 12.0) * 15.0 + eot * 0.25) * _DEG2RAD
        sin_alt = max(-1.0, min(1.0, math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha)))
        if sin_alt <= 0.0175:
            continue
        cos_alt = math.sqrt(max(0.0, 1.0 - sin_alt * sin_alt))
        sx = -math.cos(decl) * math.sin(ha)
        sy = max(-1.0, min(1.0, math.cos(lat_rad) * math.sin(decl) - math.sin(lat_rad) * math.cos(decl) * math.cos(ha)))
        lxy = math.hypot(sx, sy)
        nx, ny = (sx * cos_alt / lxy, sy * cos_alt / lxy) if lxy > 1e-12 else (0.0, 0.0)
        g_ext = 1367.0 * (1.0 + 0.033 * math.cos(2.0 * math.pi * day / 365.0))
        d_hor = max(0.0, min(g_hor, dhi[h]))
        dni = max(0.0, min(1200.0, (g_hor - d_hor) / sin_alt))

        if not is_trk:
            ct, st = math.cos(tilt_r), math.sin(tilt_r)
            pn = (face_x * st, face_y * st, ct)
            cos_beta = ct
            f_shd_row = 0.0
        else:
            phi_true = math.atan2(nx, sin_alt)
            phi = max(-phi_max_r, min(phi_max_r, phi_true))
            f_shd_row = 0.0
            if abs(math.cos(phi_true)) < gcr:
                if bt:
                    bt_d = math.acos(max(-1.0, min(1.0, abs(math.cos(phi_true)) / gcr)))
                    phi = max(-phi_max_r, min(phi_max_r, phi_true - (1.0 if phi_true >= 0 else -1.0) * bt_d))
                else:
                    tan_prof_abs = min(50.0, abs(nx) / max(sin_alt, 1e-4))
                    proj_w = abs(math.cos(phi)) + abs(math.sin(phi)) * tan_prof_abs
                    f_shd_row = max(0.0, min(1.0, (gcr * proj_w - 1.0) / max(gcr * proj_w, 1e-6)))
            pn = (math.sin(phi), 0.0, math.cos(phi))
            cos_beta = max(0.0, math.cos(phi))

        cos_aoi = max(0.0, min(1.0, nx * pn[0] + ny * pn[1] + sin_alt * pn[2]))
        f_shd_bvh = 0.0
        if has_tris and cos_aoi > 1e-4 and dni > 1.0:
            sun_d = (nx, ny, sin_alt)
            hits = 0
            for pt, own_id in sample_pts:
                for tri, box in static_tris:
                    if tri[3] != own_id and _ray_aabb_hit_py(pt, sun_d, box) and _ray_tri_hit_py(pt, sun_d, tri, own_id):
                        hits += 1
                        break
            f_shd_bvh = hits / n_samples
        f_shd_b = max(0.0, min(1.0, 1.0 - (1.0 - f_shd_bvh) * (1.0 - f_shd_row)))
        ai = max(0.0, min(1.0, dni / max(1000.0, g_ext)))
        rb = min(5.0, cos_aoi / max(0.087, sin_alt))
        gb_raw = dni * cos_aoi
        gb_eff = gb_raw * (1.0 - f_shd_b)
        gd_sky = d_hor * (ai * rb * (1.0 - f_shd_b) + (1.0 - ai) * 0.5 * (1.0 + cos_beta) * (1.0 - f_shd_diff))
        g_gnd = alb * g_hor * 0.5 * (1.0 - cos_beta) * (1.0 - f_shd_diff)
        glob_inc += gb_raw + d_hor * (ai * rb + (1.0 - ai) * 0.5 * (1.0 + cos_beta)) + alb * g_hor * 0.5 * (1.0 - cos_beta)
        beam_raw += gb_raw
        beam_shd += gb_raw * f_shd_b
        iam_b = max(0.0, min(1.0, 1.0 - 0.05 * (1.0 / cos_aoi - 1.0))) if cos_aoi > 0.087 else 0.0
        g_eff = (gb_eff * iam_b + (gd_sky + g_gnd) * 0.95) * (1.0 - soil_f)
        if g_eff <= 0.0:
            continue
        glob_eff += g_eff
        t_cell = tamb[h] + g_eff / (25.0 + 6.84 * 2.0)
        tf = max(0.5, min(1.25, 1.0 - 0.0032 * (t_cell - 25.0)))
        p_dc = dc_kw * (g_eff / 1000.0) * tf * 0.965
        e_array += max(0.0, p_dc)
        p_ac = max(0.0, min(p_ac_cap, p_dc * 0.982))
        e_grid += p_ac

    gi_kwh = glob_inc / 1000.0
    ge_kwh = glob_eff / 1000.0
    shd_pct = (beam_shd / beam_raw * 100.0) if beam_raw > 1.0 else 0.0
    pr = (e_grid / (dc_kw * gi_kwh)) if (dc_kw > 0.0 and gi_kwh > 1.0) else 0.0
    return e_grid, e_array, gi_kwh, ge_kwh, shd_pct, pr


def prescreen_pv_candidates_bvh(
    *,
    latitude_deg: float,
    candidates: list[dict[str, Any]],
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
    tamb_8760: list[float] | None = None,
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Evaluate N PV design candidates with 3D SAH-BVH 8760h physics (Rust rayon or Python fallback)."""
    provided_weather = [x is not None for x in (ghi_8760, dhi_8760, tamb_8760)]
    if any(provided_weather) and not all(provided_weather):
        raise ValueError("Provide all three of (ghi_8760, dhi_8760, tamb_8760) or omit all three for clear-sky meteo")
    if all(provided_weather):
        n_w = len(ghi_8760)  # type: ignore[arg-type]
        if n_w == 0 or len(dhi_8760) != n_w or len(tamb_8760) != n_w:  # type: ignore[arg-type]
            raise ValueError("ghi_8760, dhi_8760, tamb_8760 must have matching non-zero length")
    else:
        ghi_8760, dhi_8760, tamb_8760 = generate_clear_sky_meteo(latitude_deg)
    obs = list(obstacle_tris or [])
    tuples: list[tuple[float, float, float, float, float, float, float, bool, bool, float, float, float]] = []
    for c in candidates:
        tuples.append((
            float(c.get("tilt_deg", 25.0)),
            float(c.get("pitch_m", 6.5)),
            float(c.get("azimuth_deg", 0.0)),
            float(c.get("collector_width_m", 2.3)),
            float(c.get("dc_ac_ratio", 1.2)),
            float(c.get("albedo", 0.2)),
            float(c.get("soiling_pct", 2.0)),
            bool(c.get("is_tracker", False)),
            bool(c.get("backtracking", True)),
            float(c.get("phi_max_deg", 55.0)),
            float(c.get("dc_kw", 1000.0)),
            float(c.get("grid_limit_kw", 0.0)),
        ))

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "prescreen_pv_candidates_bvh_rs"):
        raw = rs.prescreen_pv_candidates_bvh_rs(float(latitude_deg), ghi_8760, dhi_8760, tamb_8760, obs, tuples)
        backend = "rust_bvh"
    else:
        lat_rad = float(latitude_deg) * _DEG2RAD
        raw = [_prescreen_candidate_py(t, lat_rad, ghi_8760, dhi_8760, tamb_8760, obs) for t in tuples]
        backend = "python_bvh"

    results: list[dict[str, Any]] = []
    has_bifi = any(float(c.get("bifaciality") or 0.0) > 0.0 for c in candidates)
    bifi_res: list[dict[str, Any]] | None = None
    bifi_backend: str | None = None
    if has_bifi:
        from pvsyst_auto.workflows._bifacial_vf import compute_bifacial_view_factor_3d
        bifi_res, bifi_backend = compute_bifacial_view_factor_3d(
            latitude_deg=latitude_deg, candidates=candidates,
            ghi_8760=ghi_8760, dhi_8760=dhi_8760, tamb_8760=tamb_8760, obstacle_tris=obs or None,
        )

    for idx, (e_grid, e_array, glob_inc, glob_eff, shd_pct, pr) in enumerate(raw):
        eg_f, ea_f, gi_f, ge_f, pr_f = float(e_grid), float(e_array), float(glob_inc), float(glob_eff), float(pr)
        extra_bifi: dict[str, Any] = {}
        if bifi_res is not None and float(candidates[idx].get("bifaciality") or 0.0) > 0.0:
            br = bifi_res[idx]
            bg_pct = float(br["bifacial_gain_pct"])
            # Use exact hourly-clipped DC/AC bifacial energy (never exceeds inverter/grid cap!)
            eg_f = float(br["e_grid_bifacial_kwh"])
            ea_f = float(br["e_array_bifacial_kwh"])
            ge_f = float(br["glob_eff_bifacial_kwh_m2"])
            pr_f = (eg_f / (float(candidates[idx].get("dc_kw", 1000.0)) * gi_f)) if gi_f > 1.0 else pr_f
            extra_bifi = {
                "RearIrrad_pred_kwh_m2": br["rear_eff_kwh_m2"],
                "BifacialGain_pred_pct": bg_pct,
                "bifacial_vf_backend": bifi_backend,
            }
        results.append({
            "scenario_index": idx,
            "E_Grid_pred_kwh": round(eg_f, 2),
            "EArray_pred_kwh": round(ea_f, 2),
            "GlobInc_pred_kwh_m2": round(gi_f, 2),
            "GlobEff_pred_kwh_m2": round(ge_f, 2),
            "ShdBeamLoss_pred_pct": round(float(shd_pct), 3),
            "PR_pred": round(pr_f, 4),
            **extra_bifi,
        })
    return results, backend


def _extract_variant_site_context(workspace: Path, proj: str, var: str) -> dict[str, Any]:
    """Best-effort extraction of site latitude, base tilt/pitch/azimuth/dc_kw from project/variant files."""
    ctx: dict[str, Any] = {
        "latitude_deg": 35.0, "tilt_deg": 25.0, "pitch_m": 6.5, "azimuth_deg": 0.0,
        "collector_width_m": 2.3, "dc_ac_ratio": 1.2, "albedo": 0.2, "soiling_pct": 2.0,
        "is_tracker": False, "backtracking": True, "phi_max_deg": 55.0, "dc_kw": 1000.0,
    }
    try:
        prj_path = workspace / "Projects" / proj
        if prj_path.is_file():
            for line in prj_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                s = line.strip()
                if s.startswith("Latitude="):
                    v = float(s.split("=", 1)[1].strip())
                    if -89.0 <= v <= 89.0:
                        ctx["latitude_deg"] = v
        vc_path = workspace / "Projects" / f"{Path(proj).stem}.{var}"
        if vc_path.is_file():
            txt = vc_path.read_text(encoding="utf-8-sig", errors="replace")
            if "TrackingPlane" in txt or "pvTracker" in txt:
                ctx["is_tracker"] = True
            for line in txt.splitlines():
                s = line.strip()
                if "=" not in s:
                    continue
                k, v_str = s.split("=", 1)
                k, v_str = k.strip(), v_str.strip()
                try:
                    if k == "PlaneTilt":
                        ctx["tilt_deg"] = float(v_str)
                    elif k == "PlaneAzimut":
                        ctx["azimuth_deg"] = float(v_str)
                    elif k in ("Pitch", "PitchSheds"):
                        fv = float(v_str)
                        if fv > 0.5:
                            ctx["pitch_m"] = fv
                    elif k in ("WidthSheds", "CollWidth"):
                        fv = float(v_str)
                        if fv > 0.3:
                            ctx["collector_width_m"] = fv
                    elif k == "Albedo":
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.9:
                            ctx["albedo"] = fv
                    elif k == "PhiLimit":
                        fv = float(v_str)
                        if 5.0 <= fv <= 85.0:
                            ctx["phi_max_deg"] = fv
                    elif k == "BiFacialityFactor" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 < fv <= 1.0:
                            ctx["bifaciality"] = fv
                    elif k == "GroundAlbedo" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.95:
                            ctx["albedo"] = fv
                    elif k == "RearShdFactor" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.5:
                            ctx["rear_structure_shading_frac"] = fv
                    elif k == "MismatchLossFactor" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.5:
                            ctx["rear_mismatch_frac"] = fv
                    elif k == "HeightGr" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if fv > 0.0:
                            ctx["height_over_ground"] = fv
                except ValueError:
                    continue
        if "height_over_ground" in ctx and "hub_height_m" not in ctx:
            hg = float(ctx["height_over_ground"])
            ctx["hub_height_m"] = hg if ctx["is_tracker"] else (hg + 0.5 * ctx["collector_width_m"] * math.sin(math.radians(ctx["tilt_deg"])))
        ctx["obstacle_tris"] = []
        try:
            from pvsyst_auto.workflows._shade_mppt import extract_variant_3d_obstacles
            # Convert PVsyst native (+X West, +Y South) obstacle triangles into ENU (+X East, +Y North) for prescreen_pv_candidates_bvh
            raw_obs = extract_variant_3d_obstacles(workspace, proj, var, center_on_array=True)
            ctx["obstacle_tris"] = [((-a[0], -a[1], a[2]), (-b[0], -b[1], b[2]), (-c[0], -c[1], c[2])) for a, b, c in raw_obs]
        except Exception:
            ctx["obstacle_tris"] = []
    except OSError:
        pass
    return ctx


def run_physics_bvh_batch_sweep(
    *,
    cli: Any,
    proj: str,
    var: str,
    run_subset_fn: Any,
    expanded: list[dict[str, Any]],
    sort_metric: str,
    sort_descending: bool,
    surrogate_top_k: int,
    base_result: dict[str, Any],
    preflight_warnings: list[str],
    rank_fn: Any,
) -> dict[str, Any]:
    """Two-stage 3D SAH-BVH physics pre-screening -> Top-K authoritative PVsystCLI verification."""
    _METRIC_MAP = {
        "E_Grid": "E_Grid_pred_kwh",
        "EArray": "EArray_pred_kwh",
        "GlobInc": "GlobInc_pred_kwh_m2",
        "GlobEff": "GlobEff_pred_kwh_m2",
        "PR": "PR_pred",
        "ShdBLss": "ShdBeamLoss_pred_pct",
    }
    if sort_metric not in _METRIC_MAP:
        raise ValueError(
            f"surrogate_mode='physics_bvh' does not predict sort_by={sort_metric!r} "
            f"(supported: {', '.join(sorted(_METRIC_MAP))}); use surrogate_mode='rbf' for other KPIs"
        )
    n_total = len(expanded)
    base_ctx = _extract_variant_site_context(Path(cli.workspace), proj, var)

    cands: list[dict[str, Any]] = []
    for sc in expanded:
        params = sc.get("parameters") or sc.get("params") or {}
        c = dict(base_ctx)
        for tk in ("tilt", "plane_tilt", "shed_tilt"):
            if tk in params:
                c["tilt_deg"] = float(params[tk])
        for ak in ("azimuth", "plane_azimuth", "shed_azimuth"):
            if ak in params:
                c["azimuth_deg"] = float(params[ak])
        for wk in ("shed_width", "sheds_3d_width"):
            if wk in params and float(params[wk]) > 0.1:
                c["collector_width_m"] = float(params[wk])
        for pk in ("pitch", "shed_pitch", "sheds_3d_pitch", "tracker_pitch_ew"):
            if pk in params:
                c["pitch_m"] = float(params[pk])
                if pk == "tracker_pitch_ew":
                    c["is_tracker"] = True
        if "gcr" in params:
            gv = float(params["gcr"])
            gcr_frac = (gv / 100.0) if gv > 1.0 else gv
            if gcr_frac > 0.01:
                c["pitch_m"] = c["collector_width_m"] / gcr_frac
        if "albedo" in params:
            av = float(params["albedo"])
            c["albedo"] = av / 100.0 if av > 1.0 else av
        for sk in ("soiling", "soiling_loss_pct"):
            if sk in params:
                c["soiling_pct"] = float(params[sk])
        if "dc_ac_ratio" in params:
            c["dc_ac_ratio"] = float(params["dc_ac_ratio"])
        if "backtracking" in params:
            c["backtracking"] = bool(params["backtracking"])
            c["is_tracker"] = True
        for fk in ("phi_max", "tracker_phi_max"):
            if fk in params:
                c["phi_max_deg"] = float(params[fk])
                c["is_tracker"] = True
        for gk in ("grid_limitation_kw", "grid_limit_kw"):
            if gk in params and float(params[gk]) > 0.0:
                c["grid_limit_kw"] = float(params[gk])
        for bk in ("bifaciality", "bifaciality_factor"):
            if bk in params:
                c["bifaciality"] = float(params[bk])
        for hk in ("height_over_ground", "height_above_ground", "ground_clearance_m"):
            if hk in params and float(params[hk]) > 0.0:
                hg = float(params[hk])
                c["hub_height_m"] = hg if c["is_tracker"] else (hg + 0.5 * c["collector_width_m"] * math.sin(math.radians(c["tilt_deg"])))
        if "hub_height_m" in params and float(params["hub_height_m"]) > 0.0:
            c["hub_height_m"] = float(params["hub_height_m"])
        if "cross_slope_deg" in params:
            c["cross_slope_deg"] = float(params["cross_slope_deg"])
        cands.append(c)

    obs_tris = list(base_ctx.get("obstacle_tris") or [])
    preds, backend = prescreen_pv_candidates_bvh(
        latitude_deg=base_ctx["latitude_deg"], candidates=cands, obstacle_tris=obs_tris or None,
    )
    metric_key = _METRIC_MAP[sort_metric]
    for item in preds:
        item["predicted_score"] = item[metric_key]
    preds_sorted = sorted(preds, key=lambda x: x["predicted_score"], reverse=sort_descending)
    top_indices = [item["scenario_index"] for item in preds_sorted[:surrogate_top_k]]

    # Authoritative real PVsystCLI verification of Top-K candidates
    stage2_rows = run_subset_fn([expanded[i] for i in top_indices], "bvh_topk")
    s2_by_id = {str(r.get("id") or r.get("sim_id")): r for r in stage2_rows}
    verified_parsed: list[dict[str, Any]] = []
    failed_top: list[dict[str, Any]] = []
    for i in top_indices:
        sid = str(expanded[i].get("id") or expanded[i].get("sim_id"))
        row = s2_by_id.get(sid)
        vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
        err = str((row or {}).get("error") or "").strip()
        val_ok = isinstance(vals, dict) and sort_metric in vals and isinstance(vals[sort_metric], (int, float)) and math.isfinite(float(vals[sort_metric]))
        if row and val_ok and not err.lower().startswith("error"):
            verified_parsed.append({"id": sid, "values": dict(vals), "hourly_file": "", "error": err})
        else:
            failed_top.append({
                "id": sid,
                "parameters": dict(expanded[i].get("parameters") or expanded[i].get("params") or {}),
                "comment": str(expanded[i].get("comment") or ""),
                "hourly_file": "",
                "error": err or f"Top-K verification failed or omitted {sort_metric}",
                "values": dict(vals) if isinstance(vals, dict) else {},
            })

    ranked = rank_fn({"scenarios": verified_parsed}, expanded, sort_by=sort_metric, sort_descending=sort_descending)
    all_failed = [*ranked["failed_scenarios"], *failed_top]
    warnings_out = list(preflight_warnings)
    issues_out = list(base_result.get("issues") or [])
    if failed_top:
        msg = f"Physics BVH Top-K verification failed for {len(failed_top)} of {len(top_indices)} candidate(s)"
        warnings_out.append(msg)
        issues_out.append(msg)
        status_out = "failed" if len(failed_top) == len(top_indices) else "needs_review"
    else:
        status_out = "completed"

    res = dict(base_result)
    res.update(
        status=status_out,
        stage="completed",
        native_consumption_verified=not bool(failed_top),
        issues=issues_out,
        surrogate_screening={
            "enabled": True,
            "surrogate_mode": "physics_bvh",
            "physics_backend": backend,
            "scene_obstacle_triangles": len(obs_tris),
            "total_candidates": n_total,
            "anchors_evaluated": 0,
            "topk_verified_additional": len(top_indices) - len(failed_top),
            "topk_failed": len(failed_top),
            "total_cli_evaluated": len(verified_parsed),
            "cli_calls_saved": max(0, n_total - len(verified_parsed)),
            "surrogate_predictions": preds_sorted[:min(20, n_total)],
        },
        scenario_count=len(verified_parsed),
        ranked_scenarios=ranked["ranked_scenarios"],
        best_scenario=ranked["best_scenario"],
        failed_scenarios=all_failed,
        warnings=warnings_out,
    )
    return res
