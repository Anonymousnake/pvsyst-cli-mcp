"""DEM Slope-Constrained Site Access Roads, Turning Pads & Perimeter Fence Civil Engine (v0.32.0).

Uses Rust ``plan_site_roads_and_fence_rs`` with exact 1:1 pure-Python fallback under
``PVSYST_DISABLE_RUST=1``. Enforces sub-sampled segment clearance against site boundary & exclusions,
intermediate DEM ridge grade verification, and bit-identical A* tie-breaking `(f, g, idx)`.
"""
from __future__ import annotations

import heapq
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core


def _point_in_poly(x: float, y: float, poly: list[list[float]]) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i][0], poly[i][1]
        xj, yj = poly[j][0], poly[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-18) + xi):
            inside = not inside
        j = i
    return inside


def _dist_pt_seg_sq(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    qx, qy = ax + t * dx, ay + t * dy
    return (px - qx) ** 2 + (py - qy) ** 2


def _near_or_in_poly(x: float, y: float, poly: list[list[float]], clearance: float) -> bool:
    if _point_in_poly(x, y, poly):
        return True
    if clearance <= 0.0 or len(poly) < 3:
        return False
    c2 = clearance * clearance
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        if _dist_pt_seg_sq(x, y, a[0], a[1], b[0], b[1]) <= c2:
            return True
    return False


def _buffer_polyline_quads(pts: list[list[float]], half_w: float) -> list[list[list[float]]]:
    polys: list[list[list[float]]] = []
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        dx, dy = b[0] - a[0], b[1] - a[1]
        ln = math.hypot(dx, dy)
        if ln <= 1e-4:
            continue
        nx, ny = -dy / ln * half_w, dx / ln * half_w
        ex, ey = dx / ln * (half_w * 0.45), dy / ln * (half_w * 0.45)
        polys.append([
            [a[0] - ex + nx, a[1] - ey + ny],
            [b[0] + ex + nx, b[1] + ey + ny],
            [b[0] + ex - nx, b[1] + ey - ny],
            [a[0] - ex - nx, a[1] - ey - ny],
        ])
    return polys


def _plan_roads_py(
    site_polygon: list[list[float]],
    exclusion_zones: list[list[list[float]]],
    terrain_verts: list[list[float]],
    terrain_tris: list[list[int]],
    substation_pt: list[float],
    pad_points: list[list[float]],
    main_road_width_m: float,
    branch_road_width_m: float,
    max_road_slope_deg: float,
    grid_step_m: float,
    fence_setback_m: float,
    turning_pad_half_m: float,
):
    tin_tris = []
    gx0 = gx1 = gy0 = gy1 = None
    for a, b, c in terrain_tris:
        if a >= len(terrain_verts) or b >= len(terrain_verts) or c >= len(terrain_verts):
            continue
        p0, p1, p2 = terrain_verts[a], terrain_verts[b], terrain_verts[c]
        denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1])
        if abs(denom) <= 1e-12:
            continue
        x0t, x1t = min(p0[0], p1[0], p2[0]), max(p0[0], p1[0], p2[0])
        y0t, y1t = min(p0[1], p1[1], p2[1]), max(p0[1], p1[1], p2[1])
        gx0 = x0t if gx0 is None else min(gx0, x0t)
        gx1 = x1t if gx1 is None else max(gx1, x1t)
        gy0 = y0t if gy0 is None else min(gy0, y0t)
        gy1 = y1t if gy1 is None else max(gy1, y1t)
        tin_tris.append((p0, p1, p2, denom, x0t, x1t, y0t, y1t))

    has_tin = bool(tin_tris)
    side = max(4, min(64, int(math.ceil(math.sqrt(len(tin_tris)))))) if has_tin else 0
    tin_cells: list[list[int]] = [[] for _ in range(side * side)]
    inv_cx = inv_cy = 0.0
    if has_tin and gx0 is not None and gx1 is not None and gy0 is not None and gy1 is not None:
        inv_cx = side / max(1e-3, gx1 - gx0)
        inv_cy = side / max(1e-3, gy1 - gy0)
        for ti, (_, _, _, _, x0t, x1t, y0t, y1t) in enumerate(tin_tris):
            ix0 = max(0, min(side - 1, int(math.floor((x0t - gx0) * inv_cx))))
            ix1 = max(0, min(side - 1, int(math.floor((x1t - gx0) * inv_cx))))
            iy0 = max(0, min(side - 1, int(math.floor((y0t - gy0) * inv_cy))))
            iy1 = max(0, min(side - 1, int(math.floor((y1t - gy0) * inv_cy))))
            for iy in range(iy0, iy1 + 1):
                for ix in range(ix0, ix1 + 1):
                    tin_cells[iy * side + ix].append(ti)

    def _sample_z_opt(x: float, y: float) -> float | None:
        if not has_tin:
            return 0.0
        assert gx0 is not None and gy0 is not None
        fx, fy = (x - gx0) * inv_cx, (y - gy0) * inv_cy
        if fx < -1e-4 or fy < -1e-4 or fx > side + 1e-4 or fy > side + 1e-4:
            return None
        ix = max(0, min(side - 1, int(math.floor(fx))))
        iy = max(0, min(side - 1, int(math.floor(fy))))
        for ti in tin_cells[iy * side + ix]:
            p0, p1, p2, denom, x0t, x1t, y0t, y1t = tin_tris[ti]
            if x < x0t - 1e-4 or x > x1t + 1e-4 or y < y0t - 1e-4 or y > y1t + 1e-4:
                continue
            w1 = ((p1[1] - p2[1]) * (x - p2[0]) + (p2[0] - p1[0]) * (y - p2[1])) / denom
            w2 = ((p2[1] - p0[1]) * (x - p2[0]) + (p0[0] - p2[0]) * (y - p2[1])) / denom
            w3 = 1.0 - w1 - w2
            if w1 >= -1e-4 and w2 >= -1e-4 and w3 >= -1e-4:
                return w1 * p0[2] + w2 * p1[2] + w3 * p2[2]
        return None

    def _eval_seg(ax: float, ay: float, bx: float, by: float, half_w: float) -> tuple[bool, bool, float, float]:
        hd = math.hypot(bx - ax, by - ay)
        if hd <= 1e-6:
            z_opt = _sample_z_opt(ax, ay)
            ok = _near_or_in_poly(ax, ay, site_polygon, 0.25) and not any(_near_or_in_poly(ax, ay, ez, half_w) for ez in exclusion_zones)
            return ok, (z_opt is not None), 0.0, 0.0
        n_sub = max(1, int(math.ceil(hd / 1.5)))
        sub_h = hd / n_sub
        prev_z = _sample_z_opt(ax, ay)
        all_s = prev_z is not None
        clr_ok = True
        max_tan = 0.0
        d3 = 0.0
        for s in range(n_sub + 1):
            t = s / n_sub
            x, y = ax + (bx - ax) * t, ay + (by - ay) * t
            if not _near_or_in_poly(x, y, site_polygon, 0.25) or any(_near_or_in_poly(x, y, ez, half_w) for ez in exclusion_zones):
                clr_ok = False
            cur_z = _sample_z_opt(x, y)
            if cur_z is None:
                all_s = False
            if s > 0:
                dz = abs((cur_z or 0.0) - (prev_z or 0.0))
                st = dz / sub_h
                if st > max_tan:
                    max_tan = st
                d3 += math.hypot(sub_h, dz)
            prev_z = cur_z
        return clr_ok, all_s, max_tan, d3

    all_xy = [substation_pt] + list(site_polygon) + list(pad_points)
    x0 = min(p[0] for p in all_xy)
    x1 = max(p[0] for p in all_xy)
    y0 = min(p[1] for p in all_xy)
    y1 = max(p[1] for p in all_xy)
    span_x = max(grid_step_m * 2.0, x1 - x0)
    span_y = max(grid_step_m * 2.0, y1 - y0)
    step = max(grid_step_m, max(span_x, span_y) / 150.0)
    nx = max(4, min(165, int(math.ceil(span_x / step)) + 3))
    ny = max(4, min(165, int(math.ceil(span_y / step)) + 3))
    ox, oy = x0 - step, y0 - step
    n_cells = nx * ny
    cell_info = [
        (_sample_z_opt(ox + (i % nx) * step, oy + (i // nx) * step), _near_or_in_poly(ox + (i % nx) * step, oy + (i // nx) * step, site_polygon, 0.25))
        for i in range(n_cells)
    ]

    def _to_cell(p: list[float]) -> int:
        ix = max(0, min(nx - 1, round((p[0] - ox) / step)))
        iy = max(0, min(ny - 1, round((p[1] - oy) / step)))
        return iy * nx + ix

    max_slope_tan = math.tan(math.radians(max_road_slope_deg))
    dirs = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0), (1, 1, math.sqrt(2.0)), (1, -1, math.sqrt(2.0)), (-1, 1, math.sqrt(2.0)), (-1, -1, math.sqrt(2.0)))

    def _astar(net: list[int], goal: int, half_w: float, hard_slope: bool) -> list[int] | None:
        gx, gy = float(goal % nx), float(goal // nx)
        g_score = [math.inf] * n_cells
        parent = [-1] * n_cells
        heap: list[tuple[float, float, int]] = []
        for s in net:
            g_score[s] = 0.0
            heapq.heappush(heap, (math.hypot(gx - (s % nx), gy - (s // nx)) * step, 0.0, s))
        while heap:
            _, cg, cur = heapq.heappop(heap)
            if cur == goal:
                path = [goal]
                p = parent[goal]
                while p != -1:
                    path.append(p)
                    p = parent[p]
                path.reverse()
                return path
            if cg > g_score[cur] + 1e-9:
                continue
            cx, cy = cur % nx, cur // nx
            ax, ay = ox + cx * step, oy + cy * step
            for dx, dy, dm in dirs:
                nx_i, ny_i = cx + dx, cy + dy
                if nx_i < 0 or ny_i < 0 or nx_i >= nx or ny_i >= ny:
                    continue
                nb = ny_i * nx + nx_i
                if not cell_info[nb][1]:
                    continue
                bx, by = ox + nx_i * step, oy + ny_i * step
                s_clr, s_srv, s_tan, _ = _eval_seg(ax, ay, bx, by, half_w)
                if not s_clr:
                    continue
                if hard_slope and (not s_srv or s_tan > max_slope_tan + 1e-6):
                    continue
                s_pen = 25.0 if not s_srv else ((1.0 + 18.0 * (s_tan - max_slope_tan)) if s_tan > max_slope_tan else (1.0 + 1.5 * s_tan))
                ng = cg + dm * step * s_pen
                if ng < g_score[nb] - 1e-9:
                    g_score[nb] = ng
                    parent[nb] = cur
                    heapq.heappush(heap, (ng + math.hypot(gx - nx_i, gy - ny_i) * step, ng, nb))
        return None

    ordered = sorted(enumerate(pad_points), key=lambda it: (math.hypot(it[1][0] - substation_pt[0], it[1][1] - substation_pt[1]), it[0]))
    sub_cell = _to_cell(substation_pt)
    net_cells = [sub_cell]
    net_pts = [list(substation_pt)]
    road_segs = []
    corridors: list[list[list[float]]] = []
    turning_pads: list[list[list[float]]] = []
    tot_m = main_m = br_m = max_gr = ew_m3 = 0.0
    all_ok = True

    for p_ord, (_, pad) in enumerate(ordered):
        is_main = p_ord == 0
        rw = main_road_width_m if is_main else branch_road_width_m
        half_w = 0.5 * rw
        g_cell = _to_cell(pad)
        pad_clear = _near_or_in_poly(pad[0], pad[1], site_polygon, 0.25) and not any(_near_or_in_poly(pad[0], pad[1], ez, half_w) for ez in exclusion_zones)
        if not pad_clear:
            path, used_hard = None, False
        else:
            path = _astar(net_cells, g_cell, half_w, True)
            used_hard = path is not None
            if path is None:
                path = _astar(net_cells, g_cell, half_w, False)

        pts3: list[list[float]] = []
        routed = path is not None
        if path is not None:
            if len(path) == 1:
                nearest = min(net_pts, key=lambda q: math.hypot(q[0] - pad[0], q[1] - pad[1]))
                pts3 = [
                    [nearest[0], nearest[1], _sample_z_opt(nearest[0], nearest[1]) or 0.0],
                    [pad[0], pad[1], _sample_z_opt(pad[0], pad[1]) or 0.0],
                ]
            else:
                for c in path:
                    if c not in net_cells:
                        net_cells.append(c)
                    x, y = ox + (c % nx) * step, oy + (c // nx) * step
                    pts3.append([x, y, _sample_z_opt(x, y) or 0.0])
                if path[0] == sub_cell:
                    pts3[0] = [substation_pt[0], substation_pt[1], _sample_z_opt(substation_pt[0], substation_pt[1]) or 0.0]
                pts3[-1] = [pad[0], pad[1], _sample_z_opt(pad[0], pad[1]) or 0.0]
            net_pts.append(list(pad))

        seg_len = seg_max = 0.0
        seg_clr = routed and pad_clear
        seg_srv = routed
        for i in range(len(pts3) - 1):
            a, b = pts3[i], pts3[i + 1]
            c_ok, s_ok, m_tan, d3 = _eval_seg(a[0], a[1], b[0], b[1], half_w)
            seg_clr = seg_clr and c_ok
            seg_srv = seg_srv and s_ok
            seg_len += d3
            seg_max = max(seg_max, m_tan * 100.0)
            hd = math.hypot(b[0] - a[0], b[1] - a[1])
            if hd > 1e-4:
                mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
                nx_u, ny_u = -(b[1] - a[1]) / hd, (b[0] - a[0]) / hd
                zl = _sample_z_opt(mx + nx_u * half_w, my + ny_u * half_w) or 0.0
                zr = _sample_z_opt(mx - nx_u * half_w, my - ny_u * half_w) or 0.0
                ew_m3 += (0.25 * rw * abs(zl - zr) + 0.15 * rw) * hd
        turn_ok = True
        if turning_pad_half_m > 0.0 and routed:
            h = turning_pad_half_m
            corners = [[pad[0] - h, pad[1] - h], [pad[0] + h, pad[1] - h], [pad[0] + h, pad[1] + h], [pad[0] - h, pad[1] + h]]
            turn_ok = all(not any(_near_or_in_poly(c[0], c[1], ez, 0.0) for ez in exclusion_zones) for c in corners)
        seg_ok = routed and used_hard and seg_clr and seg_srv and turn_ok and seg_max <= (max_slope_tan * 100.0 + 0.25)
        all_ok = all_ok and seg_ok
        max_gr = max(max_gr, seg_max)
        tot_m += seg_len
        if is_main:
            main_m += seg_len
        else:
            br_m += seg_len
        if routed:
            corridors.extend(_buffer_polyline_quads(pts3, half_w))
            if turning_pad_half_m > 0.0:
                h = turning_pad_half_m
                turning_pads.append([[pad[0] - h, pad[1] - h], [pad[0] + h, pad[1] - h], [pad[0] + h, pad[1] + h], [pad[0] - h, pad[1] + h]])
        road_segs.append((is_main, pts3, seg_len, seg_max, seg_ok))

    cx = sum(p[0] for p in site_polygon) / len(site_polygon)
    cy = sum(p[1] for p in site_polygon) / len(site_polygon)
    fence = []
    for p in site_polygon:
        dx, dy = cx - p[0], cy - p[1]
        d = math.hypot(dx, dy)
        fence.append([p[0] + dx / d * fence_setback_m, p[1] + dy / d * fence_setback_m] if (d > fence_setback_m * 2.0 and fence_setback_m > 0.0) else [p[0], p[1]])
    fence_len = 0.0
    for i in range(len(fence)):
        a, b = fence[i], fence[(i + 1) % len(fence)]
        za = _sample_z_opt(a[0], a[1]) or 0.0
        zb = _sample_z_opt(b[0], b[1]) or 0.0
        fence_len += math.hypot(math.hypot(b[0] - a[0], b[1] - a[1]), zb - za)
    return road_segs, corridors, turning_pads, fence, (tot_m, main_m, br_m, max_gr, ew_m3, fence_len, all_ok)


def plan_site_roads_and_fence(
    *,
    site_polygon: list[list[float]],
    exclusion_zones: list[list[list[float]]] | None = None,
    terrain: Any = None,
    substation_pt: list[float] | tuple[float, float] | None = None,
    pad_points: list[list[float]] | None = None,
    main_road_width_m: float = 5.0,
    branch_road_width_m: float = 4.0,
    max_road_slope_deg: float = 7.0,
    grid_step_m: float = 6.0,
    fence_setback_m: float = 0.5,
    turning_pad_half_m: float = 6.0,
) -> dict[str, Any]:
    """Plan slope-constrained site access roads, turning pads, corridor exclusions, and perimeter fence."""
    sp = [[float(p[0]), float(p[1])] for p in site_polygon]
    if len(sp) < 3:
        raise ValueError("site_polygon must have at least 3 vertices")
    ezs = [[[float(p[0]), float(p[1])] for p in z] for z in (exclusion_zones or ()) if len(z) >= 3]
    sub = [min(p[0] for p in sp), min(p[1] for p in sp)] if substation_pt is None else [float(substation_pt[0]), float(substation_pt[1])]
    pads = [[float(p[0]), float(p[1])] for p in (pad_points or ())]
    if not pads:
        pads = [[sum(p[0] for p in sp) / len(sp), sum(p[1] for p in sp) / len(sp)]]

    t_verts: list[list[float]] = []
    t_tris: list[list[int]] = []
    if terrain is not None:
        if isinstance(terrain, dict) and terrain.get("vertices") and terrain.get("triangles"):
            t_verts = [[float(v[0]), float(v[1]), float(v[2])] for v in terrain["vertices"]]
            t_tris = [[int(t[0]), int(t[1]), int(t[2])] for t in terrain["triangles"]]
        elif hasattr(terrain, "vertices") and hasattr(terrain, "triangles"):
            t_verts = [[float(v[0]), float(v[1]), float(v[2])] for v in terrain.vertices]
            t_tris = [[int(t[0]), int(t[1]), int(t[2])] for t in terrain.triangles]

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "plan_site_roads_and_fence_rs"):
        segs, corridors, pads_poly, fence, stats = rs.plan_site_roads_and_fence_rs(
            sp, ezs, t_verts, t_tris, sub, pads,
            float(main_road_width_m), float(branch_road_width_m), float(max_road_slope_deg),
            float(grid_step_m), float(fence_setback_m), float(turning_pad_half_m),
        )
        backend = "rust_civil_roads"
    else:
        segs, corridors, pads_poly, fence, stats = _plan_roads_py(
            sp, ezs, t_verts, t_tris, sub, pads,
            float(main_road_width_m), float(branch_road_width_m), float(max_road_slope_deg),
            float(grid_step_m), float(fence_setback_m), float(turning_pad_half_m),
        )
        backend = "python_civil_roads"

    tot_m, main_m, br_m, max_gr, ew_m3, fence_m, all_ok = stats
    fence_posts = max(len(fence), int(math.ceil(fence_m / 3.0)))
    gates = 2 if fence_m >= 800.0 else 1
    corridor_exclusions = [
        [[round(p[0], 3), round(p[1], 3)] for p in poly]
        for poly in (list(corridors) + list(pads_poly))
    ]
    return {
        "enabled": True,
        "backend": backend,
        "road_count": len(segs),
        "total_road_length_m": round(float(tot_m), 2),
        "main_road_length_m": round(float(main_m), 2),
        "branch_road_length_m": round(float(br_m), 2),
        "max_road_grade_pct": round(float(max_gr), 2),
        "all_slope_compliant": bool(all_ok),
        "estimated_road_earthwork_m3": round(float(ew_m3), 2),
        "fence_length_m": round(float(fence_m), 2),
        "fence_post_count": fence_posts,
        "gate_count": gates,
        "roads": [
            {
                "kind": "main" if is_m else "branch",
                "width_m": main_road_width_m if is_m else branch_road_width_m,
                "length_m": round(float(sl), 2),
                "max_grade_pct": round(float(mg), 2),
                "slope_compliant": bool(ok),
                "points": [[round(p[0], 3), round(p[1], 3), round(p[2], 3)] for p in pts],
            }
            for is_m, pts, sl, mg, ok in segs
        ],
        "corridor_polygons": [[[round(p[0], 3), round(p[1], 3)] for p in poly] for poly in corridors],
        "turning_pad_polygons": [[[round(p[0], 3), round(p[1], 3)] for p in poly] for poly in pads_poly],
        "corridor_exclusion_zones": corridor_exclusions,
        "fence_polygon": [[round(p[0], 3), round(p[1], 3)] for p in fence],
    }


def merge_civil_road_exclusions(
    exclusion_zones: list[list[list[float]]] | None,
    civil_plan: dict[str, Any] | None,
) -> list[list[list[float]]]:
    """Merge civil road corridors and turning pads into layout exclusion_zones for realistic PV re-packing."""
    out = [list(z) for z in (exclusion_zones or ())]
    if isinstance(civil_plan, dict):
        out.extend(civil_plan.get("corridor_exclusion_zones") or ())
    return out
