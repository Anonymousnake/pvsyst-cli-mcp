"""Rust-accelerated CAD DXF loop stitching & WebGL2 GPU instance buffer pre-packing."""
from __future__ import annotations

import base64
from typing import Any

from pvsyst_auto._accel import require_rust_core


def pack_webgl_instances_if_rust(
    tables: list[dict[str, Any]],
    terrain_verts: list[list[float]] | None = None,
    terrain_tris: list[list[int]] | None = None,
    *,
    min_tables: int = 200,
) -> dict[str, Any] | None:
    """Pre-pack WebGL2 buffers during HTML export via native Rust for large scenes."""
    if len(tables) < min_tables:
        return None
    return pack_webgl_instances(tables, terrain_verts, terrain_tris)


def pack_webgl_instances(
    tables: list[dict[str, Any]],
    terrain_verts: list[list[float]] | None = None,
    terrain_tris: list[list[int]] | None = None,
) -> dict[str, Any]:
    """Pre-pack normalized 3D preview tables into base64 Float32 WebGL2 instance buffers via Rust."""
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

    rs = require_rust_core()
    inst_b, shd_b, extra_b, inst_n, shd_n, extra_n, buried_n = rs.pack_webgl_instances_rs(t_in, tv, tt)
    backend = "rust_webgl_pack"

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
