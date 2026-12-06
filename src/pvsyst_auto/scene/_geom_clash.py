"""Rust-accelerated 2D Polygon Offset, Exact Boolean Clipping (Intersection / Difference / Union),
and Spatial-Grid Full-Site General-Arrangement (GA) Clash & Setback Audit (v0.35.0).

Uses `rayon`-parallel Rust ``offset_polygon_2d_rs``, ``clip_polygon_2d_rs``, and
``audit_site_layout_clashes_rs`` with exact 1:1 pure-Python fallback under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_EPS = 1e-9
_CLASH_LABELS: tuple[str, ...] = (
    "table_table_gap",
    "site_boundary_setback",
    "exclusion_zone",
    "road_corridor",
    "equipment_pad",
    "cable_trench",
)


def _signed_area(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    return 0.5 * sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))


def _clean_ccw(raw: list[Any]) -> list[tuple[float, float]]:
    clean: list[tuple[float, float]] = []
    for p in raw:
        x, y = float(p[0]), float(p[1])
        if not clean or math.hypot(x - clean[-1][0], y - clean[-1][1]) > 1e-7:
            clean.append((x, y))
    while len(clean) > 1 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1e-7:
        clean.pop()
    if len(clean) >= 3:
        filt: list[tuple[float, float]] = []
        m = len(clean)
        for i in range(m):
            a, b, c = clean[(i - 1) % m], clean[i], clean[(i + 1) % m]
            abx, aby = b[0] - a[0], b[1] - a[1]
            bcx, bcy = c[0] - b[0], c[1] - b[1]
            sc = max(1.0, math.hypot(abx, aby) * math.hypot(bcx, bcy))
            if abs(abx * bcy - aby * bcx) <= 1e-9 * sc and (abx * bcx + aby * bcy) > 0.0:
                continue
            filt.append(b)
        if len(filt) >= 3:
            clean = filt
    if _signed_area(clean) < 0.0:
        clean.reverse()
    return clean


def _pt_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-18:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _segs_intersect(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]) -> bool:
    if (
        max(a[0], b[0]) < min(c[0], d[0]) - _EPS
        or max(c[0], d[0]) < min(a[0], b[0]) - _EPS
        or max(a[1], b[1]) < min(c[1], d[1]) - _EPS
        or max(c[1], d[1]) < min(a[1], b[1]) - _EPS
    ):
        return False
    abx, aby = b[0] - a[0], b[1] - a[1]
    c1 = abx * (c[1] - a[1]) - aby * (c[0] - a[0])
    c2 = abx * (d[1] - a[1]) - aby * (d[0] - a[0])
    cdx, cdy = d[0] - c[0], d[1] - c[1]
    c3 = cdx * (a[1] - c[1]) - cdy * (a[0] - c[0])
    c4 = cdx * (b[1] - c[1]) - cdy * (b[0] - c[0])
    if ((c1 > 0.0 and c2 < 0.0) or (c1 < 0.0 and c2 > 0.0)) and ((c3 > 0.0 and c4 < 0.0) or (c3 < 0.0 and c4 > 0.0)):
        return True
    return (
        _pt_seg_dist(a[0], a[1], c[0], c[1], d[0], d[1]) <= _EPS
        or _pt_seg_dist(b[0], b[1], c[0], c[1], d[0], d[1]) <= _EPS
        or _pt_seg_dist(c[0], c[1], a[0], a[1], b[0], b[1]) <= _EPS
        or _pt_seg_dist(d[0], d[1], a[0], a[1], b[0], b[1]) <= _EPS
    )


def _seg_seg_dist(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]) -> float:
    if _segs_intersect(a, b, c, d):
        return 0.0
    return min(
        _pt_seg_dist(a[0], a[1], c[0], c[1], d[0], d[1]),
        _pt_seg_dist(b[0], b[1], c[0], c[1], d[0], d[1]),
        _pt_seg_dist(c[0], c[1], a[0], a[1], b[0], b[1]),
        _pt_seg_dist(d[0], d[1], a[0], a[1], b[0], b[1]),
    )


def _point_in_poly(p: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    px, py = p
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        if _pt_seg_dist(px, py, a[0], a[1], b[0], b[1]) <= 1e-7:
            return True
        if (a[1] > py) != (b[1] > py) and px < a[0] + (py - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
            inside = not inside
    return inside


def _poly_poly_dist(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    na, nb = len(a), len(b)
    for i in range(na):
        a0, a1 = a[i], a[(i + 1) % na]
        for j in range(nb):
            if _segs_intersect(a0, a1, b[j], b[(j + 1) % nb]):
                return 0.0
    if _point_in_poly(a[0], b) or _point_in_poly(b[0], a):
        return 0.0
    best = math.inf
    for i in range(na):
        a0, a1 = a[i], a[(i + 1) % na]
        for j in range(nb):
            d = _seg_seg_dist(a0, a1, b[j], b[(j + 1) % nb])
            if d < best:
                best = d
    return best


def _poly_seg_dist(poly: list[tuple[float, float]], s0: tuple[float, float], s1: tuple[float, float]) -> float:
    if _point_in_poly(s0, poly) or _point_in_poly(s1, poly):
        return 0.0
    best = math.inf
    n = len(poly)
    for i in range(n):
        d = _seg_seg_dist(poly[i], poly[(i + 1) % n], s0, s1)
        if d <= 0.0:
            return 0.0
        if d < best:
            best = d
    return best


def _ear_clip_py(pts: list[tuple[float, float]]) -> list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]]:
    n = len(pts)
    if n < 3:
        return []
    if n == 3:
        return [(pts[0], pts[1], pts[2])]
    rem = list(range(n))
    tris = []
    guard = n * n * 2
    idx = 0
    while len(rem) > 3 and guard > 0:
        guard -= 1
        m = len(rem)
        ip, ic, inx = rem[(idx - 1) % m], rem[idx % m], rem[(idx + 1) % m]
        a, b, c = pts[ip], pts[ic], pts[inx]
        if (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) > 1e-9:
            has_in = False
            for k in rem:
                if k in (ip, ic, inx):
                    continue
                p = pts[k]
                if (
                    (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) >= -1e-9
                    and (c[0] - b[0]) * (p[1] - b[1]) - (c[1] - b[1]) * (p[0] - b[0]) >= -1e-9
                    and (a[0] - c[0]) * (p[1] - c[1]) - (a[1] - c[1]) * (p[0] - c[0]) >= -1e-9
                ):
                    has_in = True
                    break
            if not has_in:
                tris.append((a, b, c))
                rem.pop(idx % m)
                idx %= len(rem)
                continue
        idx = (idx + 1) % m
    if len(rem) == 3:
        tris.append((pts[rem[0]], pts[rem[1]], pts[rem[2]]))
    return tris


def _split_convex_py(poly: list[tuple[float, float]], a: tuple[float, float], b: tuple[float, float]):
    if len(poly) < 3:
        return [], []
    abx, aby = b[0] - a[0], b[1] - a[1]
    left: list[tuple[float, float]] = []
    right: list[tuple[float, float]] = []
    prev = poly[-1]
    prev_d = abx * (prev[1] - a[1]) - aby * (prev[0] - a[0])
    for cur in poly:
        cur_d = abx * (cur[1] - a[1]) - aby * (cur[0] - a[0])
        pl, cl = prev_d >= -1e-10, cur_d >= -1e-10
        if pl != cl:
            den = prev_d - cur_d
            t = max(0.0, min(1.0, prev_d / den)) if abs(den) > 1e-18 else 0.5
            inter = (prev[0] + t * (cur[0] - prev[0]), prev[1] + t * (cur[1] - prev[1]))
            left.append(inter)
            right.append(inter)
        (left if cl else right).append(cur)
        prev, prev_d = cur, cur_d

    def _clean(v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for p in v:
            if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-7:
                out.append(p)
        while len(out) > 1 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= 1e-7:
            out.pop()
        return out if len(out) >= 3 and _signed_area(out) > 1e-9 else []

    return _clean(left), _clean(right)


def _stitch_pieces_py(pieces: list[list[tuple[float, float]]]) -> list[list[list[float]]]:
    if not pieces:
        return []
    Q = 1e5
    qpt = lambda p: (int(round(p[0] * Q)), int(round(p[1] * Q)))
    all_verts: list[tuple[float, float]] = []
    seen_v: set[tuple[int, int]] = set()
    for pc in pieces:
        for p in pc:
            k = qpt(p)
            if k not in seen_v:
                seen_v.add(k)
                all_verts.append(p)
    edge_counts: dict[tuple[tuple[int, int], tuple[int, int]], int] = {}
    coord_map: dict[tuple[int, int], tuple[float, float]] = {}
    for pc in pieces:
        m = len(pc)
        for i in range(m):
            a, b = pc[i], pc[(i + 1) % m]
            abx, aby = b[0] - a[0], b[1] - a[1]
            l2 = abx * abx + aby * aby
            if l2 <= 1e-14:
                continue
            ln = math.sqrt(l2)
            xmin, xmax = min(a[0], b[0]) - 1e-4, max(a[0], b[0]) + 1e-4
            ymin, ymax = min(a[1], b[1]) - 1e-4, max(a[1], b[1]) + 1e-4
            splits = [(0.0, a), (1.0, b)]
            for v in all_verts:
                if v[0] < xmin or v[0] > xmax or v[1] < ymin or v[1] > ymax:
                    continue
                avx, avy = v[0] - a[0], v[1] - a[1]
                t = (avx * abx + avy * aby) / l2
                if 1e-6 < t < 1.0 - 1e-6 and abs(abx * avy - aby * avx) / ln <= 2e-5:
                    splits.append((t, v))
            splits.sort(key=lambda item: item[0])
            for j in range(len(splits) - 1):
                ka, kb = qpt(splits[j][1]), qpt(splits[j + 1][1])
                if ka == kb:
                    continue
                coord_map.setdefault(ka, splits[j][1])
                coord_map.setdefault(kb, splits[j + 1][1])
                if edge_counts.get((kb, ka), 0) > 0:
                    edge_counts[(kb, ka)] -= 1
                else:
                    edge_counts[(ka, kb)] = edge_counts.get((ka, kb), 0) + 1
    adj: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for (u, v), cnt in edge_counts.items():
        if cnt > 0:
            adj.setdefault(u, []).extend([v] * cnt)
    for vs in adj.values():
        vs.sort()
    loops: list[list[list[float]]] = []
    while True:
        starts = sorted(k for k, vs in adj.items() if vs)
        if not starts:
            break
        start = starts[0]
        chain = [start]
        cur = start
        pdir = (1.0, 0.0)
        for _ in range(10000):
            vs = adj.get(cur)
            if not vs:
                break
            if len(vs) == 1:
                nxt = vs.pop(0)
            else:
                pc = coord_map[cur]
                bi = max(
                    range(len(vs)),
                    key=lambda idx: math.atan2(
                        pdir[0] * (coord_map[vs[idx]][1] - pc[1]) - pdir[1] * (coord_map[vs[idx]][0] - pc[0]),
                        pdir[0] * (coord_map[vs[idx]][0] - pc[0]) + pdir[1] * (coord_map[vs[idx]][1] - pc[1]),
                    ),
                )
                nxt = vs.pop(bi)
            pdir = (coord_map[nxt][0] - coord_map[cur][0], coord_map[nxt][1] - coord_map[cur][1])
            if nxt == start:
                break
            chain.append(nxt)
            cur = nxt
        if len(chain) >= 3:
            pts = [coord_map[k] for k in chain]
            m = len(pts)
            filt = []
            for i in range(m):
                a, b, c = pts[(i - 1) % m], pts[i], pts[(i + 1) % m]
                abx, aby = b[0] - a[0], b[1] - a[1]
                bcx, bcy = c[0] - b[0], c[1] - b[1]
                sc = max(1.0, math.hypot(abx, aby) * math.hypot(bcx, bcy))
                if abs(abx * bcy - aby * bcx) <= 1e-8 * sc and (abx * bcx + aby * bcy) > 0.0:
                    continue
                filt.append(b)
            res = filt if len(filt) >= 3 else pts
            if len(res) >= 3 and abs(_signed_area(res)) > 1e-6:
                loops.append([[p[0], p[1]] for p in res])
    loops.sort(key=lambda lp: abs(_signed_area([(p[0], p[1]) for p in lp])), reverse=True)
    return loops


def offset_polygon_2d(polygon: list[Any], delta_m: float, *, miter_limit: float = 4.0) -> list[list[float]]:
    """Offset a 2D simple polygon outward (`delta_m > 0`) or inward (`delta_m < 0`)."""
    if len(polygon) < 3:
        raise ValueError("polygon must have at least 3 vertices")
    if isinstance(delta_m, bool) or not math.isfinite(float(delta_m)):
        raise ValueError("delta_m must be finite")
    if isinstance(miter_limit, bool) or not math.isfinite(float(miter_limit)) or float(miter_limit) < 1.0:
        raise ValueError("miter_limit must be finite and >= 1.0")
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "offset_polygon_2d_rs"):
        return [[float(p[0]), float(p[1])] for p in rs.offset_polygon_2d_rs(polygon, float(delta_m), float(miter_limit))]
    for p in polygon:
        if not (math.isfinite(float(p[0])) and math.isfinite(float(p[1]))):
            raise ValueError("polygon vertices must be finite")
    ccw = _clean_ccw(polygon)
    if len(ccw) < 3 or _signed_area(ccw) <= 1e-9:
        return []
    if abs(delta_m) <= 1e-9:
        return [[p[0], p[1]] for p in ccw]
    n = len(ccw)
    cx = sum(p[0] for p in ccw) / n
    cy = sum(p[1] for p in ccw) / n
    pts = [(p[0] - cx, p[1] - cy) for p in ccw]
    normals = []
    for i in range(n):
        ex, ey = pts[(i + 1) % n][0] - pts[i][0], pts[(i + 1) % n][1] - pts[i][1]
        l = max(1e-12, math.hypot(ex, ey))
        normals.append((ey / l, -ex / l))
    out: list[tuple[float, float]] = []
    for i in range(n):
        np_, nc = normals[(i - 1) % n], normals[i]
        p = pts[i]
        den = 1.0 + np_[0] * nc[0] + np_[1] * nc[1]
        is_outer = delta_m * (np_[0] * nc[1] - np_[1] * nc[0]) > 0.0
        if den > 1e-8:
            ml = math.sqrt(2.0 / den)
            if is_outer and ml > miter_limit:
                out.append((p[0] + np_[0] * delta_m, p[1] + np_[1] * delta_m))
                out.append((p[0] + nc[0] * delta_m, p[1] + nc[1] * delta_m))
            else:
                s = delta_m / den
                out.append((p[0] + (np_[0] + nc[0]) * s, p[1] + (np_[1] + nc[1]) * s))
        else:
            out.append((p[0] + np_[0] * delta_m, p[1] + np_[1] * delta_m))
            out.append((p[0] + nc[0] * delta_m, p[1] + nc[1] * delta_m))
    def _has_self_inter(ring: list[tuple[float, float]]) -> bool:
        m = len(ring)
        for i in range(m):
            for j in range(i + 2, m):
                if i == 0 and j == m - 1:
                    continue
                if _segs_intersect(ring[i], ring[(i + 1) % m], ring[j], ring[(j + 1) % m]):
                    return True
        return False

    needs_bool = _signed_area(out) <= 1e-6 or _has_self_inter(out)
    if not needs_bool and len(out) == n:
        for i in range(n):
            e0x, e0y = pts[(i + 1) % n][0] - pts[i][0], pts[(i + 1) % n][1] - pts[i][1]
            e1x, e1y = out[(i + 1) % n][0] - out[i][0], out[(i + 1) % n][1] - out[i][1]
            if e0x * e1x + e0y * e1y <= 0.0:
                needs_bool = True
                break
    if needs_bool:
        d_abs = abs(delta_m)
        _bb = lambda poly: (min(p[0] for p in poly), min(p[1] for p in poly), max(p[0] for p in poly), max(p[1] for p in poly))
        _ov_bb = lambda a, b: not (a[2] + 1e-7 < b[0] or b[2] + 1e-7 < a[0] or a[3] + 1e-7 < b[1] or b[3] + 1e-7 < a[1])
        _cap = lambda p, r: [(p[0] + r * math.cos(k * math.pi / 4.0), p[1] + r * math.sin(k * math.pi / 4.0)) for k in range(8)]

        def _sub_t(poly, tri):
            res, rem = [], list(poly)
            for k in range(3):
                ins, outs = _split_convex_py(rem, tri[k], tri[(k + 1) % 3])
                if len(outs) >= 3:
                    res.append(outs)
                if len(ins) < 3:
                    return res
                rem = ins
            return res

        if delta_m < 0.0:
            cur_p = [list(t) for t in _ear_clip_py(pts)]
            cuts = []
            for i in range(n):
                a, b, ni = pts[i], pts[(i + 1) % n], normals[i]
                ai = (a[0] - ni[0] * d_abs, a[1] - ni[1] * d_abs)
                bi = (b[0] - ni[0] * d_abs, b[1] - ni[1] * d_abs)
                cuts.extend([(a, b, bi), (a, bi, ai)])
                np_ = normals[(i - 1) % n]
                if np_[0] * ni[1] - np_[1] * ni[0] < -1e-6:
                    cuts.extend(_ear_clip_py(_cap(a, d_abs)))
            for tc in cuts:
                bbc = _bb(tc)
                nxt = []
                for pc in cur_p:
                    nxt.extend([pc] if not _ov_bb(_bb(pc), bbc) else _sub_t(pc, tc))
                cur_p = nxt
                if not cur_p:
                    break
            loops = _stitch_pieces_py(cur_p)
            return [[p[0] + cx, p[1] + cy] for p in loops[0]] if loops else []
        pieces = [list(t) for t in _ear_clip_py(pts)]
        adds = []
        for i in range(n):
            a, b, ni = pts[i], pts[(i + 1) % n], normals[i]
            ao = (a[0] + ni[0] * d_abs, a[1] + ni[1] * d_abs)
            bo = (b[0] + ni[0] * d_abs, b[1] + ni[1] * d_abs)
            adds.extend([(a, ao, bo), (a, bo, b)])
            np_ = normals[(i - 1) % n]
            if np_[0] * ni[1] - np_[1] * ni[0] > 1e-6:
                adds.extend(_ear_clip_py(_cap(a, d_abs)))
        for tc in adds:
            cur_a = [list(tc)]
            for ex in pieces:
                bbe = _bb(ex)
                nxt_a = []
                for pc in cur_a:
                    if not _ov_bb(_bb(pc), bbe):
                        nxt_a.append(pc)
                    else:
                        sc = [pc]
                        for k in range(1, len(ex) - 1):
                            te = (ex[0], ex[k], ex[k + 1])
                            bbt = _bb(te)
                            sn = []
                            for sp in sc:
                                sn.extend([sp] if not _ov_bb(_bb(sp), bbt) else _sub_t(sp, te))
                            sc = sn
                            if not sc:
                                break
                        nxt_a.extend(sc)
                cur_a = nxt_a
                if not cur_a:
                    break
            pieces.extend(cur_a)
        loops = _stitch_pieces_py(pieces)
        return [[p[0] + cx, p[1] + cy] for p in loops[0]] if loops else []
    return [[p[0] + cx, p[1] + cy] for p in out]


def clip_polygon_2d(subject: list[Any], clip: list[Any], *, mode: str = "difference") -> dict[str, Any]:
    """Exact 2D polygon Boolean clipping ('intersection', 'difference', or 'union')."""
    if mode not in ("intersection", "difference", "union"):
        raise ValueError("mode must be 'intersection', 'difference', or 'union'")
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "clip_polygon_2d_rs"):
        polys, area = rs.clip_polygon_2d_rs(subject, clip, mode)
        return {
            "backend": "rust_geom_clip",
            "mode": mode,
            "polygons": [[[float(p[0]), float(p[1])] for p in lp] for lp in polys],
            "area_m2": round(float(area), 4),
        }
    for p in list(subject) + list(clip):
        if not (math.isfinite(float(p[0])) and math.isfinite(float(p[1]))):
            raise ValueError("polygon vertices must be finite")
    subj, clp = _clean_ccw(subject), _clean_ccw(clip)
    if len(subj) < 3 or _signed_area(subj) <= 1e-9:
        if mode == "union" and len(clp) >= 3 and _signed_area(clp) > 1e-9:
            return {"backend": "python_geom_clip", "mode": mode, "polygons": [[[p[0], p[1]] for p in clp]], "area_m2": round(_signed_area(clp), 4)}
        return {"backend": "python_geom_clip", "mode": mode, "polygons": [], "area_m2": 0.0}
    if len(clp) < 3 or _signed_area(clp) <= 1e-9:
        if mode == "intersection":
            return {"backend": "python_geom_clip", "mode": mode, "polygons": [], "area_m2": 0.0}
        return {"backend": "python_geom_clip", "mode": mode, "polygons": [[[p[0], p[1]] for p in subj]], "area_m2": round(_signed_area(subj), 4)}
    cx = sum(p[0] for p in subj) / len(subj)
    cy = sum(p[1] for p in subj) / len(subj)
    ss = [(p[0] - cx, p[1] - cy) for p in subj]
    cs = [(p[0] - cx, p[1] - cy) for p in clp]
    tris_s, tris_c = _ear_clip_py(ss), _ear_clip_py(cs)

    def _sub_tri(poly, tri):
        out, rem = [], list(poly)
        for i in range(3):
            ins, outs = _split_convex_py(rem, tri[i], tri[(i + 1) % 3])
            if len(outs) >= 3:
                out.append(outs)
            if len(ins) < 3:
                return out
            rem = ins
        return out

    _bb = lambda poly: (min(p[0] for p in poly), min(p[1] for p in poly), max(p[0] for p in poly), max(p[1] for p in poly))
    _ov_bb = lambda a, b: not (a[2] + 1e-7 < b[0] or b[2] + 1e-7 < a[0] or a[3] + 1e-7 < b[1] or b[3] + 1e-7 < a[1])
    tris_s_bb = [_bb(t) for t in tris_s]
    tris_c_bb = [_bb(t) for t in tris_c]

    pieces: list[list[tuple[float, float]]] = []
    if mode == "intersection":
        for ti, ts in enumerate(tris_s):
            for tj, tc in enumerate(tris_c):
                if not _ov_bb(tris_s_bb[ti], tris_c_bb[tj]):
                    continue
                cur = list(ts)
                for i in range(3):
                    cur, _ = _split_convex_py(cur, tc[i], tc[(i + 1) % 3])
                    if len(cur) < 3:
                        break
                if len(cur) >= 3:
                    pieces.append(cur)
    elif mode == "difference":
        for ts in tris_s:
            cur_p = [list(ts)]
            for tj, tc in enumerate(tris_c):
                nxt = []
                for pc in cur_p:
                    if not _ov_bb(_bb(pc), tris_c_bb[tj]):
                        nxt.append(pc)
                    else:
                        nxt.extend(_sub_tri(pc, tc))
                cur_p = nxt
                if not cur_p:
                    break
            pieces.extend(cur_p)
    else:
        pieces.extend(list(ts) for ts in tris_s)
        for tc in tris_c:
            cur_p = [list(tc)]
            for ti, ts in enumerate(tris_s):
                nxt = []
                for pc in cur_p:
                    if not _ov_bb(_bb(pc), tris_s_bb[ti]):
                        nxt.append(pc)
                    else:
                        nxt.extend(_sub_tri(pc, ts))
                cur_p = nxt
                if not cur_p:
                    break
            pieces.extend(cur_p)

    area = sum(max(0.0, _signed_area(pc)) for pc in pieces)
    loops = [[[p[0] + cx, p[1] + cy] for p in lp] for lp in _stitch_pieces_py(pieces)]
    return {"backend": "python_geom_clip", "mode": mode, "polygons": loops, "area_m2": round(area, 4)}


def audit_site_layout_clashes(
    *,
    table_quads: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], int]],
    site_polygon: list[Any] | None = None,
    boundary_setback_m: float = 0.0,
    exclusion_polygons: list[list[Any]] | None = None,
    exclusion_clearance_m: float = 0.0,
    road_segments: list[tuple[tuple[float, float], tuple[float, float], float]] | None = None,
    road_clearance_m: float = 0.5,
    pad_boxes: list[tuple[tuple[float, float], float, float]] | None = None,
    pad_clearance_m: float = 1.0,
    trench_segments: list[tuple[tuple[float, float], tuple[float, float], float]] | None = None,
    min_table_gap_m: float = 0.2,
    max_records: int = 500,
) -> dict[str, Any]:
    """Full-site General-Arrangement (GA) clash & clearance audit across 6 EPC geometric rules."""
    for name, val in (
        ("boundary_setback_m", boundary_setback_m), ("exclusion_clearance_m", exclusion_clearance_m),
        ("road_clearance_m", road_clearance_m), ("pad_clearance_m", pad_clearance_m), ("min_table_gap_m", min_table_gap_m),
    ):
        if isinstance(val, bool) or not math.isfinite(float(val)) or float(val) < 0.0:
            raise ValueError(f"{name} must be finite and >= 0")

    excls = list(exclusion_polygons or [])
    roads = list(road_segments or [])
    pads = list(pad_boxes or [])
    trenches = list(trench_segments or [])

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "audit_site_layout_clashes_rs"):
        counts, clash_ids, records = rs.audit_site_layout_clashes_rs(
            table_quads, site_polygon, float(boundary_setback_m), excls, float(exclusion_clearance_m),
            roads, float(road_clearance_m), pads, float(pad_clearance_m), trenches, float(min_table_gap_m), int(max_records),
        )
        backend = "rust_ga_clash_audit"
    else:
        counts, clash_ids, records = _audit_clashes_py(
            table_quads, site_polygon, float(boundary_setback_m), excls, float(exclusion_clearance_m),
            roads, float(road_clearance_m), pads, float(pad_clearance_m), trenches, float(min_table_gap_m), int(max_records),
        )
        backend = "python_ga_clash_audit"

    tot = sum(counts)
    quad_centers = {
        int(q[4]): (
            round(0.25 * sum(float(p[0]) for p in q[:4]), 3),
            round(0.25 * sum(float(p[1]) for p in q[:4]), 3),
        )
        for q in table_quads
    }
    return {
        "backend": backend,
        "table_count": len(table_quads),
        "compliance_pass": tot == 0,
        "total_clashes": int(tot),
        "clashing_table_count": len(clash_ids),
        "clean_table_count": len(table_quads) - len(clash_ids),
        "clashing_table_ids": [int(x) for x in clash_ids],
        "counts_by_category": {lbl: int(counts[i]) for i, lbl in enumerate(_CLASH_LABELS)},
        "clashes": [
            {
                "table_id": int(r[0]),
                "x": quad_centers[int(r[0])][0] if int(r[0]) in quad_centers else None,
                "y": quad_centers[int(r[0])][1] if int(r[0]) in quad_centers else None,
                "category": _CLASH_LABELS[int(r[1])],
                "target_id": int(r[2]),
                "measured_dist_m": round(float(r[3]), 4),
                "required_clearance_m": round(float(r[4]), 4),
            }
            for r in records
        ],
    }


def _audit_clashes_py(
    table_quads, site_polygon, boundary_setback_m, excls, exclusion_clearance_m,
    roads, road_clearance_m, pads, pad_clearance_m, trenches, min_table_gap_m, max_records,
):
    if site_polygon is not None and (len(site_polygon) < 3 or any(not (math.isfinite(float(p[0])) and math.isfinite(float(p[1]))) for p in site_polygon)):
        raise ValueError("site_polygon must have >= 3 finite vertices")
    for ep in excls:
        if len(ep) < 3 or any(not (math.isfinite(float(p[0])) and math.isfinite(float(p[1]))) for p in ep):
            raise ValueError("Each exclusion polygon must have >= 3 finite vertices")
    if not table_quads:
        return (0, 0, 0, 0, 0, 0), [], []

    quads = []
    avg_span = 0.0
    for c0, c1, c2, c3, tid in table_quads:
        pts = [(float(c0[0]), float(c0[1])), (float(c1[0]), float(c1[1])), (float(c2[0]), float(c2[1])), (float(c3[0]), float(c3[1]))]
        if any(not (math.isfinite(p[0]) and math.isfinite(p[1])) for p in pts):
            raise ValueError("Non-finite table corner coordinate")
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        bb = (min(xs), min(ys), max(xs), max(ys))
        avg_span += max(bb[2] - bb[0], bb[3] - bb[1])
        quads.append((pts, bb, int(tid)))

    cell_sz = max(5.0, max(4.0, avg_span / len(quads)) + min_table_gap_m * 2.0)
    inv_c = 1.0 / cell_sz
    pad_t = min_table_gap_m + 1e-4
    grid: dict[tuple[int, int], list[int]] = {}
    for i, (_, bb, _) in enumerate(quads):
        for gx in range(math.floor((bb[0] - pad_t) * inv_c), math.floor((bb[2] + pad_t) * inv_c) + 1):
            for gy in range(math.floor((bb[1] - pad_t) * inv_c), math.floor((bb[3] + pad_t) * inv_c) + 1):
                grid.setdefault((gx, gy), []).append(i)

    site_ccw = _clean_ccw(site_polygon) if site_polygon is not None else None
    excl_ccw = [(_clean_ccw(ep), (min(float(p[0]) for p in ep), min(float(p[1]) for p in ep), max(float(p[0]) for p in ep), max(float(p[1]) for p in ep))) for ep in excls]
    road_bb = []
    for p0, p1, hw in roads:
        a, b, hwf = (float(p0[0]), float(p0[1])), (float(p1[0]), float(p1[1])), float(hw)
        if not (math.isfinite(a[0]) and math.isfinite(a[1]) and math.isfinite(b[0]) and math.isfinite(b[1]) and math.isfinite(hwf) and hwf >= 0.0):
            raise ValueError("Segment endpoints and half-widths must be finite with half-width >= 0")
        req = hwf + road_clearance_m
        road_bb.append((a, b, req, (min(a[0], b[0]) - req, min(a[1], b[1]) - req, max(a[0], b[0]) + req, max(a[1], b[1]) + req)))
    pad_polys = []
    for c, hw, hd in pads:
        cx, cy, hwf, hdf = float(c[0]), float(c[1]), float(hw), float(hd)
        if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(hwf) and math.isfinite(hdf) and hwf >= 0.0 and hdf >= 0.0):
            raise ValueError("Pad boxes must have finite center and non-negative half-extents")
        pad_polys.append((
            [(cx - hwf, cy - hdf), (cx + hwf, cy - hdf), (cx + hwf, cy + hdf), (cx - hwf, cy + hdf)],
            (cx - hwf - pad_clearance_m, cy - hdf - pad_clearance_m, cx + hwf + pad_clearance_m, cy + hdf + pad_clearance_m),
        ))
    trench_bb = []
    for p0, p1, hw in trenches:
        a, b, hwf = (float(p0[0]), float(p0[1])), (float(p1[0]), float(p1[1])), float(hw)
        if not (math.isfinite(a[0]) and math.isfinite(a[1]) and math.isfinite(b[0]) and math.isfinite(b[1]) and math.isfinite(hwf) and hwf >= 0.0):
            raise ValueError("Segment endpoints and half-widths must be finite with half-width >= 0")
        trench_bb.append((a, b, hwf, (min(a[0], b[0]) - hwf, min(a[1], b[1]) - hwf, max(a[0], b[0]) + hwf, max(a[1], b[1]) + hwf)))

    def _ov(a, b, pad=0.0):
        return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])

    counts = [0] * 6
    all_hits: list[tuple[int, int, int, float, float]] = []
    clash_ids: set[int] = set()
    for i, (pts, bb, tid) in enumerate(quads):
        checked: set[int] = set()
        for gx in range(math.floor((bb[0] - pad_t) * inv_c), math.floor((bb[2] + pad_t) * inv_c) + 1):
            for gy in range(math.floor((bb[1] - pad_t) * inv_c), math.floor((bb[3] + pad_t) * inv_c) + 1):
                for j in grid.get((gx, gy), ()):
                    if j <= i or j in checked:
                        continue
                    checked.add(j)
                    q_pts, q_bb, q_tid = quads[j]
                    if not _ov(bb, q_bb, pad_t):
                        continue
                    d = _poly_poly_dist(pts, q_pts)
                    if d < min_table_gap_m - 1e-6 or (min_table_gap_m <= 1e-6 and d <= 1e-6):
                        counts[0] += 1; clash_ids.add(tid); clash_ids.add(q_tid)
                        all_hits.append((tid, 0, q_tid, d, min_table_gap_m))
        if site_ccw is not None:
            out_site = any(not _point_in_poly(p, site_ccw) for p in pts)
            min_ed, cross = math.inf, False
            ns = len(site_ccw)
            for e in range(ns):
                d = _poly_seg_dist(pts, site_ccw[e], site_ccw[(e + 1) % ns])
                if d <= 1e-7:
                    cross, min_ed = True, 0.0
                    break
                if d < min_ed:
                    min_ed = d
            if out_site or cross:
                counts[1] += 1; clash_ids.add(tid); all_hits.append((tid, 1, -1, 0.0, boundary_setback_m))
            elif boundary_setback_m > 1e-6 and min_ed < boundary_setback_m - 1e-6:
                counts[1] += 1; clash_ids.add(tid); all_hits.append((tid, 1, -1, min_ed, boundary_setback_m))
        for ei, (ep, ebb) in enumerate(excl_ccw):
            if not _ov(bb, ebb, exclusion_clearance_m + 1e-4):
                continue
            d = _poly_poly_dist(pts, ep)
            if d < exclusion_clearance_m - 1e-6 or (exclusion_clearance_m <= 1e-6 and d <= 1e-6):
                counts[2] += 1; clash_ids.add(tid); all_hits.append((tid, 2, ei, d, exclusion_clearance_m))
        for ri, (a, b, req, rbb) in enumerate(road_bb):
            if not _ov(bb, rbb, 1e-4):
                continue
            d = _poly_seg_dist(pts, a, b)
            if d < req - 1e-6:
                counts[3] += 1; clash_ids.add(tid); all_hits.append((tid, 3, ri, d, req))
        for pi, (p_pts, pbb) in enumerate(pad_polys):
            if not _ov(bb, pbb, 1e-4):
                continue
            d = _poly_poly_dist(pts, p_pts)
            if d < pad_clearance_m - 1e-6 or (pad_clearance_m <= 1e-6 and d <= 1e-6):
                counts[4] += 1; clash_ids.add(tid); all_hits.append((tid, 4, pi, d, pad_clearance_m))
        len_a = 0.5 * (math.hypot(pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]) + math.hypot(pts[2][0] - pts[3][0], pts[2][1] - pts[3][1]))
        len_b = 0.5 * (math.hypot(pts[2][0] - pts[1][0], pts[2][1] - pts[1][1]) + math.hypot(pts[3][0] - pts[0][0], pts[3][1] - pts[0][1]))
        if len_a >= len_b:
            mid0 = (0.5 * (pts[0][0] + pts[3][0]), 0.5 * (pts[0][1] + pts[3][1]))
            mid1 = (0.5 * (pts[1][0] + pts[2][0]), 0.5 * (pts[1][1] + pts[2][1]))
        else:
            mid0 = (0.5 * (pts[0][0] + pts[1][0]), 0.5 * (pts[0][1] + pts[1][1]))
            mid1 = (0.5 * (pts[2][0] + pts[3][0]), 0.5 * (pts[2][1] + pts[3][1]))
        for ti, (a, b, hw, tbb) in enumerate(trench_bb):
            if not _ov(bb, tbb, 1e-4):
                continue
            d = _seg_seg_dist(mid0, mid1, a, b)
            if d < hw - 1e-6 or (hw <= 1e-6 and d <= 1e-6):
                counts[5] += 1; clash_ids.add(tid); all_hits.append((tid, 5, ti, d, hw))

    all_hits.sort(key=lambda r: (r[1], r[0], r[2]))
    return tuple(counts), sorted(clash_ids), all_hits[:max_records]
