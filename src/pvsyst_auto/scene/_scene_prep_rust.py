"""Rust-accelerated CAD DXF loop stitching & WebGL2 GPU instance buffer pre-packing (v0.31.0).

Provides exact dual-backend parity under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import base64
import math
import struct
from typing import Any

from pvsyst_auto._accel import get_rust_core

_QUAD_STRUCT = struct.Struct("<16f")


def _ear_clip_triangulate_py(pts: list[list[float]]) -> list[tuple[int, int, int]]:
    raw_n = len(pts)
    if raw_n < 3:
        return []
    ring: list[int] = []
    for i in range(raw_n):
        p = pts[i]
        if ring:
            prev = pts[ring[-1]]
            if math.hypot(p[0] - prev[0], p[1] - prev[1]) <= 1e-7:
                continue
        ring.append(i)
    while len(ring) > 2:
        first, last = pts[ring[0]], pts[ring[-1]]
        if math.hypot(first[0] - last[0], first[1] - last[1]) <= 1e-7:
            ring.pop()
        else:
            break
    n = len(ring)
    if n < 3:
        return []
    if n == 3:
        return [(ring[0], ring[1], ring[2])]
    area2 = sum(pts[ring[i]][0] * pts[ring[(i + 1) % n]][1] - pts[ring[(i + 1) % n]][0] * pts[ring[i]][1] for i in range(n))
    idx = list(ring) if area2 >= 0.0 else list(reversed(ring))

    def _cross2(a, b, c) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def _in_tri(p, a, b, c) -> bool:
        return _cross2(a, b, p) >= -1e-9 and _cross2(b, c, p) >= -1e-9 and _cross2(c, a, p) >= -1e-9

    tris: list[tuple[int, int, int]] = []
    guard = n * n + 10
    while len(idx) > 3 and guard > 0:
        guard -= 1
        clipped = False
        m = len(idx)
        for p_i in range(2):
            if clipped:
                break
            min_cr = 1e-9 if p_i == 0 else -1e-9
            for i in range(m):
                ia, ib, ic = idx[(i + m - 1) % m], idx[i], idx[(i + 1) % m]
                a, b, c = pts[ia], pts[ib], pts[ic]
                cr = _cross2(a, b, c)
                if cr <= min_cr:
                    continue
                if any(_in_tri(pts[ij], a, b, c) for ij in idx if ij not in (ia, ib, ic)):
                    continue
                if cr > 1e-12:
                    tris.append((ia, ib, ic))
                idx.pop(i)
                clipped = True
                break
        if not clipped:
            break
    if len(idx) == 3:
        tris.append((idx[0], idx[1], idx[2]))
    return tris


def _pack_webgl_instances_py(
    tables_in: list[tuple[list[list[float]], float, float, float, float]],
    terrain_verts: list[list[float]],
    terrain_tris: list[list[int]],
) -> tuple[bytes, bytes, bytes, int, int, int, int]:
    tin_bounds = []
    gx0 = gx1 = gy0 = gy1 = None
    for tri in terrain_tris:
        if len(tri) != 3:
            continue
        ia, ib, ic = tri[0], tri[1], tri[2]
        if ia >= len(terrain_verts) or ib >= len(terrain_verts) or ic >= len(terrain_verts):
            continue
        p0, p1, p2 = terrain_verts[ia], terrain_verts[ib], terrain_verts[ic]
        denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1])
        if abs(denom) <= 1e-12:
            continue
        x0, x1 = min(p0[0], p1[0], p2[0]), max(p0[0], p1[0], p2[0])
        y0, y1 = min(p0[1], p1[1], p2[1]), max(p0[1], p1[1], p2[1])
        gx0 = x0 if gx0 is None else min(gx0, x0)
        gx1 = x1 if gx1 is None else max(gx1, x1)
        gy0 = y0 if gy0 is None else min(gy0, y0)
        gy1 = y1 if gy1 is None else max(gy1, y1)
        tin_bounds.append((p0, p1, p2, denom, x0, x1, y0, y1))

    side = max(4, min(128, int(math.ceil(math.sqrt(len(tin_bounds)))))) if tin_bounds else 0
    cells: list[list[int]] = [[] for _ in range(side * side)]
    inv_cx = inv_cy = 0.0
    if tin_bounds and gx0 is not None and gx1 is not None and gy0 is not None and gy1 is not None:
        inv_cx = side / max(1e-3, gx1 - gx0)
        inv_cy = side / max(1e-3, gy1 - gy0)
        for ti, (_, _, _, _, x0, x1, y0, y1) in enumerate(tin_bounds):
            ix0 = max(0, min(side - 1, int(math.floor((x0 - gx0) * inv_cx))))
            ix1 = max(0, min(side - 1, int(math.floor((x1 - gx0) * inv_cx))))
            iy0 = max(0, min(side - 1, int(math.floor((y0 - gy0) * inv_cy))))
            iy1 = max(0, min(side - 1, int(math.floor((y1 - gy0) * inv_cy))))
            for iy in range(iy0, iy1 + 1):
                row_off = iy * side
                for ix in range(ix0, ix1 + 1):
                    cells[row_off + ix].append(ti)

    def _sample_z(x: float, y: float) -> float | None:
        if not tin_bounds or gx0 is None or gy0 is None:
            return None
        fx, fy = (x - gx0) * inv_cx, (y - gy0) * inv_cy
        if fx < -1e-4 or fy < -1e-4 or fx > side + 1e-4 or fy > side + 1e-4:
            return None
        ix = max(0, min(side - 1, int(math.floor(fx))))
        iy = max(0, min(side - 1, int(math.floor(fy))))
        for ti in cells[iy * side + ix]:
            p0, p1, p2, denom, x0, x1, y0, y1 = tin_bounds[ti]
            if x < x0 - 1e-4 or x > x1 + 1e-4 or y < y0 - 1e-4 or y > y1 + 1e-4:
                continue
            w1 = ((p1[1] - p2[1]) * (x - p2[0]) + (p2[0] - p1[0]) * (y - p2[1])) / denom
            w2 = ((p2[1] - p0[1]) * (x - p2[0]) + (p0[0] - p2[0]) * (y - p2[1])) / denom
            w3 = 1.0 - w1 - w2
            if w1 >= -1e-4 and w2 >= -1e-4 and w3 >= -1e-4:
                return w1 * p0[2] + w2 * p1[2] + w3 * p2[2]
        return None

    def _is_buried(cs: list[list[float]]) -> bool:
        if not tin_bounds or not cs:
            return False
        checked = 0
        for p in cs:
            gz = _sample_z(p[0], p[1])
            if gz is None or p[2] >= gz - 0.05:
                return False
            checked += 1
        return checked > 0

    inst_buf = bytearray()
    shd_buf = bytearray()
    extra_buf = bytearray()
    inst_n = shd_n = extra_n = buried_n = 0

    for cs, is_trk, shd, grp, gr_m in tables_in:
        if len(cs) < 3:
            continue
        buried = _is_buried(cs)
        if buried:
            buried_n += 1
        if len(cs) == 4:
            c0, c1, c2, c3 = cs[0], cs[1], cs[2], cs[3]
            packed = _QUAD_STRUCT.pack(
                c0[0], c0[1], c0[2], c1[0], c1[1], c1[2], c2[0], c2[1], c2[2], c3[0], c3[1], c3[2],
                is_trk, shd, grp, gr_m,
            )
            inst_buf.extend(packed)
            inst_n += 1
            if not buried:
                shd_buf.extend(packed)
                shd_n += 1
        else:
            for ia, ib, ic in _ear_clip_triangulate_py(cs):
                p0, p1, p2 = cs[ia], cs[ib], cs[ic]
                inst_buf.extend(_QUAD_STRUCT.pack(
                    p0[0], p0[1], p0[2], p1[0], p1[1], p1[2], p2[0], p2[1], p2[2], p2[0], p2[1], p2[2],
                    is_trk, shd, grp, gr_m,
                ))
                inst_n += 1
                if not buried:
                    extra_buf.extend(_QUAD_STRUCT.pack(
                        p0[0], p0[1], p0[2], p1[0], p1[1], p1[2], p2[0], p2[1], p2[2], p2[0], p2[1], p2[2],
                        0.0, 0.0, 0.0, 0.0,
                    ))
                    extra_n += 1
    return bytes(inst_buf), bytes(shd_buf), bytes(extra_buf), inst_n, shd_n, extra_n, buried_n


def pack_webgl_instances_if_rust(
    tables: list[dict[str, Any]],
    terrain_verts: list[list[float]] | None = None,
    terrain_tris: list[list[int]] | None = None,
    *,
    min_tables: int = 200,
) -> dict[str, Any] | None:
    """Pre-pack WebGL2 buffers during HTML export only when native Rust is active (zero Python-fallback slowdown)."""
    if len(tables) < min_tables:
        return None
    rs = get_rust_core()
    if rs is None or not hasattr(rs, "pack_webgl_instances_rs"):
        return None
    return pack_webgl_instances(tables, terrain_verts, terrain_tris)


def pack_webgl_instances(
    tables: list[dict[str, Any]],
    terrain_verts: list[list[float]] | None = None,
    terrain_tris: list[list[int]] | None = None,
) -> dict[str, Any]:
    """Pre-pack normalized 3D preview tables into base64 Float32 WebGL2 instance buffers (Rust or Python)."""
    t_in: list[tuple[list[list[float]], float, float, float, float]] = []
    for tbl in tables:
        cs = tbl.get("corners")
        if not cs or len(cs) < 3:
            continue
        t_in.append((
            [[float(p[0]), float(p[1]), float(p[2])] for p in cs],
            1.0 if tbl.get("tracker") else 0.0,
            float(tbl["shade"]) if isinstance(tbl.get("shade"), (int, float)) else -1.0,
            float(tbl["group"]) if isinstance(tbl.get("group"), (int, float)) else -1.0,
            float(tbl["grading_m"]) if isinstance(tbl.get("grading_m"), (int, float)) else -999.0,
        ))
    tv = [[float(v[0]), float(v[1]), float(v[2])] for v in (terrain_verts or ())]
    tt = [[int(t[0]), int(t[1]), int(t[2])] for t in (terrain_tris or ())]

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "pack_webgl_instances_rs"):
        inst_b, shd_b, extra_b, inst_n, shd_n, extra_n, buried_n = rs.pack_webgl_instances_rs(t_in, tv, tt)
        backend = "rust_webgl_pack"
    else:
        inst_b, shd_b, extra_b, inst_n, shd_n, extra_n, buried_n = _pack_webgl_instances_py(t_in, tv, tt)
        backend = "python_webgl_pack"

    return {
        "backend": backend,
        "inst_count": int(inst_n),
        "shd_quad_count": int(shd_n),
        "extra_shd_count": int(extra_n),
        "buried_count": int(buried_n),
        "inst_b64": base64.b64encode(inst_b).decode("ascii"),
        "shd_quad_b64": base64.b64encode(shd_b).decode("ascii"),
        "extra_shd_b64": base64.b64encode(extra_b).decode("ascii"),
    }
