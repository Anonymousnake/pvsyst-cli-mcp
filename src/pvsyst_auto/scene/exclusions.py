"""Pure-stdlib 2D exclusion-zone validation, polygon predicates, and interval subtraction."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.validation import finite_number as _finite

MAX_EXCLUSION_ZONES = 128
_EPS = 1e-9


def polygon_area(pts: list[tuple[float, float]]) -> float:
    """Return unsigned 2D polygon area via the shoelace formula."""
    n = len(pts)
    return 0.5 * abs(sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)))


def point_segment_distance(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """Return Euclidean distance from point (px, py) to segment (x1, y1)-(x2, y2)."""
    dx, dy = x2 - x1, y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= _EPS:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len_sq))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _ray_cast_inside(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside, n = False, len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def point_in_polygon(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon check (inclusive of boundary within 1e-7 m)."""
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if point_segment_distance(x, y, x1, y1, x2, y2) <= 1e-7:
            return True
    return _ray_cast_inside(x, y, poly)


def segments_intersect(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    """Return True if closed segments AB and CD intersect (shift-invariant for UTM coords)."""
    if (
        max(ax, bx) < min(cx, dx) - _EPS
        or max(cx, dx) < min(ax, bx) - _EPS
        or max(ay, by) < min(cy, dy) - _EPS
        or max(cy, dy) < min(ay, by) - _EPS
    ):
        return False
    abx, aby = bx - ax, by - ay
    cx_, cy_ = cx - ax, cy - ay
    dx_, dy_ = dx - ax, dy - ay
    c1 = abx * cy_ - aby * cx_
    c2 = abx * dy_ - aby * dx_
    cdx, cdy = dx_ - cx_, dy_ - cy_
    c3 = cdx * (-cy_) - cdy * (-cx_)
    c4 = cdx * (aby - cy_) - cdy * (abx - cx_)
    if ((c1 > 0.0 and c2 < 0.0) or (c1 < 0.0 and c2 > 0.0)) and (
        (c3 > 0.0 and c4 < 0.0) or (c3 < 0.0 and c4 > 0.0)
    ):
        return True
    return (
        point_segment_distance(ax, ay, cx, cy, dx, dy) <= _EPS
        or point_segment_distance(bx, by, cx, cy, dx, dy) <= _EPS
        or point_segment_distance(cx, cy, ax, ay, bx, by) <= _EPS
        or point_segment_distance(dx, dy, ax, ay, bx, by) <= _EPS
    )


def _clip_polygon_half_plane(
    pts: list[tuple[float, float]], inside_fn, intersect_fn
) -> list[tuple[float, float]]:
    if not pts:
        return []
    out: list[tuple[float, float]] = []
    prev = pts[-1]
    prev_in = inside_fn(prev)
    for cur in pts:
        cur_in = inside_fn(cur)
        if cur_in:
            if not prev_in:
                out.append(intersect_fn(prev, cur))
            out.append(cur)
        elif prev_in:
            out.append(intersect_fn(prev, cur))
        prev, prev_in = cur, cur_in
    return out


def rect_overlaps_polygon(
    u0: float, u1: float, v0: float, v1: float,
    poly: list[tuple[float, float]], *, tol: float = 1e-7,
) -> bool:
    """Return True if unshrunk rectangle [u0, u1] x [v0, v1] shares positive area with poly."""
    if u0 > u1:
        u0, u1 = u1, u0
    if v0 > v1:
        v0, v1 = v1, v0
    w, h = u1 - u0, v1 - v0
    if w <= 0.0 or h <= 0.0 or len(poly) < 3:
        return False

    shifted = [(px - u0, py - v0) for px, py in poly]
    pxs = [p[0] for p in shifted]
    pys = [p[1] for p in shifted]
    if max(pxs) <= 0.0 or min(pxs) >= w or max(pys) <= 0.0 or min(pys) >= h:
        return False

    def _lerp_x(xb: float, a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
        dx = b[0] - a[0]
        if abs(dx) <= 1e-18:
            return (xb, a[1])
        t = max(0.0, min(1.0, (xb - a[0]) / dx))
        return (xb, a[1] + t * (b[1] - a[1]))

    def _lerp_y(yb: float, a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
        dy = b[1] - a[1]
        if abs(dy) <= 1e-18:
            return (a[0], yb)
        t = max(0.0, min(1.0, (yb - a[1]) / dy))
        return (a[0] + t * (b[0] - a[0]), yb)

    clipped = _clip_polygon_half_plane(shifted, lambda p: p[0] >= 0.0, lambda a, b: _lerp_x(0.0, a, b))
    clipped = _clip_polygon_half_plane(clipped, lambda p: p[0] <= w, lambda a, b: _lerp_x(w, a, b))
    clipped = _clip_polygon_half_plane(clipped, lambda p: p[1] >= 0.0, lambda a, b: _lerp_y(0.0, a, b))
    clipped = _clip_polygon_half_plane(clipped, lambda p: p[1] <= h, lambda a, b: _lerp_y(h, a, b))
    if len(clipped) < 3:
        return False

    area_tol = max(tol * max(w, h, 1.0) * 0.5, 1e-12) if tol > 0.0 else 1e-12
    return polygon_area(clipped) > area_tol


def rect_overlaps_any_polygon(
    u0: float, u1: float, v0: float, v1: float,
    polys: list[list[tuple[float, float]]], *, tol: float = 1e-7,
) -> bool:
    """Return True if rectangle [u0, u1] x [v0, v1] overlaps any exclusion polygon."""
    return any(rect_overlaps_polygon(u0, u1, v0, v1, poly, tol=tol) for poly in polys)


def _is_self_intersecting_polygon_py(pts: list[tuple[float, float]]) -> bool:
    """Return True if a closed polygon has zero-length/fold-back edges or self-intersecting non-adjacent edges."""
    n = len(pts)
    if n < 3:
        return False
    for i in range(n):
        p_prev = pts[(i - 1) % n]
        p_cur = pts[i]
        p_next = pts[(i + 1) % n]
        ux, uy = p_prev[0] - p_cur[0], p_prev[1] - p_cur[1]
        vx, vy = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
        lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
        if lu <= _EPS or lv <= _EPS:
            return True
        if abs(ux * vy - uy * vx) <= _EPS * lu * lv and (ux * vx + uy * vy) > 0.0:
            return True
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            cx, cy = pts[j]
            dx, dy = pts[(j + 1) % n]
            if segments_intersect(ax, ay, bx, by, cx, cy, dx, dy):
                return True
    return False


def is_self_intersecting_polygon(pts: list[tuple[float, float]]) -> bool:
    """Return True if a closed polygon has zero-length/fold-back edges or self-intersecting non-adjacent edges."""
    from pvsyst_auto.scene._scene_geom_rust import check_polygons_self_intersecting

    return check_polygons_self_intersecting([pts])[0]


def batch_rect_overlaps_any_polygon(
    rects: list[tuple[float, float, float, float]],
    polys: list[list[tuple[float, float]]],
    *,
    tol: float = 1e-7,
) -> list[bool]:
    """Batch-test rectangles against exclusion polygons using Rust ``rayon`` when enabled."""
    from pvsyst_auto.scene._scene_geom_rust import batch_rect_overlaps_polygons

    return batch_rect_overlaps_polygons(rects, polys, tol=tol)


def round_closed_polygon(pts: list[tuple[float, float]], decimals: int = 4) -> list[list[float]]:
    """Round polygon vertices and drop consecutive or closing duplicate points."""
    out: list[list[float]] = []
    for x, y in pts:
        pt = [round(x, decimals), round(y, decimals)]
        if not out or pt != out[-1]:
            out.append(pt)
    while len(out) > 1 and out[0] == out[-1]:
        out.pop()
    return out


def validate_exclusion_zones(exclusion_zones: Any) -> list[list[tuple[float, float]]]:
    """Validate optional list of 2D exclusion polygons [[x, y], ...]."""
    if exclusion_zones is None:
        return []
    if not isinstance(exclusion_zones, list):
        raise ValueError("exclusion_zones must be a list of polygons")
    if len(exclusion_zones) > MAX_EXCLUSION_ZONES:
        raise ValueError(f"exclusion_zones supports at most {MAX_EXCLUSION_ZONES} polygons")
    out: list[list[tuple[float, float]]] = []
    for z_idx, raw_poly in enumerate(exclusion_zones):
        if not isinstance(raw_poly, (list, tuple)) or not 3 <= len(raw_poly) <= 64:
            raise ValueError(f"exclusion_zones[{z_idx}] must be a list of 3..64 [x, y] vertices")
        pts: list[tuple[float, float]] = []
        for v_idx, pt in enumerate(raw_poly):
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                raise ValueError(f"exclusion_zones[{z_idx}][{v_idx}] must be a [x, y] pair")
            pts.append((
                _finite(pt[0], f"exclusion_zones[{z_idx}][{v_idx}][0]"),
                _finite(pt[1], f"exclusion_zones[{z_idx}][{v_idx}][1]"),
            ))
        if len(pts) > 3 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= _EPS:
            pts.pop()
        if len(pts) < 3 or polygon_area(pts) <= 1e-3:
            raise ValueError(f"exclusion_zones[{z_idx}] must enclose a positive non-degenerate area")
        out.append(pts)
    if out:
        from pvsyst_auto.scene._scene_geom_rust import check_polygons_self_intersecting

        flags = check_polygons_self_intersecting(out)
        for z_idx, is_bad in enumerate(flags):
            if is_bad:
                raise ValueError(f"exclusion_zones[{z_idx}] must be a simple (non-self-intersecting) polygon")
    return out


def merge_intervals(intervals: list[tuple[float, float]], *, eps: float = _EPS) -> list[tuple[float, float]]:
    """Sort and merge overlapping or touching [lo, hi] 1D intervals."""
    valid = [(lo, hi) for lo, hi in intervals if hi >= lo - eps]
    if not valid:
        return []
    valid.sort(key=lambda seg: (seg[0], seg[1]))
    merged: list[tuple[float, float]] = [(min(valid[0][0], valid[0][1]), max(valid[0][0], valid[0][1]))]
    for lo, hi in valid[1:]:
        lo, hi = (lo, hi) if lo <= hi else (hi, lo)
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + eps:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def subtract_intervals(
    base: list[tuple[float, float]],
    cutouts: list[tuple[float, float]],
    *,
    min_length: float = 0.0,
) -> list[tuple[float, float]]:
    """Subtract merged cutouts from base intervals and retain segments with length >= min_length."""
    if not base:
        return []
    merged_cuts = merge_intervals(cutouts)
    if not merged_cuts:
        return [(lo, hi) for lo, hi in base if hi - lo >= min_length]
    surviving: list[tuple[float, float]] = []
    for seg_lo, seg_hi in base:
        if seg_hi - seg_lo < min_length:
            continue
        pieces: list[tuple[float, float]] = [(seg_lo, seg_hi)]
        for cut_lo, cut_hi in merged_cuts:
            next_pieces: list[tuple[float, float]] = []
            for p_lo, p_hi in pieces:
                if cut_hi <= p_lo + _EPS or cut_lo >= p_hi - _EPS:
                    next_pieces.append((p_lo, p_hi))
                else:
                    if cut_lo - p_lo >= min_length:
                        next_pieces.append((p_lo, cut_lo))
                    if p_hi - cut_hi >= min_length:
                        next_pieces.append((cut_hi, p_hi))
            pieces = next_pieces
            if not pieces:
                break
        surviving.extend(pieces)
    return [(lo, hi) for lo, hi in surviving if hi - lo >= min_length]


def polygon_x_shadow_in_band(poly: list[tuple[float, float]], y0: float, y1: float) -> list[tuple[float, float]]:
    """Return exact merged X-intervals of poly intersected with horizontal band y0 <= y <= y1."""
    if y0 > y1:
        y0, y1 = y1, y0
    pys = [p[1] for p in poly]
    if max(pys) < y0 - _EPS or min(pys) > y1 + _EPS:
        return []
    eps_y = max(_EPS, 1e-12 * max(1.0, abs(y0), abs(y1)))
    n = len(poly)
    if y1 - y0 <= eps_y:
        ym = 0.5 * (y0 + y1)
        xs: list[float] = []
        for i in range(n):
            x1, y1_e = poly[i]
            x2, y2_e = poly[(i + 1) % n]
            if (y1_e <= ym < y2_e) or (y2_e <= ym < y1_e):
                xs.append(x1 + (ym - y1_e) * (x2 - x1) / (y2_e - y1_e))
        xs.sort()
        return merge_intervals([(xs[i], xs[i + 1]) for i in range(0, len(xs) - 1, 2)], eps=_EPS)

    raw_ys = sorted([y0, y1, *(py for _, py in poly if y0 < py < y1)])
    levels = [y0]
    for yv in raw_ys:
        if y1 - yv <= eps_y:
            continue
        if yv - levels[-1] > eps_y:
            levels.append(yv)
    levels.append(y1)

    shadows: list[tuple[float, float]] = []
    for s_idx in range(len(levels) - 1):
        ya, yb = levels[s_idx], levels[s_idx + 1]
        ym = 0.5 * (ya + yb)
        crossings: list[tuple[float, float, float]] = []
        for i in range(n):
            x1, y1_e = poly[i]
            x2, y2_e = poly[(i + 1) % n]
            if (y1_e <= ym < y2_e) or (y2_e <= ym < y1_e):
                inv_dy = (x2 - x1) / (y2_e - y1_e)
                ya_c = max(ya, min(y1_e, y2_e))
                yb_c = min(yb, max(y1_e, y2_e))
                crossings.append((
                    x1 + (ym - y1_e) * inv_dy,
                    x1 + (ya_c - y1_e) * inv_dy,
                    x1 + (yb_c - y1_e) * inv_dy,
                ))
        crossings.sort(key=lambda item: (item[0], min(item[1], item[2])))
        for i in range(0, len(crossings) - 1, 2):
            _, l1, l2 = crossings[i]
            _, r1, r2 = crossings[i + 1]
            shadows.append((min(l1, l2, r1, r2), max(l1, l2, r1, r2)))
    return merge_intervals(shadows, eps=_EPS)


def subtract_exclusions_from_intervals(
    intervals: list[tuple[float, float]],
    exclusions: list[list[tuple[float, float]]],
    y0: float,
    y1: float,
    *,
    margin: float = 0.0,
    min_length: float = 0.0,
) -> list[tuple[float, float]]:
    """Subtract 2D exclusion polygon shadows over band [y0, y1] from 1D row intervals."""
    if not intervals:
        return []
    if not exclusions:
        return [(lo, hi) for lo, hi in intervals if hi - lo >= min_length]
    cutouts: list[tuple[float, float]] = []
    for poly in exclusions:
        for lo, hi in polygon_x_shadow_in_band(poly, y0 - margin, y1 + margin):
            cutouts.append((lo - margin, hi + margin) if margin > 0.0 else (lo, hi))
    return subtract_intervals(intervals, cutouts, min_length=min_length)


def _rect_clear(
    x0: float, y0: float, x1: float, y1: float, *,
    poly: list[tuple[float, float]], setback_m: float, exclusions: list[list[tuple[float, float]]],
) -> bool:
    """Exact check that [x0, x1] x [y0, y1] lies inside poly (>= setback_m from edges) and outside exclusions."""
    if x1 - x0 < 0.5 or y1 - y0 < 0.5:
        return False
    cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
    if not point_in_polygon(cx, cy, poly):
        return False
    for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        if not point_in_polygon(px, py, poly):
            return False
    n_p = len(poly)
    for i in range(n_p):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n_p]
        if max(ax, bx) >= x0 - setback_m and min(ax, bx) <= x1 + setback_m and max(ay, by) >= y0 - setback_m and min(ay, by) <= y1 + setback_m:
            for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
                if point_segment_distance(px, py, ax, ay, bx, by) < setback_m - 1e-6:
                    return False
            inset = max(1e-5, setback_m - 1e-6)
            ix0, iy0, ix1, iy1 = x0 + inset, y0 + inset, x1 - inset, y1 - inset
            if ix0 >= ix1 or iy0 >= iy1:
                return False
            for ex_seg in ((ix0, iy0, ix1, iy0), (ix1, iy0, ix1, iy1), (ix1, iy1, ix0, iy1), (ix0, iy1, ix0, iy0)):
                if segments_intersect(ax, ay, bx, by, *ex_seg):
                    return False
            for vx, vy in ((ax, ay), (bx, by)):
                if ix0 < vx < ix1 and iy0 < vy < iy1:
                    return False
    for ex in exclusions:
        if rect_overlaps_polygon(x0, x1, y0, y1, ex, tol=1e-7):
            return False
    return True


def usable_rects_for_parcel(
    poly: list[list[float]], *, setback_m: float, exclusions: list[list[list[float]]] | None,
    is_rect: bool, bbox_w: float, bbox_d: float,
) -> list[tuple[float, float, float, float]]:
    """Return exclusion-free, setback-safe buildable `(x0, y0, x1, y1)` rects sorted largest-area-first."""
    import bisect

    pts = [(float(p[0]), float(p[1])) for p in poly]
    xs_p = [p[0] for p in pts]
    ys_p = [p[1] for p in pts]
    min_px, max_px = min(xs_p), max(xs_p)
    min_py, max_py = min(ys_p), max(ys_p)
    if is_rect and not exclusions:
        x0, y0, x1, y1 = min_px + setback_m, min_py + setback_m, max_px - setback_m, max_py - setback_m
        return [(x0, y0, x1, y1)] if (x1 - x0) >= 0.5 and (y1 - y0) >= 0.5 else []

    excl_pts = [[(float(q[0]), float(q[1])) for q in ex] for ex in (exclusions or ())]
    from pvsyst_auto.scene._roof_rust import usable_rects_for_parcel_fast
    fast_rects = usable_rects_for_parcel_fast(pts, setback_m=setback_m, excl_pts=excl_pts, is_rect=is_rect)
    if fast_rects is not None:
        return fast_rects
    raw_xs = {p[0] for p in pts} | {p[0] + setback_m for p in pts} | {p[0] - setback_m for p in pts}
    raw_ys = {p[1] for p in pts} | {p[1] + setback_m for p in pts} | {p[1] - setback_m for p in pts}
    for ex in excl_pts:
        exs_q = [q[0] for q in ex]
        eys_q = [q[1] for q in ex]
        is_ex_r = len(ex) == 4 and len({round(x, 6) for x in exs_q}) == 2 and len({round(y, 6) for y in eys_q}) == 2
        if not is_ex_r and len(excl_pts) <= 32:
            raw_xs.update(exs_q)
            raw_ys.update(eys_q)
        else:
            raw_xs.update((min(exs_q), max(exs_q)))
            raw_ys.update((min(eys_q), max(eys_q)))
    cxs = sorted({round(v, 6) for v in raw_xs if min_px <= v <= max_px})
    cys = sorted({round(v, 6) for v in raw_ys if min_py <= v <= max_py})
    nx, ny = len(cxs) - 1, len(cys) - 1
    if nx < 1 or ny < 1:
        return []

    if is_rect:
        ok = [
            [
                (cxs[i] >= min_px + setback_m - 1e-6 and cxs[i + 1] <= max_px - setback_m + 1e-6
                 and cys[j] >= min_py + setback_m - 1e-6 and cys[j + 1] <= max_py - setback_m + 1e-6)
                for j in range(ny)
            ]
            for i in range(nx)
        ]
    else:
        ok = [
            [point_in_polygon(0.5 * (cxs[i] + cxs[i + 1]), 0.5 * (cys[j] + cys[j + 1]), pts) for j in range(ny)]
            for i in range(nx)
        ]
        n_p = len(pts)
        for idx_p in range(n_p):
            ax, ay = pts[idx_p]
            bx, by = pts[(idx_p + 1) % n_p]
            ilo = max(0, bisect.bisect_right(cxs, min(ax, bx) - setback_m - 1e-6) - 1)
            ihi = min(nx - 1, bisect.bisect_left(cxs, max(ax, bx) + setback_m + 1e-6))
            jlo = max(0, bisect.bisect_right(cys, min(ay, by) - setback_m - 1e-6) - 1)
            jhi = min(ny - 1, bisect.bisect_left(cys, max(ay, by) + setback_m + 1e-6))
            for i in range(ilo, ihi + 1):
                for j in range(jlo, jhi + 1):
                    if ok[i][j]:
                        mx, my = 0.5 * (cxs[i] + cxs[i + 1]), 0.5 * (cys[j] + cys[j + 1])
                        if point_segment_distance(mx, my, ax, ay, bx, by) < setback_m - 1e-6 or not _rect_clear(
                            cxs[i], cys[j], cxs[i + 1], cys[j + 1], poly=pts, setback_m=setback_m, exclusions=[],
                        ):
                            ok[i][j] = False

    for ex in excl_pts:
        exs = [q[0] for q in ex]
        eys = [q[1] for q in ex]
        ex_x0, ex_x1 = min(exs), max(exs)
        ex_y0, ex_y1 = min(eys), max(eys)
        is_ex_rect = len(ex) == 4 and len({round(x, 6) for x in exs}) == 2 and len({round(y, 6) for y in eys}) == 2
        ilo = max(0, bisect.bisect_right(cxs, ex_x0 + 1e-6) - 1)
        ihi = min(nx - 1, bisect.bisect_left(cxs, ex_x1 - 1e-6))
        jlo = max(0, bisect.bisect_right(cys, ex_y0 + 1e-6) - 1)
        jhi = min(ny - 1, bisect.bisect_left(cys, ex_y1 - 1e-6))
        for i in range(ilo, ihi + 1):
            if cxs[i + 1] <= ex_x0 + 1e-6 or cxs[i] >= ex_x1 - 1e-6:
                continue
            for j in range(jlo, jhi + 1):
                if not ok[i][j] or cys[j + 1] <= ex_y0 + 1e-6 or cys[j] >= ex_y1 - 1e-6:
                    continue
                if is_ex_rect or len(excl_pts) > 32 or rect_overlaps_polygon(cxs[i], cxs[i + 1], cys[j], cys[j + 1], ex, tol=1e-7):
                    ok[i][j] = False

    # O(nx * ny) maximal histogram sweep
    heights = [0] * nx
    candidates: dict[tuple[float, float, float, float], float] = {}
    for j in range(ny):
        for i in range(nx):
            heights[i] = (heights[i] + 1) if ok[i][j] else 0
        stack: list[tuple[int, int]] = []
        for i in range(nx + 1):
            cur_h = heights[i] if i < nx else 0
            start_i = i
            while stack and stack[-1][1] > cur_h:
                s_i, h = stack.pop()
                start_i = s_i
                if h > 0:
                    rx0, ry0, rx1, ry1 = cxs[s_i], cys[j + 1 - h], cxs[i], cys[j + 1]
                    rw, rd = rx1 - rx0, ry1 - ry0
                    if rw >= 1.0 and rd >= 1.0:
                        candidates[(rx0, ry0, rx1, ry1)] = rw * rd
            if cur_h > 0 and (not stack or stack[-1][1] < cur_h):
                stack.append((start_i, cur_h))

    # Keep non-dominated (non-nested) clear rectangles across aspect ratios without truncating feasible wings
    verified: list[tuple[float, float, float, float]] = []
    for rect, _ in sorted(candidates.items(), key=lambda kv: (-kv[1], kv[0])):
        rx0, ry0, rx1, ry1 = rect
        if any(vx0 <= rx0 + 1e-6 and vy0 <= ry0 + 1e-6 and vx1 >= rx1 - 1e-6 and vy1 >= ry1 - 1e-6 for vx0, vy0, vx1, vy1 in verified):
            continue
        if _rect_clear(*rect, poly=pts, setback_m=setback_m, exclusions=excl_pts):
            verified.append(rect)
            if len(verified) >= 64:
                break
    return verified
