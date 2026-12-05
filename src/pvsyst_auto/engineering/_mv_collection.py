"""Multi-transformer MV subfield zoning, exclusion-avoiding A* routing & 10kV/35kV collection sizing (v0.29.0).

Uses Rust `plan_mv_collection_network_rs` with exact 1:1 pure-Python fallback under `PVSYST_DISABLE_RUST=1`.
"""
from __future__ import annotations

import heapq
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

# Standard 10kV/35kV 3-core XLPE armored cable sections (mm2, Al ampacity A, Cu ampacity A)
_MV_CABLE_TABLE: tuple[tuple[int, float, float], ...] = (
    (70, 175.0, 225.0),
    (95, 210.0, 270.0),
    (120, 240.0, 310.0),
    (150, 270.0, 350.0),
    (185, 305.0, 395.0),
    (240, 355.0, 460.0),
    (300, 405.0, 520.0),
    (400, 465.0, 600.0),
)


def _point_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _point_blocked_py(x: float, y: float, exclusions: list[list[tuple[float, float]]], bboxes: list[tuple[float, float, float, float]], clearance: float) -> bool:
    for poly, (x0, x1, y0, y1) in zip(exclusions, bboxes):
        if x < x0 - clearance or x > x1 + clearance or y < y0 - clearance or y > y1 + clearance:
            continue
        n = len(poly)
        if n < 3:
            continue
        inside = False
        for i in range(n):
            px1, py1 = poly[i]
            px2, py2 = poly[(i + 1) % n]
            if clearance > 0.0 and _point_seg_dist(x, y, px1, py1, px2, py2) <= clearance:
                return True
            if ((py1 > y) != (py2 > y)) and (x < px1 + (y - py1) * (px2 - px1) / (py2 - py1)):
                inside = not inside
        if inside:
            return True
    return False


def _orient2d(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_dist(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]) -> float:
    o1, o2 = _orient2d(a, b, c), _orient2d(a, b, d)
    o3, o4 = _orient2d(c, d, a), _orient2d(c, d, b)
    if ((o1 > 1e-9 and o2 < -1e-9) or (o1 < -1e-9 and o2 > 1e-9)) and ((o3 > 1e-9 and o4 < -1e-9) or (o3 < -1e-9 and o4 > 1e-9)):
        return 0.0
    return min(
        _point_seg_dist(a[0], a[1], c[0], c[1], d[0], d[1]),
        _point_seg_dist(b[0], b[1], c[0], c[1], d[0], d[1]),
        _point_seg_dist(c[0], c[1], a[0], a[1], b[0], b[1]),
        _point_seg_dist(d[0], d[1], a[0], a[1], b[0], b[1]),
    )


def _segment_blocked_py(
    a: tuple[float, float],
    b: tuple[float, float],
    exclusions: list[list[tuple[float, float]]],
    bboxes: list[tuple[float, float, float, float]],
    clearance: float,
) -> bool:
    sx0, sx1 = min(a[0], b[0]), max(a[0], b[0])
    sy0, sy1 = min(a[1], b[1]), max(a[1], b[1])
    mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
    for poly, (x0, x1, y0, y1) in zip(exclusions, bboxes):
        if sx1 < x0 - clearance or sx0 > x1 + clearance or sy1 < y0 - clearance or sy0 > y1 + clearance:
            continue
        if (
            _point_blocked_py(a[0], a[1], [poly], [(x0, x1, y0, y1)], clearance)
            or _point_blocked_py(b[0], b[1], [poly], [(x0, x1, y0, y1)], clearance)
            or _point_blocked_py(mid[0], mid[1], [poly], [(x0, x1, y0, y1)], clearance)
        ):
            return True
        n = len(poly)
        for i in range(n):
            if _segments_dist(a, b, poly[i], poly[(i + 1) % n]) <= clearance:
                return True
    return False


def _pad_blocked_py(
    cx: float,
    cy: float,
    exclusions: list[list[tuple[float, float]]],
    bboxes: list[tuple[float, float, float, float]],
    clearance: float,
) -> bool:
    if _point_blocked_py(cx, cy, exclusions, bboxes, clearance):
        return True
    corners = ((cx - 2.0, cy - 1.5), (cx + 2.0, cy - 1.5), (cx + 2.0, cy + 1.5), (cx - 2.0, cy + 1.5))
    for i in range(4):
        if _segment_blocked_py(corners[i], corners[(i + 1) % 4], exclusions, bboxes, clearance):
            return True
    return False


def _route_astar_py(
    start: tuple[float, float, float],
    goal: tuple[float, float, float],
    blocked: list[bool],
    nx: int,
    ny: int,
    x0: float,
    y0: float,
    step: float,
    exclusions: list[list[tuple[float, float]]],
    excl_bboxes: list[tuple[float, float, float, float]],
    clearance: float,
) -> tuple[list[tuple[float, float, float]], float, bool]:
    sx = max(0, min(nx - 1, int(round((start[0] - x0) / step))))
    sy = max(0, min(ny - 1, int(round((start[1] - y0) / step))))
    tx = max(0, min(nx - 1, int(round((goal[0] - x0) / step))))
    ty = max(0, min(ny - 1, int(round((goal[1] - y0) / step))))
    s_idx, t_idx = sy * nx + sx, ty * nx + tx
    if s_idx == t_idx:
        if exclusions and _segment_blocked_py((start[0], start[1]), (goal[0], goal[1]), exclusions, excl_bboxes, clearance):
            return [], 0.0, False
        d = math.sqrt((goal[0] - start[0]) ** 2 + (goal[1] - start[1]) ** 2 + (goal[2] - start[2]) ** 2)
        return [start, goal], d, True

    sqrt2 = math.sqrt(2.0)

    def _h(cx: int, cy: int) -> float:
        dx, dy = abs(cx - tx), abs(cy - ty)
        return (max(dx, dy) + (sqrt2 - 1.0) * min(dx, dy)) * step

    n_cells = nx * ny
    g_score = [math.inf] * n_cells
    came = [-1] * n_cells
    closed = [False] * n_cells
    g_score[s_idx] = 0.0
    heap: list[tuple[float, int, float]] = [(_h(sx, sy), s_idx, 0.0)]
    dirs = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0), (1, 1, sqrt2), (1, -1, sqrt2), (-1, 1, sqrt2), (-1, -1, sqrt2))
    found = False
    while heap:
        _, cur_idx, cur_g = heapq.heappop(heap)
        if closed[cur_idx]:
            continue
        closed[cur_idx] = True
        if cur_idx == t_idx:
            found = True
            break
        cx, cy = cur_idx % nx, cur_idx // nx
        cw = (x0 + cx * step, y0 + cy * step)
        for dx, dy, mult in dirs:
            ux, uy = cx + dx, cy + dy
            if not (0 <= ux < nx and 0 <= uy < ny):
                continue
            n_idx = uy * nx + ux
            if closed[n_idx] or (n_idx != t_idx and blocked[n_idx]):
                continue
            if dx != 0 and dy != 0:
                a1, a2 = cy * nx + ux, uy * nx + cx
                if (a1 != t_idx and blocked[a1]) or (a2 != t_idx and blocked[a2]):
                    continue
            if exclusions:
                uw = (x0 + ux * step, y0 + uy * step)
                if _segment_blocked_py(cw, uw, exclusions, excl_bboxes, clearance):
                    continue
            ng = cur_g + mult * step
            if ng + 1e-9 < g_score[n_idx]:
                g_score[n_idx] = ng
                came[n_idx] = cur_idx
                heapq.heappush(heap, (ng + _h(ux, uy), n_idx, ng))

    if not found:
        return [], 0.0, False

    rev: list[tuple[int, int]] = []
    cur = t_idx
    while cur >= 0:
        rev.append((cur % nx, cur // nx))
        if cur == s_idx:
            break
        cur = came[cur]
    rev.reverse()

    simp: list[tuple[int, int]] = []
    for pt in rev:
        if len(simp) >= 2:
            a, b = simp[-2], simp[-1]
            if (b[0] - a[0]) * (pt[1] - b[1]) == (b[1] - a[1]) * (pt[0] - b[0]):
                simp[-1] = pt
                continue
        simp.append(pt)

    pts: list[tuple[float, float, float]] = [start]
    ns = len(simp)
    for k, (gx, gy) in enumerate(simp):
        if k == 0 or k + 1 == ns:
            continue
        frac = k / max(1, ns - 1)
        pts.append((x0 + gx * step, y0 + gy * step, start[2] + frac * (goal[2] - start[2])))
    pts.append(goal)

    if exclusions:
        for si in range(len(pts) - 1):
            if _segment_blocked_py((pts[si][0], pts[si][1]), (pts[si + 1][0], pts[si + 1][1]), exclusions, excl_bboxes, clearance):
                return [], 0.0, False

    tot = sum(
        math.sqrt((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2 + (b[2] - a[2]) ** 2)
        for a, b in zip(pts[:-1], pts[1:])
    )
    return pts, tot, True


def _plan_mv_py(
    inverters_xyz: list[tuple[float, float, float]],
    inv_ac_kw: float,
    target_tx_ac_kw: float,
    n_subfields: int | None,
    substation_xyz: tuple[float, float, float],
    exclusions: list[list[tuple[float, float]]],
    topology_mode: str,
    max_tx_per_feeder: int,
    clearance: float,
) -> tuple[list[int], list[tuple[int, float, float, float, float, int]], list[tuple[int, int, int, list[tuple[float, float, float]], float, float]]]:
    n_inv = len(inverters_xyz)
    total_ac = n_inv * inv_ac_kw
    m = min(n_inv, n_subfields) if (n_subfields and n_subfields >= 1) else min(n_inv, max(1, int(math.ceil(total_ac / target_tx_ac_kw))))

    first = 0
    for i in range(1, n_inv):
        if inverters_xyz[i][0] < inverters_xyz[first][0] - 1e-9 or (
            abs(inverters_xyz[i][0] - inverters_xyz[first][0]) <= 1e-9 and inverters_xyz[i][1] < inverters_xyz[first][1] - 1e-9
        ):
            first = i
    centers = [(inverters_xyz[first][0], inverters_xyz[first][1])]
    min_d2 = [math.inf] * n_inv
    for _ in range(1, m):
        lc = centers[-1]
        far_i, far_d = 0, -1.0
        for i in range(n_inv):
            d2 = (inverters_xyz[i][0] - lc[0]) ** 2 + (inverters_xyz[i][1] - lc[1]) ** 2
            if d2 < min_d2[i]:
                min_d2[i] = d2
            if min_d2[i] > far_d + 1e-9:
                far_d, far_i = min_d2[i], i
        centers.append((inverters_xyz[far_i][0], inverters_xyz[far_i][1]))

    assign = [0] * n_inv
    for _ in range(20):
        changed = False
        for i in range(n_inv):
            x, y, _ = inverters_xyz[i]
            bc, bd = 0, math.inf
            for c in range(m):
                d2 = (x - centers[c][0]) ** 2 + (y - centers[c][1]) ** 2
                if d2 < bd - 1e-12:
                    bd, bc = d2, c
            if assign[i] != bc:
                assign[i] = bc
                changed = True
        sx, sy, cnt = [0.0] * m, [0.0] * m, [0] * m
        for i in range(n_inv):
            c = assign[i]
            sx[c] += inverters_xyz[i][0]
            sy[c] += inverters_xyz[i][1]
            cnt[c] += 1
        for c in range(m):
            if cnt[c] > 0:
                centers[c] = (sx[c] / cnt[c], sy[c] / cnt[c])
        if not changed:
            break

    if m > 1:
        min_sz, max_sz = n_inv // m, (n_inv + m - 1) // m
        cnt = [0] * m
        for c in assign:
            cnt[c] += 1
        for _ in range(n_inv * 2):
            over_c = next((c for c in range(m) if cnt[c] > max_sz), None)
            if over_c is not None:
                best: tuple[int, int, float] | None = None
                for i in range(n_inv):
                    if assign[i] != over_c:
                        continue
                    x, y, _ = inverters_xyz[i]
                    d_cur = (x - centers[over_c][0]) ** 2 + (y - centers[over_c][1]) ** 2
                    for tc in range(m):
                        if tc == over_c or cnt[tc] >= max_sz:
                            continue
                        delta = (x - centers[tc][0]) ** 2 + (y - centers[tc][1]) ** 2 - d_cur
                        if best is None or delta < best[2] - 1e-12:
                            best = (i, tc, delta)
                if best is not None:
                    cnt[over_c] -= 1
                    cnt[best[1]] += 1
                    assign[best[0]] = best[1]
                    continue
            under_c = next((c for c in range(m) if cnt[c] < min_sz), None)
            if under_c is not None:
                best = None
                for i in range(n_inv):
                    sc = assign[i]
                    if sc == under_c or cnt[sc] <= min_sz:
                        continue
                    x, y, _ = inverters_xyz[i]
                    delta = ((x - centers[under_c][0]) ** 2 + (y - centers[under_c][1]) ** 2) - ((x - centers[sc][0]) ** 2 + (y - centers[sc][1]) ** 2)
                    if best is None or delta < best[2] - 1e-12:
                        best = (i, sc, delta)
                if best is not None:
                    cnt[best[1]] -= 1
                    cnt[under_c] += 1
                    assign[best[0]] = under_c
                    continue
            break

    raw_groups = []
    for c in range(m):
        members = [i for i in range(n_inv) if assign[i] == c]
        if members:
            nf = float(len(members))
            raw_groups.append((
                c,
                sum(inverters_xyz[i][0] for i in members) / nf,
                sum(inverters_xyz[i][1] for i in members) / nf,
                sum(inverters_xyz[i][2] for i in members) / nf,
                members,
            ))
    raw_groups.sort(key=lambda g: (g[1], g[2]))

    excl_bboxes = [
        (min(p[0] for p in ex), max(p[0] for p in ex), min(p[1] for p in ex), max(p[1] for p in ex))
        for ex in exclusions
    ]
    final_assign = [0] * n_inv
    transformers: list[tuple[int, float, float, float, float, int, bool]] = []
    for new_id, (_, cx0, cy0, cz, members) in enumerate(raw_groups):
        for i in members:
            final_assign[i] = new_id
        wx, wy = cx0, cy0
        for _ in range(15):
            nx_s = ny_s = den = 0.0
            for i in members:
                ix, iy, _ = inverters_xyz[i]
                w = 1.0 / max(1e-3, math.hypot(wx - ix, wy - iy))
                nx_s += ix * w
                ny_s += iy * w
                den += w
            if den > 1e-12:
                wx, wy = nx_s / den, ny_s / den
        pad_valid = True
        if exclusions and _pad_blocked_py(wx, wy, exclusions, excl_bboxes, clearance):
            pad_valid = False
            for ring in range(1, 61):
                rad = ring * 4.0
                for k in range(16):
                    ang = k * math.tau / 16.0
                    cx, cy = wx + rad * math.cos(ang), wy + rad * math.sin(ang)
                    if not _pad_blocked_py(cx, cy, exclusions, excl_bboxes, clearance):
                        wx, wy, pad_valid = cx, cy, True
                        break
                if pad_valid:
                    break
        transformers.append((new_id, wx, wy, cz, len(members) * inv_ac_kw, len(members), pad_valid))

    all_x = [substation_xyz[0], *[t[1] for t in transformers], *[b[0] for b in excl_bboxes], *[b[1] for b in excl_bboxes]]
    all_y = [substation_xyz[1], *[t[2] for t in transformers], *[b[2] for b in excl_bboxes], *[b[3] for b in excl_bboxes]]
    pad = max(20.0, clearance * 3.0)
    min_x, max_x = min(all_x) - pad, max(all_x) + pad
    min_y, max_y = min(all_y) - pad, max(all_y) + pad
    span = max(max_x - min_x, max_y - min_y, 20.0)
    step = max(2.0, span / 120.0)
    nx = max(4, min(160, int(math.ceil((max_x - min_x) / step)) + 1))
    ny = max(4, min(160, int(math.ceil((max_y - min_y) / step)) + 1))
    blocked = [False] * (nx * ny)
    if exclusions:
        for gy in range(ny):
            y = min_y + gy * step
            for gx in range(nx):
                if _point_blocked_py(min_x + gx * step, y, exclusions, excl_bboxes, clearance):
                    blocked[gy * nx + gx] = True

    hops: list[tuple[int, int, int, tuple[float, float, float], tuple[float, float, float], float]] = []
    if topology_mode != "daisy_chain" or len(transformers) <= 1:
        for f_idx, (tid, tx, ty, tz, ac_kw, _, _) in enumerate(transformers):
            hops.append((tid, -1, f_idx, (tx, ty, tz), substation_xyz, ac_kw))
    else:
        order = sorted(
            [(tid, math.atan2(ty - substation_xyz[1], tx - substation_xyz[0]), math.hypot(tx - substation_xyz[0], ty - substation_xyz[1]))
             for tid, tx, ty, _, _, _, _ in transformers],
            key=lambda item: (item[1], -item[2]),
        )
        for f_idx in range(0, len(order), max_tx_per_feeder):
            chunk = order[f_idx:f_idx + max_tx_per_feeder]
            rem = [c[0] for c in chunk]
            cur_k = max(range(len(rem)), key=lambda k: math.hypot(transformers[rem[k]][1] - substation_xyz[0], transformers[rem[k]][2] - substation_xyz[1]))
            chain = [rem.pop(cur_k)]
            while rem:
                px, py = transformers[chain[-1]][1], transformers[chain[-1]][2]
                bk = min(range(len(rem)), key=lambda k: math.hypot(transformers[rem[k]][1] - px, transformers[rem[k]][2] - py))
                chain.append(rem.pop(bk))
            cum_kw = 0.0
            for wi, u in enumerate(chain):
                _, ux, uy, uz, u_kw, _, _ = transformers[u]
                cum_kw += u_kw
                if wi + 1 < len(chain):
                    v = chain[wi + 1]
                    _, vx, vy, vz, _, _, _ = transformers[v]
                    hops.append((u, v, f_idx // max_tx_per_feeder, (ux, uy, uz), (vx, vy, vz), cum_kw))
                else:
                    hops.append((u, -1, f_idx // max_tx_per_feeder, (ux, uy, uz), substation_xyz, cum_kw))

    routes = []
    for fid, tid, feeder_id, sp, gp, cum_kw in hops:
        pts, l_m, routable = _route_astar_py(sp, gp, blocked, nx, ny, min_x, min_y, step, exclusions, excl_bboxes, clearance)
        routes.append((fid, tid, feeder_id, pts, l_m, cum_kw, routable))
    return final_assign, transformers, routes


def _mv_cable_candidates(metal: str) -> list[tuple[int, int, float]]:
    is_al = metal.lower().startswith("al")
    return [
        (mm2, par, (amp_al if is_al else amp_cu) * 0.85 * par)
        for par in (1, 2, 3)
        for mm2, amp_al, amp_cu in _MV_CABLE_TABLE
    ]


def _mv_hop_metrics(length_m: float, power_kw: float, mv_kv: float, metal: str, mm2: int, par: int) -> tuple[float, float, float]:
    is_al = metal.lower().startswith("al")
    rho = 0.0365 if is_al else 0.0225
    i_mv = (power_kw * 1000.0) / (math.sqrt(3.0) * mv_kv * 1000.0 * 0.98)
    r_ph = rho * length_m / (mm2 * par)
    vd_pct = (math.sqrt(3.0) * i_mv * r_ph) / (mv_kv * 1000.0) * 100.0
    loss_w = 3.0 * (i_mv ** 2) * r_ph
    return i_mv, loss_w, vd_pct


def plan_mv_collection_network(
    *,
    inverters: list[dict[str, Any]],
    inv_ac_kw: float,
    substation: tuple[float, float, float],
    exclusions: list[list[list[float]]] | None = None,
    mv_voltage_kv: float = 35.0,
    target_tx_ac_kw: float = 3125.0,
    n_subfields: int | None = None,
    topology_mode: str = "daisy_chain",
    max_tx_per_feeder: int = 4,
    mv_metal: str = "Aluminum",
    max_mv_vdrop_pct: float = 2.0,
    slack: float = 1.05,
) -> dict[str, Any]:
    """Plan capacity-balanced MV subfields, obstacle-free transformer pads, and A* 10kV/35kV collection feeders."""
    if not inverters:
        raise ValueError("inverters must be non-empty")
    for nm, val in (
        ("inv_ac_kw", inv_ac_kw), ("mv_voltage_kv", mv_voltage_kv),
        ("target_tx_ac_kw", target_tx_ac_kw), ("max_mv_vdrop_pct", max_mv_vdrop_pct),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
            raise ValueError(f"{nm} must be finite and > 0")
    if isinstance(slack, bool) or not isinstance(slack, (int, float)) or not math.isfinite(float(slack)) or float(slack) < 1.0:
        raise ValueError("slack must be finite and >= 1.0")
    if isinstance(max_tx_per_feeder, bool) or int(max_tx_per_feeder) < 1:
        raise ValueError("max_tx_per_feeder must be >= 1")
    if n_subfields is not None and (isinstance(n_subfields, bool) or int(n_subfields) < 1):
        raise ValueError("n_subfields must be >= 1")
    if topology_mode not in ("daisy_chain", "radial"):
        raise ValueError("topology_mode must be 'daisy_chain' or 'radial'")

    inv_xyz = [(float(i["x"]), float(i["y"]), float(i.get("z") or 0.0)) for i in inverters]
    sub_xyz = (float(substation[0]), float(substation[1]), float(substation[2]) if len(substation) > 2 else 0.0)
    excl_2d = [[(float(p[0]), float(p[1])) for p in ex] for ex in (exclusions or ()) if len(ex) >= 3]
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "plan_mv_collection_network_rs"):
        inv_sf, raw_tx, raw_routes = rs.plan_mv_collection_network_rs(
            inv_xyz, float(inv_ac_kw), float(target_tx_ac_kw), n_subfields,
            sub_xyz, excl_2d, str(topology_mode), int(max_tx_per_feeder), 2.0,
        )
        backend = "rust_mv_collection"
    else:
        inv_sf, raw_tx, raw_routes = _plan_mv_py(
            inv_xyz, float(inv_ac_kw), float(target_tx_ac_kw), n_subfields,
            sub_xyz, excl_2d, str(topology_mode), int(max_tx_per_feeder), 2.0,
        )
        backend = "python_mv_collection"

    mv_transformers: list[dict[str, Any]] = []
    pad_conflicts: list[str] = []
    for tid, tx, ty, tz, ac_kw, n_inv_sf, pad_ok in raw_tx:
        kva = int(math.ceil(ac_kw * 1.08 / 50.0) * 50)
        tx_id = f"MV-TX-{tid + 1:02d}"
        if not pad_ok:
            pad_conflicts.append(tx_id)
        mv_transformers.append({
            "id": tx_id,
            "subfield_id": int(tid),
            "subfield_label": f"SF-{tid + 1:02d}",
            "x": round(float(tx), 3),
            "y": round(float(ty), 3),
            "z": round(float(tz), 3),
            "ac_kw": round(float(ac_kw), 2),
            "rated_kva": kva,
            "inverter_count": int(n_inv_sf),
            "mv_voltage_kv": float(mv_voltage_kv),
            "pad_clear": bool(pad_ok),
        })

    # Size cables with cumulative feeder voltage-drop compliance (daisy-chain path sum!)
    cands = _mv_cable_candidates(mv_metal)
    feeder_hops: dict[int, list[dict[str, Any]]] = {}
    unroutable_hops: list[str] = []
    for from_id, to_id, feeder_id, pts, g_len, cum_kw, routable in raw_routes:
        f_int = int(feeder_id)
        from_lbl = f"MV-TX-{int(from_id) + 1:02d}"
        to_lbl = "MV-SUB-POI" if int(to_id) < 0 else f"MV-TX-{int(to_id) + 1:02d}"
        if not routable:
            unroutable_hops.append(f"{from_lbl}->{to_lbl}")
            feeder_hops.setdefault(f_int, []).append({
                "feeder_id": f"MV-F{f_int + 1:02d}", "from": from_lbl, "to": to_lbl,
                "points": [], "length_m": 0.0, "power_kw": round(float(cum_kw), 2),
                "section_mm2": 0, "parallel": 0, "metal": mv_metal,
                "vdrop_pct": 0.0, "loss_w": 0.0, "ampacity_compliant": False,
                "vdrop_compliant": False, "routable": False, "cand_idx": len(cands) - 1,
            })
            continue
        l_m = max(10.0, float(g_len) * slack)
        i_mv_req = (float(cum_kw) * 1000.0) / (math.sqrt(3.0) * mv_voltage_kv * 1000.0 * 0.98)
        ci = next((k for k, (_, _, amp) in enumerate(cands) if amp >= i_mv_req * 1.05), len(cands) - 1)
        mm2, par, amp = cands[ci]
        amp_ok = amp >= i_mv_req * 1.05
        _, loss_w, vd_pct = _mv_hop_metrics(l_m, float(cum_kw), mv_voltage_kv, mv_metal, mm2, par)
        feeder_hops.setdefault(f_int, []).append({
            "feeder_id": f"MV-F{f_int + 1:02d}", "from": from_lbl, "to": to_lbl,
            "points": [[round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)] for p in pts],
            "length_m": l_m, "power_kw": float(cum_kw),
            "section_mm2": mm2, "parallel": par, "metal": mv_metal,
            "vdrop_pct": vd_pct, "loss_w": loss_w, "ampacity_compliant": amp_ok,
            "routable": True, "cand_idx": ci,
        })

    # Iteratively upsize hops along each feeder until cumulative end-to-end feeder Vdrop <= max_mv_vdrop_pct
    feeder_vdrop_pct: dict[str, float] = {}
    mv_routes: list[dict[str, Any]] = []
    mv_cable_by_mm2: dict[int, float] = {}
    tot_loss_w = 0.0
    amp_all_ok = True
    vd_all_ok = True
    for f_int in sorted(feeder_hops):
        hlist = feeder_hops[f_int]
        f_lbl = f"MV-F{f_int + 1:02d}"
        while True:
            tot_vd = sum(h["vdrop_pct"] for h in hlist if h["routable"])
            if tot_vd <= max_mv_vdrop_pct + 1e-9:
                break
            upgradable = [h for h in hlist if h["routable"] and h["cand_idx"] + 1 < len(cands)]
            if not upgradable:
                break
            pick = max(upgradable, key=lambda h: h["vdrop_pct"])
            pick["cand_idx"] += 1
            mm2, par, _ = cands[pick["cand_idx"]]
            _, lw, vd = _mv_hop_metrics(pick["length_m"], pick["power_kw"], mv_voltage_kv, mv_metal, mm2, par)
            pick["section_mm2"], pick["parallel"], pick["loss_w"], pick["vdrop_pct"] = mm2, par, lw, vd
        f_vd = sum(h["vdrop_pct"] for h in hlist if h["routable"])
        f_ok = all(h["routable"] for h in hlist) and (f_vd <= max_mv_vdrop_pct + 1e-9)
        feeder_vdrop_pct[f_lbl] = round(f_vd, 3)
        vd_all_ok = vd_all_ok and f_ok
        for h in hlist:
            amp_all_ok = amp_all_ok and bool(h["ampacity_compliant"])
            if h["routable"]:
                tot_loss_w += h["loss_w"]
                mv_cable_by_mm2[h["section_mm2"]] = mv_cable_by_mm2.get(h["section_mm2"], 0.0) + h["length_m"] * h["parallel"]
            mv_routes.append({
                "feeder_id": h["feeder_id"], "from": h["from"], "to": h["to"],
                "points": h["points"], "length_m": round(h["length_m"], 2),
                "power_kw": round(h["power_kw"], 2), "section_mm2": h["section_mm2"],
                "parallel": h["parallel"], "metal": h["metal"],
                "vdrop_pct": round(h["vdrop_pct"], 3),
                "feeder_cumulative_vdrop_pct": round(f_vd, 3),
                "ampacity_compliant": bool(h["ampacity_compliant"]),
                "vdrop_compliant": bool(f_ok and h["ampacity_compliant"]),
                "routable": bool(h["routable"]),
            })

    all_routable = (not unroutable_hops) and (not pad_conflicts)
    max_vd = max(feeder_vdrop_pct.values(), default=0.0)
    total_ac_kw = len(inverters) * inv_ac_kw
    mv_loss_pct = (tot_loss_w / (total_ac_kw * 1000.0)) * 100.0 if total_ac_kw > 1e-6 else 0.0
    return {
        "backend": backend,
        "topology_mode": topology_mode,
        "mv_voltage_kv": float(mv_voltage_kv),
        "mv_metal": mv_metal,
        "subfield_count": len(mv_transformers),
        "feeder_count": len(feeder_hops),
        "all_routable": all_routable,
        "unroutable_hops": unroutable_hops,
        "pad_conflicts": pad_conflicts,
        "total_mv_cable_m": round(sum(mv_cable_by_mm2.values()), 1),
        "mv_cable_by_section_m": {f"{k}mm2": round(v, 1) for k, v in sorted(mv_cable_by_mm2.items())},
        "mv_loss_pct": round(mv_loss_pct, 3),
        "max_mv_vdrop_pct": round(max_vd, 3),
        "feeder_vdrop_pct": feeder_vdrop_pct,
        "mv_ampacity_compliant": amp_all_ok,
        "mv_vdrop_compliant": bool(all_routable and amp_all_ok and vd_all_ok),
        "inverter_subfield_ids": [int(x) for x in inv_sf],
        "mv_transformers": mv_transformers,
        "mv_routes": mv_routes,
    }
