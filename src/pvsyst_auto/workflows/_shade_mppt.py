"""Real-scene 3D SAH-BVH per-table annual shading & shade-aware MPPT/subarray clustering (v0.26.0).

Supports:
  1. Extracting real 3D obstacle & DEM triangles from PVsyst .VC0/.SHD files (reusing native report_layout parser)
     or Python layout specs (reusing native author.obstacle_profiles).
  2. Rayon-parallel Rust SAH-BVH 8760h per-table shading in PVsyst native frame (+X West, +Y South, +Z Up)
     or ENU frame, with dynamic tracker rotation & dome two-face expansion (exact 1:1 pure-Python fallback).
  3. Deterministic capacity-balanced shade-aware MPPT/subarray clustering (Rust + exact Python fallback).
  4. Native multi-subarray synthesis wiring (`subarray_allocations`) with exact PVsyst circuit divisibility checks.
"""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.workflows._bvh_surrogate import _DEG2RAD, generate_clear_sky_meteo

Vec3 = tuple[float, float, float]
Tri3 = tuple[Vec3, Vec3, Vec3]
Quad5 = tuple[Vec3, Vec3, Vec3, Vec3, int]
TrackerMeta = tuple[bool, float, float, bool]

_LOG = logging.getLogger(__name__)


def _box_to_tris(
    cx: float, cy: float, z0: float, wx: float, dy: float, h: float, az_deg: float = 0.0,
) -> list[Tri3]:
    """Convert an axis-aligned or azimuth-rotated 3D box (center x,y, base z0, dims wx,dy,h) into 12 triangles."""
    hx, hy = 0.5 * abs(wx), 0.5 * abs(dy)
    hz = abs(h)
    if hx <= 1e-6 or hy <= 1e-6 or hz <= 1e-6:
        return []
    ar = az_deg * _DEG2RAD
    ca, sa = math.cos(ar), math.sin(ar)

    def _pt(lx: float, ly: float, z: float) -> Vec3:
        return (cx + lx * ca - ly * sa, cy + lx * sa + ly * ca, z)

    b0, b1, b2, b3 = _pt(-hx, -hy, z0), _pt(hx, -hy, z0), _pt(hx, hy, z0), _pt(-hx, hy, z0)
    t0, t1, t2, t3 = _pt(-hx, -hy, z0 + hz), _pt(hx, -hy, z0 + hz), _pt(hx, hy, z0 + hz), _pt(-hx, hy, z0 + hz)
    return [
        (t0, t1, t2), (t0, t2, t3),
        (b0, b2, b1), (b0, b3, b2),
        (b0, b1, t1), (b0, t1, t0),
        (b1, b2, t2), (b1, t2, t1),
        (b2, b3, t3), (b2, t3, t2),
        (b3, b0, t0), (b3, t0, t3),
    ]


def _indexed_mesh_to_tris(verts_raw: Any, tris_raw: Any) -> list[Tri3]:
    if not isinstance(verts_raw, (list, tuple)) or not isinstance(tris_raw, (list, tuple)):
        return []
    verts: list[Vec3] = []
    for v in verts_raw:
        if isinstance(v, (list, tuple)) and len(v) >= 3:
            verts.append((float(v[0]), float(v[1]), float(v[2])))
    out: list[Tri3] = []
    n_v = len(verts)
    for t in tris_raw:
        if isinstance(t, (list, tuple)) and len(t) == 3 and all(isinstance(x, int) and not isinstance(x, bool) for x in t):
            a, b, c = int(t[0]), int(t[1]), int(t[2])
            if 0 <= a < n_v and 0 <= b < n_v and 0 <= c < n_v:
                out.append((verts[a], verts[b], verts[c]))
    return out


def _parse_vec3_field(raw: str) -> Vec3 | None:
    parts = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
    if len(parts) < 3:
        return None
    try:
        vals = (float(parts[0]), float(parts[1]), float(parts[2]))
        if all(math.isfinite(v) for v in vals):
            return vals
    except ValueError:
        return None
    return None


def _tree_to_tris(ox: float, oy: float, oz: float, crown_d: float, top_h: float) -> list[Tri3]:
    """Approximate a PVsyst oeTree as an 8-sided canopy prism + trunk box for BVH shading."""
    r = max(0.25, 0.5 * abs(crown_d))
    h = max(0.5, abs(top_h))
    z_crown = oz + 0.35 * h
    pts = [(ox + r * math.cos(2.0 * math.pi * k / 8.0), oy + r * math.sin(2.0 * math.pi * k / 8.0)) for k in range(8)]
    out: list[Tri3] = []
    for k in range(8):
        x0, y0 = pts[k]
        x1, y1 = pts[(k + 1) % 8]
        out.append(((x0, y0, z_crown), (x1, y1, z_crown), (x1, y1, oz + h)))
        out.append(((x0, y0, z_crown), (x1, y1, oz + h), (x0, y0, oz + h)))
    for k in range(1, 7):
        out.append(((pts[0][0], pts[0][1], oz + h), (pts[k][0], pts[k][1], oz + h), (pts[k + 1][0], pts[k + 1][1], oz + h)))
    trunk_w = max(0.2, min(0.8, 0.15 * crown_d))
    out.extend(_box_to_tris(ox, oy, oz, trunk_w, trunk_w, 0.35 * h, 0.0))
    return out


def _array_origin_shift(tables: list[dict[str, Any]]) -> Vec3 | None:
    if not tables:
        return None
    try:
        from pvsyst_auto.workflows.report_layout import _table_corners_3d
    except Exception:
        return None
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    for idx, tbl in enumerate(tables):
        if not isinstance(tbl, dict):
            continue
        try:
            cs = _table_corners_3d(tbl, idx)
        except Exception:
            cs = []
        for p in cs:
            if len(p) >= 3:
                xs.append(float(p[0]))
                ys.append(float(p[1]))
                zs.append(float(p[2]))
    if not xs:
        return None
    return (0.5 * (min(xs) + max(xs)), 0.5 * (min(ys) + max(ys)), min(zs))


def extract_variant_3d_obstacles(
    workspace: Path, proj: str, var: str, *, center_on_array: bool = False,
) -> list[Tri3]:
    """Extract real 3D obstacles and DEM terrain triangles in PVsyst native frame from .VC0/.SHD."""
    stem = Path(proj).stem
    vc_path = workspace / "Projects" / f"{stem}.{var}"
    if not vc_path.is_file():
        return []
    try:
        vc_text = vc_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []

    sources = [vc_text]
    shd_match = re.search(r"^\s*(?:ShdFile|OmbrageFile|ShadingFile)\s*=\s*(.+?)\s*$", vc_text, re.MULTILINE | re.IGNORECASE)
    if shd_match:
        shd_name = Path(shd_match.group(1).strip()).name
        shd_path = workspace / "Shadings" / shd_name
        if shd_path.is_file():
            try:
                sources.append(shd_path.read_text(encoding="utf-8-sig", errors="replace"))
            except OSError:
                pass

    tris: list[Tri3] = []
    parsed_tables: list[dict[str, Any]] = []
    # 1. Reuse native PVsyst parser (transforms, -1-delimited Faces, pvShdGenObject, oeTree & DEM ground)
    try:
        from pvsyst_auto.workflows.report_layout import extract_vc_layout_preview
        for src_text in sources:
            parsed = extract_vc_layout_preview(src_text)
            if not isinstance(parsed, dict):
                continue
            if not parsed_tables and isinstance(parsed.get("tables"), list):
                parsed_tables = list(parsed["tables"])
            for obs in parsed.get("obstacles") or ():
                if not isinstance(obs, dict):
                    continue
                if obs.get("vertices") and obs.get("triangles"):
                    tris.extend(_indexed_mesh_to_tris(obs["vertices"], obs["triangles"]))
                else:
                    tris.extend(_obstacle_dict_to_tris(obs))
            tm = parsed.get("terrain_mesh")
            if isinstance(tm, dict) and tm.get("vertices") and tm.get("triangles"):
                tris.extend(_indexed_mesh_to_tris(tm["vertices"], tm["triangles"]))
    except (ValueError, KeyError, TypeError) as exc:
        _LOG.warning('Falling back to simplified block parser after VC layout preview failed: %s', exc)

    if not tris:
        # 2. Fallback for simplified/synthetic pvShdObj box blocks
        in_obj = False
        obj_kind = ""
        fields: dict[str, str] = {}

        def _flush() -> None:
            if not in_obj:
                return
            k_low = obj_kind.lower()
            if any(tag in k_low for tag in ("pvshdarray", "pvshdshed", "pvshdfield", "pvtracker", "pvshdtable")):
                return
            orig = _parse_vec3_field(fields.get("Origine") or fields.get("DOrigine") or fields.get("Origin") or "0,0,0") or (0.0, 0.0, 0.0)
            try:
                dx = float(fields.get("DimX") or fields.get("Largeur") or fields.get("Width") or 0.0)
                dy = float(fields.get("DimY") or fields.get("Longueur") or fields.get("Depth") or 0.0)
                dz = float(fields.get("DimZ") or fields.get("Hauteur") or fields.get("Height") or 0.0)
                az = float(fields.get("Azimut") or fields.get("DAzimut") or fields.get("Azimuth") or 0.0)
            except ValueError:
                return
            if dx > 1e-4 and dy > 1e-4 and dz > 1e-4:
                tris.extend(_box_to_tris(orig[0] + 0.5 * dx, orig[1] + 0.5 * dy, orig[2], dx, dy, dz, az))

        for raw_ln in vc_text.splitlines():
            s = raw_ln.strip()
            if s.startswith("PVObject_") and "=" in s:
                _flush()
                obj_kind = s.split("=", 1)[1].strip()
                in_obj = obj_kind.lower().startswith("pvshd")
                fields = {}
                continue
            if s.startswith("End of PVObject"):
                _flush()
                in_obj = False
                obj_kind = ""
                fields = {}
                continue
            if in_obj and "=" in s:
                k, v = s.split("=", 1)
                fields[k.strip()] = v.strip()
        _flush()

    if center_on_array and tris and parsed_tables:
        shift = _array_origin_shift(parsed_tables)
        if shift is not None:
            sx, sy, sz = shift
            tris = [
                ((a[0] - sx, a[1] - sy, a[2] - sz), (b[0] - sx, b[1] - sy, b[2] - sz), (c[0] - sx, c[1] - sy, c[2] - sz))
                for a, b, c in tris
            ]
    return tris


def _obstacle_dict_to_tris(obs: dict[str, Any]) -> list[Tri3]:
    """Convert native author.py obstacle specs (building/wall/tree/mesh) OR simplified box/polygon dicts to triangles."""
    if obs.get("kind") == "tree":
        orig = obs.get("origin_m")
        if isinstance(orig, (list, tuple)) and len(orig) >= 3:
            ox, oy, oz = float(orig[0]), float(orig[1]), float(orig[2])
        else:
            ox = float(obs.get("x", obs.get("x_m", 0.0)))
            oy = float(obs.get("y", obs.get("y_m", 0.0)))
            oz = float(obs.get("z", obs.get("z_m", 0.0)))
        cd = float(obs.get("crown_diameter_m", obs.get("diameter_m", obs.get("width_m", 4.0))))
        th = float(obs.get("top_height_m", obs.get("height_m", obs.get("h", 6.0))))
        return _tree_to_tris(ox, oy, oz, cd, th)

    # 1. Native PVsyst author obstacle_profiles (exact building origin_m/roof, wall, indexed mesh)
    if obs.get("kind") in ("building", "wall", "mesh") and obs.get("name"):
        try:
            from pvsyst_auto.scene.author import obstacle_profiles
            recs = obstacle_profiles([obs])
            if recs and recs[0].get("vertices") and recs[0].get("triangles"):
                return _indexed_mesh_to_tris(recs[0].get("vertices"), recs[0].get("triangles"))
        except (ValueError, KeyError, TypeError) as exc:
            _LOG.warning('Falling back to generic mesh/box conversion after obstacle profile parsing failed: %s', exc)

    # 2. Raw indexed mesh dict {"vertices": [...], "triangles": [[i, j, k], ...]}
    if isinstance(obs.get("vertices"), (list, tuple)) and isinstance(obs.get("triangles"), (list, tuple)):
        return _indexed_mesh_to_tris(obs["vertices"], obs["triangles"])

    # 3. Direct coordinate triangles [{"triangles": [(v0, v1, v2), ...]}]
    if isinstance(obs.get("triangles"), list):
        out: list[Tri3] = []
        for tri in obs["triangles"]:
            if (
                isinstance(tri, (list, tuple)) and len(tri) == 3
                and all(isinstance(v, (list, tuple)) and len(v) >= 3 for v in tri)
            ):
                out.append((
                    (float(tri[0][0]), float(tri[0][1]), float(tri[0][2])),
                    (float(tri[1][0]), float(tri[1][1]), float(tri[1][2])),
                    (float(tri[2][0]), float(tri[2][1]), float(tri[2][2])),
                ))
        if out:
            return out

    # 4. Extruded polygon obstacle
    poly = obs.get("polygon") or obs.get("footprint")
    if isinstance(poly, (list, tuple)) and len(poly) >= 3:
        z0 = float(obs.get("z", obs.get("z_m", obs.get("base_z_m", 0.0))))
        h = float(obs.get("h", obs.get("height_m", obs.get("height", 3.0))))
        if h > 1e-4:
            pts2 = [(float(p[0]), float(p[1])) for p in poly]
            n_p = len(pts2)
            out = []
            for j in range(n_p):
                x0, y0 = pts2[j]
                x1, y1 = pts2[(j + 1) % n_p]
                out.append(((x0, y0, z0), (x1, y1, z0), (x1, y1, z0 + h)))
                out.append(((x0, y0, z0), (x1, y1, z0 + h), (x0, y0, z0 + h)))
            for j in range(1, n_p - 1):
                out.append((
                    (pts2[0][0], pts2[0][1], z0 + h),
                    (pts2[j][0], pts2[j][1], z0 + h),
                    (pts2[j + 1][0], pts2[j + 1][1], z0 + h),
                ))
            return out

    # 5. Box / building with origin_m or center (x, y)
    wx = float(obs.get("w", obs.get("width_m", obs.get("dx", 4.0))))
    dy = float(obs.get("d", obs.get("depth_m", obs.get("length_m", obs.get("dy", 4.0)))))
    h = float(obs.get("h", obs.get("height_m", obs.get("height", obs.get("dz", 4.0)))))
    az = float(obs.get("azimuth_deg", obs.get("rotation_deg", 0.0)))
    if isinstance(obs.get("origin_m"), (list, tuple)) and len(obs["origin_m"]) >= 3:
        ox, oy, oz = float(obs["origin_m"][0]), float(obs["origin_m"][1]), float(obs["origin_m"][2])
        lx, ly = (float(obs.get("length_m", wx)), float(obs.get("width_m", dy))) if "length_m" in obs else (wx, dy)
        return _box_to_tris(ox + 0.5 * lx, oy + 0.5 * ly, oz, lx, ly, h, az)
    cx = float(obs.get("x", obs.get("x_m", obs.get("center_x", 0.0))))
    cy = float(obs.get("y", obs.get("y_m", obs.get("center_y", 0.0))))
    z0 = float(obs.get("z", obs.get("z_m", obs.get("base_z_m", 0.0))))
    return _box_to_tris(cx, cy, z0, wx, dy, h, az)


def extract_spec_3d_scene_geometry(
    tables: list[dict[str, Any]],
    obstacles: list[dict[str, Any]] | None = None,
    terrain_mesh: Any = None,
    *,
    default_gcr: float = 0.35,
    default_phi_max_deg: float = 55.0,
    default_backtracking: bool = True,
) -> tuple[list[Quad5], list[tuple[float, float]], list[Tri3], list[TrackerMeta], list[int]]:
    """Convert layout table dicts, 3D obstacles, and DEM TIN into BVH primitives."""
    from pvsyst_auto.workflows.report_layout import _table_corners_3d

    table_quads: list[Quad5] = []
    centroids: list[tuple[float, float]] = []
    tracker_meta: list[TrackerMeta] = []
    source_indices: list[int] = []
    quad_id = 0

    for t_idx, tbl in enumerate(tables):
        if not isinstance(tbl, dict):
            continue
        is_trk = bool(tbl.get("kind") == "tracker" or "axis_azimuth_deg" in tbl or "axis_tilt_deg" in tbl or tbl.get("tracker"))
        is_unsplit_dome = bool(
            (tbl.get("kind") == "dome" or "dome_footprint_depth_m" in tbl) and "dome_face" not in tbl
        )
        variants = [{**tbl, "kind": "dome", "dome_face": "front"}, {**tbl, "kind": "dome", "dome_face": "back"}] if is_unsplit_dome else [tbl]
        for sub_tbl in variants:
            if isinstance(sub_tbl.get("corners"), list) and len(sub_tbl["corners"]) >= 4:
                cs = [(float(p[0]), float(p[1]), float(p[2])) for p in sub_tbl["corners"][:4]]
            elif any(k in sub_tbl for k in ("origin_m", "long_shed_m", "larg_shed_m", "footprint", "polygon", "kind", "axis_azimuth_deg")):
                cs = [(float(p[0]), float(p[1]), float(p[2])) for p in _table_corners_3d(sub_tbl, t_idx)[:4]]
            else:
                tx = float(sub_tbl.get("x", sub_tbl.get("x_m", 0.0)))
                ty = float(sub_tbl.get("y", sub_tbl.get("y_m", 0.0)))
                tz = float(sub_tbl.get("z", sub_tbl.get("z_m", 0.8)))
                tw = float(sub_tbl.get("width_m", sub_tbl.get("length_m", sub_tbl.get("w", 10.0))))
                td = float(sub_tbl.get("depth_m", sub_tbl.get("chord_m", sub_tbl.get("d", 3.5))))
                tilt = float(sub_tbl.get("tilt_deg", sub_tbl.get("tilt", 20.0)))
                azim = float(sub_tbl.get("azimuth_deg", sub_tbl.get("azimuth", 0.0)))
                cs = [(float(p[0]), float(p[1]), float(p[2])) for p in _table_corners_3d({
                    "origin_m": [tx + 0.5 * tw, ty, tz],
                    "long_shed_m": tw, "larg_shed_m": td,
                    "tilt_deg": tilt, "azimuth_deg": azim,
                }, t_idx)[:4]]
            if len(cs) < 4:
                continue
            table_quads.append((cs[0], cs[1], cs[2], cs[3], quad_id))
            centroids.append((
                0.25 * (cs[0][0] + cs[1][0] + cs[2][0] + cs[3][0]),
                0.25 * (cs[0][1] + cs[1][1] + cs[2][1] + cs[3][1]),
            ))
            gcr_t = float(sub_tbl.get("gcr", default_gcr))
            phi_t = float(sub_tbl.get("phi_max_deg", sub_tbl.get("max_phi_deg", default_phi_max_deg)))
            bt_t = bool(sub_tbl.get("backtracking", default_backtracking))
            tracker_meta.append((is_trk, gcr_t, phi_t, bt_t))
            source_indices.append(t_idx)
            quad_id += 1

    obstacle_tris: list[Tri3] = []
    for obs in (obstacles or ()):
        if isinstance(obs, dict):
            obstacle_tris.extend(_obstacle_dict_to_tris(obs))

    if terrain_mesh is not None:
        if isinstance(terrain_mesh, dict) and terrain_mesh.get("vertices") and terrain_mesh.get("triangles"):
            obstacle_tris.extend(_indexed_mesh_to_tris(terrain_mesh["vertices"], terrain_mesh["triangles"]))
        elif hasattr(terrain_mesh, "vertices") and hasattr(terrain_mesh, "triangles"):
            obstacle_tris.extend(_indexed_mesh_to_tris(terrain_mesh.vertices, terrain_mesh.triangles))

    return table_quads, centroids, obstacle_tris, tracker_meta, source_indices


def analyze_scene_annual_shading(
    *,
    latitude_deg: float,
    table_quads: list[Quad5],
    obstacle_tris: list[Tri3] | None = None,
    ghi: list[float] | None = None,
    dhi: list[float] | None = None,
    samples_per_table: int = 5,
    pvsyst_frame: bool = True,
    tracker_meta: list[TrackerMeta] | None = None,
) -> tuple[list[float], list[list[float]], float, str]:
    """Compute per-table annual shading loss (%) and 24-dim seasonal profiles (Rust SAH-BVH or Python)."""
    if (ghi is None) != (dhi is None):
        raise ValueError("Provide both ghi and dhi or omit both for clear-sky meteo")
    if ghi is None or dhi is None:
        ghi, dhi, _ = generate_clear_sky_meteo(latitude_deg)
    obs = list(obstacle_tris or [])
    rs = require_rust_core()
    losses, profs, overall = rs.raycast_scene_annual_shading_rs(
        float(latitude_deg), ghi, dhi, table_quads, obs, int(samples_per_table), bool(pvsyst_frame), tracker_meta,
    )
    return list(losses), [list(p) for p in profs], float(overall), "rust_bvh"


def plan_shade_aware_mppt_grouping(
    *,
    tables: list[dict[str, Any]],
    obstacles: list[dict[str, Any]] | None = None,
    terrain_mesh: Any = None,
    latitude_deg: float = 35.0,
    n_groups: int = 2,
    ghi: list[float] | None = None,
    dhi: list[float] | None = None,
    samples_per_table: int = 5,
    spatial_weight: float = 0.15,
    max_imbalance_ratio: float = 1.25,
    pvsyst_frame: bool = True,
    mismatch_weighted: bool = False,
    cell_layout: str = "half_cut",
    mlpe_eta: float = 0.988,
    include_shading_table: bool = False,
) -> dict[str, Any]:
    """End-to-end real-scene BVH shading + shade-aware MPPT/subarray grouping plan."""
    quads, centroids, obs_tris, trk_meta, src_idxs = extract_spec_3d_scene_geometry(
        tables, obstacles=obstacles, terrain_mesh=terrain_mesh,
    )
    if not quads:
        return {
            "enabled": False, "backend": "none", "table_count": 0, "obstacle_triangles": len(obs_tris),
            "table_shading_pct": [], "table_mppt_group": [], "group_summary": [],
            "overall_beam_loss_pct": 0.0, "variance_reduction_pct": 0.0,
        }
    losses_q, profs_q, overall, backend = analyze_scene_annual_shading(
        latitude_deg=latitude_deg, table_quads=quads, obstacle_tris=obs_tris,
        ghi=ghi, dhi=dhi, samples_per_table=samples_per_table,
        pvsyst_frame=pvsyst_frame, tracker_meta=trk_meta,
    )
    if len(src_idxs) != len(tables):
        n_src = len(tables)
        agg_l = [0.0] * n_src
        agg_p = [[0.0] * 24 for _ in range(n_src)]
        agg_c = [[0.0, 0.0] for _ in range(n_src)]
        agg_n = [0] * n_src
        for qi, si in enumerate(src_idxs):
            agg_l[si] += losses_q[qi]
            for b in range(24):
                agg_p[si][b] += profs_q[qi][b]
            agg_c[si][0] += centroids[qi][0]
            agg_c[si][1] += centroids[qi][1]
            agg_n[si] += 1
        valid_s = [i for i in range(n_src) if agg_n[i] > 0]
        losses = [agg_l[i] / agg_n[i] for i in valid_s]
        profs = [[agg_p[i][b] / agg_n[i] for b in range(24)] for i in valid_s]
        cents_use = [(agg_c[i][0] / agg_n[i], agg_c[i][1] / agg_n[i]) for i in valid_s]
    else:
        losses, profs, cents_use = losses_q, profs_q, centroids

    rs = require_rust_core()
    mism_out: dict[str, Any] | None = None
    losses_for_cluster, profs_for_cluster = losses, profs
    if mismatch_weighted:
        from pvsyst_auto.workflows._shade_mismatch import simulate_string_electrical_mismatch
        pre_mism = simulate_string_electrical_mismatch(
            latitude_deg=latitude_deg, table_quads=quads, obstacle_tris=obs_tris,
            mppt_groups=[0] * len(quads), ghi_8760=ghi, dhi_8760=dhi,
            cell_layout=cell_layout, pvsyst_frame=pvsyst_frame, mlpe_eta=mlpe_eta,
            tracker_meta=trk_meta, skip_string_compare=True,
        )
        el_q = pre_mism["table_electrical_loss_pct"]
        ep_q = pre_mism["table_mismatch_profiles_24d"]
        if len(src_idxs) != len(tables):
            n_src = len(tables)
            agg_el = [0.0] * n_src
            agg_ep = [[0.0] * 24 for _ in range(n_src)]
            agg_en = [0] * n_src
            for qi, si in enumerate(src_idxs):
                agg_el[si] += el_q[qi]
                for b in range(24):
                    agg_ep[si][b] += ep_q[qi][b]
                agg_en[si] += 1
            valid_s = [i for i in range(n_src) if agg_en[i] > 0]
            losses_for_cluster = [agg_el[i] / agg_en[i] for i in valid_s]
            profs_for_cluster = [[agg_ep[i][b] / agg_en[i] for b in range(24)] for i in valid_s]
        else:
            losses_for_cluster = el_q
            profs_for_cluster = ep_q

    assign, grp_means, b_var, c_var, v_red = rs.cluster_shade_aware_mppt_rs(
        cents_use, losses_for_cluster, profs_for_cluster, int(n_groups), float(spatial_weight), float(max_imbalance_ratio),
    )

    if mismatch_weighted:
        from pvsyst_auto.workflows._shade_mismatch import simulate_string_electrical_mismatch
        if len(src_idxs) != len(tables):
            valid_s = sorted(set(src_idxs))
            s_to_pos = {si: pos for pos, si in enumerate(valid_s)}
            quad_groups = [int(assign[s_to_pos[si]]) for si in src_idxs]
        else:
            quad_groups = [int(a) for a in assign]
        mism_out = simulate_string_electrical_mismatch(
            latitude_deg=latitude_deg, table_quads=quads, obstacle_tris=obs_tris,
            mppt_groups=quad_groups, ghi_8760=ghi, dhi_8760=dhi,
            cell_layout=cell_layout, pvsyst_frame=pvsyst_frame, mlpe_eta=mlpe_eta,
            tracker_meta=trk_meta, skip_string_compare=False,
        )
        mism_out.pop("table_mismatch_profiles_24d", None)

    k_eff = len(grp_means)
    summary: list[dict[str, Any]] = []
    for g in range(k_eff):
        cnt = sum(1 for a in assign if a == g)
        tag = "Unshaded" if g == 0 else ("Shaded" if g == k_eff - 1 else f"Mid{g}")
        summary.append({
            "mppt_group": g,
            "label": f"MPPT_{g + 1}_{tag}",
            "table_count": cnt,
            "table_share": round(cnt / len(assign), 4),
            "mean_annual_shading_pct": round(float(grp_means[g]), 3),
        })
    shd_tbl_out: dict[str, Any] | None = None
    if include_shading_table:
        if trk_meta and any(m[0] > 0.5 for m in trk_meta):
            shd_tbl_out = {
                "enabled": False,
                "reason": "Static 2D (altitude x azimuth) shading factor tables apply to fixed-tilt scenes; tracker scenes use dynamic hourly tracker raycasting",
            }
        else:
            from pvsyst_auto.workflows._shading_table import compute_orientation_shading_tables
            shd_tbl_out = compute_orientation_shading_tables(
                table_quads=quads, obstacle_tris=obs_tris, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
            )

    return {
        "enabled": True,
        "backend": backend,
        "coordinate_frame": "pvsyst" if pvsyst_frame else "enu",
        "table_count": len(losses),
        "collector_quad_count": len(quads),
        "obstacle_triangles": len(obs_tris),
        "overall_beam_loss_pct": round(float(overall), 3),
        "baseline_variance": round(float(b_var), 4),
        "clustered_variance": round(float(c_var), 4),
        "variance_reduction_pct": round(float(v_red), 2),
        "group_count": k_eff,
        "group_summary": summary,
        "table_shading_pct": [round(float(x), 3) for x in losses],
        "table_mppt_group": [int(a) for a in assign],
        **({"electrical_mismatch": mism_out} if mism_out is not None else {}),
        **({"shading_factor_table": shd_tbl_out} if shd_tbl_out is not None else {}),
    }


def _partition_positive_ints(total: int, weights: list[float]) -> list[int]:
    """Largest-remainder integer partition guaranteeing each entry >= 1 and exact sum == total."""
    raw = [total * w for w in weights]
    base = [max(1, int(math.floor(x))) for x in raw]
    while sum(base) > total:
        idx = max((i for i in range(len(base)) if base[i] > 1), key=lambda i: base[i] - raw[i])
        base[idx] -= 1
    rem = total - sum(base)
    order = sorted(range(len(base)), key=lambda i: raw[i] - base[i], reverse=True)
    for j in range(rem):
        base[order[j % len(base)]] += 1
    return base


def build_shade_aware_explicit_subarrays(
    *,
    group_summary: list[dict[str, Any]],
    n_mod_serie: int,
    total_strings: int,
    total_inverters: int,
    mppt_per_inverter: int,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Convert shade-aware MPPT group shares into PVsyst-valid `subarray_allocations`."""
    k = len(group_summary)
    if k < 2:
        return None, "Fewer than 2 shade groups produced; single subarray retained"
    if total_inverters < 1 or mppt_per_inverter < 1 or n_mod_serie < 1:
        return None, "Invalid inverter/MPPT/series count for subarray partitioning"
    if total_strings < k:
        return None, f"total_strings ({total_strings}) < shade group count ({k}); cannot assign >=1 string per subarray"

    total_mppt = total_inverters * mppt_per_inverter
    if total_strings % total_mppt != 0:
        return None, (
            f"total_strings ({total_strings}) is not divisible by total MPPT inputs ({total_mppt} = "
            f"{total_inverters}x{mppt_per_inverter}); PVsyst independent MPPT subarrays require uniform strings/MPPT"
        )
    str_per_mppt = total_strings // total_mppt
    shares = [max(0.0, float(g["table_share"])) for g in group_summary]
    s_sum = sum(shares) or 1.0
    shares = [x / s_sum for x in shares]

    if total_inverters >= k:
        inv_counts = _partition_positive_ints(total_inverters, shares)
        str_per_inv = total_strings // total_inverters
        out: list[dict[str, Any]] = []
        for idx, (g_info, ni) in enumerate(zip(group_summary, inv_counts), start=1):
            n_mppt = ni * mppt_per_inverter
            ns = ni * str_per_inv
            out.append({
                "subarray_id": idx,
                "comment": str(g_info["label"]),
                "n_mod_serie": int(n_mod_serie),
                "n_string_ch": int(ns),
                "n_inv_mppt": int(n_mppt),
                "n_inverter": int(ni),
                "orientation_id": 1,
                "power_sharing_inverter_id": -1,
            })
        return out, None

    if mppt_per_inverter >= k:
        per_inv_mppts = _partition_positive_ints(mppt_per_inverter, shares)
        out = []
        for idx, (g_info, m_per_inv) in enumerate(zip(group_summary, per_inv_mppts), start=1):
            n_mppt = m_per_inv * total_inverters
            ns = n_mppt * str_per_mppt
            out.append({
                "subarray_id": idx,
                "comment": str(g_info["label"]),
                "n_mod_serie": int(n_mod_serie),
                "n_string_ch": int(ns),
                "n_inv_mppt": int(n_mppt),
                "n_inverter": int(total_inverters),
                "orientation_id": 1,
                "power_sharing_inverter_id": 0,
            })
        return out, None

    return None, (
        f"Inverter count ({total_inverters}) and per-inverter MPPTs ({mppt_per_inverter}) are both below "
        f"requested shade group count ({k})"
    )


def _resolve_site_latitude(store: Any, kwargs: dict[str, Any], spec: dict[str, Any]) -> float:
    latitude = kwargs.get("site_latitude")
    if latitude is None:
        latitude = (spec.get("weather") or {}).get("latitude")
    if latitude is None:
        from pvsyst_auto.project.paths import workspace_file
        from pvsyst_auto.weather.horizon import read_site_coordinates

        ws, name = getattr(store, "workspace", None), kwargs.get("site_name")
        if ws is None or not name:
            raise ValueError("site latitude unavailable: supply site_latitude or a site file")
        coords = read_site_coordinates(workspace_file(Path(ws), "Sites", name, ".SIT"))
        if coords is None:
            raise ValueError(f"no readable coordinates in {name}")
        latitude = coords[0]
    if isinstance(latitude, bool) or not -90.0 <= float(latitude) <= 90.0:
        raise ValueError("site latitude must be in [-90, 90]")
    return float(latitude)


def _utility_summary(preview: dict[str, Any]) -> dict[str, Any]:
    if preview.get("utility_summary") is None:
        preview["utility_summary"] = {}
    return preview["utility_summary"]


def maybe_apply_shade_aware_mppt_synthesis(
    store: Any,
    *,
    kwargs: dict[str, Any],
    synth_preview: dict[str, Any],
    capacity_plan: dict[str, Any],
    ond_info: dict[str, Any],
    spec: dict[str, Any],
    synthesize_fn: Any,
) -> dict[str, Any]:
    """Run real-scene Rust BVH shading + MPPT clustering and re-synthesize multi-subarray .VC0 when feasible."""
    req_k = spec.get("shade_mppt_groups")
    if req_k is not None and (type(req_k) is not int or not 2 <= req_k <= 12):
        raise ValueError("shade_mppt_groups must be an integer in [2, 12]")
    if not spec.get("shade_aware_mppt"):
        return synth_preview
    u_sum = _utility_summary(synth_preview)

    def fallback(reason: str) -> dict[str, Any]:
        u_sum.setdefault("warnings", []).append(f"shade_aware_mppt: {reason}; using linear shading")
        u_sum["shade_aware_mppt"] = {
            "enabled": False, "subarrays_written": False, "requested_mode": "shade_aware_mppt",
            "applied_mode": "linear_shading", "fallback_reason": reason, "reason": reason,
        }
        return synth_preview

    g3d = u_sum.get("ground_3d_layout") if isinstance(u_sum, dict) else None
    tables = list(g3d.get("tables") or []) if isinstance(g3d, dict) else []
    obstacles_use = kwargs.get("obstacles")
    t_mesh = g3d.get("terrain_mesh") if isinstance(g3d, dict) else None

    vc0_txt = synth_preview.get("vc0_text")
    if (len(tables) < 2 or kwargs.get("field_type") == "Dome") and isinstance(vc0_txt, str):
        try:
            from pvsyst_auto.workflows.report_layout import extract_vc_layout_preview
            parsed_vc = extract_vc_layout_preview(vc0_txt)
            if isinstance(parsed_vc, dict) and len(parsed_vc.get("tables") or []) >= 2:
                tables = list(parsed_vc["tables"])
                if not obstacles_use and parsed_vc.get("obstacles"):
                    obstacles_use = list(parsed_vc["obstacles"])
                if t_mesh is None and parsed_vc.get("terrain_mesh"):
                    t_mesh = parsed_vc["terrain_mesh"]
        except Exception as exc:
            return fallback(f"VC0 layout parsing failed: {exc}")

    if len(tables) < 2:
        return fallback("fewer than 2 3D tables available")

    if t_mesh is None and isinstance(kwargs.get("terrain"), dict):
        try:
            from pvsyst_auto.scene.terrain import build_terrain_mesh
            t_mesh = build_terrain_mesh(kwargs["terrain"], workspace=getattr(store, "workspace", None))
            if t_mesh is None:
                raise ValueError("no terrain mesh returned")
        except Exception as exc:
            return fallback(f"terrain mesh construction failed: {exc}")

    try:
        lat = _resolve_site_latitude(store, kwargs, spec)
    except Exception as exc:
        return fallback(f"site latitude resolution failed: {exc}")

    ond_el = (ond_info or {}).get("electrical") or {}
    ond_fields = ond_el.get("fields") if isinstance(ond_el.get("fields"), dict) else {}
    nb_mppt_ond = (ond_fields.get("NbMPPT") or {}).get("value") if isinstance(ond_fields.get("NbMPPT"), dict) else None
    mppt_per_inv = max(1, int(
        capacity_plan.get("mppt_per_inverter") or nb_mppt_ond or ond_el.get("nb_mppt") or ond_el.get("n_mppt") or 1
    ))
    tot_inv = max(1, int(capacity_plan.get("inverter_count") or kwargs.get("n_inverter") or 1))
    tot_str = max(1, int(capacity_plan.get("string_count") or kwargs.get("n_string_ch") or 1))
    n_ser = max(1, int(capacity_plan.get("series_modules") or kwargs.get("n_mod_serie") or 1))

    n_groups = req_k if req_k is not None else min(4, max(2, min(tot_inv * mppt_per_inv, len(tables))))
    plan = plan_shade_aware_mppt_grouping(
        tables=tables,
        obstacles=obstacles_use,
        terrain_mesh=t_mesh,
        latitude_deg=lat,
        n_groups=n_groups,
        pvsyst_frame=True,
    )
    subarrays_written = False
    reason: str | None = None
    sub_orients = kwargs.get("sub_orientations")
    if kwargs.get("field_type") == "Dome":
        reason = "PVsyst dome two-orientation scenes use fixed orientation-pair wiring; per-table clusters emitted for 3D preview & field stringing"
    elif isinstance(sub_orients, (list, tuple)) and len(sub_orients) >= 2:
        reason = "Multi-orientation scene uses orientation-mapped subarrays; preserved multi-orientation wiring"
    elif capacity_plan.get("explicit_subarrays") or kwargs.get("subarray_allocations"):
        reason = "Caller already supplied explicit subarray allocations; preserved caller wiring"
    elif plan.get("enabled"):
        sub_specs, reason = build_shade_aware_explicit_subarrays(
            group_summary=plan["group_summary"],
            n_mod_serie=n_ser,
            total_strings=tot_str,
            total_inverters=tot_inv,
            mppt_per_inverter=mppt_per_inv,
        )
        if sub_specs:
            new_kw = dict(kwargs)
            new_kw["subarray_allocations"] = sub_specs
            try:
                re_synth = synthesize_fn(store, **new_kw)
                subarrays_written = "SubArrayId=2" in (re_synth.get("vc0_text") or "")
                if subarrays_written:
                    u_sum = _utility_summary(re_synth)
                    synth_preview = re_synth
                else:
                    reason = "Re-synthesis did not produce multiple subarrays"
                plan["subarray_allocations"] = sub_specs
            except Exception as exc:
                reason = f"Re-synthesis with shade-aware subarray_allocations failed: {exc}"

    plan["latitude_deg"] = round(lat, 4)
    plan["subarrays_written"] = subarrays_written
    plan["requested_mode"] = "shade_aware_mppt"
    plan["applied_mode"] = "subarray_mppt_allocation" if subarrays_written else "linear_shading"
    plan["fallback_reason"] = None if subarrays_written else (reason or "subarray MPPT allocation not applied")
    plan["wiring_granularity"] = "subarray_mppt_allocation"
    plan["wiring_note"] = (
        "PVsyst .VC0 PVObject_SystemCircuit stores balanced subarray string/MPPT counts; "
        "per-table assignments are emitted in table_mppt_group for 3D preview and field stringing."
    )
    if not (isinstance(g3d, dict) and isinstance(g3d.get("tables"), list) and len(g3d["tables"]) >= 2):
        plan["analyzed_tables"] = tables
    if not subarrays_written:
        u_sum.setdefault("warnings", []).append(f"shade_aware_mppt: {plan['fallback_reason']}; using linear shading")
    if reason:
        plan["subarray_write_reason"] = reason
    u_sum["shade_aware_mppt"] = plan
    return synth_preview
