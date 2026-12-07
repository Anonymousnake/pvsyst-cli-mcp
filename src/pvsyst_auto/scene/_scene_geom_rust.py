"""Rust bridge for 3D scene, CAD `.PVC`, exclusion & vector geometry."""
from __future__ import annotations

import math

from pvsyst_auto._accel import require_rust_core


def triangulate_polygon_2d_fast(ccw_pts: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Ear-clipping triangulation of a CCW simple 2D polygon via Rust."""
    pts = [(float(x), float(y)) for x, y in ccw_pts]
    rs = require_rust_core()
    return [tuple(t) for t in rs.triangulate_polygon_2d_rs(pts)]


def batch_rect_overlaps_polygons(
    rects: list[tuple[float, float, float, float]],
    polys: list[list[tuple[float, float]]],
    *,
    tol: float = 1e-7,
) -> list[bool]:
    """Batch-test rectangles ``(u0, u1, v0, v1)`` for positive-area overlap against exclusion polygons via Rust."""
    if not math.isfinite(float(tol)) or float(tol) < 0.0:
        raise ValueError("tol must be finite and >= 0")
    rs = require_rust_core()
    return list(rs.batch_rect_overlaps_polygons_rs(rects, polys, float(tol)))


def check_polygons_self_intersecting(polys: list[list[tuple[float, float]]]) -> list[bool]:
    """Batch-validate polygons for zero-length, fold-back, or self-intersecting edges via Rust."""
    rs = require_rust_core()
    return list(rs.check_polygons_self_intersecting_rs(polys))


def batch_table_corners_3d(
    specs: list[tuple[int, float, float, float, float, float, float, float, float, int, float, bool]],
) -> list[list[tuple[float, float, float]]]:
    """Compute 3D world corner quads for Fixed (0), Tracker (1), Dome (2), or DXF center-origin (3) tables via Rust."""
    rs = require_rust_core()
    return [list(q) for q in rs.batch_table_corners_3d_rs(specs)]


def convex_hull_2d_fast(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Compute 2D convex hull via Andrew's monotone chain in Rust."""
    rs = require_rust_core()
    return [tuple(p) for p in rs.convex_hull_2d_rs(pts)]


def extract_pvc_instances_top_quads(
    geoms: list[tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]],
    instances: list[tuple[int, list[float]]],
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    """Batch-transform shared Collada `.PVC` geometry templates + instances in Rust."""
    rs = require_rust_core()
    return [(list(q), tuple(n)) for q, n in rs.extract_pvc_top_quads_rs(geoms, instances)]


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
