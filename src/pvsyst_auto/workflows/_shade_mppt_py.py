"""Pure-Python 1:1 fallback kernels for real-scene 3D BVH shading & shade-aware MPPT clustering (v0.26.0)."""
from __future__ import annotations

import math

from pvsyst_auto.workflows._bvh_surrogate import (
    _DEG2RAD,
    _ray_aabb_hit_py,
    _ray_tri_hit_py,
    _tri_with_aabb,
)

Vec3 = tuple[float, float, float]
Tri3 = tuple[Vec3, Vec3, Vec3]
Quad5 = tuple[Vec3, Vec3, Vec3, Vec3, int]
TrackerMeta = tuple[bool, float, float, bool]


def raycast_scene_annual_py(
    latitude_deg: float,
    ghi: list[float],
    dhi: list[float],
    table_quads: list[Quad5],
    obstacle_tris: list[Tri3],
    samples_per_table: int = 5,
    pvsyst_frame: bool = True,
    tracker_meta: list[TrackerMeta] | None = None,
) -> tuple[list[float], list[list[float]], float]:
    """Pure-Python 1:1 fallback mirroring raycast_scene_annual_shading_rs."""
    if not table_quads:
        return [], [], 0.0
    if samples_per_table <= 1:
        uv_grid = [(0.5, 0.5)]
    elif samples_per_table <= 6:
        uv_grid = [(0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8)]
    else:
        uv_grid = [(u, v) for v in (0.15, 0.5, 0.85) for u in (0.15, 0.5, 0.85)]

    trk_list = tracker_meta if tracker_meta is not None else [(False, 0.35, 55.0, True)] * len(table_quads)
    n_trackers = sum(1 for t in trk_list if t[0])
    all_tris = []
    for idx, (c0, c1, c2, c3, oid) in enumerate(table_quads):
        if trk_list[idx][0]:
            continue
        all_tris.append(_tri_with_aabb(c0, c1, c2, oid))
        all_tris.append(_tri_with_aabb(c0, c2, c3, oid))
    obs_oid = -2147483648
    for v0, v1, v2 in obstacle_tris:
        all_tris.append(_tri_with_aabb(v0, v1, v2, obs_oid))

    lat_rad = latitude_deg * _DEG2RAD
    daylight: list[tuple[int, Vec3, Vec3, float]] = []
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
        d_hor = max(0.0, min(g_hor, dhi[h]))
        dni = max(0.0, min(1200.0, (g_hor - d_hor) / sin_alt))
        if dni <= 1.0:
            continue
        sun_enu = (nx, ny, sin_alt)
        sun_scene = (-nx, -ny, sin_alt) if pvsyst_frame else sun_enu
        d_idx = (h // 24) % 365
        season = min(3, (d_idx * 4) // 365)
        slot = min(5, (h % 24) // 4)
        daylight.append((season * 6 + slot, sun_scene, sun_enu, dni))

    n_samp = float(len(uv_grid))
    losses: list[float] = []
    profiles: list[list[float]] = []
    tot_raw = tot_shd = 0.0

    for idx, (c0, c1, c2, c3, oid) in enumerate(table_quads):
        is_trk, gcr_raw, phi_max_deg, bt = trk_list[idx]
        gcr = max(0.05, min(0.98, gcr_raw))
        phi_max_r = max(5.0, min(85.0, phi_max_deg)) * _DEG2RAD

        ux, uy, uz = c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2]
        vx, vy, vz = c3[0] - c0[0], c3[1] - c0[1], c3[2] - c0[2]
        nx_v, ny_v, nz_v = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        if nx_v * nx_v + ny_v * ny_v + nz_v * nz_v <= 1e-12:
            ux, uy, uz = c2[0] - c0[0], c2[1] - c0[1], c2[2] - c0[2]
            nx_v, ny_v, nz_v = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        n_len = math.sqrt(nx_v * nx_v + ny_v * ny_v + nz_v * nz_v)
        if n_len > 1e-12:
            nx_v, ny_v, nz_v = nx_v / n_len, ny_v / n_len, nz_v / n_len
        else:
            nx_v, ny_v, nz_v = 0.0, 0.0, 1.0
        if nz_v < 0.0:
            nx_v, ny_v, nz_v = -nx_v, -ny_v, -nz_v

        pts: list[Vec3] = []
        for u, v in uv_grid:
            bx = c0[0] * (1.0 - u) + c1[0] * u
            by = c0[1] * (1.0 - u) + c1[1] * u
            bz = c0[2] * (1.0 - u) + c1[2] * u
            tx = c3[0] * (1.0 - u) + c2[0] * u
            ty = c3[1] * (1.0 - u) + c2[1] * u
            tz = c3[2] * (1.0 - u) + c2[2] * u
            pts.append((
                bx * (1.0 - v) + tx * v + nx_v * 2e-3,
                by * (1.0 - v) + ty * v + ny_v * 2e-3,
                bz * (1.0 - v) + tz * v + nz_v * 2e-3,
            ))

        beam_raw = beam_shd = 0.0
        bin_raw = [0.0] * 24
        bin_shd = [0.0] * 24
        for b_idx, sun_d, sun_enu, dni in daylight:
            if not is_trk:
                cos_aoi = sun_d[0] * nx_v + sun_d[1] * ny_v + sun_d[2] * nz_v
                f_row = 0.0
            else:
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
                cos_aoi = sun_enu[0] * math.sin(phi) + sun_enu[2] * math.cos(phi)
            if cos_aoi <= 1e-4:
                continue
            gb = dni * cos_aoi
            f_bvh = 0.0
            if all_tris:
                hits = 0
                for pt in pts:
                    for tri, box in all_tris:
                        if tri[3] != oid and _ray_aabb_hit_py(pt, sun_d, box) and _ray_tri_hit_py(pt, sun_d, tri, oid):
                            hits += 1
                            break
                f_bvh = hits / n_samp
            f_hit = max(0.0, min(1.0, 1.0 - (1.0 - f_bvh) * (1.0 - f_row)))
            shd = gb * f_hit
            beam_raw += gb
            beam_shd += shd
            bin_raw[b_idx] += gb
            bin_shd[b_idx] += shd
        losses.append((beam_shd / beam_raw * 100.0) if beam_raw > 1.0 else 0.0)
        profiles.append([(bin_shd[b] / bin_raw[b]) if bin_raw[b] > 1.0 else 0.0 for b in range(24)])
        tot_raw += beam_raw
        tot_shd += beam_shd

    overall = (tot_shd / tot_raw * 100.0) if tot_raw > 1.0 else 0.0
    return losses, profiles, overall


def cluster_mppt_py(
    centroids: list[tuple[float, float]],
    annual_loss_pct: list[float],
    shading_profiles: list[list[float]],
    n_groups: int,
    spatial_weight: float = 0.15,
    max_imbalance_ratio: float = 1.25,
) -> tuple[list[int], list[float], float, float, float]:
    """Pure-Python 1:1 fallback mirroring cluster_shade_aware_mppt_rs."""
    n = len(centroids)
    if n == 0 or len(annual_loss_pct) != n or len(shading_profiles) != n:
        raise ValueError("centroids, annual_loss_pct, shading_profiles must have matching non-zero length")
    if n_groups <= 0:
        raise ValueError("n_groups must be >= 1")
    k = min(n_groups, n)
    xs = [c[0] for c in centroids]
    ys = [c[1] for c in centroids]
    x_min, y_min = min(xs), min(ys)
    span = max(max(xs) - x_min, max(ys) - y_min, 1e-6)
    prof_dim = len(shading_profiles[0])
    dim = prof_dim + 2
    feats = [
        list(shading_profiles[i]) + [((centroids[i][0] - x_min) / span) * spatial_weight, ((centroids[i][1] - y_min) / span) * spatial_weight]
        for i in range(n)
    ]

    def _sq(a: list[float], b: list[float]) -> float:
        s = 0.0
        for j in range(dim):
            d = a[j] - b[j]
            s += d * d
        return s

    first_seed = 0
    for i in range(1, n):
        if annual_loss_pct[i] < annual_loss_pct[first_seed]:
            first_seed = i
    centers = [list(feats[first_seed])]
    min_d2 = [math.inf] * n
    for _ in range(1, k):
        lc = centers[-1]
        far_i, far_v = 0, -1.0
        for i in range(n):
            d2 = _sq(feats[i], lc)
            if d2 < min_d2[i]:
                min_d2[i] = d2
            if min_d2[i] > far_v:
                far_v, far_i = min_d2[i], i
        centers.append(list(feats[far_i]))

    assign = [0] * n
    for _ in range(25):
        changed = False
        for i in range(n):
            bc, bd = 0, _sq(feats[i], centers[0])
            for c in range(1, k):
                d = _sq(feats[i], centers[c])
                if d < bd:
                    bd, bc = d, c
            if assign[i] != bc:
                assign[i] = bc
                changed = True
        sums = [[0.0] * dim for _ in range(k)]
        counts = [0] * k
        for i in range(n):
            c = assign[i]
            counts[c] += 1
            for j in range(dim):
                sums[c][j] += feats[i][j]
        for c in range(k):
            if counts[c] > 0:
                inv = 1.0 / counts[c]
                centers[c] = [sums[c][j] * inv for j in range(dim)]
            else:
                far_i, far_d = 0, -1.0
                for i in range(n):
                    d = _sq(feats[i], centers[assign[i]])
                    if d > far_d:
                        far_d, far_i = d, i
                centers[c] = list(feats[far_i])
                assign[far_i] = c
                changed = True
        if not changed:
            break

    if max_imbalance_ratio >= 1.0 and k > 1:
        avg = n / k
        max_sz = max(math.ceil(avg * max_imbalance_ratio), (n + k - 1) // k)
        min_sz = min(math.floor(avg / max_imbalance_ratio), n // k)
        counts = [0] * k
        for c in assign:
            counts[c] += 1
        for _ in range(n * 2):
            over_c = next((c for c in range(k) if counts[c] > max_sz), None)
            if over_c is not None:
                best_m: tuple[int, int, float] | None = None
                for i in range(n):
                    if assign[i] != over_c:
                        continue
                    d_cur = _sq(feats[i], centers[over_c])
                    for tc in range(k):
                        if tc == over_c or counts[tc] >= max_sz:
                            continue
                        delta = _sq(feats[i], centers[tc]) - d_cur
                        if best_m is None or delta < best_m[2]:
                            best_m = (i, tc, delta)
                if best_m is not None:
                    counts[over_c] -= 1
                    counts[best_m[1]] += 1
                    assign[best_m[0]] = best_m[1]
                    continue
            under_c = next((c for c in range(k) if counts[c] < min_sz), None)
            if under_c is not None:
                best_m = None
                for i in range(n):
                    sc = assign[i]
                    if sc == under_c or counts[sc] <= min_sz:
                        continue
                    delta = _sq(feats[i], centers[under_c]) - _sq(feats[i], centers[sc])
                    if best_m is None or delta < best_m[2]:
                        best_m = (i, sc, delta)
                if best_m is not None:
                    counts[best_m[1]] -= 1
                    counts[under_c] += 1
                    assign[best_m[0]] = under_c
                    continue
            break

    grp_stats: list[tuple[int, float, int]] = []
    for c in range(k):
        members = [i for i in range(n) if assign[i] == c]
        if members:
            grp_stats.append((c, sum(annual_loss_pct[i] for i in members) / len(members), members[0]))
    grp_stats.sort(key=lambda x: (x[1], x[2]))
    remap = {old: new for new, (old, _, _) in enumerate(grp_stats)}
    group_means = [m for _, m, _ in grp_stats]
    assign = [remap[c] for c in assign]

    mean_all = sum(annual_loss_pct) / n
    base_var = sum((x - mean_all) ** 2 for x in annual_loss_pct) / n
    clus_var = sum((annual_loss_pct[i] - group_means[assign[i]]) ** 2 for i in range(n)) / n
    var_red = max(0.0, min(100.0, (base_var - clus_var) / base_var * 100.0)) if base_var > 1e-12 else 0.0
    return assign, group_means, base_var, clus_var, var_red
