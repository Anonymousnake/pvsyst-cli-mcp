"""Dual-backend Rust + pure-Python bridge for 3D scene, CAD `.PVC`, exclusion & vector geometry (v0.38.0).

Provides exact 1:1 pure-Python fallbacks under ``PVSYST_DISABLE_RUST=1`` for:
- ``triangulate_polygon_2d_fast``
- ``batch_rect_overlaps_polygons``
- ``check_polygons_self_intersecting``
- ``batch_table_corners_3d``
- ``convex_hull_2d_fast``
- ``extract_pvc_top_quads_batch``
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_DEG2RAD = math.pi / 180.0
_EPS = 1e-9


def _signed_area_2d_py(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    return 0.5 * sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))


def _triangulate_polygon_2d_py(pts: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    n = len(pts)
    if n < 3:
        raise ValueError("Roof polygon needs at least 3 distinct vertices")
    for i, (x, y) in enumerate(pts):
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Non-finite vertex at index {i}")
    if _signed_area_2d_py(pts) < -1e-12:
        raise ValueError("Polygon must be counter-clockwise (call ensure_ccw first)")
    if n == 3:
        return [(0, 1, 2)]

    def _cross(o: tuple[float, float], u: tuple[float, float], v: tuple[float, float]) -> float:
        return (u[0] - o[0]) * (v[1] - o[1]) - (u[1] - o[1]) * (v[0] - o[0])

    def _in_tri(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> bool:
        return _cross(a, b, p) >= -1e-9 and _cross(b, c, p) >= -1e-9 and _cross(c, a, p) >= -1e-9

    rem = list(range(n))
    tris: list[tuple[int, int, int]] = []
    guard = n * n * 2
    idx = 0
    while len(rem) > 3 and guard > 0:
        guard -= 1
        m = len(rem)
        i_prev, i_cur, i_next = rem[(idx - 1) % m], rem[idx % m], rem[(idx + 1) % m]
        a, b, c = pts[i_prev], pts[i_cur], pts[i_next]
        if _cross(a, b, c) > 1e-9 and not any(
            k not in (i_prev, i_cur, i_next) and _in_tri(pts[k], a, b, c) for k in rem
        ):
            tris.append((i_prev, i_cur, i_next))
            rem.pop(idx % m)
            idx %= len(rem)
            continue
        idx = (idx + 1) % m
    if len(rem) == 3:
        tris.append((rem[0], rem[1], rem[2]))
    if len(tris) < n - 2:
        raise ValueError("Could not triangulate roof polygon; check for self-intersection or duplicate edges")
    return tris


def triangulate_polygon_2d_fast(ccw_pts: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Ear-clipping triangulation of a CCW simple 2D polygon using Rust when enabled."""
    pts = [(float(x), float(y)) for x, y in ccw_pts]
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "triangulate_polygon_2d_rs"):
        return [tuple(t) for t in rs.triangulate_polygon_2d_rs(pts)]
    return _triangulate_polygon_2d_py(pts)


def batch_rect_overlaps_polygons(
    rects: list[tuple[float, float, float, float]],
    polys: list[list[tuple[float, float]]],
    *,
    tol: float = 1e-7,
) -> list[bool]:
    """Batch-test rectangles ``(u0, u1, v0, v1)`` for positive-area overlap against exclusion polygons."""
    if not math.isfinite(float(tol)) or float(tol) < 0.0:
        raise ValueError("tol must be finite and >= 0")
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "batch_rect_overlaps_polygons_rs"):
        return list(rs.batch_rect_overlaps_polygons_rs(rects, polys, float(tol)))
    from pvsyst_auto.scene.exclusions import rect_overlaps_any_polygon

    for i, (u0, u1, v0, v1) in enumerate(rects):
        if not (math.isfinite(u0) and math.isfinite(u1) and math.isfinite(v0) and math.isfinite(v1)):
            raise ValueError(f"Non-finite rect at index {i}")
    for pi, poly in enumerate(polys):
        for x, y in poly:
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError(f"Non-finite polygon vertex at polygon {pi}")
    return [rect_overlaps_any_polygon(u0, u1, v0, v1, polys, tol=float(tol)) for u0, u1, v0, v1 in rects]


def check_polygons_self_intersecting(polys: list[list[tuple[float, float]]]) -> list[bool]:
    """Batch-validate polygons for zero-length, fold-back, or self-intersecting edges."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "check_polygons_self_intersecting_rs"):
        return list(rs.check_polygons_self_intersecting_rs(polys))
    from pvsyst_auto.scene.exclusions import _is_self_intersecting_polygon_py

    for pi, poly in enumerate(polys):
        for x, y in poly:
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError(f"Non-finite vertex in polygon {pi}")
    return [_is_self_intersecting_polygon_py(p) for p in polys]


def _rotate_local_to_world_py(ox: float, oy: float, du: float, dv: float, azim_deg: float) -> tuple[float, float]:
    rad = azim_deg * _DEG2RAD
    c, s = math.cos(rad), math.sin(rad)
    return ox + du * c + dv * s, oy - du * s + dv * c


def _batch_table_corners_3d_py(
    specs: list[tuple[int, float, float, float, float, float, float, float, float, int, float, bool]],
) -> list[list[tuple[float, float, float]]]:
    out: list[list[tuple[float, float, float]]] = []
    for i, (kind, ox, oy, oz, long_s, larg_s, tilt, az, slope, type_orig, top_sp, is_back) in enumerate(specs):
        if kind < 0 or kind > 3 or not (
            math.isfinite(ox) and math.isfinite(oy) and math.isfinite(oz)
            and math.isfinite(long_s) and long_s > 0.0
            and math.isfinite(larg_s) and larg_s > 0.0
            and math.isfinite(tilt) and math.isfinite(az) and math.isfinite(slope)
            and math.isfinite(top_sp) and top_sp >= 0.0
        ):
            raise ValueError(f"Invalid table corner spec at index {i}")
        if kind == 1:
            ca, sa = math.cos(tilt * _DEG2RAD), math.sin(tilt * _DEG2RAD)
            v0, v1 = (-0.5 * larg_s, 0.5 * larg_s) if type_orig == 7 else (0.0, larg_s)
            local = [(-0.5 * long_s, v0), (0.5 * long_s, v0), (0.5 * long_s, v1), (-0.5 * long_s, v1)]
            out.append([(*_rotate_local_to_world_py(ox, oy, du, dv * ca, az), oz + dv * sa) for du, dv in local])
        elif kind == 2:
            cs, ss = math.cos(slope * _DEG2RAD), math.sin(slope * _DEG2RAD)
            proj_v = larg_s * math.cos(tilt * _DEG2RAD)
            rise_z = larg_s * math.sin(tilt * _DEG2RAD)
            v_lo, v_hi = (-(proj_v + top_sp), -(2.0 * proj_v + top_sp)) if is_back else (0.0, -proj_v)
            dz_lo, dz_hi = (rise_z, 0.0) if is_back else (0.0, rise_z)
            local = [(-0.5 * long_s, v_lo, dz_lo), (0.5 * long_s, v_lo, dz_lo), (0.5 * long_s, v_hi, dz_hi), (-0.5 * long_s, v_hi, dz_hi)]
            quad = []
            for du0, dv0, dz0 in local:
                wx, wy = _rotate_local_to_world_py(ox, oy, du0 * cs - dz0 * ss, dv0, az)
                quad.append((wx, wy, oz + du0 * ss + dz0 * cs))
            out.append(quad)
        elif kind == 3:
            tr, ar = tilt * _DEG2RAD, az * _DEG2RAD
            ux, uy = math.cos(ar), -math.sin(ar)
            vx, vy, vz = math.sin(ar) * math.cos(tr), math.cos(ar) * math.cos(tr), math.sin(tr)
            hw, hl = 0.5 * long_s, 0.5 * larg_s
            out.append([
                (ox - hw * ux - hl * vx, oy - hw * uy - hl * vy, oz - hl * vz),
                (ox + hw * ux - hl * vx, oy + hw * uy - hl * vy, oz - hl * vz),
                (ox + hw * ux + hl * vx, oy + hw * uy + hl * vy, oz + hl * vz),
                (ox - hw * ux + hl * vx, oy - hw * uy + hl * vy, oz + hl * vz),
            ])
        else:
            cs, ss = math.cos(slope * _DEG2RAD), math.sin(slope * _DEG2RAD)
            proj_v = larg_s * math.cos(tilt * _DEG2RAD)
            rise_z = larg_s * math.sin(tilt * _DEG2RAD)
            u0, u1 = (-long_s, 0.0) if type_orig == 1 else (-0.5 * long_s, 0.5 * long_s)
            v0, v1 = (0.5 * proj_v, -0.5 * proj_v) if type_orig == 7 else (0.0, -proj_v)
            dz0, dz1 = (-0.5 * rise_z, 0.5 * rise_z) if type_orig == 7 else (0.0, rise_z)
            local = [(u0, v0, dz0), (u1, v0, dz0), (u1, v1, dz1), (u0, v1, dz1)]
            quad = []
            for du0, dv0, dz in local:
                wx, wy = _rotate_local_to_world_py(ox, oy, du0 * cs - dz * ss, dv0, az)
                quad.append((wx, wy, oz + du0 * ss + dz * cs))
            out.append(quad)
    return out


def batch_table_corners_3d(
    specs: list[tuple[int, float, float, float, float, float, float, float, float, int, float, bool]],
) -> list[list[tuple[float, float, float]]]:
    """Compute 3D world corner quads for Fixed (0), Tracker (1), Dome (2), or DXF center-origin (3) tables."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "batch_table_corners_3d_rs"):
        return [list(q) for q in rs.batch_table_corners_3d_rs(specs)]
    return _batch_table_corners_3d_py(specs)


def convex_hull_2d_fast(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Compute 2D convex hull via Andrew's monotone chain (Rust-accelerated when enabled)."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "convex_hull_2d_rs"):
        return [tuple(p) for p in rs.convex_hull_2d_rs(pts)]
    for i, (x, y) in enumerate(pts):
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Non-finite point at index {i}")
    unique = sorted({(round(x, 6), round(y, 6)) for x, y in pts})
    if len(unique) <= 2:
        return unique
    cross = lambda o, a, b: (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower: list[tuple[float, float]] = []
    for p in unique:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(unique):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _strict_hull_2d_indices_py(pts2: list[tuple[float, float]]) -> list[int]:
    n = len(pts2)
    if n <= 3:
        return list(range(n))
    us = [p[0] for p in pts2]
    vs = [p[1] for p in pts2]
    max_span = max(max(us) - min(us), max(vs) - min(vs), 1.0)
    col_tol = 1e-6 * max_span * max_span

    def _cross(i: int, j: int, k: int) -> float:
        a, b, c = pts2[i], pts2[j], pts2[k]
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    order = sorted(range(n), key=lambda idx: (0.0 if pts2[idx][0] == 0.0 else pts2[idx][0], 0.0 if pts2[idx][1] == 0.0 else pts2[idx][1]))
    lower: list[int] = []
    for idx in order:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], idx) <= col_tol:
            lower.pop()
        lower.append(idx)
    upper: list[int] = []
    for idx in reversed(order):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], idx) <= col_tol:
            upper.pop()
        upper.append(idx)
    return lower[:-1] + upper[:-1]


def extract_pvc_instances_top_quads(
    geoms: list[tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]],
    instances: list[tuple[int, list[float]]],
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    """Batch-transform shared Collada `.PVC` geometry templates + instances without duplicating mesh buffers."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "extract_pvc_top_quads_rs"):
        return [(list(q), tuple(n)) for q, n in rs.extract_pvc_top_quads_rs(geoms, instances)]

    for gi, (pts, tris) in enumerate(geoms):
        np = len(pts)
        for x, y, z in pts:
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                raise ValueError(f"Non-finite vertex at geometry {gi}")
        for a, b, c in tris:
            if a < 0 or b < 0 or c < 0 or a >= np or b >= np or c >= np:
                raise ValueError(f"Out-of-bounds triangle index at geometry {gi}")

    out: list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]] = []
    for ii, (gi, m) in enumerate(instances):
        if gi < 0 or gi >= len(geoms):
            raise ValueError(f"Out-of-bounds geometry index {gi} at instance {ii}")
        if len(m) != 16 or not all(math.isfinite(float(v)) for v in m):
            raise ValueError(f"Non-finite or invalid transform matrix at instance {ii}")
        pts, tris = geoms[gi]
        wpts = [
            (
                m[0] * x + m[1] * y + m[2] * z + m[3],
                m[4] * x + m[5] * y + m[6] * z + m[7],
                m[8] * x + m[9] * y + m[10] * z + m[11],
            )
            for x, y, z in pts
        ]
        best_n: tuple[float, float, float] | None = None
        best_area = 0.0
        for a, b, c in tris:
            pa, pb, pc = wpts[a], wpts[b], wpts[c]
            ux, uy, uz = pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]
            vx, vy, vz = pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2]
            cx, cy, cz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            area = math.sqrt(cx * cx + cy * cy + cz * cz)
            if area > best_area and abs(cz) >= 0.05 * area:
                best_area = area
                best_n = (cx / area, cy / area, cz / area)
        if best_n is None:
            raise ValueError(f"PV frame geometry {ii} has no valid inclined or horizontal surface")
        if best_n[2] < 0.0:
            best_n = (-best_n[0], -best_n[1], -best_n[2])
        ref = (1.0, 0.0, 0.0) if abs(best_n[0]) < 0.9 else (0.0, 1.0, 0.0)
        ux = best_n[1] * ref[2] - best_n[2] * ref[1]
        uy = best_n[2] * ref[0] - best_n[0] * ref[2]
        uz = best_n[0] * ref[1] - best_n[1] * ref[0]
        ulen = math.sqrt(ux * ux + uy * uy + uz * uz)
        u_ax = (ux / ulen, uy / ulen, uz / ulen)
        v_ax = (
            best_n[1] * u_ax[2] - best_n[2] * u_ax[1],
            best_n[2] * u_ax[0] - best_n[0] * u_ax[2],
            best_n[0] * u_ax[1] - best_n[1] * u_ax[0],
        )
        dots = [p[0] * best_n[0] + p[1] * best_n[1] + p[2] * best_n[2] for p in wpts]
        max_d = max(dots)
        band = [
            (p, d, p[0] * u_ax[0] + p[1] * u_ax[1] + p[2] * u_ax[2], p[0] * v_ax[0] + p[1] * v_ax[1] + p[2] * v_ax[2])
            for p, d in zip(wpts, dots)
            if d >= max_d - 0.01
        ]
        band.sort(key=lambda item: (-item[1], item[2], item[3]))
        top_pts: list[tuple[float, float, float]] = []
        top_uv: list[tuple[float, float]] = []
        for p, _d, pu, pv in band:
            if not any(math.hypot(pu - qu, pv - qv) <= 1e-3 for qu, qv in top_uv):
                top_pts.append(p)
                top_uv.append((pu, pv))
        if len(top_pts) < 4:
            dedup: list[tuple[float, float, float]] = []
            for p in wpts:
                if not any(math.dist(p, q) <= 1e-4 for q in dedup):
                    dedup.append(p)
                    if len(dedup) == 4:
                        break
            top_pts = dedup
        if len(top_pts) < 4:
            raise ValueError(f"PV frame geometry {ii} requires at least 4 distinct vertices")
        cx = sum(p[0] for p in top_pts) / len(top_pts)
        cy = sum(p[1] for p in top_pts) / len(top_pts)
        cz = sum(p[2] for p in top_pts) / len(top_pts)
        pts2 = [
            (
                (p[0] - cx) * u_ax[0] + (p[1] - cy) * u_ax[1] + (p[2] - cz) * u_ax[2],
                (p[0] - cx) * v_ax[0] + (p[1] - cy) * v_ax[1] + (p[2] - cz) * v_ax[2],
            )
            for p in top_pts
        ]
        hull_idx = _strict_hull_2d_indices_py(pts2)
        while len(hull_idx) > 4:
            hm = len(hull_idx)
            min_k = 0
            min_area = math.inf
            for k in range(hm):
                pa = pts2[hull_idx[(k - 1) % hm]]
                pb = pts2[hull_idx[k]]
                pc = pts2[hull_idx[(k + 1) % hm]]
                area2 = abs((pb[0] - pa[0]) * (pc[1] - pa[1]) - (pb[1] - pa[1]) * (pc[0] - pa[0]))
                if area2 < min_area:
                    min_area = area2
                    min_k = k
            hull_idx.pop(min_k)
        if len(hull_idx) == 4:
            quad = [top_pts[i] for i in hull_idx]
        else:
            ordered = [p for _, p in sorted(zip([math.atan2(v, u) for u, v in pts2], top_pts), key=lambda kv: kv[0])]
            if len(ordered) > 4:
                ordered = [ordered[0], ordered[len(ordered) // 4], ordered[len(ordered) // 2], ordered[(3 * len(ordered)) // 4]]
            quad = ordered
        out.append((quad, best_n))
    return out


def extract_pvc_top_quads_batch(
    meshes: list[tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], list[float]]],
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    """Convenience batch wrapper that deduplicates identical geometry buffers by object identity."""
    geom_map: dict[tuple[int, int], int] = {}
    geoms: list[tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]] = []
    instances: list[tuple[int, list[float]]] = []
    for pts, tris, mat in meshes:
        key = (id(pts), id(tris))
        gi = geom_map.get(key)
        if gi is None:
            gi = len(geoms)
            geom_map[key] = gi
            geoms.append((pts, tris))
        instances.append((gi, mat))
    return extract_pvc_instances_top_quads(geoms, instances)
