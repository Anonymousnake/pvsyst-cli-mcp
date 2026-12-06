"""PVsyst-Grade Full-Sun-Trajectory 2D Shading Factor Table (`altitude x azimuth`) &
Fast 8,760h Bilinear Interpolation Shading Evaluator (v0.33.0).

Uses `rayon`-parallel Rust ``compute_shading_factor_table_rs`` & ``evaluate_8760_from_shading_table_rs``
with exact 1:1 pure-Python fallback under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import bisect
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bifacial_vf import _solar_vec_py
from pvsyst_auto.workflows._bvh_surrogate import _DEG2RAD, _tri_with_aabb, generate_clear_sky_meteo

_RAD2DEG = 180.0 / math.pi

STANDARD_PVSYST_ALTITUDES_DEG: tuple[float, ...] = (2.0, 5.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0)
STANDARD_PVSYST_AZIMUTHS_DEG: tuple[float, ...] = tuple(float(a) for a in range(-180, 181, 20))


def _pvsyst_alt_az_to_enu(alt_deg: float, az_deg: float) -> tuple[float, float, float]:
    ar, zr = alt_deg * _DEG2RAD, az_deg * _DEG2RAD
    ca = math.cos(ar)
    return (-ca * math.sin(zr), -ca * math.cos(zr), math.sin(ar))


def _ray_aabb_hit_max_t_py(orig: tuple[float, float, float], rdir: tuple[float, float, float], box: tuple[float, ...], max_t: float) -> bool:
    tmin, tmax = 1e-4, max_t
    for k in range(3):
        bmin, bmax = box[2 * k], box[2 * k + 1]
        dk = rdir[k]
        if abs(dk) < 1e-12:
            if orig[k] < bmin or orig[k] > bmax:
                return False
            continue
        inv = 1.0 / dk
        t0 = (bmin - orig[k]) * inv
        t1 = (bmax - orig[k]) * inv
        lo, hi = (t0, t1) if t0 < t1 else (t1, t0)
        if lo > tmin:
            tmin = lo
        if hi < tmax:
            tmax = hi
        if tmax < tmin:
            return False
    return True


def _ray_tri_hit_max_t_py(orig: tuple[float, float, float], rdir: tuple[float, float, float], tri: tuple[Any, ...], excl: int, max_t: float) -> bool:
    v0, v1, v2, oid = tri
    if excl >= 0 and oid == excl:
        return False
    e1 = (v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2])
    e2 = (v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2])
    px, py, pz = rdir[1] * e2[2] - rdir[2] * e2[1], rdir[2] * e2[0] - rdir[0] * e2[2], rdir[0] * e2[1] - rdir[1] * e2[0]
    det = e1[0] * px + e1[1] * py + e1[2] * pz
    if abs(det) < 1e-12:
        return False
    inv = 1.0 / det
    tx, ty, tz = orig[0] - v0[0], orig[1] - v0[1], orig[2] - v0[2]
    u = (tx * px + ty * py + tz * pz) * inv
    if u < -1e-7 or u > 1.0 + 1e-7:
        return False
    qx, qy, qz = ty * e1[2] - tz * e1[1], tz * e1[0] - tx * e1[2], tx * e1[1] - ty * e1[0]
    v = (rdir[0] * qx + rdir[1] * qy + rdir[2] * qz) * inv
    if v < -1e-7 or u + v > 1.0 + 1e-7:
        return False
    t = (e2[0] * qx + e2[1] * qy + e2[2] * qz) * inv
    return 1e-4 < t < max_t


def _module_elec_beam_loss_py(sub_shd: list[float], half_cut: bool) -> float:
    if half_cut:
        subs = sorted((0.5 * ((1.0 - sub_shd[k]) + (1.0 - sub_shd[k + 3])) for k in range(3)), reverse=True)
    else:
        subs = sorted((1.0 - max(sub_shd[k], sub_shd[k + 3]) for k in range(3)), reverse=True)
    best_p = 0.0
    for m in (1, 2, 3):
        i_cur = subs[m - 1]
        if i_cur <= 1e-6:
            break
        v_eff = m - (3 - m) * 0.045
        if v_eff > 0.0:
            best_p = max(best_p, i_cur * (v_eff / 3.0))
    return max(0.0, min(1.0, 1.0 - best_p))


def _quad_normal_and_orientation(
    c0: tuple[float, float, float], c1: tuple[float, float, float], c2: tuple[float, float, float], c3: tuple[float, float, float], pvsyst_frame: bool,
) -> tuple[tuple[float, float, float], float, float]:
    e1 = (c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2])
    e2 = (c2[0] - c0[0], c2[1] - c0[1], c2[2] - c0[2])
    e3 = (c3[0] - c0[0], c3[1] - c0[1], c3[2] - c0[2])
    nr = (e1[1] * e3[2] - e1[2] * e3[1], e1[2] * e3[0] - e1[0] * e3[2], e1[0] * e3[1] - e1[1] * e3[0])
    if sum(x * x for x in nr) <= 1e-12:
        nr = (e2[1] * e3[2] - e2[2] * e3[1], e2[2] * e3[0] - e2[0] * e3[2], e2[0] * e3[1] - e2[1] * e3[0])
    nl = math.sqrt(sum(x * x for x in nr))
    nv = (nr[0] / nl, nr[1] / nl, nr[2] / nl) if nl > 1e-12 else (0.0, 0.0, 1.0)
    if nv[2] < 0.0:
        nv = (-nv[0], -nv[1], -nv[2])
    enu = (-nv[0], -nv[1], nv[2]) if pvsyst_frame else nv
    tilt = math.degrees(math.acos(max(-1.0, min(1.0, enu[2]))))
    az = math.degrees(math.atan2(-enu[0], -enu[1])) if tilt > 0.25 else 0.0
    return nv, tilt, az


def _compute_table_py(
    table_quads, obstacle_tris, altitudes_deg: list[float], azimuths_deg: list[float], half_cut: bool, pvsyst_frame: bool,
):
    na, nz = len(altitudes_deg), len(azimuths_deg)
    if not table_quads:
        return [[0.0] * nz for _ in range(na)], [[0.0] * nz for _ in range(na)], 0.0, 0.0, 0.0

    all_tris = []
    part_uvs = (
        (1.0 / 6.0, 0.25), (0.5, 0.25), (5.0 / 6.0, 0.25),
        (1.0 / 6.0, 0.75), (0.5, 0.75), (5.0 / 6.0, 0.75),
    )
    tbl_geom = []
    tot_area = 0.0
    min_tbl_z = math.inf
    for c0, c1, c2, c3, oid in table_quads:
        min_tbl_z = min(min_tbl_z, c0[2], c1[2], c2[2], c3[2])
        all_tris.append(_tri_with_aabb(c0, c1, c2, oid))
        all_tris.append(_tri_with_aabb(c0, c2, c3, oid))
        e1 = (c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2])
        e2 = (c2[0] - c0[0], c2[1] - c0[1], c2[2] - c0[2])
        e3 = (c3[0] - c0[0], c3[1] - c0[1], c3[2] - c0[2])
        cr1 = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
        cr2 = (e2[1] * e3[2] - e2[2] * e3[1], e2[2] * e3[0] - e2[0] * e3[2], e2[0] * e3[1] - e2[1] * e3[0])
        area = max(1e-6, 0.5 * (math.sqrt(sum(x * x for x in cr1)) + math.sqrt(sum(x * x for x in cr2))))
        tot_area += area
        nv, _, _ = _quad_normal_and_orientation(c0, c1, c2, c3, pvsyst_frame)
        len_u = 0.5 * (math.dist(c1, c0) + math.dist(c2, c3))
        len_v = 0.5 * (math.dist(c3, c0) + math.dist(c2, c1))
        n_u = max(1, min(8, int(math.floor(len_u / 2.5 + 0.5))))
        n_v = max(1, min(4, int(math.floor(len_v / 2.2 + 0.5))))

        def _eval_uv(u: float, v: float, _c0=c0, _c1=c1, _c2=c2, _c3=c3, _nv=nv):
            bx, by, bz = _c0[0] * (1 - u) + _c1[0] * u, _c0[1] * (1 - u) + _c1[1] * u, _c0[2] * (1 - u) + _c1[2] * u
            tx, ty, tz = _c3[0] * (1 - u) + _c2[0] * u, _c3[1] * (1 - u) + _c2[1] * u, _c3[2] * (1 - u) + _c2[2] * u
            return (bx * (1 - v) + tx * v + _nv[0] * 2e-3, by * (1 - v) + ty * v + _nv[1] * 2e-3, bz * (1 - v) + tz * v + _nv[2] * 2e-3)

        parts = []
        for iv in range(n_v):
            v0, v1 = iv / n_v, (iv + 1) / n_v
            for iu in range(n_u):
                u0, u1 = iu / n_u, (iu + 1) / n_u
                parts.append([_eval_uv(u0 + (u1 - u0) * lu, v0 + (v1 - v0) * lv) for lu, lv in part_uvs])
        tbl_geom.append((nv, area, oid, parts, (_eval_uv(0.28, 0.50), _eval_uv(0.72, 0.50))))
    for a, b, c in obstacle_tris:
        all_tris.append(_tri_with_aabb(a, b, c, -2147483648))
    z_ground = (min_tbl_z - 1.5 if min_tbl_z > 5.0 else min(0.0, min_tbl_z)) if math.isfinite(min_tbl_z) else 0.0

    def _any_hit(pt, sdir, oid, max_t: float = 1e12) -> bool:
        if max_t <= 1e-4:
            return False
        for tri, box in all_tris:
            if tri[3] != oid and _ray_aabb_hit_max_t_py(pt, sdir, box, max_t) and _ray_tri_hit_max_t_py(pt, sdir, tri, oid, max_t):
                return True
        return False

    lin_tbl = [[0.0] * nz for _ in range(na)]
    elec_tbl = [[0.0] * nz for _ in range(na)]
    for ai, alt in enumerate(altitudes_deg):
        for zi, az in enumerate(azimuths_deg):
            se = _pvsyst_alt_az_to_enu(alt, az)
            sd = (-se[0], -se[1], se[2]) if pvsyst_frame else se
            w_sum = l_sum = e_sum = 0.0
            for nv, area, oid, parts, _hemi in tbl_geom:
                cos_inc = sd[0] * nv[0] + sd[1] * nv[1] + sd[2] * nv[2]
                if cos_inc <= 1e-4:
                    continue
                t_lin = t_el = 0.0
                for p_pts in parts:
                    sub_shd = [1.0 if _any_hit(p_pts[s], sd, oid, 1e12) else 0.0 for s in range(6)]
                    t_lin += sum(sub_shd) / 6.0
                    t_el += _module_elec_beam_loss_py(sub_shd, half_cut)
                np = float(len(parts))
                w = area * cos_inc
                w_sum += w
                l_sum += w * (t_lin / np)
                e_sum += w * (t_el / np)
            if w_sum <= 1e-9:
                lin_tbl[ai][zi] = elec_tbl[ai][zi] = 1.0
            else:
                lin_tbl[ai][zi] = max(0.0, min(1.0, l_sum / w_sum))
                elec_tbl[ai][zi] = max(0.0, min(1.0, e_sum / w_sum))

    sky_dirs = []
    for sa in (7.5, 22.5, 37.5, 52.5, 67.5, 82.5):
        dw = math.cos(sa * _DEG2RAD)
        for k in range(24):
            se = _pvsyst_alt_az_to_enu(sa, -180.0 + (k + 0.5) * 15.0)
            sky_dirs.append(((-se[0], -se[1], se[2]) if pvsyst_frame else se, dw))
    gnd_dirs = []
    for ga in (-7.5, -22.5, -37.5, -52.5, -67.5):
        dw = math.cos(ga * _DEG2RAD)
        for k in range(24):
            se = _pvsyst_alt_az_to_enu(ga, -180.0 + (k + 0.5) * 15.0)
            gnd_dirs.append(((-se[0], -se[1], se[2]) if pvsyst_frame else se, dw))

    dn = dd = an = ad = 0.0
    for nv, area, oid, _parts, hemi in tbl_geom:
        for sd, dw in sky_dirs:
            ci = sd[0] * nv[0] + sd[1] * nv[1] + sd[2] * nv[2]
            if ci <= 1e-4:
                continue
            w = area * dw * ci
            dn += w * 0.5 * (int(_any_hit(hemi[0], sd, oid, 1e12)) + int(_any_hit(hemi[1], sd, oid, 1e12)))
            dd += w
        for sd, dw in gnd_dirs:
            ci = sd[0] * nv[0] + sd[1] * nv[1] + sd[2] * nv[2]
            if ci <= 1e-4 or sd[2] >= -1e-6:
                continue
            w = area * dw * ci
            t0 = max(0.0, (hemi[0][2] - z_ground) / (-sd[2]))
            t1 = max(0.0, (hemi[1][2] - z_ground) / (-sd[2]))
            an += w * 0.5 * (int(_any_hit(hemi[0], sd, oid, t0)) + int(_any_hit(hemi[1], sd, oid, t1)))
            ad += w
    return lin_tbl, elec_tbl, (dn / dd if dd > 1e-9 else 0.0), (an / ad if ad > 1e-9 else 0.0), tot_area


def _bilinear_py(
    alts: list[float], azs: list[float], tbl: list[list[float]], alt: float, az: float, pn: tuple[float, float, float],
) -> float:
    na, nz = len(alts), len(azs)
    ac = max(alts[0], min(alts[-1], alt))
    ia = min(na - 2, max(0, bisect.bisect_right(alts, ac) - 1))
    ta = max(0.0, min(1.0, (ac - alts[ia]) / max(1e-9, alts[ia + 1] - alts[ia])))

    seam_gap = (azs[0] + 360.0) - azs[-1]
    if (az < azs[0] or az > azs[-1]) and 1e-6 < seam_gap <= 180.0:
        delta = (az - azs[-1]) if az > azs[-1] else ((az + 360.0) - azs[-1])
        iz0, iz1, tz = nz - 1, 0, max(0.0, min(1.0, delta / seam_gap))
    else:
        zc = max(azs[0], min(azs[-1], az))
        iz0 = min(nz - 2, max(0, bisect.bisect_right(azs, zc) - 1))
        iz1 = iz0 + 1
        tz = max(0.0, min(1.0, (zc - azs[iz0]) / max(1e-9, azs[iz1] - azs[iz0])))

    w_valid = val_sum = 0.0
    for r, c, w in (
        (ia, iz0, (1.0 - ta) * (1.0 - tz)),
        (ia, iz1, (1.0 - ta) * tz),
        (ia + 1, iz0, ta * (1.0 - tz)),
        (ia + 1, iz1, ta * tz),
    ):
        if w <= 0.0:
            continue
        cs = _pvsyst_alt_az_to_enu(alts[r], azs[c])
        if cs[0] * pn[0] + cs[1] * pn[1] + cs[2] * pn[2] > 1e-4:
            w_valid += w
            val_sum += w * tbl[r][c]
    return max(0.0, min(1.0, val_sum / w_valid)) if w_valid > 1e-9 else 0.0


def _eval_8760_py(
    latitude_deg: float, tilt_deg: float, azimuth_deg: float, albedo: float,
    ghi: list[float], dhi: list[float], alts: list[float], azs: list[float],
    lin_tbl: list[list[float]], elec_tbl: list[list[float]], f_diff: float, f_alb: float,
):
    lat_r, tilt_r, az_r = latitude_deg * _DEG2RAD, tilt_deg * _DEG2RAD, azimuth_deg * _DEG2RAD
    pn = (-math.sin(az_r) * math.sin(tilt_r), -math.cos(az_r) * math.sin(tilt_r), math.cos(tilt_r))
    cos_b = math.cos(tilt_r)
    b_raw = b_lin = b_el = d_raw = d_loss = g_inc = g_lin = g_el = 0.0
    for h in range(len(ghi)):
        gh = max(0.0, ghi[h])
        if gh <= 1.0:
            continue
        se, sin_alt, g_ext = _solar_vec_py(lat_r, h)
        if sin_alt <= 0.0175:
            continue
        dh = max(0.0, min(gh, dhi[h]))
        dni = max(0.0, min(1200.0, (gh - dh) / sin_alt))
        cos_aoi = max(0.0, min(1.0, se[0] * pn[0] + se[1] * pn[1] + se[2] * pn[2]))
        alt_deg = math.asin(sin_alt) * _RAD2DEG
        az_deg = math.atan2(-se[0], -se[1]) * _RAD2DEG
        fl = _bilinear_py(alts, azs, lin_tbl, alt_deg, az_deg, pn) if cos_aoi > 1e-4 else 0.0
        fe = _bilinear_py(alts, azs, elec_tbl, alt_deg, az_deg, pn) if cos_aoi > 1e-4 else 0.0
        ai = max(0.0, min(1.0, dni / max(1000.0, g_ext)))
        rb = min(5.0, cos_aoi / max(0.087, sin_alt))
        gb_raw = dni * cos_aoi
        gd_circ = dh * ai * rb
        gd_iso = dh * (1.0 - ai) * 0.5 * (1.0 + cos_b)
        gd_alb = albedo * gh * 0.5 * (1.0 - cos_b)
        gi = gb_raw + gd_circ + gd_iso + gd_alb
        gl = (gb_raw + gd_circ) * (1.0 - fl) + gd_iso * (1.0 - f_diff) + gd_alb * (1.0 - f_alb)
        ge = max(0.0, min(gl, gb_raw * (1.0 - fe) + gd_circ * (1.0 - fl) + gd_iso * (1.0 - f_diff) + gd_alb * (1.0 - f_alb)))
        b_raw += gb_raw + gd_circ
        b_lin += (gb_raw + gd_circ) * fl
        b_el += gb_raw * fe + gd_circ * fl
        d_raw += gd_iso + gd_alb
        d_loss += gd_iso * f_diff + gd_alb * f_alb
        g_inc += gi
        g_lin += gl
        g_el += ge

    pct = lambda num, den: max(0.0, min(100.0, num / den * 100.0)) if den > 1.0 else 0.0
    return (
        pct(b_lin, b_raw), pct(b_el, b_raw), pct(d_loss, d_raw),
        pct(g_inc - g_lin, g_inc), pct(g_inc - g_el, g_inc),
        g_inc / 1000.0, g_lin / 1000.0, g_el / 1000.0,
    )


def _validate_axes(alts: list[float], azs: list[float]) -> None:
    if len(alts) < 2 or len(azs) < 2:
        raise ValueError("altitudes_deg and azimuths_deg must each have at least 2 sorted entries")
    for i, a in enumerate(alts):
        if not math.isfinite(a) or not (0.0 <= a <= 90.0) or (i > 0 and a <= alts[i - 1]):
            raise ValueError("altitudes_deg must be strictly increasing finite values in [0, 90]")
    for i, z in enumerate(azs):
        if not math.isfinite(z) or not (-180.0 <= z <= 180.0) or (i > 0 and z <= azs[i - 1]):
            raise ValueError("azimuths_deg must be strictly increasing finite values in [-180, 180]")


def compute_shading_factor_table(
    *,
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
    altitudes_deg: list[float] | None = None,
    azimuths_deg: list[float] | None = None,
    cell_layout: str = "half_cut",
    pvsyst_frame: bool = True,
) -> dict[str, Any]:
    """Generate a PVsyst-grade 2D `(altitude x azimuth)` linear & electrical Shading Factor Table."""
    alts = [float(a) for a in (altitudes_deg if altitudes_deg is not None else STANDARD_PVSYST_ALTITUDES_DEG)]
    azs = [float(z) for z in (azimuths_deg if azimuths_deg is not None else STANDARD_PVSYST_AZIMUTHS_DEG)]
    _validate_axes(alts, azs)
    if cell_layout not in ("half_cut", "full_cell"):
        raise ValueError("cell_layout must be 'half_cut' or 'full_cell'")
    obs = list(obstacle_tris or [])

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "compute_shading_factor_table_rs"):
        lin_tbl, elec_tbl, f_diff, f_alb, area = rs.compute_shading_factor_table_rs(
            table_quads, obs, alts, azs, cell_layout, bool(pvsyst_frame),
        )
        backend = "rust_shading_table"
    else:
        lin_tbl, elec_tbl, f_diff, f_alb, area = _compute_table_py(
            table_quads, obs, alts, azs, cell_layout == "half_cut", bool(pvsyst_frame),
        )
        backend = "python_shading_table"

    return {
        "enabled": True,
        "backend": backend,
        "cell_layout": cell_layout,
        "table_count": len(table_quads),
        "total_collector_area_m2": round(float(area), 2),
        "altitudes_deg": alts,
        "azimuths_deg": azs,
        "linear_table": [[round(float(v), 5) for v in row] for row in lin_tbl],
        "electrical_table": [[round(float(v), 5) for v in row] for row in elec_tbl],
        "diffuse_shading_factor": round(float(f_diff), 5),
        "albedo_shading_factor": round(float(f_alb), 5),
    }


def compute_orientation_shading_tables(
    *,
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
    altitudes_deg: list[float] | None = None,
    azimuths_deg: list[float] | None = None,
    cell_layout: str = "half_cut",
    pvsyst_frame: bool = True,
    orientation_tolerance_deg: float = 2.5,
) -> dict[str, Any]:
    """Build per-orientation 2D Shading Factor Tables while retaining the full scene as occluders."""
    if not table_quads:
        return compute_shading_factor_table(
            table_quads=[], obstacle_tris=obstacle_tris, altitudes_deg=altitudes_deg,
            azimuths_deg=azimuths_deg, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
        )
    clusters: list[dict[str, Any]] = []
    for q in table_quads:
        _, tilt, az = _quad_normal_and_orientation(q[0], q[1], q[2], q[3], pvsyst_frame)
        matched = None
        for cl in clusters:
            d_az = abs(((az - cl["az"] + 180.0) % 360.0) - 180.0)
            if abs(tilt - cl["tilt"]) <= orientation_tolerance_deg and (tilt < 1.0 or d_az <= orientation_tolerance_deg):
                matched = cl
                break
        if matched is None:
            clusters.append({"tilt": tilt, "az": az, "quads": [q]})
        else:
            n = len(matched["quads"])
            matched["tilt"] = (matched["tilt"] * n + tilt) / (n + 1)
            matched["quads"].append(q)
    if len(clusters) == 1:
        res = compute_shading_factor_table(
            table_quads=table_quads, obstacle_tris=obstacle_tris, altitudes_deg=altitudes_deg,
            azimuths_deg=azimuths_deg, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
        )
        res["tilt_deg"] = round(clusters[0]["tilt"], 2)
        res["azimuth_deg"] = round(clusters[0]["az"], 2)
        return res

    base_obs = list(obstacle_tris or [])
    orient_tables: list[dict[str, Any]] = []
    for idx, cl in enumerate(clusters):
        member_ids = {id(q) for q in cl["quads"]}
        extra_occ = list(base_obs)
        for q in table_quads:
            if id(q) not in member_ids:
                extra_occ.append((q[0], q[1], q[2]))
                extra_occ.append((q[0], q[2], q[3]))
        ot = compute_shading_factor_table(
            table_quads=cl["quads"], obstacle_tris=extra_occ, altitudes_deg=altitudes_deg,
            azimuths_deg=azimuths_deg, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
        )
        ot["orientation_index"] = idx + 1
        ot["tilt_deg"] = round(cl["tilt"], 2)
        ot["azimuth_deg"] = round(cl["az"], 2)
        orient_tables.append(ot)

    dom = max(orient_tables, key=lambda item: item["total_collector_area_m2"])
    return {
        "enabled": True,
        "backend": dom["backend"],
        "cell_layout": cell_layout,
        "multi_orientation": True,
        "orientation_count": len(orient_tables),
        "table_count": len(table_quads),
        "total_collector_area_m2": round(sum(o["total_collector_area_m2"] for o in orient_tables), 2),
        "altitudes_deg": dom["altitudes_deg"],
        "azimuths_deg": dom["azimuths_deg"],
        "linear_table": dom["linear_table"],
        "electrical_table": dom["electrical_table"],
        "diffuse_shading_factor": dom["diffuse_shading_factor"],
        "albedo_shading_factor": dom["albedo_shading_factor"],
        "orientations": orient_tables,
    }


def evaluate_8760_from_shading_table(
    *,
    shading_table: dict[str, Any],
    latitude_deg: float,
    tilt_deg: float = 20.0,
    azimuth_deg: float = 0.0,
    albedo: float = 0.2,
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
) -> dict[str, Any]:
    """Evaluate 8,760h linear, electrical, and diffuse shading losses from a precomputed 2D Shading Factor Table."""
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if isinstance(albedo, bool) or not math.isfinite(float(albedo)) or not (0.0 <= float(albedo) <= 1.0):
        raise ValueError("albedo must be finite in [0, 1]")
    if (ghi_8760 is None) != (dhi_8760 is None):
        raise ValueError("Provide both ghi_8760 and dhi_8760 or omit both")
    if ghi_8760 is None:
        ghi_8760, dhi_8760, _ = generate_clear_sky_meteo(float(latitude_deg))
    if not ghi_8760 or len(dhi_8760) != len(ghi_8760):  # type: ignore[arg-type]
        raise ValueError("ghi_8760 and dhi_8760 must have matching non-zero length")
    for h, (gv, dv) in enumerate(zip(ghi_8760, dhi_8760)):  # type: ignore[arg-type]
        if not (math.isfinite(float(gv)) and math.isfinite(float(dv))):
            raise ValueError(f"non-finite weather sample at index {h}")

    if isinstance(shading_table.get("orientations"), list) and len(shading_table["orientations"]) >= 2:
        sub_evals = []
        tot_area = tot_inc = tot_gl = tot_ge = 0.0
        backend = "python_shading_table_eval"
        for ot in shading_table["orientations"]:
            ev = evaluate_8760_from_shading_table(
                shading_table=ot, latitude_deg=latitude_deg,
                tilt_deg=float(ot.get("tilt_deg", tilt_deg)), azimuth_deg=float(ot.get("azimuth_deg", azimuth_deg)),
                albedo=albedo, ghi_8760=ghi_8760, dhi_8760=dhi_8760,
            )
            area_o = max(1e-6, float(ot.get("total_collector_area_m2", 1.0)))
            tot_area += area_o
            tot_inc += area_o * ev["glob_inc_kwh_m2"]
            tot_gl += area_o * ev["glob_eff_linear_kwh_m2"]
            tot_ge += area_o * ev["glob_eff_electrical_kwh_m2"]
            backend = ev["backend"]
            sub_evals.append({**ev, "tilt_deg": ot.get("tilt_deg"), "azimuth_deg": ot.get("azimuth_deg"), "area_m2": area_o})
        gi, gl, ge = tot_inc / tot_area, tot_gl / tot_area, tot_ge / tot_area
        t_lin = ((gi - gl) / gi * 100.0) if gi > 1e-6 else 0.0
        t_el = ((gi - ge) / gi * 100.0) if gi > 1e-6 else 0.0
        return {
            "backend": backend,
            "multi_orientation": True,
            "orientation_evaluations": sub_evals,
            "total_linear_loss_pct": round(t_lin, 3),
            "total_electrical_loss_pct": round(t_el, 3),
            "mismatch_amplification_ratio": round((t_el / t_lin) if t_lin > 1e-6 else 1.0, 3),
            "glob_inc_kwh_m2": round(gi, 2),
            "glob_eff_linear_kwh_m2": round(gl, 2),
            "glob_eff_electrical_kwh_m2": round(ge, 2),
        }

    if isinstance(tilt_deg, bool) or not math.isfinite(float(tilt_deg)) or not (0.0 <= float(tilt_deg) <= 90.0):
        raise ValueError("tilt_deg must be finite in [0, 90]")
    if isinstance(azimuth_deg, bool) or not math.isfinite(float(azimuth_deg)) or not (-180.0 <= float(azimuth_deg) <= 180.0):
        raise ValueError("azimuth_deg must be finite in [-180, 180]")

    alts = [float(a) for a in shading_table["altitudes_deg"]]
    azs = [float(z) for z in shading_table["azimuths_deg"]]
    _validate_axes(alts, azs)
    lin_tbl = [[float(v) for v in row] for row in shading_table["linear_table"]]
    elec_tbl = [[float(v) for v in row] for row in shading_table["electrical_table"]]
    na, nz = len(alts), len(azs)
    if len(lin_tbl) != na or len(elec_tbl) != na:
        raise ValueError("Invalid shading table dimensions")
    for r in range(na):
        if len(lin_tbl[r]) != nz or len(elec_tbl[r]) != nz:
            raise ValueError("Shading table row width mismatch")
        if any(not math.isfinite(v) for v in lin_tbl[r]) or any(not math.isfinite(v) for v in elec_tbl[r]):
            raise ValueError("Shading table entries must be finite")
    fd = float(shading_table.get("diffuse_shading_factor", 0.0))
    fa = float(shading_table.get("albedo_shading_factor", 0.0))
    if not (math.isfinite(fd) and 0.0 <= fd <= 1.0 and math.isfinite(fa) and 0.0 <= fa <= 1.0):
        raise ValueError("diffuse_shading_factor and albedo_shading_factor must be finite in [0, 1]")

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "evaluate_8760_from_shading_table_rs"):
        b_lin, b_el, d_l, t_lin, t_el, gi, gl, ge = rs.evaluate_8760_from_shading_table_rs(
            float(latitude_deg), float(tilt_deg), float(azimuth_deg), float(albedo),
            ghi_8760, dhi_8760, alts, azs, lin_tbl, elec_tbl, fd, fa,
        )
        backend = "rust_shading_table_eval"
    else:
        b_lin, b_el, d_l, t_lin, t_el, gi, gl, ge = _eval_8760_py(
            float(latitude_deg), float(tilt_deg), float(azimuth_deg), float(albedo),
            ghi_8760, dhi_8760, alts, azs, lin_tbl, elec_tbl, fd, fa,
        )
        backend = "python_shading_table_eval"

    return {
        "backend": backend,
        "beam_linear_loss_pct": round(float(b_lin), 3),
        "beam_electrical_loss_pct": round(float(b_el), 3),
        "diffuse_loss_pct": round(float(d_l), 3),
        "total_linear_loss_pct": round(float(t_lin), 3),
        "total_electrical_loss_pct": round(float(t_el), 3),
        "mismatch_amplification_ratio": round(float(t_el / t_lin) if t_lin > 1e-6 else 1.0, 3),
        "glob_inc_kwh_m2": round(float(gi), 2),
        "glob_eff_linear_kwh_m2": round(float(gl), 2),
        "glob_eff_electrical_kwh_m2": round(float(ge), 2),
    }
