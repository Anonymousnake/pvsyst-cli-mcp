"""Pure-stdlib DXF polyline simplification, 3D prism extrusion, matrix transforms, curve tessellation, and loop stitching."""
from __future__ import annotations

from collections.abc import Callable
import math
from typing import Any


def _douglas_peucker_2d(pts: list[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return pts
    ax, ay = pts[0]
    bx, by = pts[-1]
    dx, dy = bx - ax, by - ay
    seg_len = math.hypot(dx, dy)
    max_d, idx = -1.0, 0
    for i in range(1, len(pts) - 1):
        px, py = pts[i]
        d = abs((px - ax) * dy - (py - ay) * dx) / seg_len if seg_len > 1e-12 else math.hypot(px - ax, py - ay)
        if d > max_d:
            max_d, idx = d, i
    if max_d > eps:
        return _douglas_peucker_2d(pts[:idx + 1], eps)[:-1] + _douglas_peucker_2d(pts[idx:], eps)
    return [pts[0], pts[-1]]


def _simplify_closed_polygon(pts: list[tuple[float, float]], max_verts: int = 64) -> tuple[list[tuple[float, float]], bool]:
    clean: list[tuple[float, float]] = []
    for x, y in pts:
        if not clean or math.hypot(x - clean[-1][0], y - clean[-1][1]) > 1e-6:
            clean.append((x, y))
    if len(clean) > 3 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1e-6:
        clean.pop()
    if len(clean) <= max_verts:
        return clean, False
    span = max(max(p[0] for p in clean) - min(p[0] for p in clean), max(p[1] for p in clean) - min(p[1] for p in clean), 1.0)
    lo, hi, closed, best = 0.0, span * 0.2, clean + [clean[0]], clean
    for _ in range(28):
        mid = 0.5 * (lo + hi)
        simp = _douglas_peucker_2d(closed, mid)[:-1]
        if len(simp) <= max_verts:
            best, hi = simp, mid
        else:
            lo = mid
    if len(best) > max_verts:
        step = len(best) / max_verts
        best = [best[int(i * step)] for i in range(max_verts)]
    return best, True


def _mat_identity() -> tuple[tuple[float, float, float, float], ...]:
    return ((1.0, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0))


def _mat_mul(
    a: tuple[tuple[float, float, float, float], ...],
    b: tuple[tuple[float, float, float, float], ...],
) -> tuple[tuple[float, float, float, float], ...]:
    return tuple(
        tuple(sum(a[i][k] * b[k][j] for k in range(3)) + (a[i][3] if j == 3 else 0.0) for j in range(4))
        for i in range(3)
    )


def _ocs_matrix(nx: float, ny: float, nz: float) -> tuple[tuple[float, float, float, float], ...]:
    n_len = math.sqrt(nx * nx + ny * ny + nz * nz)
    if n_len <= 1e-9:
        return _mat_identity()
    nx, ny, nz = nx / n_len, ny / n_len, nz / n_len
    ax, ay, az = (nz, 0.0, -nx) if (abs(nx) < 1.0 / 64.0 and abs(ny) < 1.0 / 64.0) else (-ny, nx, 0.0)
    a_len = math.sqrt(ax * ax + ay * ay + az * az)
    ax, ay, az = ax / a_len, ay / a_len, az / a_len
    bx, by, bz = ny * az - nz * ay, nz * ax - nx * az, nx * ay - ny * ax
    return ((ax, bx, nx, 0.0), (ay, by, ny, 0.0), (az, bz, nz, 0.0))


def _insert_matrix(
    base: tuple[float, float, float], pos: tuple[float, float, float], scale: tuple[float, float, float], rot_deg: float,
) -> tuple[tuple[float, float, float, float], ...]:
    rad = math.radians(rot_deg)
    c, s = math.cos(rad), math.sin(rad)
    sx, sy, sz = scale
    bx, by, bz = base
    px, py, pz = pos
    r00, r01, r10, r11 = c * sx, -s * sy, s * sx, c * sy
    return ((r00, r01, 0.0, px - (r00 * bx + r01 * by)), (r10, r11, 0.0, py - (r10 * bx + r11 * by)), (0.0, 0.0, sz, pz - sz * bz))


def _apply_mat(m: tuple[tuple[float, float, float, float], ...], pt: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        m[0][0] * pt[0] + m[0][1] * pt[1] + m[0][2] * pt[2] + m[0][3],
        m[1][0] * pt[0] + m[1][1] * pt[1] + m[1][2] * pt[2] + m[1][3],
        m[2][0] * pt[0] + m[2][1] * pt[1] + m[2][2] * pt[2] + m[2][3],
    )


def _extrude_3d_prism(pts3: list[tuple[float, float, float]], ext: tuple[float, float, float]) -> tuple[list[list[float]], list[list[int]]] | None:
    """Extrude a closed 3D planar loop along an arbitrary 3D world extrusion vector."""
    clean: list[tuple[float, float, float]] = []
    for p in ((round(q[0], 5), round(q[1], 5), round(q[2], 5)) for q in pts3):
        if not clean or math.dist(p, clean[-1]) > 1e-5:
            clean.append(p)
    if len(clean) > 3 and math.dist(clean[0], clean[-1]) <= 1e-5:
        clean.pop()
    if len(clean) < 3:
        return None
    nx, ny, nz = (
        sum((clean[i][a] - clean[(i + 1) % len(clean)][a]) * (clean[i][b] + clean[(i + 1) % len(clean)][b]) for i in range(len(clean)))
        for a, b in ((1, 2), (2, 0), (0, 1))
    )
    if (n_len := math.hypot(nx, ny, nz)) <= 1e-8:
        return None
    nn = (nx / n_len, ny / n_len, nz / n_len)
    if abs(proj := nn[0] * ext[0] + nn[1] * ext[1] + nn[2] * ext[2]) <= 1e-8:
        return None
    if len(clean) > 48:
        m_pl = _ocs_matrix(*nn)
        inv_pl = tuple(tuple(m_pl[c][r] for c in range(3)) + (0.0,) for r in range(3))
        uv3 = [_apply_mat(inv_pl, p) for p in clean]
        simp2, _ = _simplify_closed_polygon([(u, v) for u, v, _ in uv3], 48)
        w0 = sum(p[2] for p in uv3) / len(uv3)
        clean = [(round(q[0], 5), round(q[1], 5), round(q[2], 5)) for q in (_apply_mat(m_pl, (u, v, w0)) for u, v in simp2)]
        if len(clean) < 3:
            return None
    if proj < 0.0:
        clean.reverse()
    n = len(clean)
    base = [[p[0], p[1], p[2]] for p in clean]
    top = [[round(p[0] + ext[0], 5), round(p[1] + ext[1], 5), round(p[2] + ext[2], 5)] for p in clean]
    if base == top:
        return None
    verts, faces, seen = base + top, [], set()
    cands = [f for i in range(1, n - 1) for f in ([0, i + 1, i], [n, n + i, n + i + 1])] + [f for i in range(n) for j in ((i + 1) % n,) for f in ([i, j, n + j], [i, n + j, n + i])]
    for tri in cands:
        pa, pb, pc = (verts[vi] for vi in tri)
        u, v = (pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]), (pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2])
        cx, cy, cz = u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]
        if cx * cx + cy * cy + cz * cz > 1e-12:
            key = tuple(sorted((tuple(pa), tuple(pb), tuple(pc))))
            if key not in seen:
                seen.add(key)
                faces.append(tri)
    return (verts, faces) if faces else None


def _discretize_bulge_chain(
    verts: list[tuple[float, float, float, float]], closed: bool, charge_fn: Callable[[int], None] | None = None, *, precharged: bool = False,
) -> list[tuple[float, float, float]]:
    """Tessellate (x, y, z, bulge) vertices into 3D polyline vertices."""
    n = len(verts)
    if charge_fn is not None and not precharged:
        charge_fn(n)
    if n == 0:
        return []
    if not closed and n == 1:
        return [(verts[0][0], verts[0][1], verts[0][2])]
    out: list[tuple[float, float, float]] = []
    for i in range(n if closed else n - 1):
        x1, y1, z1, bulge = verts[i]
        x2, y2, z2, _ = verts[(i + 1) % n]
        out.append((x1, y1, z1))
        if abs(bulge) > 1e-9:
            dx, dy = x2 - x1, y2 - y1
            if math.hypot(dx, dy) > 1e-12:
                k = 0.25 * (1.0 - bulge * bulge) / bulge
                cx, cy = 0.5 * (x1 + x2) - k * dy, 0.5 * (y1 + y2) + k * dx
                r, a1, theta = math.hypot(x1 - cx, y1 - cy), math.atan2(y1 - cy, x1 - cx), 4.0 * math.atan(bulge)
                n_arc = max(2, min(64, int(math.ceil(abs(theta) / math.radians(10.0)))))
                if charge_fn is not None:
                    charge_fn(n_arc - 1)
                for j in range(1, n_arc):
                    frac = j / n_arc
                    ang = a1 + theta * frac
                    out.append((cx + r * math.cos(ang), cy + r * math.sin(ang), z1 + (z2 - z1) * frac))
    if not closed:
        out.append((verts[-1][0], verts[-1][1], verts[-1][2]))
    return out


def _discretize_circle(cx: float, cy: float, cz: float, r: float, n_seg: int = 32) -> list[tuple[float, float, float]]:
    if r <= 1e-9:
        return []
    return [(cx + r * math.cos(2.0 * math.pi * i / n_seg), cy + r * math.sin(2.0 * math.pi * i / n_seg), cz) for i in range(n_seg)]


def _discretize_arc(cx: float, cy: float, cz: float, r: float, start_deg: float, end_deg: float) -> tuple[list[tuple[float, float, float]], bool]:
    if r <= 1e-9:
        return [], False
    sweep = (end_deg - start_deg) % 360.0
    full = sweep <= 1e-9
    sweep = 360.0 if full else sweep
    n_seg = max(4, min(64, int(math.ceil(sweep / 10.0))))
    pts = [
        (cx + r * math.cos(math.radians(start_deg + sweep * j / n_seg)), cy + r * math.sin(math.radians(start_deg + sweep * j / n_seg)), cz)
        for j in range(n_seg if full else n_seg + 1)
    ]
    return pts, full


def _discretize_ellipse(ent: dict[str, Any]) -> tuple[list[tuple[float, float, float]], bool]:
    cx, cy, cz = ent["cx"], ent["cy"], ent["cz"]
    mx, my, mz = ent["mx"], ent["my"], ent["mz"]
    ratio, start_rad, end_rad = ent["ratio"], ent["start"], ent["end"]
    nx, ny, nz = ent["nx"], ent["ny"], ent["nz"]
    a = math.sqrt(mx * mx + my * my + mz * mz)
    if a <= 1e-9 or ratio <= 1e-9:
        return [], False
    n_len = math.sqrt(nx * nx + ny * ny + nz * nz)
    if n_len <= 1e-9:
        nx, ny, nz = 0.0, 0.0, 1.0
    else:
        nx, ny, nz = nx / n_len, ny / n_len, nz / n_len
    ux, uy, uz = mx / a, my / a, mz / a
    vx, vy, vz = ny * uz - nz * uy, nz * ux - nx * uz, nx * uy - ny * ux
    v_len = math.sqrt(vx * vx + vy * vy + vz * vz)
    if v_len <= 1e-9:
        return [], False
    b = a * ratio
    bx, by, bz = b * vx / v_len, b * vy / v_len, b * vz / v_len
    tau = 2.0 * math.pi
    raw_diff = end_rad - start_rad
    if abs(raw_diff) >= tau - 1e-4:
        full, sweep = True, tau
    else:
        sweep = raw_diff % tau
        if sweep <= 1e-6:
            return [], False
        full = sweep >= tau - 1e-4
        if full:
            sweep = tau
    n_seg = max(8, min(64, int(math.ceil(sweep / math.radians(10.0)))))
    pts = [(cx + math.cos(t) * mx + math.sin(t) * bx, cy + math.cos(t) * my + math.sin(t) * by, cz + math.cos(t) * mz + math.sin(t) * bz)
           for t in (start_rad + sweep * j / n_seg for j in range(n_seg if full else n_seg + 1))]
    return pts, full


def _de_boor(u: float, knots: list[float], ctrl: list[tuple[float, float, float]], weights: list[float], p: int) -> tuple[float, float, float]:
    n = len(ctrl)
    u_min, u_max = knots[p], knots[n]
    if u <= u_min:
        u = u_min
    elif u >= u_max:
        if knots[n] == knots[n + p]:
            return ctrl[-1]
        u = u_max
    for idx in range(p, n):
        if knots[idx] <= u < knots[idx + 1]:
            k = idx
            break
    else:
        k = n - 1
        while k > p and knots[k] >= knots[k + 1]:
            k -= 1
    d = [[ctrl[j][0] * weights[j], ctrl[j][1] * weights[j], ctrl[j][2] * weights[j], weights[j]] for j in range(k - p, k + 1)]
    for r in range(1, p + 1):
        for j in range(p, r - 1, -1):
            i = k - p + j
            denom = knots[i + p - r + 1] - knots[i]
            alpha = (u - knots[i]) / denom if denom > 1e-12 else 0.0
            one_minus = 1.0 - alpha
            for ax in range(4):
                d[j][ax] = one_minus * d[j - 1][ax] + alpha * d[j][ax]
    w = d[p][3] if abs(d[p][3]) > 1e-12 else 1.0
    return (d[p][0] / w, d[p][1] / w, d[p][2] / w)


def _catmull_rom_fit(fit: list[tuple[float, float, float]], closed: bool) -> tuple[list[tuple[float, float, float]], bool]:
    pts = list(fit)
    if len(pts) >= 3 and math.dist(pts[0], pts[-1]) <= 1e-5:
        closed = True
        pts.pop()
    if len(pts) < 2 or len(pts) == 2:
        return pts, closed if len(pts) < 2 else False
    n = len(pts)
    n_segs = n if closed else n - 1
    steps = max(2, min(8, 64 // max(1, n_segs)))
    out: list[tuple[float, float, float]] = []

    def _lerp(a: tuple[float, float, float], b: tuple[float, float, float], ta: float, tb: float, t: float) -> tuple[float, float, float]:
        w = (t - ta) / (tb - ta)
        return (a[0] + (b[0] - a[0]) * w, a[1] + (b[1] - a[1]) * w, a[2] + (b[2] - a[2]) * w)

    for i in range(n_segs):
        if closed:
            p0, p1, p2, p3 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        else:
            p1, p2 = pts[i], pts[i + 1]
            p0 = pts[i - 1] if i > 0 else (2.0 * p1[0] - p2[0], 2.0 * p1[1] - p2[1], 2.0 * p1[2] - p2[2])
            p3 = pts[i + 2] if i + 2 < n else (2.0 * p2[0] - p1[0], 2.0 * p2[1] - p1[1], 2.0 * p2[2] - p1[2])
        t0 = 0.0
        t1 = t0 + max(math.dist(p0, p1) ** 0.5, 1e-6)
        t2 = t1 + max(math.dist(p1, p2) ** 0.5, 1e-6)
        t3 = t2 + max(math.dist(p2, p3) ** 0.5, 1e-6)
        for s in range(steps):
            t = t1 + (t2 - t1) * (s / steps)
            a1, a2, a3 = _lerp(p0, p1, t0, t1, t), _lerp(p1, p2, t1, t2, t), _lerp(p2, p3, t2, t3, t)
            out.append(_lerp(_lerp(a1, a2, t0, t2, t), _lerp(a2, a3, t1, t3, t), t1, t2, t))
    if not closed:
        out.append(pts[-1])
    return out, closed


def _discretize_spline(ent: dict[str, Any]) -> tuple[list[tuple[float, float, float]], bool]:
    ctrl, fit, knots, weights = ent["ctrl_pts"], ent["fit_pts"], ent["knots"], ent["weights"]
    closed = bool(ent["flag"] & 1)
    degree = max(1, min(int(ent.get("degree", 3)), 5))
    if len(ctrl) >= 2:
        p = min(degree, len(ctrl) - 1)
        valid_knots = (
            len(knots) == len(ctrl) + p + 1
            and all(knots[i] <= knots[i + 1] + 1e-12 for i in range(len(knots) - 1))
            and knots[len(ctrl)] > knots[p] + 1e-12
        )
        if valid_knots:
            w_ctrl, w_knots = list(ctrl), list(knots)
            w_weights = list(weights) if len(weights) == len(ctrl) else [1.0] * len(ctrl)
        elif closed and len(ctrl) >= 3 and math.dist(ctrl[0], ctrl[-1]) > 1e-7:
            w_ctrl = list(ctrl) + list(ctrl[:p])
            w_weights = (list(weights) + list(weights[:p])) if len(weights) == len(ctrl) else [1.0] * len(w_ctrl)
            w_knots = [float(i) for i in range(len(w_ctrl) + p + 1)]
        else:
            w_ctrl = list(ctrl)
            w_weights = list(weights) if len(weights) == len(ctrl) else [1.0] * len(ctrl)
            spans = max(1, len(w_ctrl) - p)
            w_knots = [0.0] * (p + 1) + [float(i) for i in range(1, spans)] + [float(spans)] * (p + 1)
        u0, u1 = w_knots[p], w_knots[len(w_ctrl)]
        m = max(16, min(64, len(w_ctrl) * 8))
        pts = [_de_boor(u0 + (u1 - u0) * (i / m), w_knots, w_ctrl, w_weights, p) for i in range(m if closed else m + 1)]
        is_closed = closed or (len(pts) >= 4 and math.dist(pts[0], pts[-1]) <= 1e-4)
        if is_closed and len(pts) >= 4 and math.dist(pts[0], pts[-1]) <= 1e-5:
            pts.pop()
        return pts, is_closed
    if len(fit) >= 2:
        if len(fit) == 2 or degree <= 1:
            return list(fit), closed or math.dist(fit[0], fit[-1]) <= 1e-4
        return _catmull_rom_fit(fit, closed)
    return [], False


def _stitch_open_loops(
    chains: list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]], tol: float = 1e-3, *, match_3d: bool = False,
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    """Stitch connected open polylines endpoint-to-endpoint into closed loops, preserving 3D Z and extrusion metadata."""
    from pvsyst_auto._accel import get_rust_core

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "stitch_open_loops_rs"):
        return rs.stitch_open_loops_rs(chains, float(tol), bool(match_3d))
    pool = [(list(pts), ext) for pts, ext in chains if len(pts) >= 2]
    if not pool:
        return []
    dist = math.dist if match_3d else (lambda a, b: math.hypot(a[0] - b[0], a[1] - b[1]))
    used, cell = [False] * len(pool), max(tol * 4.0, 1e-3)
    buckets: dict[tuple[int, int], list[tuple[int, bool]]] = {}
    for idx, (ch, _) in enumerate(pool):
        for pt, at_start in ((ch[0], True), (ch[-1], False)):
            buckets.setdefault((round(pt[0] / cell), round(pt[1] / cell)), []).append((idx, at_start))

    def _find_match(pt: tuple[float, float, float]) -> tuple[int, bool] | None:
        gx, gy = round(pt[0] / cell), round(pt[1] / cell)
        best: tuple[float, int, bool] | None = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx, at_start in buckets.get((gx + dx, gy + dy), ()):
                    if not used[idx]:
                        cand = pool[idx][0][0] if at_start else pool[idx][0][-1]
                        if (d := dist(pt, cand)) <= tol and (best is None or d < best[0]):
                            best = (d, idx, at_start)
        return (best[1], best[2]) if best is not None else None

    closed_loops: list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]] = []
    for start_idx in range(len(pool)):
        if used[start_idx]:
            continue
        used[start_idx] = True
        cur, exts = list(pool[start_idx][0]), [pool[start_idx][1]]
        while not (len(cur) >= 3 and dist(cur[0], cur[-1]) <= tol):
            if (hit := _find_match(cur[-1])) is not None:
                used[hit[0]] = True
                pts_h, ext_h = pool[hit[0]]
                cur.extend((pts_h if hit[1] else list(reversed(pts_h)))[1:])
                exts.append(ext_h)
            elif (hit_f := _find_match(cur[0])) is not None:
                used[hit_f[0]] = True
                pts_h, ext_h = pool[hit_f[0]]
                cur = (list(reversed(pts_h)) if hit_f[1] else pts_h)[:-1] + cur
                exts.append(ext_h)
            else:
                break
        if len(cur) >= 4 and dist(cur[0], cur[-1]) <= tol:
            cur.pop()
            if len(cur) >= 3:
                nz_exts = [e for e in exts if any(abs(c) > 0.0 for c in e)]
                closed_loops.append((cur, nz_exts[0] if nz_exts else (0.0, 0.0, 0.0)))
    return closed_loops
